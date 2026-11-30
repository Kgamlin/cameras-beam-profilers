"""
Minimal camera abstraction for Allied Vision cameras using vmbpy.

Purpose
-------
This class provides a clean interface to:
- configure camera parameters declaratively
- acquire single frames (fast)
- save snapshot data with cached metadata

Design principles
-----------------
- Camera configuration is slow and happens once
- Snapshots are fast and never query hardware
- All camera metadata is cached internally

Live mode (for camera_live_view): start_live() streams frames into a
one-frame buffer that grab_latest() empties; stop_live() ends it. Exposure
and gain can be changed while streaming; set_aoi() / reset_aoi() restart the
stream around the change. The properties exposure_us, gain_db, aoi,
sensor_width / sensor_height, pixel_size_um (from the config, the camera does
not report it) and the ranges exposure_range_us() / gain_range_db() complete
the interface. Alvium and Mako (GigE) cameras share it; features whose names
differ between the families are looked up by _feature().
"""

import threading
import time

import numpy as np
from pathlib import Path
import vmbpy as vpy
import matplotlib.pyplot as plt
from vmbpy import AccessMode

from camera_common import CameraBase

# vmbpy's errors share only a private base class
VMB_ERRORS = (vpy.VmbCameraError, vpy.VmbFeatureError, vpy.VmbFrameError, vpy.VmbSystemError,
              vpy.VmbTransportLayerError, vpy.VmbTimeout)


