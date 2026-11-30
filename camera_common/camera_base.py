"""
CameraBase: the part of a camera driver that does not talk to the camera, so
every driver configures itself and saves snapshots the same way.

A driver subclasses it and provides _PARAMETERS (config key -> default and
setter, applied in order), _LOG (prefix of its messages), _connect_camera(),
_query_static_metadata(), capture_frame(), set_exposure(), aoi / set_aoi(),
max_value and close(). Its __init__ calls super().__init__(config), sets up
its own state (driver DLL, SDK) and then self._open(). It gets:

- the config dict, data_root (created), camera_id and the metadata cache;
- _open(): connect, apply the config, cache the metadata, and close the
  camera again if any of it fails (else nothing else can open it until
  Python exits);
- exposure_us / gain_db from the cache (the setters keep it current);
- snapshot(): one frame saved as data_*.npy with metadata_*.json and
  preview_*.png, the same files whatever the camera.
"""

import json
from datetime import datetime
from pathlib import Path

import numpy as np


class CameraBase:

    _PARAMETERS: dict = {}   # config key -> {"default", "setter" (method name), optional "requires"(config) -> bool}
    _LOG = "[Camera]"

    def __init__(self, config: dict):
        self._cfg = config
        self.data_root = Path(config["data_root"])
        self.data_root.mkdir(parents=True, exist_ok=True)
        self.camera_id = config.get("camera_id")
        self._camera_metadata = {}

    def _open(self):
        """Connect, apply the config, then cache the metadata (last: it records what the camera actually set)."""
        try:
            self._connect_camera()
            self._apply_initial_settings()
            self._camera_metadata = self._query_static_metadata()
        except Exception:
            try:
                self.close()
            except Exception:
                pass
            raise

    def _apply_initial_settings(self):
        """Each parameter of _PARAMETERS, in its order: the config's value, else its default (None: left alone)."""
        for param, spec in self._PARAMETERS.items():
            value = self._cfg.get(param)
            if value is None:
                value = spec.get("default")
            requires = spec.get("requires")
            if value is None or (requires is not None and not requires(self._cfg)):
                continue
            getattr(self, spec["setter"])(value)

    @property
    def exposure_us(self) -> float:
        """Exposure in force (µs), from the cache."""
        return self._camera_metadata["exposure_us"]

    @property
    def gain_db(self) -> float:
        return self._camera_metadata["gain_db"]

    def snapshot(
        self,
        experiment_name: str,
        comment: str = "",
        save_preview: bool = False,
        save_metadata: bool = True,
        path: str | Path = None,
        filename: str = None,
        exposure_time_us: float = None,
        cropping_params: dict = None,
        plot_psf_3d: bool = False,
    ) -> tuple[np.ndarray, Path]:
        """
        Take one frame and save it in `path`, else in
        data_root/<experiment_name>/snapshot_<timestamp>/: data_<stem>.npy (the
        raw frame), metadata_<stem>.json (the cached camera metadata, the readout
        region of this frame as "aoi", timestamp, comment) and, with save_preview,
        preview_<stem>.png (plus a 3-D plot with plot_psf_3d); <stem> is
        `filename`, else the timestamp. exposure_time_us and cropping_params
        (offset_px, width_px, height_px) hold for this frame only: the exposure
        and readout region in force before are restored afterwards.
        Returns the frame and its folder.
        """
        timestamp = datetime.now().strftime("%Y_%m_%d-%H_%M_%S")
        base_dir = self.data_root / experiment_name / f"snapshot_{timestamp}" if path is None else Path(path)
        base_dir.mkdir(parents=True, exist_ok=True)
        stem = timestamp if filename is None else filename

        previous_exposure_us, previous_aoi = self.exposure_us, self.aoi
        if exposure_time_us is not None:
            self.set_exposure(exposure_time_us)
            print(f"{self._LOG} Exposure {exposure_time_us} us for this snapshot")
        if cropping_params is not None:
            self.set_aoi(**cropping_params)
        try:
            img = self.capture_frame()
            metadata = {**self._camera_metadata, "aoi": self.aoi, "timestamp": timestamp, "comment": comment}
        finally:
            if cropping_params is not None:
                a = previous_aoi
                self.set_aoi((a["offset_x"], a["offset_y"]), a["width"], a["height"])
            if exposure_time_us is not None:
                self.set_exposure(previous_exposure_us)
                print(f"{self._LOG} Exposure back to {previous_exposure_us:.0f} us")

        np.save(base_dir / f"data_{stem}.npy", img)
        if save_preview:
            from .plot_helpers import save_psf_2d, save_psf_3d
            title = f"{experiment_name}\n{timestamp}"
            save_psf_2d(img, base_dir / f"preview_{stem}.png", title=title, max_value=self.max_value)
            if plot_psf_3d:
                name_3d = f"preview_3d_{timestamp}.png" if filename is None else f"preview_3d_{filename}_{timestamp}.png"
                save_psf_3d(img, base_dir / name_3d, title=title, max_value=self.max_value)
        if save_metadata:
            (base_dir / f"metadata_{stem}.json").write_text(json.dumps(metadata, indent=4))

        print(f"{self._LOG} Snapshot saved to {base_dir}")
        return img, base_dir
