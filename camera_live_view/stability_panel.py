"""
Position stability log in the live viewer's Measurements dock: how far, and
on what timescale, does the spot drift?

Choose the interval, start, and the 2D Gaussian fits of the viewer (up to 10
a second) are averaged over each interval: one logged point per interval, the
mean centre with its standard deviation and the number of fits (interval 0:
every fit is a point). The live plot shows x and y of the points minus the
first one against the time since the start, in the units of the fit menu (px
or µm on the sensor). Leave it running as long as the drift needs; Stop saves.

Folder (as the power-meter scan): <folder>/<name>_<YYYY_MM_DD-HH_MM_SS>/ with
stability.csv, a row per point written as it comes (a crash loses at most
the interval being averaged): t_s (mean time of its fits, since the start),
x_px, y_px (mean fitted centre), x_sd_px, y_sd_px (standard deviation of the
fits, empty for one fit), n_fits, w_major_px, w_minor_px (mean 1/e² radii) and
peak_counts (mean fitted peak), in sensor pixels with the top-left pixel at 0;
scan.json with the interval, the camera, its settings and the start time
(started_unix_s puts t_s on the clock), and once stopped the duration and the
mean, standard deviation, range and drift (last - first) of the points' x and
y; stability.png, x and y against time.

    meta, rows = load_stability(folder)       # rows["t_s"], rows["x_px"], ...

LiveView builds the panel, passes it every successful fit (on_fit(), sensor
pixels) and calls shutdown() when it closes. From the viewer it uses: cam
(exposure_us, gain_db), data_root, _settings, _aoi, _raw_last, _region(),
fit_on, fit_units, fit_window and fit_in_region.
"""

import csv
import time
from pathlib import Path

import numpy as np
import pyqtgraph as pg
from matplotlib.figure import Figure
from pyqtgraph.Qt import QtCore, QtWidgets

from .position_scan import PositionScan

DATA_FILE = "stability.csv"
COLUMNS = ("t_s", "x_px", "y_px", "x_sd_px", "y_sd_px", "n_fits", "w_major_px", "w_minor_px", "peak_counts")


def time_unit(span_s: float) -> tuple[float, str]:
    """(seconds per unit, unit) to show a time span in: s up to 2 min, min up to 2 h, then h."""
    if span_s < 120:
        return 1.0, "s"
    return (60.0, "min") if span_s < 7200 else (3600.0, "h")


def stability_figure(rows, title: str = "") -> Figure:
    """x and y of the logged centres against the time since the start (sensor px), one panel each."""
    t = np.asarray(rows["t_s"], float)
    per, unit = time_unit(t[-1] if len(t) else 0.0)
    style = "o-" if len(t) <= 500 else "-"
    fig = Figure(figsize=(9, 6))
    axes = fig.subplots(2, 1, sharex=True)
    for ax, key, colour in zip(axes, ("x", "y"), ("C0", "C1")):
        ax.plot(t / per, np.asarray(rows[f"{key}_px"], float), style, ms=3, lw=0.8, color=colour)
        ax.set_ylabel(f"{key} (sensor px)")
        ax.grid(alpha=0.3)
    axes[-1].set_xlabel(f"time since the start ({unit})")
    axes[0].set_title(title)
    fig.tight_layout()
    return fig


def load_stability(folder: str | Path) -> tuple[dict, np.ndarray]:
    """(scan.json contents, rows as a structured array with the COLUMNS as fields)."""
    folder = Path(folder)
    meta = PositionScan.load(folder).meta
    rows = np.genfromtxt(folder / meta.get("data_file", DATA_FILE), delimiter=",", names=True, ndmin=1)
    return meta, rows