class AlviumG1(CameraBase):
    """
    Snapshot-oriented camera class.
    """

    _LOG = "[Camera]"

    # ---------- Pixel format ----------
    # Candidates for pixel_format="auto", highest bit depth first
    _MONO_FORMATS = ("Mono16", "Mono14", "Mono12", "Mono10", "Mono8")

    # ---------- Declarative parameter registry ----------
    _PARAMETERS = {
        "exposure_auto": {
            "default": False,
            "setter": "set_exposure_auto",
        },
        "pixel_format": {
            "default": "auto",
            "setter": "set_pixel_format",
        },
        "gain_auto": {
            "default": False,
            "setter": "set_gain_auto",
        },
        "exposure_us": {
            "default": 6000,
            "setter": "set_exposure",
            "requires": lambda cfg: not cfg.get("exposure_auto", False),
        },
        "gain_db": {
            "default": 0.0,
            "setter": "set_gain",
            "requires": lambda cfg: not cfg.get("gain_auto", False),
        },
    }

    # ---------- Initialization ----------

    def __init__(self, config: dict):
        """
        Initialize camera and apply configuration.

        Parameters
        ----------
        config : dict
            Configuration dictionary.

            Required keys
            -------------
            data_root : str
                Root directory where snapshot data will be stored.

            Optional keys
            -------------
            camera_id : str or None
            exposure_us : float or None
            gain_db : float or None
            exposure_auto : bool or None
            gain_auto : bool or None
            use_camera_roi : bool
                True (default) keeps the AOI the camera already has, e.g. one
                set in Vimba X Viewer. False resets to the full sensor.
            pixel_format : str or None
                "auto" (highest Mono bit depth the camera supports) or an
                explicit format such as "Mono8", "Mono10", "Mono12".
        """
        super().__init__(config)
        self.vmb = vpy.VmbSystem.get_instance()
        self.vmb.__enter__()  # enter ONCE; close() shuts Vimba down (else its threads keep Python from exiting)
        self._open()

    # ---------- Camera connection ----------

    # GigE cameras (Mako) appear in Vimba's list only once its discovery has run, ~3 s after start
    _DISCOVERY_S = 6.0

    def _wait_for_cameras(self) -> list:
        """Real cameras (Vimba X Camera Simulator skipped), the wanted one if camera_id is set,
        waiting up to _DISCOVERY_S for GigE discovery."""
        deadline = time.monotonic() + self._DISCOVERY_S
        while True:
            cams = [c for c in self.vmb.get_all_cameras() if "Simulator" not in c.get_interface_id()]
            if self.camera_id is not None:
                cams = [c for c in cams if c.get_id() == self.camera_id]
            if cams or time.monotonic() > deadline:
                return cams
            time.sleep(0.25)

    def _connect_camera(self):
        """
        Connect to the Allied Vision camera.
        """
        cams = self._wait_for_cameras()
        if self.camera_id is not None:
            self.cam = cams[0] if cams else self.vmb.get_camera_by_id(self.camera_id)
        else:
            if not cams:
                raise RuntimeError(
                    "No Allied Vision cameras found. Check the camera is plugged in "
                    "and not open in another program (e.g. Vimba X Viewer)."
                )
            #here I decide which amera gets connected might need to be changed eventually
            self.cam = cams[0]
            self.camera_id = self.cam.get_id()

        print(self.cam.get_access_mode(), "\n now setting to Full")
        try:
            self.set_access_mode("Full")
            self.cam._open()  # explicit, once
            self._opened = True
        except vpy.VmbCameraError as exc:
            raise RuntimeError(
                f"[Camera] Could not open '{self.camera_id}' in Full access mode.\n"
                f"  Another process (e.g. Vimba Viewer) likely has the camera open.\n"
                f"  Close that application and run again.\n"
                f"  Underlying error: {exc}"
            ) from exc

        self._set_packet_size()

        # Keep whatever AOI the camera already has (e.g. set in Vimba X Viewer)
        # unless the caller asked for the full sensor.
        if self._cfg.get("use_camera_roi", True):
            offx, offy, w, h = self.get_roi()
            if (w, h) != (self.cam.Width.get_range()[1], self.cam.Height.get_range()[1]):
                print(f"[Camera] Using the camera's ROI: {w}x{h} at ({offx}, {offy}). "
                      f"Set use_camera_roi=False for the full sensor.")
            else:
                print(f"AOI: {w} {h} {offx} {offy}")
        else:
            self._uncrop_camera()

    # Bandwidth with standard 1500-byte packets when the config gives none. The camera's full 115 MB/s
    # is then ~77 000 packets/s, more than a USB-to-Ethernet adapter receives: a Mako G-131B behind a
    # Realtek USB GbE lost 28 % of the packets at 115 MB/s and 11 % at 70 MB/s (no complete frame),
    # none at 40 MB/s (14 fps of 12-bit full frames). Jumbo packets need ~5x fewer and keep the full rate.
    _BANDWIDTH_STANDARD_PACKETS = 40e6

    def _set_packet_size(self):
        """
        GigE cameras (Mako): the network packet size must fit the link. A camera
        left at jumbo packets (8228 bytes) behind a USB-to-Ethernet adapter or an
        unconfigured switch delivers only incomplete frames. Uses the config key
        "packet_size" (bytes) when given, else lets Vimba negotiate the largest
        size the link carries (GVSPAdjustPacketSize), else falls back to 1500.

        The config key "stream_bytes_per_second" caps the camera's bandwidth
        (StreamBytesPerSecond, clipped to its range). A lower rate spaces the
        packets out, for a host that loses them in bursts although each one fits
        the link (USB-to-Ethernet adapters). None: _BANDWIDTH_STANDARD_PACKETS
        with standard 1500-byte packets, the camera's own setting with jumbo packets.
        """
        if (size := self._optional("GevSCPSPacketSize")) is None:
            return                                   # not a GigE camera
        wanted = self._cfg.get("packet_size")
        if wanted is None:
            try:
                stream = self.cam.get_streams()[0]
                stream.GVSPAdjustPacketSize.run()
                while not stream.GVSPAdjustPacketSize.is_done():
                    time.sleep(0.01)
            except (*VMB_ERRORS, AttributeError, IndexError):
                wanted = 1500
        if wanted is not None:
            size.set(int(wanted))
        bandwidth = self._optional("StreamBytesPerSecond")
        rate = self._cfg.get("stream_bytes_per_second")
        if rate is None and size.get() <= 1500:
            rate = self._BANDWIDTH_STANDARD_PACKETS
        if rate is not None and bandwidth is not None:
            lo, hi = bandwidth.get_range()
            bandwidth.set(int(min(max(rate, lo), hi)))
        print(f"[Camera] GigE packet size: {size.get()} bytes"
              + (f", bandwidth {bandwidth.get() / 1e6:.0f} MB/s" if bandwidth is not None else ""))

    # Vimba's GigE stream: receive driver (Filter or Socket) and packet/frame counters since the stream opened
    _STREAM_REPORT = ("GevSCPSPacketSize", "StreamBytesPerSecond", "PayloadSize", "GVSPDriver",
                      "StatPacketReceived", "StatPacketMissed", "StatPacketResent", "StatPacketUnavailable",
                      "StatFrameDelivered", "StatFrameDropped", "StatFrameUnderrun")

    def stream_report(self) -> str:
        """Stream settings and Vimba's packet counters (GigE), to tell why frames arrive broken."""
        try:
            owners = [self.cam.get_streams()[0], self.cam]
        except (*VMB_ERRORS, AttributeError, IndexError):
            owners = [self.cam]
        parts = []
        for name in self._STREAM_REPORT:
            for owner in owners:
                try:
                    parts.append(f"{name} {owner.get_feature_by_name(name).get()}")
                    break
                except (*VMB_ERRORS, AttributeError):
                    pass
        return ", ".join(parts) or "no stream features"

    def _broken_frames_message(self, broken: dict, complete: int) -> str:
        """What arrived broken (frame status -> count), the stream report, and what to change."""
        n = sum(broken.values())
        msg = (f"[Camera] {n} of {n + complete} frames arrived broken "
               f"({', '.join(f'{status} {k}' for status, k in broken.items())}).\n  {self.stream_report()}")
        if "Incomplete" in broken:
            msg += ("\n  Incomplete: packets were lost between the camera and Vimba. Lower the bandwidth "
                    "(config 'stream_bytes_per_second', e.g. 25e6) or enable jumbo frames on the network "
                    "adapter; 'packet_size': 1500 only helps if the packet size above is larger.")
        if "TooSmall" in broken:
            msg += "\n  TooSmall: the frame is larger than its buffer. Try config 'pixel_format': 'Mono8'."
        return msg

    def reconnect(self):
        """
        Open the camera again after its connection was lost, keeping Vimba running. A GigE camera
        drops its host when the heartbeat stops, e.g. while Windows Modern Standby suspends this
        process (screen locked). Applies the config settings as at start; the caller restores what
        it changed since (exposure, gain, readout region) and restarts live mode. Raises
        RuntimeError while the camera is not back yet.
        """
        self._live = False
        for step in (self.cam.stop_streaming, self.cam._close):   # best effort: the old link may be dead
            try:
                step()
            except Exception:
                pass
        self._opened = False
        self._connect_camera()          # waits for the camera to be discovered again
        self._apply_initial_settings()

    def close(self):
        try:
            if getattr(self, "_opened", False):
                # best effort: a failed stop (e.g. Vimba's low-level VmbCError) must not keep the camera
                # open, or a GigE camera stays locked until its heartbeat times out
                for step in (self.stop_live, lambda: self.cam.set_pixel_format(vpy.PixelFormat.Mono8)):
                    try:
                        step()
                    except Exception as err:
                        print(f"[Camera] while closing: {type(err).__name__} {err}")
                self.cam._close()
        finally:
            if hasattr(self, "vmb"):
                self.vmb._shutdown()  # <-- NOT __exit__()

    # ---------- Area of interest ----------

    def get_roi(self) -> tuple[int, int, int, int]:
        """
        Current area of interest as (offset_x, offset_y, width, height), in pixels.
        """
        return (
            int(self.cam.OffsetX.get()),
            int(self.cam.OffsetY.get()),
            int(self.cam.Width.get()),
            int(self.cam.Height.get()),
        )

    def _uncrop_camera(self):
        # Reset offsets first (many cameras require this order)
        offx_min, offx_max = self.cam.OffsetX.get_range()
        offy_min, offy_max = self.cam.OffsetY.get_range()

        self.cam.OffsetX.set(offx_min)
        self.cam.OffsetY.set(offy_min)

        # Then set width/height to maximum
        w_min, w_max = self.cam.Width.get_range()
        h_min, h_max = self.cam.Height.get_range()

        self.cam.Width.set(w_max)
        self.cam.Height.set(h_max)

        print(
            "AOI:",
            self.cam.Width.get(),
            self.cam.Height.get(),
            self.cam.OffsetX.get(),
            self.cam.OffsetY.get(),
        )
    
    def _crop_camera(
            self,
            offset_px: tuple[int, int] = (0, 0),
            width_px: int = None,
            height_px: int = None,
            ):
        if width_px is None or height_px is None:
            print("[Camera] No cropping params given, skipping crop.")
            return

        # Alvium requires: reset offsets → set size → set offsets. The size ranges shrink with the offsets
        # (max width = sensor width − OffsetX), so they are read after the reset, else a region larger than
        # the current one is clipped to what the current offsets leave.
        offx_min, _ = self.cam.OffsetX.get_range()
        offy_min, _ = self.cam.OffsetY.get_range()
        self.cam.OffsetX.set(offx_min)
        self.cam.OffsetY.set(offy_min)
        w_min, w_max = self.cam.Width.get_range()
        h_min, h_max = self.cam.Height.get_range()

        w_inc = self.cam.Width.get_increment()
        h_inc = self.cam.Height.get_increment()
        ox_inc = self.cam.OffsetX.get_increment() or 1
        oy_inc = self.cam.OffsetY.get_increment() or 1

        # Clamp offset and size to valid hardware ranges, then align to increment
        ox = (int(np.clip(offset_px[0], offx_min, w_max - w_min)) // ox_inc) * ox_inc
        oy = (int(np.clip(offset_px[1], offy_min, h_max - h_min)) // oy_inc) * oy_inc
        w  = max((int(np.clip(width_px,  w_min, w_max - ox)) // w_inc) * w_inc, w_min)
        h  = max((int(np.clip(height_px, h_min, h_max - oy)) // h_inc) * h_inc, h_min)

        self.cam.Width.set(w)
        self.cam.Height.set(h)
        self.cam.OffsetX.set(ox)
        self.cam.OffsetY.set(oy)

        print(f"[Camera] AOI set: offset=({ox}, {oy}), size=({w}x{h})")

    # ---------- Metadata cache ----------

    def _query_static_metadata(self) -> dict:
        """
        Query camera metadata once and return JSON-safe values.
        """
        metadata = {
            "camera_id": self.camera_id,
            "pixel_format": str(self.px_format),
            "bit_depth": self.bit_depth,

            "resolution": [
                int(self.cam.SensorHeight.get()),
                int(self.cam.SensorWidth.get()),
            ],

            "exposure_us": float(self._feature(self._EXPOSURE_TIME).get()),
            "gain_db": self.gain_db,
            "exposure_auto": str(f.get()) if (f := self._optional("ExposureAuto")) is not None else None,
            "gain_auto": str(f.get()) if (f := self._optional("GainAuto")) is not None else None,
        }
        return metadata

    # ---------- Parameter wrappers (update cache) ----------

    # Features whose name differs between camera families: (Alvium, Mako)
    _EXPOSURE_TIME = ("ExposureTime", "ExposureTimeAbs")

    def _feature(self, names: tuple):
        """
        Return the first feature in `names` that this camera provides.
        """
        for name in names:
            try:
                return self.cam.get_feature_by_name(name)
            except vpy.VmbFeatureError:
                pass
        raise AttributeError(f"Camera '{self.camera_id}' has none of the features {names}")

    def _optional(self, name: str):
        """The feature `name`, or None when this camera (or the Vimba simulator) lacks it."""
        try:
            return self.cam.get_feature_by_name(name)
        except vpy.VmbFeatureError:
            return None

    def set_exposure(self, exposure_us: float):
        """
        Set camera exposure time (microseconds).
        """
        if (auto := self._optional("ExposureAuto")) is not None:
            auto.set("Off")
        self._feature(self._EXPOSURE_TIME).set(exposure_us)

        self._camera_metadata["exposure_us"] = exposure_us
        self._camera_metadata["exposure_auto"] = False

    def set_gain(self, gain_db: float):
        """
        Set camera analog gain (dB).
        """

        if (auto := self._optional("GainAuto")) is not None:
            auto.set("Off")
        if (gain := self._optional("Gain")) is None:
            print("[Camera] This camera has no Gain feature; gain not set.")
            return
        gain.set(gain_db)

        self._camera_metadata["gain_db"] = gain_db
        self._camera_metadata["gain_auto"] = False

    def set_exposure_auto(self, enabled: bool = True):
        """
        Enable or disable automatic exposure.
        """
        if (auto := self._optional("ExposureAuto")) is not None:
            auto.set("Continuous" if enabled else "Off")
        self._camera_metadata["exposure_auto"] = enabled

    def set_gain_auto(self, enabled: bool = True):
        """
        Enable or disable automatic gain.
        """
        if (auto := self._optional("GainAuto")) is not None:
            auto.set("Continuous" if enabled else "Off")
        self._camera_metadata["gain_auto"] = enabled

    def set_pixel_format(self, format="auto"):
        """
        Set camera pixel format.

        "auto" picks the highest Mono bit depth the camera supports.
        An explicit name (e.g. "Mono10") must be supported by the camera.
        """
        supported = {str(f) for f in self.cam.get_pixel_formats()}
        mono_supported = [f for f in self._MONO_FORMATS if f in supported]

        if format == "auto":
            if not mono_supported:
                raise RuntimeError(
                    f"Camera supports no Mono pixel format. Available: {sorted(supported)}"
                )
            format = mono_supported[0]
        elif format not in supported:
            raise ValueError(
                f"Pixel format '{format}' not supported by this camera. "
                f"Mono formats available: {mono_supported}"
            )

        self.px_format = getattr(vpy.PixelFormat, format)
        self.cam.set_pixel_format(self.px_format)

        self.bit_depth = int(format.removeprefix("Mono"))
        self.max_value = 2 ** self.bit_depth - 1
        self._camera_metadata["pixel_format"] = format
        self._camera_metadata["bit_depth"] = self.bit_depth
        print(f"[Camera] Pixel format: {format} ({self.bit_depth}-bit)")

    def set_access_mode(self, mode="Full"):
        """
        Set camera access mode (i.e. Full, 1/4,...)
        """
        if "Full" == mode:
            self.cam.set_access_mode(AccessMode.Full)
        else:
            print("Access mode not supported/setup in AlviumG1 wrapper")
            pass

    # ---------- Image acquisition ----------

    def capture_frame(self) -> np.ndarray:
        """
        Acquire a single image frame using continuous acquisition.

        Returns
        -------
        np.ndarray
            Raw camera image (uint16, values 0 to self.max_value).
        """

        if self._live:                      # get_frame() is not allowed while streaming: take the next live frame
            t0 = time.perf_counter()
            img = self.grab_latest()
            while img is None and time.perf_counter() - t0 < 2.0:
                time.sleep(0.005)
                img = self.grab_latest()
            if img is None:
                raise RuntimeError("[Camera] No frame from the live stream within 2 s")
            return img

        prev_mode = self.cam.AcquisitionMode.get()
        self.cam.AcquisitionMode.set("Continuous")

        frame = self.cam.get_frame(timeout_ms=2000)
        if frame.get_status() != vpy.FrameStatus.Complete:
            self.cam.AcquisitionMode.set(prev_mode)
            raise RuntimeError(self._broken_frames_message({frame.get_status().name: 1}, 0))
        if frame.get_pixel_format() != self.px_format:
            frame = frame.convert_pixel_format(self.px_format)

        self.cam.AcquisitionMode.set(prev_mode)

        img = frame.as_numpy_ndarray()[:, :, 0]
        return img.astype(np.uint16, copy=False)

    # ---------- Live mode ----------

    _live = False
    _lock = threading.Lock()

    def start_live(self):
        """Stream frames into a one-frame buffer (see grab_latest)."""
        if self._live:
            return
        self._latest, self._frame_count, self._t_live = None, 0, time.perf_counter()
        self._complete, self._broken, self._reported = 0, {}, False   # since start: complete, status -> count
        self.cam.AcquisitionMode.set("Continuous")
        self.cam.start_streaming(self._on_frame, buffer_count=5)
        self._live = True

    def stop_live(self):
        if self._live:
            self._live = False
            self.cam.stop_streaming()

    @property
    def live(self) -> bool:
        return self._live

    def _on_frame(self, cam, stream, frame):
        """vmbpy frame handler (runs in a Vimba thread): keep the newest complete frame, count broken ones."""
        try:
            status = frame.get_status()
            if status == vpy.FrameStatus.Complete:
                converted = frame if frame.get_pixel_format() == self.px_format \
                    else frame.convert_pixel_format(self.px_format)
                img = converted.as_numpy_ndarray()[:, :, 0].astype(np.uint16)   # copies out of the buffer
                with self._lock:
                    self._latest = img
                    self._frame_count += 1
                    self._complete += 1
            else:
                with self._lock:
                    self._broken[status.name] = self._broken.get(status.name, 0) + 1
        finally:
            cam.queue_frame(frame)

    def grab_latest(self) -> np.ndarray | None:
        """The newest frame since the previous call, or None. Reports once when 20 frames arrived broken."""
        with self._lock:
            img, self._latest = self._latest, None
            report = not self._reported and sum(self._broken.values()) >= 20
            broken, complete = dict(self._broken), self._complete
        if report:
            self._reported = True
            print(self._broken_frames_message(broken, complete))   # here, not in the Vimba thread: reads features
        return img

    def frame_rate(self) -> float:
        """Frames received per second since the previous call (measured)."""
        now = time.perf_counter()
        with self._lock:
            n, self._frame_count = self._frame_count, 0
        dt, self._t_live = now - self._t_live, now
        return n / dt if dt > 0 else 0.0

    # ---------- Viewer interface: current values, ranges, readout region ----------

    @property
    def exposure_us(self) -> float:
        return float(self._feature(self._EXPOSURE_TIME).get())

    @property
    def gain_db(self) -> float:
        try:
            return float(self.cam.Gain.get())
        except (vpy.VmbFeatureError, AttributeError):
            return 0.0

    def exposure_range_us(self) -> tuple[float, float]:
        lo, hi = self._feature(self._EXPOSURE_TIME).get_range()
        return float(lo), float(hi)

    def gain_range_db(self) -> tuple[float, float]:
        try:
            lo, hi = self.cam.Gain.get_range()
            return float(lo), float(hi)
        except (vpy.VmbFeatureError, AttributeError):
            return 0.0, 0.0

    @property
    def sensor_width(self) -> int:
        return int(self.cam.SensorWidth.get())

    @property
    def sensor_height(self) -> int:
        return int(self.cam.SensorHeight.get())

    @property
    def pixel_size_um(self) -> float | None:
        """From the config ("pixel_size_um"); Vimba does not report it."""
        return self._cfg.get("pixel_size_um")

    @property
    def aoi(self) -> dict:
        offset_x, offset_y, width, height = self.get_roi()
        return dict(offset_x=offset_x, offset_y=offset_y, width=width, height=height)

    def set_aoi(self, offset_px: tuple[int, int], width_px: int, height_px: int):
        """Readout region (aligned to the camera's increments); the stream is restarted around it."""
        was_live = self._live
        self.stop_live()
        self._crop_camera(offset_px, width_px, height_px)
        self._camera_metadata["aoi"] = self.aoi
        if was_live:
            self.start_live()

    def reset_aoi(self):
        was_live = self._live
        self.stop_live()
        self._uncrop_camera()
        self._camera_metadata["aoi"] = self.aoi
        if was_live:
            self.start_live()

    def plot(
            self,
            experiment_name: str | None = None,
            npy_path: str | Path | None = None,
            cmap=None,
    ):
        """
        Plot a snapshot image.

        If npy_path is given, plot that file.
        Otherwise, plot the most recent snapshot of the given experiment.
        If experiment_name is None, uses the last snapshot taken.

        Parameters
        ----------
        experiment_name : str or None
            Experiment directory name.
        npy_path : str | Path or None
            Explicit path to a .npy file.
        cmap : matplotlib colormap or None
            Colormap to use.  Defaults to PSF_CMAP (black → blue → green)
            with a fixed 0 to self.max_value linear scale.  Pass any
            matplotlib colormap to override.

        """
        from camera_common.plot_helpers import PSF_CMAP
        if cmap is None:
            cmap = PSF_CMAP

        # -------- Resolve image path --------
        if npy_path is not None:
            npy_path = Path(npy_path)
            exp_dir = npy_path.parent.parent
            snapshot_dir = npy_path.parent
            if not npy_path.exists():
                raise FileNotFoundError(npy_path)

        else:
            exp_dir = self.data_root / experiment_name
            snapshot_dirs = sorted(
                exp_dir.glob("snapshot_*"),
                key=lambda p: p.stat().st_mtime,
            )
            if not snapshot_dirs:
                raise FileNotFoundError("No snapshots found.")

            snapshot_dir = snapshot_dirs[-1]

            npy_files = list(snapshot_dir.glob("data_*.npy"))
            if not npy_files:
                raise FileNotFoundError("No .npy data file found.")

            npy_path = npy_files[0]

        # -------- Load & plot --------
        img = np.load(npy_path)
        timestamp = snapshot_dir.name.replace("snapshot_", "")

        fig, ax = plt.subplots(figsize=(8, 6))
        im = ax.imshow(
            img,
            cmap=cmap,
            vmin=0,
            vmax=self.max_value,
            origin="upper",
            interpolation="nearest",
        )
        cbar = fig.colorbar(im, ax=ax, fraction=0.046, pad=0.04)
        cbar.set_label(f"Intensity (counts, {self.bit_depth}-bit)", fontsize=10)
        cbar.set_ticks(np.linspace(0, self.max_value, 5).round().astype(int))
        ax.set_xlabel("x (pixels)")
        ax.set_ylabel("y (pixels)")

        ax.set_title(f"{exp_dir.name}\n{timestamp}", fontsize=10)
        fig.tight_layout()
        plt.show()


def list_cameras(include_simulators: bool = False, wait_s: float = 4.0) -> list[dict]:
    """
    Allied Vision cameras Vimba X sees, for a camera picker: driver, camera_id
    (the Vimba ID, which AlviumG1 opens), model, and status "free" or "in use"
    (another program has it, so full access is not permitted). Nothing is
    opened. GigE cameras appear only once Vimba's discovery has run, hence the
    wait. include_simulators: also list the Vimba X camera simulators.
    """
    with vpy.VmbSystem.get_instance() as vmb:
        time.sleep(wait_s)
        found = {}
        for cam in vmb.get_all_cameras():
            if "Simulator" in cam.get_interface_id() and not include_simulators:
                continue
            # a GigE camera reached through two network interfaces is listed once per interface, with the same ID:
            # keep one entry, "free" if it is free through any of them
            free = AccessMode.Full in cam.get_permitted_access_modes()
            if cam.get_id() not in found or free:
                found[cam.get_id()] = dict(driver="alvium", camera_id=cam.get_id(),
                                           model=f"Allied Vision {cam.get_model()}", status="free" if free else "in use")
        return list(found.values())