class StabilityPanel(QtWidgets.QGroupBox):

    REDRAW_S = 0.5          # plot and status at most this often

    def __init__(self, viewer):
        super().__init__()
        self.viewer = viewer
        self._log = None                    # running log: dict(scan, file, writer, t0, interval, fits)
        self._data = np.empty((1024, 3))    # t_s, x_px, y_px of the logged points: the first _n rows
        self._n = 0
        self._redrawn = 0.0
        store = QtCore.QSettings(*viewer._settings)

        help_text = QtWidgets.QLabel(
            "How far, and on what timescale, does the spot drift? Choose the interval, start, leave it running, "
            "stop: the Gaussian fits (up to 10 / s) are averaged over each interval into one point (mean centre, "
            "its standard deviation, number of fits). The plot shows x and y minus their first value against "
            "time, in the units of the fit menu. The points go to &lt;folder&gt;/&lt;name&gt;_&lt;time&gt;/"
            "stability.csv as they come (sensor px), with scan.json and a plot when stopped.")
        help_text.setWordWrap(True)
        help_text.setStyleSheet("color: gray")

        self.interval = QtWidgets.QDoubleSpinBox()
        self.interval.setRange(0.0, 3600.0)
        self.interval.setDecimals(1)
        self.interval.setSuffix(" s")
        self.interval.setSpecialValueText("every fit")       # shown at 0
        self.interval.setValue(float(store.value("stab_interval_s", 30.0)))
        self.interval.setToolTip("One point per interval: the mean of the fits in it. 0 logs every fit "
                                 "(up to 10 / s).")
        self.name = QtWidgets.QLineEdit(str(store.value("stab_name", "stability")))
        self.folder = QtWidgets.QLineEdit(str(store.value("stab_folder", viewer.data_root / "stability_data")))
        self.folder.setToolTip("Each log is saved in a new subfolder <name>_<time> of this folder")
        self._browse_btn = QtWidgets.QPushButton("…")
        self._browse_btn.setMaximumWidth(30)
        self._browse_btn.clicked.connect(lambda: self._browse())
        folder_row = QtWidgets.QHBoxLayout()
        folder_row.addWidget(self.folder, 1)
        folder_row.addWidget(self._browse_btn)
        form = QtWidgets.QFormLayout()
        form.addRow("Average over", self.interval)
        form.addRow("Name", self.name)
        form.addRow("Save in", folder_row)

        self.btn = QtWidgets.QPushButton()
        self.btn.clicked.connect(lambda: self.stop() if self._log else self.start())

        self.plot = pg.PlotWidget()
        self.plot.setMinimumHeight(220)
        self.plot.showGrid(x=True, y=True, alpha=0.3)
        self.plot.getViewBox().setDefaultPadding(0.006)     # as the power scan: ≈ 2 % margin
        self.plot.setMouseEnabled(x=False, y=False)         # always the automatic axes
        self.plot.setMenuEnabled(False)
        self.plot.hideButtons()
        self.plot.setDownsampling(auto=True, mode="peak")   # many points: drawn at the screen's resolution
        self.plot.addLegend(offset=(5, 5))
        self.curves = {key: self.plot.plot([], [], pen=pg.mkPen(colour, width=1.5), symbol="o", symbolSize=4,
                                           symbolPen=None, symbolBrush=colour, name=key)
                       for key, colour in (("x", (100, 180, 255)), ("y", (255, 170, 0)))}
        viewer.fit_units.currentIndexChanged.connect(lambda _: self._redraw())

        self.status = QtWidgets.QLabel("")
        self.status.setWordWrap(True)
        self.status.setTextFormat(QtCore.Qt.TextFormat.RichText)

        layout = QtWidgets.QVBoxLayout(self)
        layout.addWidget(help_text)
        layout.addLayout(form)
        layout.addWidget(self.btn)
        layout.addWidget(self.plot)
        layout.addWidget(self.status)
        self._buttons()
        self._redraw()

    def _browse(self):
        folder = QtWidgets.QFileDialog.getExistingDirectory(self, "Save stability logs in", self.folder.text())
        if folder:
            self.folder.setText(folder)

    def start(self):
        v = self.viewer
        if v._raw_last is None:
            QtWidgets.QMessageBox.information(self, "Stability log", "No frame yet: start the live stream.")
            return
        t0, wall = time.perf_counter(), time.time()
        try:
            scan = PositionScan.start(self.folder.text(), self.name.text().strip() or "stability", unit="px",
                                      camera=v.cam, subfolder="", kind="position stability log", data_file=DATA_FILE,
                                      interval_s=self.interval.value(), started_unix_s=round(wall, 3),
                                      exposure_us=v.cam.exposure_us, gain_db=v.cam.gain_db, aoi=dict(v._aoi),
                                      fit_window=v.fit_window.currentText(),
                                      spot_in_analysis_region=v.fit_in_region.isChecked(),
                                      analysis_region=v._region())
            for unused in ("start", "step"):      # a position scan's typed start and step: none here
                scan.meta.pop(unused, None)
            file = open(scan.folder / DATA_FILE, "w", newline="")
        except OSError as err:
            QtWidgets.QMessageBox.critical(self, "Stability log", f"Cannot use that folder: {err}")
            return
        writer = csv.writer(file)
        writer.writerow(COLUMNS)
        self._log = dict(scan=scan, file=file, writer=writer, t0=t0, interval=self.interval.value(), fits=[])
        self._n = 0
        v.fit_on.setChecked(True)
        self._buttons()
        self._redraw()

    def on_fit(self, fit: dict):
        """A new 2D Gaussian fit (sensor pixels): averaged into the point of the current interval."""
        log = self._log
        if log is None:
            return
        t = time.perf_counter() - log["t0"]
        if log["fits"] and t - log["fits"][0][0] >= log["interval"]:   # the interval is over: log its mean
            self._log_point()
        log["fits"].append((t, fit["x0"], fit["y0"], max(fit["wx"], fit["wy"]), min(fit["wx"], fit["wy"]),
                            fit["peak"]))
        if time.perf_counter() - self._redrawn >= self.REDRAW_S:
            self._redraw()

    def _log_point(self):
        """Write the mean of the fits collected so far as a point, and start the next interval."""
        log = self._log
        fits, log["fits"] = np.array(log["fits"]), []
        n = len(fits)
        t, x, y, w_major, w_minor, peak = fits.mean(axis=0)
        sd = [f"{s:.4f}" for s in fits[:, 1:3].std(axis=0, ddof=1)] if n > 1 else ["", ""]
        log["writer"].writerow([f"{t:.3f}", f"{x:.4f}", f"{y:.4f}", *sd, n, f"{w_major:.3f}", f"{w_minor:.3f}",
                                f"{peak:.1f}"])
        log["file"].flush()
        if self._n == len(self._data):
            self._data = np.concatenate([self._data, np.empty_like(self._data)])
        self._data[self._n] = t, x, y
        self._n += 1

    def stop(self):
        """Log the last (partial) interval, close the file, add the summary to scan.json, save the plot."""
        log = self._log
        if log is None:
            return
        if log["fits"]:
            self._log_point()
        self._log = None
        log["file"].close()
        scan, n = log["scan"], self._n
        t, x, y = self._data[:n].T
        scan.meta.update(n_samples=n)
        if n:
            scan.meta.update(duration_s=round(float(t[-1]), 3), summary_px={
                key: dict(mean=float(v.mean()), sd=float(v.std(ddof=1)) if n > 1 else 0.0, range=float(np.ptp(v)),
                          drift=float(v[-1] - v[0]))
                for key, v in (("x", x), ("y", y))})
        try:
            if n:
                stability_figure(dict(t_s=t, x_px=x, y_px=y), scan.folder.name).savefig(
                    scan.folder / "stability.png", dpi=130)
            folder = scan.finish()
        except OSError as err:              # the CSV is already complete
            QtWidgets.QMessageBox.warning(self, "Stability log", f"Plot or scan.json not saved: {err}")
            folder = scan.folder
        self._buttons()
        self._redraw(f"Saved {n} points to {folder}" if n else f"Stopped before the first fit: {folder} has no points.")

    def shutdown(self):
        """Save the fields and a running log (viewer closing)."""
        store = QtCore.QSettings(*self.viewer._settings)
        store.setValue("stab_name", self.name.text())
        store.setValue("stab_folder", self.folder.text())
        store.setValue("stab_interval_s", self.interval.value())
        self.stop()

    # ---------- display ----------

    def _redraw(self, text: str = ""):
        """Curves (minus the first point, fit-menu units, time in s / min / h) and the status lines."""
        self._redrawn = time.perf_counter()
        t, x, y = self._data[:self._n].T
        scale = self.viewer.fit_units.currentData()
        unit = "px" if self.viewer.fit_units.currentIndex() == 0 else "µm"
        per, t_unit = time_unit(t[-1] if self._n else 0.0)
        for key, v in (("x", x), ("y", y)):
            self.curves[key].setData(t / per, (v - v[0]) * scale) if self._n else self.curves[key].setData([], [])
        self.plot.setLabel("bottom", f"time since the start ({t_unit})")
        self.plot.setLabel("left", f"centre − first point ({unit})")
        lines = [text] if text else []
        if self._n:
            lines.append(f"{'Recording' if self._log else 'Last log'}: <b>{self._n}</b> points over "
                         f"<b>{t[-1] / per:.1f} {t_unit}</b>")
            for key, v in (("x", x), ("y", y)):
                lines.append(f"{key}: now <b>{(v[-1] - v[0]) * scale:+.2f}</b>, range {np.ptp(v) * scale:.2f}, "
                             f"sd {v.std() * scale:.2f} {unit}")
        log = self._log
        if log is not None and log["fits"] and log["interval"] > 0:
            left = log["interval"] - (time.perf_counter() - log["t0"] - log["fits"][0][0])
            lines.append(f"Next point in {max(left, 0.0):.0f} s ({len(log['fits'])} fits so far)")
        elif log is not None and not (self._n or log["fits"]):
            lines.append("Waiting for the first fit…")
        self.status.setText("<br>".join(lines))

    def _buttons(self):
        running = self._log is not None
        self.btn.setText("Stop and save" if running else "Start recording")
        for w in (self.interval, self.name, self.folder, self._browse_btn):
            w.setEnabled(not running)
