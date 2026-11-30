"""
Live camera view: the image on a logarithmic colour scale, exposure and gain
controls, zoom / pan, a region of interest that can be sent to the camera,
and a snapshot button.

    from cinogy_uc480 import CinCamUC480
    from camera_live_view import run_live_view

    cam = CinCamUC480({"data_root": "data", "exposure_us": 8000})
    try:
        run_live_view(cam, data_root="data", experiment="alignment")
    finally:
        cam.close()

Works with any camera that has the live interface of cinogy_uc480.CinCamUC480
(currently the only one): start_live(), stop_live(), live, grab_latest(),
frame_rate(); set_exposure(), set_gain(), exposure_us, gain_db,
exposure_range_us(), gain_range_db(); set_aoi(), reset_aoi(), aoi,
sensor_width, sensor_height, max_value; snapshot() and data_root. Optional:
reconnect(), called when frames stop arriving (a GigE camera after the PC's
standby); the viewer then restores its exposure, gain and readout region.

Data flow
---------
The camera runs free (start_live) into its own buffers. A QTimer in the GUI
thread polls grab_latest() about 30 times a second and draws the newest
frame. That call never blocks and skips frames the GUI did not get to, so
the display always shows the current state and stays responsive without any
threads. Settings go straight to the camera (they take effect within two
frames). A snapshot uses the camera's own snapshot(), which pauses the
stream for it, so the files are exactly those of cam.snapshot().

A recorded background (one snapshot, saved under data/background/ by
default, or any data_*.npy loaded from disk) can be subtracted from the live
feed; snapshots always save the raw frame.

With "Gaussian fit" on, a rotated 2D Gaussian is fitted to the displayed
spot FIT_PER_SECOND times a second (gaussian_fit.py, ~10 ms per fit at any
window size thanks to binning): the
centre, 1/e² radii, ellipticity (minor / major) and major-axis angle are shown under the image, in pixels or µm on the
sensor, from the top-left pixel or the camera centre, and the ellipse is
drawn on the image.

"Measurements" dock (tabbed behind the settings; float it into its own
window): a focal-plane scan takes raw snapshots at positions the user steps
through by hand (position_scan.py, data/alignment_data/<name>_<stamp>/) and
runs the chosen analysis (scan_analysis.ANALYSES) when the scan is finished.
The power-meter scan (power_scan_panel.py) logs the live fit centre against
the power behind an aperture while the beam is moved across it, along x or
y, fits a Gaussian on an offset to each and offers (x0, y0) of maximum power
as a reference point; a scan is saved only with its Save button. Any power meter with power_w() and close() works
(power_scan.py); the panel connects Thorlabs meters itself
(thorlabs_power_meter), or pass one: run_live_view(cam, ..., power_meter=pm).
The stability log (stability_panel.py) averages the fit centre over a chosen
interval and logs and plots it against time, to see how a spot drifts.

Every section of both docks folds to its title (click it); which are open is
remembered between runs, per camera, like the window layout, the regions and
the panels' fields, so live views of several cameras at once (the launcher,
launcher.py, runs each in its own process) keep their own. The camera's label
(camera_labels.py) and serial number are in the window title, at the right end
of the toolbar (in any screenshot of the image) and in the snapshot metadata.

Reference points (markers) are numbered M1, M2, ... for good; "Show beam −
marker" adds a row under the image with the fit centre minus a chosen marker.
Every marker added, moved or removed is logged, with how it was placed, in
<data root>/marker_history/<camera>.json (marker_history.py; "History…").

The highest count in the analysis region is written above it in white with
a black outline (magenta when the raw frame saturates there), readable on
every colour of the scale.

Layout after Allied Vision's viewer: toolbar on top (live on/off, save),
controls in a dock on the left, image in the middle. Mouse wheel zooms,
left- or right-drag pans; the yellow rectangle is the camera's readout region
(drag its outline to move it, its handles to resize it, then "Apply to
camera"). The wheel over the settings scrolls them, also over a spin box or
menu, which takes the wheel only once clicked into. "Hide panels" (Ctrl+H)
hides the whole left column; dragged narrower than its contents, the column
scrolls sideways.
"""

import json
import math
import os
import re
import sys
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import datetime
from pathlib import Path

import numpy as np
import pyqtgraph as pg
from pyqtgraph.Qt import QtCore, QtGui, QtWidgets

from .camera_labels import camera_ident, label_of
from .gaussian_fit import fit_gaussian_2d
from .fit_cuts import OPTICS_FIELDS, FitCutsWindow
from .marker_history import MarkerHistory
from .dead_pixels import all_bad_pixels, find_dead_pixels, load_dead_pixels, repair, save_dead_pixels
from .position_scan import POSITION_DECIMALS, PositionScan, format_position, latest_scan
from .power_scan_panel import PowerScanPanel
from .scan_analysis import ANALYSES, PSF_POSITION_ANALYSES
from .stability_panel import StabilityPanel

# Turbo colour scale (matplotlib's "turbo", an improved "jet"): dark violet -> blue -> cyan -> green ->
# yellow -> orange -> dark red at the top. It has no white (the reference points M1, M2, ... and the
# fit ellipse) and no magenta (the SATURATED warning), so those stand out on every part of the image.
_BASE_STOPS = list(np.linspace(0.0, 1.0, 17))
_BASE_COLOURS = [(48, 18, 59), (64, 64, 162), (70, 107, 227), (66, 148, 255), (40, 188, 235), (24, 221, 194),
                 (50, 242, 152), (109, 254, 98), (164, 252, 60), (205, 236, 52), (238, 207, 58), (253, 172, 52),
                 (251, 126, 33), (235, 80, 14), (208, 47, 5), (169, 22, 1), (122, 4, 3)]


class OutlinedText(pg.TextItem):
    """Bold text in a fill colour on a black edge, readable on any colour below it: a copy of the text
    stroked `edge_px` wide is drawn behind it, so the edge lies outside the letters and the fill stays whole."""

    def __init__(self, anchor=(0.5, 1.0), size_pt: int = 16, edge_px: float = 4.0):
        super().__init__("", color="w", anchor=anchor)
        font = self.textItem.font()
        font.setPointSize(size_pt)
        font.setBold(True)
        self.setFont(font)
        self._edge = QtWidgets.QGraphicsTextItem(self.textItem)
        self._edge.setFlag(QtWidgets.QGraphicsItem.GraphicsItemFlag.ItemStacksBehindParent)
        self._edge.setFont(font)
        self._pen = QtGui.QPen(QtGui.QColor("black"), edge_px, QtCore.Qt.PenStyle.SolidLine,
                               QtCore.Qt.PenCapStyle.RoundCap, QtCore.Qt.PenJoinStyle.RoundJoin)

    def set_outlined(self, text: str, fill: str = "white"):
        self.setText(text, color=fill)
        self._edge.setPlainText(text)
        cursor = QtGui.QTextCursor(self._edge.document())
        cursor.select(QtGui.QTextCursor.SelectionType.Document)
        style = QtGui.QTextCharFormat()
        style.setForeground(QtGui.QBrush(QtGui.QColor("black")))
        style.setTextOutline(self._pen)
        cursor.mergeCharFormat(style)


def colour_map(max_value: int, log: bool = True) -> pg.ColorMap:
    """The base colours over 0 .. max_value, counts mapped logarithmically if log."""
    base = pg.ColorMap(_BASE_STOPS, _BASE_COLOURS)
    u = np.linspace(0.0, 1.0, 256)
    pos = np.log1p(u * max_value) / np.log1p(max_value) if log else u
    return pg.ColorMap(u, base.map(pos, mode=pg.ColorMap.BYTE))


class _OutlineGrab:
    """Mixin for an ROI that takes the mouse only on a band EDGE_PX screen pixels wide inside its outline, so a
    left drag inside it pans the image (the readout rectangle usually covers all of it); drag the outline to
    move it, its handles to resize it."""
    EDGE_PX = 8

    def shape(self):
        r = self.boundingRect()
        w = min(self.EDGE_PX * (self.pixelLength(QtCore.QPointF(1, 0)) or 0.0), r.width() / 2, r.height() / 2)
        band, inner = QtGui.QPainterPath(), QtGui.QPainterPath()
        band.addRect(r)
        inner.addRect(r.adjusted(w, w, -w, -w))
        return band.subtracted(inner)


class _OutlineROI(_OutlineGrab, pg.ROI):
    pass


class _OutlineRectROI(_OutlineGrab, pg.RectROI):
    pass


class _PanelWheel(QtCore.QObject):
    """Event filter: the wheel over a spin box, menu or slider of a scrolling panel scrolls the panel instead of
    changing the value, unless the widget has the keyboard focus (clicked into); over a plot's viewport (never
    focused) it always scrolls the panel."""

    def eventFilter(self, obj, event):
        if event.type() == QtCore.QEvent.Type.Wheel and not obj.hasFocus():
            event.ignore()   # Qt then hands it to the parents, up to the scroll area
            return True
        return False


class _Section(QtWidgets.QWidget):
    """A panel section that folds to its title: click the title to show or hide the box below it. Whether it is
    open is remembered between runs. Its minimum width is that of the open section, so the panel keeps its
    width when sections fold."""

    def __init__(self, title: str, body: QtWidgets.QWidget, settings: tuple[str, str], opened: bool = True):
        super().__init__()
        self.title, self.body, self._settings = title, body, settings
        self._key = "sections/" + re.sub(r"\W+", "_", title).strip("_")
        self.header = QtWidgets.QPushButton()
        self.header.setCheckable(True)
        self.header.setCursor(QtCore.Qt.CursorShape.PointingHandCursor)
        self.header.setToolTip("Click to show / hide")
        self.header.setStyleSheet("QPushButton { text-align: left; font-weight: bold; border: none; "
                                  "background: transparent; padding: 4px 2px; } "
                                  "QPushButton:hover { color: palette(highlight); }")
        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self.header)
        layout.addWidget(body)
        self.header.setChecked(QtCore.QSettings(*settings).value(self._key, opened) in (True, "true"))
        self._fold(self.header.isChecked(), save=False)
        self.header.toggled.connect(self._fold)

    def _fold(self, opened: bool, save: bool = True):
        self.header.setText(("▾  " if opened else "▸  ") + self.title)
        self.body.setVisible(opened)
        if save:
            QtCore.QSettings(*self._settings).setValue(self._key, opened)

    def minimumSizeHint(self) -> QtCore.QSize:
        hint = super().minimumSizeHint()
        return QtCore.QSize(max(hint.width(), self.body.minimumSizeHint().width()), hint.height())


class _PanViewBox(pg.ViewBox):
    """ViewBox where a right-button drag pans too (a left drag pans as in any ViewBox)."""

    def mouseDragEvent(self, ev, axis=None):
        if ev.button() == QtCore.Qt.MouseButton.RightButton:
            ev.accept()
            to_view = pg.functions.invertQTransform(self.childGroup.transform())
            shift = to_view.map(ev.lastPos()) - to_view.map(ev.pos())
            self.translateBy(x=shift.x(), y=shift.y())
            self.sigRangeChangedManually.emit(self.state["mouseEnabled"])
        else:
            super().mouseDragEvent(ev, axis)


class _PositionSpin(QtWidgets.QDoubleSpinBox):
    """A typed position: up to POSITION_DECIMALS decimals (0.000001 of the unit), shown without trailing zeros
    beyond three (12.7 -> 12.700, 0.00045 -> 0.00045)."""

    def __init__(self, low: float = -1e4, high: float = 1e4):
        super().__init__()
        self.setDecimals(POSITION_DECIMALS)
        self.setRange(low, high)

    def textFromValue(self, value: float) -> str:
        loc = self.locale()
        text = loc.toString(float(value), "f", self.decimals())
        if not self.isGroupSeparatorShown():
            text = text.replace(loc.groupSeparator(), "")
        whole, point, decimals = text.partition(loc.decimalPoint())
        return f"{whole}{loc.decimalPoint()}{decimals.rstrip('0').ljust(3, '0')}" if point else text


# Units an exposure is shown in: (unit, µs per unit, shown from this many µs on)
_EXPOSURE_UNITS = (("s", 1e6, 1e6), ("ms", 1e3, 100.0), ("µs", 1.0, 0.0))


def format_exposure(us: float, locale: QtCore.QLocale | None = None) -> str:
    """An exposure in the unit that reads best: µs below 100 µs, ms from 100 µs, s from 1 s (5 significant digits)."""
    us = float(f"{float(us):.5g}")              # rounded first: 999.9999 ms is shown as 1 s, not as 1000 ms
    unit, per = next(((u, f) for u, f, start in _EXPOSURE_UNITS if us >= start), ("µs", 1.0))
    loc = QtCore.QLocale(locale or QtCore.QLocale())
    loc.setNumberOptions(QtCore.QLocale.NumberOption.OmitGroupSeparator)   # never "1,000", which reads as 1
    return f"{loc.toString(us / per, 'g', 5)} {unit}"


class _ExposureSpin(QtWidgets.QDoubleSpinBox):
    """An exposure: the value in µs, shown as format_exposure() does (85 µs, 3.009 ms, 1.5 s). A typed value may
    carry a unit (µs or us, ms, s); a bare number is in the unit shown."""

    _TYPED = re.compile(r"\s*(\d*[.,]?\d*)\s*(µs|μs|us|ms|s|µ|μ|u|m)?\s*", re.IGNORECASE)   # with half-typed units

    def textFromValue(self, value: float) -> str:
        return format_exposure(value, self.locale())

    def _typed_us(self, text: str) -> float | None:
        """The typed exposure in µs; None while it is not one yet (no digit, unit half typed)."""
        m = self._TYPED.fullmatch(text)
        if m is None or not any(c.isdigit() for c in m.group(1)):
            return None
        unit = (m.group(2) or format_exposure(self.value()).split()[-1]).lower()
        per = {"s": 1e6, "ms": 1e3, "µs": 1.0, "μs": 1.0, "us": 1.0}.get(unit)
        return None if per is None else float(m.group(1).replace(",", ".")) * per

    def valueFromText(self, text: str) -> float:
        us = self._typed_us(text)
        return self.value() if us is None else us

    def validate(self, text: str, pos: int):
        if self._TYPED.fullmatch(text) is None:
            return QtGui.QValidator.State.Invalid
        us = self._typed_us(text)
        ok = us is not None and self.minimum() <= us <= self.maximum()
        return QtGui.QValidator.State.Acceptable if ok else QtGui.QValidator.State.Intermediate


class _ParamControl(QtWidgets.QWidget):
    """
    Spin box + slider for one camera parameter. valueChanged fires when the
    user is done (slider released, value typed), not on every pixel of a drag.
    """

    valueChanged = QtCore.Signal(float)
    _STEPS = 1000

    def __init__(self, lo: float, hi: float, decimals: int, suffix: str, log: bool = False,
                 spin_class=QtWidgets.QDoubleSpinBox):
        super().__init__()
        self.lo, self.hi, self.log = lo, hi, log
        self.spin = spin_class(decimals=decimals, suffix=suffix)
        self.spin.setRange(lo, hi)
        self.spin.setKeyboardTracking(False)  # emit on Enter / focus loss, not per keystroke
        self.slider = QtWidgets.QSlider(QtCore.Qt.Orientation.Horizontal)
        self.slider.setRange(0, self._STEPS)
        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.spin)
        layout.addWidget(self.slider)

        self.spin.valueChanged.connect(self.valueChanged)
        self.slider.valueChanged.connect(self._slider_changed)
        self.slider.sliderReleased.connect(lambda: self.valueChanged.emit(self._from_slider(self.slider.value())))

    def _slider_changed(self, step: int):
        value = self._from_slider(step)
        self._show(value)
        if not self.slider.isSliderDown():  # click or keyboard: no release coming
            self.valueChanged.emit(value)

    def _show(self, value: float):
        self.spin.blockSignals(True)
        self.spin.setValue(value)
        self.spin.blockSignals(False)

    def value(self) -> float:
        return self.spin.value()

    def setValue(self, value: float):
        """Show a value without emitting valueChanged."""
        self._show(value)
        self.slider.blockSignals(True)
        self.slider.setValue(self._to_slider(value))
        self.slider.blockSignals(False)

    def _to_slider(self, value: float) -> int:
        if self.log:
            f = math.log(max(value, self.lo) / self.lo) / math.log(self.hi / self.lo)
        else:
            f = (value - self.lo) / (self.hi - self.lo)
        return int(round(self._STEPS * min(max(f, 0.0), 1.0)))

    def _from_slider(self, step: int) -> float:
        f = step / self._STEPS
        return self.lo * (self.hi / self.lo) ** f if self.log else self.lo + f * (self.hi - self.lo)


class SnapshotDialog(QtWidgets.QDialog):
    """Experiment name, data folder and comment for a snapshot."""

    def __init__(self, parent, experiment: str, data_root: Path):
        super().__init__(parent)
        self.setWindowTitle("Save snapshot")
        self.experiment = QtWidgets.QComboBox()   # type a new name or pick an existing folder
        self.experiment.setEditable(True)
        self.root = QtWidgets.QLineEdit(str(data_root))
        self.comment = QtWidgets.QLineEdit()
        browse = QtWidgets.QPushButton("…")
        browse.setFixedWidth(30)
        browse.clicked.connect(self._browse)
        self.target = QtWidgets.QLabel()
        self.target.setStyleSheet("color: gray")
        note = QtWidgets.QLabel("The raw frame is saved: background subtraction only affects the display.\n"
                                "The background file in use is recorded in the metadata.")
        note.setStyleSheet("color: gray")
        self.buttons = QtWidgets.QDialogButtonBox(
            QtWidgets.QDialogButtonBox.StandardButton.Save | QtWidgets.QDialogButtonBox.StandardButton.Cancel)
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)

        root_row = QtWidgets.QHBoxLayout()
        root_row.addWidget(self.root)
        root_row.addWidget(browse)
        form = QtWidgets.QFormLayout(self)
        form.addRow("Experiment", self.experiment)
        form.addRow("Data folder", root_row)
        form.addRow("Comment", self.comment)
        form.addRow(self.target)
        form.addRow(note)
        form.addRow(self.buttons)
        self.experiment.lineEdit().textChanged.connect(self._update_target)
        self.root.textChanged.connect(self._fill_experiments)
        self._fill_experiments()
        self.experiment.setEditText(experiment)
        self.resize(560, self.sizeHint().height())

    def _fill_experiments(self):
        """Drop-down: the experiment folders already in the data folder."""
        current = self.experiment.currentText()
        root = Path(self.root.text())
        self.experiment.clear()
        if root.is_dir():
            self.experiment.addItems(sorted(p.name for p in root.iterdir() if p.is_dir() and not p.name.startswith(".")))
        self.experiment.setEditText(current)
        self._update_target()

    def _browse(self):
        folder = QtWidgets.QFileDialog.getExistingDirectory(self, "Data folder", self.root.text())
        if folder:
            self.root.setText(folder)

    def _update_target(self):
        name = self.experiment.currentText().strip()
        self.target.setText(f"→ {Path(self.root.text()) / name / 'snapshot_<timestamp>'}")
        self.buttons.button(QtWidgets.QDialogButtonBox.StandardButton.Save).setEnabled(bool(name))

    def values(self) -> tuple[str, Path, str]:
        return self.experiment.currentText().strip(), Path(self.root.text()), self.comment.text()


class LiveView(QtWidgets.QMainWindow):

    POLL_MS = 30       # grab_latest() polling period
    PANEL_MIN_WIDTH = 270   # settings column (px); drag the separator to widen it
    PANEL_NARROWEST = 120   # the column can be dragged down to this; narrower than its contents, it scrolls sideways
    SCAN_UNITS = {"mm": 1.0, "cm": 10.0, "inch": 25.4, "µm": 1e-3}   # input units of typed positions -> mm
    STATUS_S = 0.5     # status-bar refresh
    STALL_S = 5.0      # live, but no frame for this long (+ 3 exposures): the camera link is lost
    RECONNECT_S = 5.0  # retry period while the camera is not back
    FIT_WINDOWS = (10, 20, 30, 50, 100, 200, 500)   # preset fit half-sizes (px); plus "full frame"
    FIT_PER_SECOND = 10.0   # at most; a fit slower than the interval just delays the next one
    DEAD_PIXEL_FRAMES = 8   # frames averaged by "Find dead pixels"

    def __init__(self, cam, data_root: str | Path, experiment: str = "live view", optics: dict | None = None,
                 power_meter=None, restore: tuple[str, ...] = ()):
        super().__init__()
        self.cam = cam
        self._settings = self._camera_settings()   # this camera's own store (layout, regions, panels, exposure)
        self.label = label_of(camera_ident(cam))    # "North Zelux", from the launcher (camera_labels.py)
        self._power_meter = power_meter   # handed to the power-meter scan panel, which closes it
        self.optics = optics or {}  # launcher's imaging system (wavelength_nm, na, magnification, …): cut window
        self.data_root = Path(data_root)
        self.experiment = experiment
        # "North Zelux · ThorlabsZelux 34041": window title and right end of the toolbar
        self.camera_name = " · ".join(s for s in (self.label, f"{type(cam).__name__} {camera_ident(cam) or ''}".strip())
                                      if s)
        self.setWindowTitle("Live view — " + self.camera_name)
        self._marker_history = MarkerHistory(self.data_root / "marker_history" / f"{self._camera_key}.json")
        self._history_window = None
        pg.setConfigOptions(imageAxisOrder="row-major")

        self._shape = None          # shape of the frame on screen; changes with the AOI
        self._aoi = cam.aoi
        self._last = None
        self._background = None     # int32 array and the readout rectangle it was taken with
        self._background_aoi = None
        self._background_path = None
        self._background_settings = None   # (exposure_us, gain_db) the background was taken with
        self._bg_slice = None       # part of the background covering the current readout
        self._frames, self._t_status = 0, time.perf_counter()
        self._t_frame, self._next_reconnect = time.perf_counter(), 0.0   # last frame; watchdog retry time
        self._grab_failed = False   # grab_latest() raised (link lost), reported once
        self._dead = None           # dead pixels and dark spots (dead_pixels.py dict), sensor pixels
        self._dead_path = Path(getattr(cam, "dead_pixel_file", self.data_root / "dead_pixels.json"))
        self._dead_accum = None     # raw frames being averaged for "Find dead pixels"
        self._raw_last = None       # newest raw frame (before background subtraction)
        self._scan = None           # running PositionScan, see _build_measurements
        self._pz = None             # running two-axis PSF experiment (PositionScan with axes)
        self.region_roi = None          # its analysis region on the image
        self._figures = []          # analysis windows kept alive
        self._cuts = None           # window with the x / y cuts through the fit centre (fit_cuts.py)
        self._png_pool = ThreadPoolExecutor(max_workers=1)   # experiment PNGs, drawn off the GUI thread
        self._png_jobs = []

        self._build_toolbar()
        self._build_controls()
        self._build_measurements()
        self._build_panel_toggle()
        self._build_camera_name()
        self._wheel_filter = _PanelWheel(self)
        for dock in (self.dock, self.measure_dock):   # the wheel scrolls the panels, not the values in them
            for kind in (QtWidgets.QAbstractSpinBox, QtWidgets.QComboBox, QtWidgets.QAbstractSlider):
                for w in dock.widget().findChildren(kind):
                    if isinstance(w, QtWidgets.QScrollBar):   # the panel's own scroll bars do the scrolling
                        continue
                    w.setFocusPolicy(QtCore.Qt.FocusPolicy.StrongFocus)   # no focus from the wheel
                    w.installEventFilter(self._wheel_filter)
            for plot in dock.widget().findChildren(pg.PlotWidget):   # e.g. the power scan: auto-scaled, no wheel zoom
                plot.viewport().installEventFilter(self._wheel_filter)
        self._build_image()
        self._show_region()
        self.status = QtWidgets.QLabel()
        self.statusBar().addPermanentWidget(self.status, 1)

        self.timer = QtCore.QTimer(self)
        self.timer.setInterval(self.POLL_MS)
        self.timer.timeout.connect(self._poll)
        self._restore_exposure_gain(restore)
        self.act_live.setChecked(True)

    # ---------- Widgets ----------

    def _icon(self, name: str) -> QtGui.QIcon:
        return self.style().standardIcon(getattr(QtWidgets.QStyle.StandardPixmap, name))

    def _build_toolbar(self):
        bar = self.addToolBar("Main")
        bar.setObjectName("main")      # needed to save / restore the layout
        bar.setMovable(False)
        bar.setIconSize(QtCore.QSize(24, 24))
        self.act_live = QtGui.QAction(self._icon("SP_MediaPlay"), "Live", self)
        self.act_live.setCheckable(True)
        self.act_live.toggled.connect(self.set_live)
        self.act_save = QtGui.QAction(self._icon("SP_DialogSaveButton"), "Save snapshot…", self)
        self.act_save.triggered.connect(self.save_snapshot)
        bar.addAction(self.act_live)
        bar.addAction(self.act_save)
        self.toolbar = bar

    def _build_panel_toggle(self):
        """Toolbar button (Ctrl+H) hiding the whole left column, Settings and Measurements, and bringing it back."""
        self.act_panels = QtGui.QAction("Hide panels", self)
        self.act_panels.setShortcut(QtGui.QKeySequence("Ctrl+H"))
        self.act_panels.setToolTip("Hide / show the whole left column, Settings and Measurements (Ctrl+H)")
        self.act_panels.triggered.connect(lambda: self.toggle_panels())
        self.toolbar.insertAction(self.act_settings, self.act_panels)
        self._hidden_docks = []
        for dock in (self.dock, self.measure_dock):
            dock.toggleViewAction().toggled.connect(lambda _: self._panel_toggle_text())

    def toggle_panels(self):
        docks = [d for d in (self.dock, self.measure_dock) if d.toggleViewAction().isChecked()]
        if docks:                                       # hide the open ones, remember which
            self._hidden_docks = docks
            for dock in docks:
                dock.setVisible(False)
        else:                                           # bring back those hidden here (both if none)
            for dock in self._hidden_docks or (self.dock, self.measure_dock):
                dock.setVisible(True)
            (self.dock if self.dock.toggleViewAction().isChecked() else self.measure_dock).raise_()
        self._panel_toggle_text()

    def _panel_toggle_text(self):
        shown = any(d.toggleViewAction().isChecked() for d in (self.dock, self.measure_dock))
        self.act_panels.setText("Hide panels" if shown else "Show panels")

    def _build_camera_name(self):
        """Camera label and serial number at the right end of the toolbar, above the image: in any screenshot."""
        spacer = QtWidgets.QWidget()
        spacer.setSizePolicy(QtWidgets.QSizePolicy.Policy.Expanding, QtWidgets.QSizePolicy.Policy.Preferred)
        self.toolbar.addWidget(spacer)
        name = QtWidgets.QLabel(self.camera_name)
        font = name.font()
        font.setPointSize(12)
        font.setBold(True)
        name.setFont(font)
        name.setContentsMargins(8, 0, 12, 0)
        self.toolbar.addWidget(name)

    def _panel_scroll(self, panel: QtWidgets.QWidget) -> QtWidgets.QScrollArea:
        """A dock's scroll area: scrolls down, and sideways when the column is dragged narrower than the panel."""
        scroll = QtWidgets.QScrollArea()
        scroll.setWidget(panel)
        scroll.setWidgetResizable(True)            # the panel follows the column's width, down to its own minimum
        scroll.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        scroll.setMinimumWidth(self.PANEL_NARROWEST)
        whole = panel.minimumSizeHint().width() + scroll.verticalScrollBar().sizeHint().width() + 4
        self._panel_width = max(getattr(self, "_panel_width", 0), self.PANEL_MIN_WIDTH, whole)   # shows it whole
        return scroll

    def _group(self, title: str, *widgets, opened: bool = True) -> _Section:
        """A foldable section titled `title` with the widgets in a box (open the first time if `opened`)."""
        box = QtWidgets.QGroupBox()
        layout = QtWidgets.QVBoxLayout(box)
        for w in widgets:
            layout.addWidget(w)
        return _Section(title, box, self._settings, opened)

    def _unit_box(self, tooltip: str) -> QtWidgets.QComboBox:
        """Input-unit menu (SCAN_UNITS); its data is the factor to mm."""
        box = QtWidgets.QComboBox()
        for unit, to_mm in self.SCAN_UNITS.items():
            box.addItem(unit, to_mm)
        box.setMaximumWidth(90)
        box.setToolTip(tooltip)
        return box

    def _build_controls(self):
        lo, hi = self.cam.exposure_range_us()
        self.exposure = _ParamControl(lo, hi, 1, "", log=True, spin_class=_ExposureSpin)
        self.exposure.setValue(self.cam.exposure_us)
        self.exposure.valueChanged.connect(self._set_exposure)

        glo, ghi = self.cam.gain_range_db()
        self.gain = _ParamControl(glo, ghi if ghi > glo else glo + 1, 1, " dB")
        self.gain.setEnabled(ghi > glo)
        self.gain.setValue(self.cam.gain_db)
        self.gain.valueChanged.connect(self._set_gain)

        # ROI: x, y, width, height spin boxes kept in step with the rectangle on the image
        self.roi_spins = []
        roi_grid = QtWidgets.QGridLayout()
        for i, (label, maximum) in enumerate((("X", self.cam.sensor_width), ("Y", self.cam.sensor_height),
                                              ("W", self.cam.sensor_width), ("H", self.cam.sensor_height))):
            spin = QtWidgets.QSpinBox()
            spin.setRange(0, maximum)
            spin.setSuffix(" px")
            spin.setKeyboardTracking(False)
            spin.valueChanged.connect(self._spins_changed)
            roi_grid.addWidget(QtWidgets.QLabel(label), i // 2, 2 * (i % 2))
            roi_grid.addWidget(spin, i // 2, 2 * (i % 2) + 1)
            self.roi_spins.append(spin)
        roi_widget = QtWidgets.QWidget()
        roi_widget.setLayout(roi_grid)
        apply = QtWidgets.QPushButton("Apply to camera")
        apply.clicked.connect(self._apply_roi)
        full = QtWidgets.QPushButton("Full frame")
        full.clicked.connect(self._full_frame)
        self.show_roi = QtWidgets.QCheckBox("Show rectangle")
        self.show_roi.setChecked(True)
        self.show_roi.toggled.connect(lambda on: self.roi.setVisible(on))

        # Analysis region: the square in which the analyses look for the PSF peak (sensor pixels), saved with
        # every snapshot and experiment frame; its highest count (raw or background-subtracted) is written above it
        W, H = self.cam.sensor_width, self.cam.sensor_height
        store = QtCore.QSettings(*self._settings)
        self.region_x, self.region_y, self.region_size = QtWidgets.QSpinBox(), QtWidgets.QSpinBox(), QtWidgets.QSpinBox()
        for spin, maximum, key, default in ((self.region_x, W - 1, "region_x", W // 2),
                                            (self.region_y, H - 1, "region_y", H // 2),
                                            (self.region_size, max(W, H), "region_size", 200)):
            spin.setRange(10 if spin is self.region_size else 0, maximum)
            spin.setValue(int(store.value(key, default)))     # where it was when the viewer was closed
            spin.setSuffix(" px")
            spin.setKeyboardTracking(False)
            spin.valueChanged.connect(lambda _: self._show_region())
        region_form = QtWidgets.QFormLayout()
        region_form.addRow("Centre x", self.region_x)
        region_form.addRow("Centre y", self.region_y)
        region_form.addRow("Side", self.region_size)
        region_widget = QtWidgets.QWidget()
        region_widget.setLayout(region_form)
        region_centre = QtWidgets.QPushButton("Centre on the current fit")
        region_centre.setToolTip("Centre the analysis region on the latest Gaussian centre (or the brightest pixel)")
        region_centre.clicked.connect(lambda: self.region_centre_on_fit())
        self.region_show = QtWidgets.QCheckBox("Show the square and its highest count")
        self.region_show.setChecked(store.value("region_show", "true") in (True, "true"))
        self.region_show.toggled.connect(lambda _: self._show_region())
        self.region_bg = QtWidgets.QCheckBox("Highest count with the background subtracted")
        self.region_bg.setToolTip("Uses the recorded background whether or not the image shows it subtracted. "
                                  "Magenta still means the raw frame is saturated in the square.")
        self.region_bg.setChecked(store.value("region_bg", "true") in (True, "true"))
        self.region_bg.toggled.connect(lambda _: self._show_region_peak())

        self.bg_label = QtWidgets.QLabel("none")
        self.bg_label.setStyleSheet("color: gray")
        record = QtWidgets.QPushButton("Record background…")
        record.clicked.connect(lambda: self.record_background())  # clicked passes a bool
        load = QtWidgets.QPushButton("Load background…")
        load.clicked.connect(lambda: self.load_background())
        self.subtract = QtWidgets.QCheckBox("Subtract background")
        self.subtract.setEnabled(False)
        self.bg_warning = QtWidgets.QLabel()
        self.bg_warning.setWordWrap(True)
        self.bg_warning.setStyleSheet("color: red")
        self.bg_warning.hide()

        # Gaussian fit: on / off, units and origin of the readout, window around the spot
        self.fit_on = QtWidgets.QCheckBox(f"Fit a 2D Gaussian ({self.FIT_PER_SECOND:g} / s)")
        self.fit_on.toggled.connect(lambda _: (self._fit_history.clear(), self._show_fit()))
        self.fit_units = QtWidgets.QComboBox()
        self.fit_units.addItem("pixels", 1.0)
        pixel_um = getattr(self.cam, "pixel_size_um", None)
        if pixel_um:
            self.fit_units.addItem("µm on the sensor", float(pixel_um))
        self.fit_origin = QtWidgets.QComboBox()
        self.fit_origin.addItems(["top-left pixel", "camera centre"])
        # fit window: presets (± px around the brightest spot) or the whole readout; any number can be typed
        self.fit_window = QtWidgets.QComboBox()
        self.fit_window.setEditable(True)
        self.fit_window.addItems([f"±{n} px" for n in self.FIT_WINDOWS] + ["full frame"])
        self.fit_window.setCurrentText("±30 px")
        self.fit_window.setInsertPolicy(QtWidgets.QComboBox.InsertPolicy.NoInsert)
        self.fit_window.setToolTip("Region fitted around the brightest spot. 'full frame' fits the whole readout "
                                   "(a beam larger than the sensor; its centre may then lie off the chip). "
                                   "Type any half-size in px.")
        self._fit_half = 30
        self.fit_window.currentTextChanged.connect(self._fit_window_changed)
        self.fit_avg_n = QtWidgets.QSpinBox()
        self.fit_avg_n.setRange(2, 200)
        self.fit_avg_n.setValue(10)
        self.fit_avg_n.setSuffix(" fits")
        self.fit_avg_n.setToolTip("Running average (and standard deviation) of the last N fits")
        self._fit_history = deque(maxlen=10)
        self.fit_avg_n.valueChanged.connect(lambda n: setattr(self, "_fit_history", deque(self._fit_history, maxlen=n)))
        self.fit_in_region = QtWidgets.QCheckBox("Look for the spot only in the analysis region")
        self.fit_in_region.setToolTip("The spot to fit is the brightest one inside the orange square (shown or not), "
                                      "so brighter features elsewhere are ignored. The fit window around it keeps "
                                      "its size and may reach past the square.")
        self.fit_in_region.setChecked(store.value("fit_in_region", "false") in (True, "true"))
        self.fit_in_region.toggled.connect(lambda _: self._fit_history.clear())   # another spot: new average
        self.fit_ellipse = QtWidgets.QCheckBox("Show 1/e² ellipse and axes")
        self.fit_ellipse.setChecked(True)
        for w in (self.fit_units, self.fit_origin):
            w.currentIndexChanged.connect(self._show_fit)
            w.currentIndexChanged.connect(lambda _: self._show_references())
        self.fit_ellipse.toggled.connect(self._show_fit)
        fit_form = QtWidgets.QFormLayout()
        fit_form.addRow("Units", self.fit_units)
        fit_form.addRow("(0, 0) at", self.fit_origin)
        fit_form.addRow("Fit window", self.fit_window)
        fit_form.addRow("Average over", self.fit_avg_n)
        fit_widget = QtWidgets.QWidget()
        fit_widget.setLayout(fit_form)
        cuts = QtWidgets.QPushButton("x / y cuts through the fit centre…")
        cuts.setToolTip("A window with the pixel row and column through the fitted centre, updated with every fit")
        cuts.clicked.connect(lambda: self.open_cuts())

        # dead pixels: found on demand from the lit sensor, kept in a JSON file, ignored in fits
        self.dead_label = QtWidgets.QLabel()
        self.dead_label.setStyleSheet("color: gray")
        self.dead_label.setWordWrap(True)
        find_dead = QtWidgets.QPushButton("Find dead pixels…")
        find_dead.setToolTip("Light the whole sensor with a broad beam and read out the full sensor first.\n"
                             "Averages 8 frames, maps dead pixels and dark spots (dust), saves the map.")
        find_dead.clicked.connect(lambda: self.find_dead_pixels())
        self.dead_ignore = QtWidgets.QCheckBox("Ignore them in fits")
        self.dead_show = QtWidgets.QCheckBox("Show them on the image")
        self.dead_show.setToolTip("Circles: dead pixels; dots: dark-spot pixels")
        self.dead_show.toggled.connect(self._show_dead)

        # reference points (e.g. the optical axis): named crosses kept per camera, several at once
        self.ref_name = QtWidgets.QLineEdit("optical axis")
        self.ref_name.setToolTip("Name of the point to add; adding with an existing name moves that point")
        add_current = QtWidgets.QPushButton("Add at current fit")
        add_current.clicked.connect(lambda: self.add_reference("current"))
        add_average = QtWidgets.QPushButton("Add at average")
        add_average.setToolTip("At the mean centre of the last N fits")
        add_average.clicked.connect(lambda: self.add_reference("average"))
        self.ref_x, self.ref_y = QtWidgets.QDoubleSpinBox(), QtWidgets.QDoubleSpinBox()
        for spin in (self.ref_x, self.ref_y):
            spin.setRange(-99999.99, 99999.99)
            spin.setDecimals(2)
            spin.setKeyboardTracking(False)
        add_typed = QtWidgets.QPushButton("Add typed")
        add_typed.setToolTip("At the x, y typed here, in the units and origin of the Gaussian fit menu")
        add_typed.clicked.connect(lambda: self.add_reference("typed"))
        self.ref_units = QtWidgets.QLabel()
        self.ref_units.setStyleSheet("color: gray")
        self.ref_units.setWordWrap(True)
        self.ref_list = QtWidgets.QComboBox()
        self.ref_list.setToolTip("Saved points; selecting one copies its name and position into the fields above")
        self.ref_list.currentIndexChanged.connect(self._reference_selected)
        remove_ref = QtWidgets.QPushButton("Remove")
        remove_ref.clicked.connect(lambda: self.remove_reference())
        remove_all = QtWidgets.QPushButton("Remove all")
        remove_all.clicked.connect(lambda: self.remove_reference(all_points=True))
        history = QtWidgets.QPushButton("History…")
        history.setToolTip("Every marker added, moved or removed, by day, with how it was placed and where\n"
                           f"(kept in {self._marker_history.path})")
        history.clicked.connect(lambda: self.show_marker_history())
        # beam − marker: a row under the image with the fit centre minus the chosen marker
        self.ref_offset_show = QtWidgets.QCheckBox("Show beam − marker under the image")
        self.ref_offset_show.setToolTip("Fit centre minus the chosen marker (Δx, Δy and distance, in the fit menu's "
                                        "units), with every fit; y points down, as on the image")
        self.ref_offset_show.setChecked(store.value("ref_offset_show", "false") in (True, "true"))
        self.ref_offset_show.toggled.connect(lambda _: self._show_offset())
        self.ref_offset_to = QtWidgets.QComboBox()
        self.ref_offset_to.setToolTip("Marker the beam is compared with (also chosen in the row under the image)")
        self._offset_name = store.value("ref_offset_to", "") or ""   # name of that marker

        ref_form = QtWidgets.QFormLayout()
        ref_form.addRow("Name", self.ref_name)
        ref_form.addRow(add_current)
        ref_form.addRow(add_average)
        ref_form.addRow("Typed x", self.ref_x)
        ref_form.addRow("Typed y", self.ref_y)
        ref_form.addRow(self.ref_units)
        ref_form.addRow(add_typed)
        row = QtWidgets.QHBoxLayout()
        row.addWidget(self.ref_list, 1)
        row.addWidget(remove_ref)
        ref_form.addRow(row)
        row = QtWidgets.QHBoxLayout()
        row.addWidget(remove_all)
        row.addWidget(history)
        ref_form.addRow(row)
        ref_form.addRow(self.ref_offset_show)
        ref_form.addRow("Beam −", self.ref_offset_to)
        ref_widget = QtWidgets.QWidget()
        ref_widget.setLayout(ref_form)

        # colour scale of the image: a button that says which scale is on; click to switch
        self.log_scale = QtWidgets.QPushButton("Colour scale: logarithmic")
        self.log_scale.setCheckable(True)
        self.log_scale.setChecked(True)
        self.log_scale.setToolTip("Logarithmic shows the faint wings next to the peak; click for linear")
        self.log_scale.toggled.connect(lambda on: self.log_scale.setText(
            f"Colour scale: {'logarithmic' if on else 'linear'}"))
        self.log_scale.toggled.connect(self._set_colour_scale)

        panel = QtWidgets.QWidget()
        layout = QtWidgets.QVBoxLayout(panel)
        layout.addWidget(self._group("Exposure and gain", QtWidgets.QLabel("Exposure"), self.exposure,
                                     QtWidgets.QLabel("Gain"), self.gain, self.log_scale))
        layout.addWidget(self._group("Background subtraction", self.bg_label, record, load, self.subtract,
                                     self.bg_warning))
        layout.addWidget(self._group("Gaussian fit", self.fit_on, fit_widget, self.fit_in_region, self.fit_ellipse, cuts,
                                     self.dead_label, find_dead, self.dead_ignore, self.dead_show))
        layout.addWidget(self._group("Reference points", ref_widget))
        layout.addWidget(self._group("Analysis region (orange square, peak search)", region_widget, region_centre,
                                     self.region_show, self.region_bg))
        layout.addWidget(self._group("Readout region (camera)", roi_widget, apply, full, self.show_roi))
        layout.addStretch(1)
        # The settings live in a dock: scrollable (never taller than the screen), draggable to the
        # other side, and floatable into a window of its own (drag its tab out; alone, drag or double-click
        # its title bar).
        scroll = self._panel_scroll(panel)
        self.dock = QtWidgets.QDockWidget("Settings", self)
        self.dock.setObjectName("settings")           # needed to save / restore the layout
        self.dock.setWidget(scroll)
        self.dock.setFeatures(QtWidgets.QDockWidget.DockWidgetFeature.DockWidgetMovable
                              | QtWidgets.QDockWidget.DockWidgetFeature.DockWidgetFloatable
                              | QtWidgets.QDockWidget.DockWidgetFeature.DockWidgetClosable)
        self.dock.setAllowedAreas(QtCore.Qt.DockWidgetArea.LeftDockWidgetArea
                                  | QtCore.Qt.DockWidgetArea.RightDockWidgetArea)
        self.addDockWidget(QtCore.Qt.DockWidgetArea.LeftDockWidgetArea, self.dock)
        self.resizeDocks([self.dock], [self._panel_width], QtCore.Qt.Orientation.Horizontal)

        # toolbar: show / hide the settings, put the layout back
        self.toolbar.addSeparator()
        self.act_settings = self.dock.toggleViewAction()
        self.act_settings.setText("Settings")
        self.act_settings.setToolTip("Show / hide the settings column (drag its tab out for a separate window)")
        self.toolbar.addAction(self.act_settings)
        act_reset = QtGui.QAction("Reset layout", self)
        act_reset.setToolTip("Settings and Measurements tabbed on the left, window maximised")
        act_reset.triggered.connect(self.reset_layout)
        self.toolbar.addAction(act_reset)

    def _build_measurements(self):
        """Measurements dock: focal-plane scan (snapshots at hand-stepped positions + analysis), PSF vs target and
        camera position, power-meter scan, position stability log."""
        self.scan_name = QtWidgets.QLineEdit("focus scan")
        self.scan_start = _PositionSpin()
        self.scan_step = _PositionSpin(-1e3, 1e3)
        self.scan_step.setValue(0.5)
        self.scan_unit = self._unit_box("Unit of the start position and the step you type; everything is saved in mm")
        self.scan_analysis = QtWidgets.QComboBox()
        self.scan_analysis.addItems(list(ANALYSES))
        self.scan_analysis.setSizeAdjustPolicy(QtWidgets.QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.scan_analysis.setMinimumContentsLength(12)
        self.scan_analysis.setToolTip("\n".join(ANALYSES))
        self.scan_run = QtWidgets.QCheckBox("Run it when the scan is finished")
        self.scan_run.setChecked(True)
        form = QtWidgets.QFormLayout()
        # the position of the next snapshot: pre-filled from start + n x step, editable at any time
        self.scan_pos = _PositionSpin()
        self.scan_pos.setEnabled(False)
        self.scan_pos.setToolTip("Where the camera is for the next snapshot (input unit). Pre-filled with the last "
                                 "position + the last step taken; type any value for a custom step and the "
                                 "following suggestions keep that spacing.")
        self.scan_pos.valueChanged.connect(lambda _: self._scan_say(self.scan_status.text()))
        form.addRow("Name", self.scan_name)
        form.addRow("Start position", self.scan_start)
        form.addRow("Step", self.scan_step)
        form.addRow("Unit", self.scan_unit)
        form.addRow("Next snapshot at", self.scan_pos)
        form.addRow("Analysis", self.scan_analysis)
        form_widget = QtWidgets.QWidget()
        form_widget.setLayout(form)

        self.scan_status = QtWidgets.QLabel("No scan running.")
        self.scan_status.setWordWrap(True)
        self.scan_btn_start = QtWidgets.QPushButton("Start scan")
        self.scan_btn_start.clicked.connect(self.scan_begin)
        self.scan_btn_take = QtWidgets.QPushButton("Take snapshot")
        self.scan_btn_take.clicked.connect(self.scan_take)
        self.scan_btn_retake = QtWidgets.QPushButton("Drop last snapshot")
        self.scan_btn_retake.clicked.connect(self.scan_drop_last)
        self.scan_btn_finish = QtWidgets.QPushButton("Finish scan")
        self.scan_btn_finish.clicked.connect(self.scan_finish)
        self.scan_btn_cancel = QtWidgets.QPushButton("Cancel scan")
        self.scan_btn_cancel.clicked.connect(self.scan_cancel)
        analyse = QtWidgets.QPushButton("Analyse a saved scan…")
        analyse.clicked.connect(self.scan_analyse_folder)
        for btn in (self.scan_btn_take, self.scan_btn_retake, self.scan_btn_finish, self.scan_btn_cancel):
            btn.setEnabled(False)


        # ---- PSF vs target and camera position: two typed positions per snapshot, analysis region, backgrounds ----
        self.pz_name = QtWidgets.QLineEdit("PSF-target-camera_position dependance")
        # one position field and one unit per axis (e.g. target in inch, camera in mm); saved in mm. The rail
        # offset (where the stages sit on the rail) is one value for the whole experiment, saved in scan.json.
        self.pz_pos, self.pz_units, pz_rows = {}, {}, {}
        for axis, what, tip in (("target_z", "target (pinhole)", "Where the target is for the next snapshot"),
                                ("camera_z", "camera", "Where the camera is for the next snapshot"),
                                ("rail_offset", "rail offset", "Position of the stages on the rail: one value for "
                                 "the whole experiment, saved in scan.json as rail_offset (mm)")):
            spin = _PositionSpin()
            spin.setKeyboardTracking(False)
            spin.setToolTip(tip)
            unit = self._unit_box(f"Unit of the {what} you type; everything is saved in mm")
            for signal in (spin.valueChanged, unit.currentIndexChanged):
                signal.connect(lambda _: self._pz_say(self.pz_status.text()))
            pz_rows[axis] = QtWidgets.QWidget()
            row = QtWidgets.QHBoxLayout(pz_rows[axis])
            row.setContentsMargins(0, 0, 0, 0)
            row.addWidget(spin, 1)
            row.addWidget(unit)
            self.pz_pos[axis], self.pz_units[axis] = spin, unit
        # only this experiment's analyses (none in this package: the launcher registers them)
        self.pz_analysis = QtWidgets.QComboBox()
        self.pz_analysis.addItems(list(PSF_POSITION_ANALYSES) or ["none registered"])
        self.pz_analysis.setEnabled(bool(PSF_POSITION_ANALYSES))
        self.pz_analysis.setSizeAdjustPolicy(QtWidgets.QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.pz_analysis.setMinimumContentsLength(12)
        self.pz_analysis.setToolTip("\n".join(PSF_POSITION_ANALYSES) or self.PZ_NO_ANALYSIS)
        self.pz_run = QtWidgets.QCheckBox("Analyse when finished")
        self.pz_run.setChecked(bool(PSF_POSITION_ANALYSES))
        self.pz_run.setEnabled(bool(PSF_POSITION_ANALYSES))
        pz_form = QtWidgets.QFormLayout()
        pz_form.addRow("Name", self.pz_name)
        pz_form.addRow("Target z", pz_rows["target_z"])
        pz_form.addRow("Camera z", pz_rows["camera_z"])
        pz_form.addRow("Rail offset", pz_rows["rail_offset"])
        pz_form.addRow("Analysis", self.pz_analysis)
        pz_widget = QtWidgets.QWidget()
        pz_widget.setLayout(pz_form)

        self.pz_status = QtWidgets.QLabel("No experiment running.")
        self.pz_status.setWordWrap(True)
        self.pz_btn_start = QtWidgets.QPushButton("Start experiment")
        self.pz_btn_start.clicked.connect(lambda: self.pz_begin())
        self.pz_btn_take = QtWidgets.QPushButton("Take snapshot")
        self.pz_btn_take.clicked.connect(lambda: self.pz_take())
        self.pz_btn_drop = QtWidgets.QPushButton("Drop last snapshot")
        self.pz_btn_drop.clicked.connect(lambda: self.pz_drop_last())
        self.pz_btn_bg = QtWidgets.QPushButton("Take background (PSF light blocked)")
        self.pz_btn_bg.clicked.connect(lambda: self.pz_background())
        self.pz_btn_finish = QtWidgets.QPushButton("Finish experiment")
        self.pz_btn_finish.clicked.connect(lambda: self.pz_finish())
        self.pz_btn_cancel = QtWidgets.QPushButton("Cancel experiment")
        self.pz_btn_cancel.clicked.connect(lambda: self.pz_cancel())
        pz_saved = QtWidgets.QPushButton("Analyse a saved experiment…")
        pz_saved.clicked.connect(lambda: self.pz_analyse_folder())
        self._pz_buttons(False)
        pz_help = QtWidgets.QLabel(
            "Strehl ratio against target and camera position: set the analysis region (Settings) on the PSF, "
            "start, then for "
            "every shot type the target z and camera z and take a snapshot. Take a background with the PSF light "
            "blocked (one per exposure and gain used). Frames go to data/experiment_data/&lt;name&gt;_&lt;time&gt;/ "
            "with scan.json, and a PNG of each (colour bar, scale as on screen) to its PNG folder; when "
            "finished, the Strehl ratio of every shot is mapped against the two positions.")
        pz_help.setWordWrap(True)
        pz_help.setStyleSheet("color: gray")

        help_text = QtWidgets.QLabel(
            "Find the focal plane of a lens: put the camera at the start position, start the scan, take a "
            "snapshot, move the camera by the step, take the next, … and finish. Positions are saved in mm "
            "whatever unit you type in. Raw frames go to "
            "data/alignment_data/&lt;name&gt;_&lt;time&gt;/ as data_&lt;position&gt;.npy with scan.json listing "
            "every position; the analysis fits a Gaussian to each and a parabola to w² against position.")
        help_text.setWordWrap(True)
        help_text.setStyleSheet("color: gray")

        # sections folded the first time: the dock opens as a list of its measurements
        panel = QtWidgets.QWidget()
        layout = QtWidgets.QVBoxLayout(panel)
        layout.addWidget(self._group("Focal plane scan", help_text, form_widget, self.scan_run, self.scan_status,
                                     self.scan_btn_start, self.scan_btn_take, self.scan_btn_retake,
                                     self.scan_btn_finish, self.scan_btn_cancel, analyse, opened=False))
        layout.addWidget(self._group("PSF vs target and camera position", pz_help, pz_widget,
                                     self.pz_run, self.pz_status, self.pz_btn_start, self.pz_btn_take,
                                     self.pz_btn_drop, self.pz_btn_bg, self.pz_btn_finish, self.pz_btn_cancel,
                                     pz_saved, opened=False))
        self.power_panel = PowerScanPanel(self, self._power_meter)
        layout.addWidget(_Section("Power-meter scan (maximum transmission, x / y)", self.power_panel,
                                  self._settings, opened=False))
        self.stability_panel = StabilityPanel(self)
        layout.addWidget(_Section("Position stability (drift of the spot centre)", self.stability_panel,
                                  self._settings, opened=False))
        layout.addStretch(1)
        scroll = self._panel_scroll(panel)
        self.measure_dock = QtWidgets.QDockWidget("Measurements", self)
        self.measure_dock.setObjectName("measurements")
        self.measure_dock.setWidget(scroll)
        self.measure_dock.setFeatures(self.dock.features())
        self.measure_dock.setAllowedAreas(self.dock.allowedAreas())
        self.addDockWidget(QtCore.Qt.DockWidgetArea.LeftDockWidgetArea, self.measure_dock)
        self.tabifyDockWidget(self.dock, self.measure_dock)   # tabs with the settings; drag it out for its own window
        self.dock.raise_()
        # One label per dock: the tabs sit on top, and a tabbed dock hides its own title bar.
        # GroupedDragging lets a tab be dragged out into a window of its own (Qt allows it only then).
        self.setTabPosition(QtCore.Qt.DockWidgetArea.AllDockWidgetAreas, QtWidgets.QTabWidget.TabPosition.North)
        self.setDockOptions(self.dockOptions() | QtWidgets.QMainWindow.DockOption.GroupedDragging)
        for dock in (self.dock, self.measure_dock):
            for signal in (dock.topLevelChanged, dock.dockLocationChanged, dock.visibilityChanged):
                signal.connect(self._dock_titles)   # a bound method: disconnected when the window is deleted
        self._dock_titles()
        act = self.measure_dock.toggleViewAction()
        act.setText("Measurements")
        act.setToolTip("Show / hide the measurements (drag its tab out for a separate window)")
        self.toolbar.insertAction(self.toolbar.actions()[-1], act)

    def _dock_titles(self, *_):
        """Hide the title bar of a dock while it shares tabs with another (the tab is its label)."""
        for dock in (self.dock, self.measure_dock):
            tabbed = not dock.isFloating() and any(
                other.toggleViewAction().isChecked() and not other.isFloating()
                for other in self.tabifiedDockWidgets(dock))
            if tabbed != (dock.titleBarWidget() is not None):
                dock.setTitleBarWidget(QtWidgets.QWidget() if tabbed else None)

    # ---------- focal plane scan ----------

    def _scan_buttons(self, running: bool):
        self.scan_btn_start.setEnabled(not running)
        for w in (self.scan_name, self.scan_start, self.scan_step, self.scan_unit):
            w.setEnabled(not running)
        self.scan_pos.setEnabled(running)
        for btn in (self.scan_btn_take, self.scan_btn_finish, self.scan_btn_cancel):
            btn.setEnabled(running)
        self.scan_btn_retake.setEnabled(running and self._scan is not None and len(self._scan) > 0)

    def _pos(self, mm: float) -> str:
        """A position in mm, with the value in the input unit when that is not mm: '+12.700 mm (+0.500 inch)'."""
        unit, to_mm = self.scan_unit.currentText(), self.scan_unit.currentData()
        return f"{format_position(mm)} mm" + (f" ({format_position(mm / to_mm)} {unit})" if unit != "mm" else "")

    @property
    def _scan_next(self) -> float:
        """Position of the next snapshot in mm (the 'Next snapshot at' field, in the input unit)."""
        return self.scan_pos.value() * self.scan_unit.currentData()

    def _set_scan_next(self, mm: float):
        self.scan_pos.blockSignals(True)
        self.scan_pos.setValue(mm / self.scan_unit.currentData())
        self.scan_pos.blockSignals(False)

    def _scan_say(self, text: str):
        if self._scan is not None:
            self.scan_btn_take.setText(f"Take snapshot at {self._pos(self._scan_next)}")
        self.scan_status.setText(text)

    def scan_begin(self):
        to_mm = self.scan_unit.currentData()
        try:
            self._scan = PositionScan.start(self.data_root, self.scan_name.text(), unit="mm",
                                            start=self.scan_start.value() * to_mm, step=self.scan_step.value() * to_mm,
                                            camera=self.cam, input_unit=self.scan_unit.currentText(),
                                            input_start=self.scan_start.value(), input_step=self.scan_step.value())
        except OSError as err:
            QtWidgets.QMessageBox.critical(self, "Scan", str(err))
            return
        self._scan_buttons(True)
        self._set_scan_next(self.scan_start.value() * to_mm)
        self._scan_say(f"Scan folder: {self._scan.folder.name}<br>Put the camera at the start position and take "
                       f"the first snapshot. For a custom step, type the actual position in 'Next snapshot at' "
                       f"before taking it.")

    def scan_take(self):
        if self._scan is None:
            return
        if self._raw_last is None:
            QtWidgets.QMessageBox.information(self, "Scan", "No frame yet: start the live stream.")
            return
        a = self._aoi
        taken = self._scan_next
        path = self._scan.add(taken, self._raw_last, exposure_us=self.cam.exposure_us,
                              gain_db=self.cam.gain_db, aoi=dict(a))
        peak = int(self._raw_last.max())
        # the next suggestion follows the most recent increment (a typed custom step is kept),
        # the configured step until there are two snapshots
        snaps = self._scan.meta["snapshots"]
        step_mm = snaps[-1]["position"] - snaps[-2]["position"] if len(snaps) >= 2 else self._scan.meta["step"]
        if step_mm == 0:
            step_mm = self._scan.meta["step"]
        self._set_scan_next(taken + step_mm)
        self._scan_buttons(True)
        warn = "<br><span style='color: red'>Saturated: lower the exposure and drop this snapshot.</span>" \
            if peak >= 0.99 * self.cam.max_value else ""
        self._scan_say(f"Snapshot {len(self._scan)} saved: {path.name} (peak {peak}).{warn}<br>"
                       f"Move the camera by <b>{self._pos(step_mm)}</b> to <b>{self._pos(self._scan_next)}</b>, "
                       f"then take the next, or finish.")

    def scan_drop_last(self):
        if self._scan is None:
            return
        entry = self._scan.drop_last()
        if entry is not None:
            self._set_scan_next(entry["position"])
        self._scan_buttons(True)
        self._scan_say(f"Dropped {entry['file'] if entry else 'nothing'}. Take the snapshot at "
                       f"{self._pos(self._scan_next)} again.")

    def scan_finish(self):
        if self._scan is None:
            return
        scan, self._scan = self._scan, None
        folder = scan.finish()
        self._scan_buttons(False)
        self.scan_btn_take.setText("Take snapshot")
        self.scan_status.setText(f"Finished: {len(scan)} snapshots in {folder}")
        if self.scan_run.isChecked() and len(scan):
            self.scan_analyse(folder)

    def scan_cancel(self):
        if self._scan is None:
            return
        scan, self._scan = self._scan, None
        self._scan_buttons(False)
        self.scan_btn_take.setText("Take snapshot")
        self.scan_status.setText(f"Cancelled; the {len(scan)} snapshots stay in {scan.folder.name}.")

    def scan_analyse_folder(self):
        start = latest_scan(self.data_root) or (self.data_root / "alignment_data")
        folder = QtWidgets.QFileDialog.getExistingDirectory(self, "Scan folder (contains scan.json)", str(start))
        if folder:
            self.scan_analyse(Path(folder))

    def scan_analyse(self, folder: Path, name: str | None = None, analyses: dict = ANALYSES):
        """Run analysis `name` (default: the focal-plane scan's choice) from the registry `analyses`."""
        name = name or self.scan_analysis.currentText()
        if name not in analyses:
            QtWidgets.QMessageBox.information(self, "Analysis", "No analysis selected.")
            return
        try:
            figures = analyses[name](folder)
        except Exception as err:   # a bad scan must not take the viewer down
            QtWidgets.QMessageBox.critical(self, name, f"{type(err).__name__}: {err}")
            return
        for fig in figures if isinstance(figures, (list, tuple)) else [figures]:   # one figure or several
            self.show_figure(fig, f"{name} — {Path(folder).name}")

    # ---------- PSF vs target and camera position ----------

    PZ_AXES = ("target_z", "camera_z")
    PZ_NO_ANALYSIS = ("No analysis registered for this experiment: start the viewer with Objective-testing's "
                      "scripts/live_view.py, or analyse later with its scripts/analyze_psf_scan.py.")

    @staticmethod
    def _png_path(npy_path: Path) -> Path:
        """PNG/<same name>.png in the experiment folder, for a frame saved as <name>.npy."""
        return npy_path.parent / "PNG" / f"{npy_path.stem}.png"

    def _settings_text(self) -> str:
        return f"{format_exposure(self.cam.exposure_us)}, {self.cam.gain_db:g} dB"

    def _save_png(self, npy_path: Path, frame: np.ndarray, title: str):
        """Draw the raw frame with its colour bar, in the colour scale on screen (log or linear), as
        PNG/<same name>.png, in a worker thread so the live image does not stall (~0.7 s per PNG)."""
        from allied_vision.camera_plot_helpers import save_psf_2d
        png = self._png_path(npy_path)
        png.parent.mkdir(exist_ok=True)
        job = self._png_pool.submit(save_psf_2d, frame.copy(), png, title=f"{npy_path.name}\n{title}",
                                    max_value=self.cam.max_value, log=self.log_scale.isChecked())
        job.add_done_callback(lambda j: j.exception() and print(f"[live view] {png.name} not saved: {j.exception()}"))
        self._png_jobs = [j for j in self._png_jobs if not j.done()] + [job]

    def _region(self) -> dict:
        return dict(centre=[self.region_x.value(), self.region_y.value()], size=self.region_size.value())

    def _show_region(self):
        """Draw the analysis region (a square centred on the region centre; pixel i spans [i, i + 1))."""
        if not hasattr(self, "plot"):
            return
        r = self._region()
        pos = (r["centre"][0] + 0.5 - r["size"] / 2, r["centre"][1] + 0.5 - r["size"] / 2)
        if self.region_roi is None:
            self.region_roi = _OutlineROI(pos, (r["size"], r["size"]), movable=True, rotatable=False, resizable=False,
                                          pen=pg.mkPen("#ff8c00", width=2, style=QtCore.Qt.PenStyle.DashLine))
            self.region_roi.setZValue(10)
            self.plot.addItem(self.region_roi)
            self.region_roi.sigRegionChangeFinished.connect(self._region_dragged)
            # highest count in the region, centred above the square (y points down on the image); large,
            # white with a black outline so that it stands out on every colour of the scale
            self.region_label = OutlinedText(anchor=(0.5, 1.0), size_pt=16)
            self.region_label.setZValue(10)
            self.plot.addItem(self.region_label)
        self.region_roi.blockSignals(True)
        self.region_roi.setPos(pos, update=False)
        self.region_roi.setSize((r["size"], r["size"]), update=False)
        self.region_roi.stateChanged(finish=False)
        self.region_roi.blockSignals(False)
        self.region_label.setPos(r["centre"][0] + 0.5, pos[1])
        for item in (self.region_roi, self.region_label):
            item.setVisible(self.region_show.isChecked())
        self._show_region_peak()

    def _show_region_peak(self):
        """Write the highest count of the newest frame inside the analysis region above the square: raw, or
        with the background subtracted when that box is ticked and a background covers the readout."""
        if self.region_roi is None or not self.region_show.isChecked() or self._raw_last is None:
            return
        raw = self._region_peak(self._raw_last)
        saturated = raw >= self.cam.max_value
        if self.region_bg.isChecked() and self._background_fits(self._raw_last):
            text = f"max {self._region_peak(self._raw_last, subtract=True):.0f} (bg subtracted)"
        else:
            text = f"max {raw:.0f}"
        # magenta when the raw frame saturates: a colour the turbo scale does not have
        self.region_label.set_outlined(text + ("  SATURATED" if saturated else ""),
                                       fill="#ff40ff" if saturated else "white")

    def _region_dragged(self):
        """The square was dragged on the image: follow it with the centre fields."""
        pos, size = self.region_roi.pos(), self.region_size.value()
        for spin, v in ((self.region_x, pos.x() + size / 2 - 0.5), (self.region_y, pos.y() + size / 2 - 0.5)):
            spin.blockSignals(True)
            spin.setValue(int(round(v)))
            spin.blockSignals(False)
        self._show_region()

    def region_centre_on_fit(self):
        if self._fit is not None and "error" not in self._fit:
            x, y = self._fit["x0"], self._fit["y0"]
        elif self._raw_last is not None:
            y, x = np.unravel_index(int(np.argmax(self._raw_last)), self._raw_last.shape)
            x, y = x + self._aoi["offset_x"], y + self._aoi["offset_y"]
        else:
            QtWidgets.QMessageBox.information(self, "Analysis region", "No frame yet: start the live stream.")
            return
        self.region_x.setValue(int(round(x)))
        self.region_y.setValue(int(round(y)))

    def _pz_buttons(self, running: bool):
        self.pz_btn_start.setEnabled(not running)
        for w in (self.pz_name, *self.pz_units.values(), self.pz_pos["rail_offset"]):   # fixed for an experiment
            w.setEnabled(not running)
        for b in (self.pz_btn_take, self.pz_btn_bg, self.pz_btn_finish, self.pz_btn_cancel):
            b.setEnabled(running)
        self.pz_btn_drop.setEnabled(running and self._pz is not None and len(self._pz) > 0)

    def _pz_positions(self) -> dict:
        """Typed positions in mm, each axis in its own input unit."""
        return {axis: self.pz_pos[axis].value() * self.pz_units[axis].currentData() for axis in self.PZ_AXES}

    def _pz_where(self, positions: dict) -> str:
        def one(axis):
            mm, unit, to_mm = positions[axis], self.pz_units[axis].currentText(), self.pz_units[axis].currentData()
            return f"{format_position(mm)} mm" + (f" ({format_position(mm / to_mm)} {unit})" if unit != "mm" else "")
        return f"target {one('target_z')}, camera {one('camera_z')}"

    def _pz_say(self, text: str):
        if self._pz is not None:
            self.pz_btn_take.setText(f"Take snapshot at {self._pz_where(self._pz_positions())}")
        self.pz_status.setText(text)

    def _region_box(self, shape: tuple[int, int]) -> tuple[int, int, int, int] | None:
        """(x_min, y_min, x_max, y_max) of the analysis region in frame pixels (inclusive, clipped to the
        readout of `shape`), None if the region misses the readout."""
        r, a = self._region(), self._aoi
        half = r["size"] // 2
        x0, y0 = max(r["centre"][0] - half - a["offset_x"], 0), max(r["centre"][1] - half - a["offset_y"], 0)
        x1 = min(r["centre"][0] + half - a["offset_x"], shape[1] - 1)
        y1 = min(r["centre"][1] + half - a["offset_y"], shape[0] - 1)
        return (x0, y0, x1, y1) if x1 >= x0 and y1 >= y0 else None

    def _background_fits(self, frame: np.ndarray) -> bool:
        """A background is loaded and covers the readout of `frame`."""
        return self._bg_slice is not None and self._bg_slice.shape == frame.shape

    def _region_peak(self, frame: np.ndarray, subtract: bool = False) -> float:
        """Highest count inside the analysis region (0 if the region misses the readout), of the raw frame or,
        with subtract, of the frame minus the background (negative differences count as 0, as on screen)."""
        box = self._region_box(frame.shape)
        if box is None:
            return 0.0
        x0, y0, x1, y1 = box
        part = frame[y0:y1 + 1, x0:x1 + 1]
        if subtract:
            part = part.astype(np.int32) - self._bg_slice[y0:y1 + 1, x0:x1 + 1]
        return max(float(part.max()), 0.0)

    def pz_begin(self):
        try:
            self._pz = PositionScan.start(self.data_root, self.pz_name.text(), unit="mm", camera=self.cam,
                                          subfolder="experiment_data", axes=self.PZ_AXES,
                                          input_units={a: u.currentText() for a, u in self.pz_units.items()},
                                          rail_offset=self.pz_pos["rail_offset"].value()
                                          * self.pz_units["rail_offset"].currentData(),
                                          analysis_region=self._region())
        except OSError as err:
            QtWidgets.QMessageBox.critical(self, "Experiment", str(err))
            return
        self._pz_buttons(True)
        self._pz_say(f"Experiment folder: {self._pz.folder.name}<br>Type the target and camera positions and take "
                     f"the first snapshot. Keep the PSF inside the orange square.")

    def pz_take(self):
        if self._pz is None:
            return
        if self._raw_last is None:
            QtWidgets.QMessageBox.information(self, "Experiment", "No frame yet: start the live stream.")
            return
        frame, positions = self._raw_last, self._pz_positions()
        path = self._pz.add(positions, frame, exposure_us=self.cam.exposure_us, gain_db=self.cam.gain_db,
                            aoi=dict(self._aoi), analysis_region=self._region())
        self._save_png(path, frame, f"{self._pz_where(positions)}\n{self._settings_text()}")
        peak = self._region_peak(frame)
        warn = ""
        if peak >= 0.99 * self.cam.max_value:
            warn = "<br><span style='color: red'>Saturated in the region: lower the exposure and take it again.</span>"
        elif peak < 20:
            warn = ("<br><span style='color: red'>Only {:.0f} counts in the region: is the PSF inside the orange "
                    "square?</span>".format(peak))
        self._pz_buttons(True)
        self._pz_say(f"Snapshot {len(self._pz)} saved at {self._pz_where(positions)}: {path.name} "
                     f"(region peak {peak:.0f} counts).{warn}<br>Type the next positions and take the next "
                     f"snapshot; take a background (PSF light blocked) before finishing.")

    def pz_drop_last(self):
        if self._pz is None:
            return
        wait(self._png_jobs)        # its PNG may still be drawing
        entry = self._pz.drop_last()
        if entry:
            self._png_path(self._pz.folder / entry["file"]).unlink(missing_ok=True)
        self._pz_buttons(True)
        self._pz_say(f"Dropped {entry['file'] if entry else 'nothing'}.")

    def pz_background(self) -> bool:
        """Save the current raw frame as the background for the current exposure and gain."""
        if self._pz is None or self._raw_last is None:
            return False
        frame = self._raw_last
        path = self._pz.add_background(frame, exposure_us=self.cam.exposure_us, gain_db=self.cam.gain_db,
                                       aoi=dict(self._aoi))
        self._save_png(path, frame, f"background (PSF light blocked)\n{self._settings_text()}")
        peak = self._region_peak(frame)
        snaps = [e for e in self._pz.meta["snapshots"] if e.get("peak")]
        warn = ""
        if snaps and peak > 0.3 * max(e["peak"] for e in snaps):
            warn = ("<br><span style='color: red'>The region still has {:.0f} counts: was the PSF light blocked? "
                    "Take the background again if not.</span>".format(peak))
        missing = self._pz.missing_backgrounds()
        self._pz_say(f"Background saved: {path.name} (region peak {peak:.0f} counts).{warn}"
                     + (f"<br>Still missing a background for: "
                        + ", ".join(f"{format_exposure(e)} / {g:g} dB" for e, g in missing) if missing else ""))
        return True

    def pz_finish(self):
        """Finish: make sure every exposure / gain used has a background, then analyse."""
        if self._pz is None:
            return
        while self._pz.missing_backgrounds():
            exposure, gain = self._pz.missing_backgrounds()[0]
            box = QtWidgets.QMessageBox(self)
            box.setWindowTitle("Background missing")
            box.setText(f"No background yet for {format_exposure(exposure)} / {gain:g} dB.\n\nBlock the PSF light, "
                        f"wait for the image to update, then take it. The camera is now at "
                        f"{format_exposure(self.cam.exposure_us)} / {self.cam.gain_db:g} dB.")
            take = box.addButton("Take background now", QtWidgets.QMessageBox.ButtonRole.AcceptRole)
            skip = box.addButton("Finish without", QtWidgets.QMessageBox.ButtonRole.DestructiveRole)
            box.addButton("Back to the experiment", QtWidgets.QMessageBox.ButtonRole.RejectRole)
            box.exec()
            if box.clickedButton() is take:
                if not (np.isclose(self.cam.exposure_us, exposure, rtol=1e-3) and np.isclose(self.cam.gain_db, gain)):
                    QtWidgets.QMessageBox.information(self, "Background", f"Set the camera to "
                                                      f"{format_exposure(exposure)} and {gain:g} dB first, then "
                                                      f"finish again.")
                    return
                self.pz_background()
            elif box.clickedButton() is skip:
                break
            else:
                return
        scan, self._pz = self._pz, None
        folder = scan.finish()
        self._pz_buttons(False)
        self.pz_btn_take.setText("Take snapshot")
        self.pz_status.setText(f"Finished: {len(scan)} snapshots, {len(scan.backgrounds)} background(s) in {folder}")
        if self.pz_run.isChecked() and len(scan):
            self.scan_analyse(folder, self.pz_analysis.currentText(), PSF_POSITION_ANALYSES)

    def pz_cancel(self):
        if self._pz is None:
            return
        scan, self._pz = self._pz, None
        self._pz_buttons(False)
        self.pz_btn_take.setText("Take snapshot")
        self.pz_status.setText(f"Cancelled; the {len(scan)} snapshots stay in {scan.folder.name}.")

    def pz_analyse_folder(self):
        if not PSF_POSITION_ANALYSES:
            QtWidgets.QMessageBox.information(self, "Analysis", self.PZ_NO_ANALYSIS)
            return
        start = latest_scan(self.data_root, "experiment_data") or (self.data_root / "experiment_data")
        folder = QtWidgets.QFileDialog.getExistingDirectory(self, "Experiment folder (contains scan.json)", str(start))
        if folder:
            self.scan_analyse(Path(folder), self.pz_analysis.currentText(), PSF_POSITION_ANALYSES)

    def show_figure(self, fig, title: str):
        """A matplotlib figure in its own (non-blocking) window with the usual toolbar."""
        from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg, NavigationToolbar2QT
        window = QtWidgets.QMainWindow(self)
        window.setWindowTitle(title)
        canvas = FigureCanvasQTAgg(fig)
        window.setCentralWidget(canvas)
        window.addToolBar(NavigationToolbar2QT(canvas, window))
        window.resize(900, 620)
        window.show()
        self._figures.append(window)
        return window

    def _build_image(self):
        W, H = self.cam.sensor_width, self.cam.sensor_height
        self.view = pg.GraphicsLayoutWidget()
        centre = QtWidgets.QWidget()
        column = QtWidgets.QVBoxLayout(centre)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(2)
        column.addWidget(self.view, 1)
        # Rows under the plot: pixel under the mouse and its value; the Gaussian fit numbers (large); its notes,
        # warnings and average. Each row is one line of fixed height, so fits that come and go never resize the
        # image; a line too long for the window is cut at the right (the notes row shows it whole as a tooltip).
        self.readout, self.fit_values, self.fit_notes = QtWidgets.QLabel(), QtWidgets.QLabel(), QtWidgets.QLabel()
        for label, sample in ((self.readout, "pixel x = 0"), (self.fit_values, self._fit_values_text()),
                              (self.fit_notes, "fitted peak 0 counts")):
            label.setTextFormat(QtCore.Qt.TextFormat.RichText)
            label.setContentsMargins(8, 0, 8, 2)
            label.setSizePolicy(QtWidgets.QSizePolicy.Policy.Ignored, QtWidgets.QSizePolicy.Policy.Fixed)
            font = label.font()
            font.setPointSize(10)
            label.setFont(font)
            label.setText(sample)
            label.setFixedHeight(label.sizeHint().height())
            label.setText("")
            column.addWidget(label)
        self.fit_values.setVisible(self.fit_on.isChecked())   # the fit rows only while the fit is on
        self.fit_notes.setVisible(self.fit_on.isChecked())
        # beam − marker row (Settings → Reference points): its own marker menu, kept in step with the one there
        self.offset_row = QtWidgets.QWidget()
        row = QtWidgets.QHBoxLayout(self.offset_row)
        row.setContentsMargins(8, 0, 8, 2)
        row.addWidget(QtWidgets.QLabel("beam −"))
        self.ref_offset_menu = QtWidgets.QComboBox()
        self.ref_offset_menu.setToolTip(self.ref_offset_to.toolTip())
        row.addWidget(self.ref_offset_menu)
        self.offset_values = QtWidgets.QLabel()
        self.offset_values.setTextFormat(QtCore.Qt.TextFormat.RichText)
        self.offset_values.setSizePolicy(QtWidgets.QSizePolicy.Policy.Ignored, QtWidgets.QSizePolicy.Policy.Fixed)
        row.addWidget(self.offset_values, 1)
        for w in self.offset_row.findChildren(QtWidgets.QWidget):
            font = w.font()
            font.setPointSize(10)
            w.setFont(font)
        for menu in (self.ref_offset_to, self.ref_offset_menu):
            menu.currentIndexChanged.connect(lambda _, m=menu: self._offset_marker_chosen(m))
        column.addWidget(self.offset_row)
        self.offset_row.setVisible(False)
        self.setCentralWidget(centre)
        self.plot = self.view.addPlot(viewBox=_PanViewBox())
        self.plot.setAspectLocked(True)
        self.plot.invertY(True)                       # row 0 at the top, like the sensor
        self.plot.setLabel("bottom", "x (px)")
        self.plot.setLabel("left", "y (px)")
        self.plot.setLimits(xMin=-0.1 * W, xMax=1.1 * W, yMin=-0.1 * H, yMax=1.1 * H)

        self.img_item = pg.ImageItem()
        self.plot.addItem(self.img_item)
        self.bar = pg.ColorBarItem(values=(0, self.cam.max_value), colorMap=colour_map(self.cam.max_value),
                                   interactive=False, label="counts")
        self.bar.setImageItem(self.img_item, insert_in=self.plot)

        self.roi = _OutlineRectROI([0, 0], [W, H], pen=pg.mkPen("y", width=2), sideScalers=True,
                                   maxBounds=QtCore.QRectF(0, 0, W, H))
        self.roi.setZValue(10)
        self.plot.addItem(self.roi)
        self.roi.sigRegionChanged.connect(self._roi_moved)
        self._set_roi(**self._aoi)
        self.plot.autoRange()

        self.fit_curve = pg.PlotDataItem(pen=pg.mkPen("w", width=2), connect="finite")
        self.fit_curve.setZValue(11)
        self.plot.addItem(self.fit_curve)
        self._fit = None          # last fit, in sensor pixel coordinates
        self._fit_time = 0.0
        self.dead_marks = pg.ScatterPlotItem(pen=pg.mkPen("r", width=1.5), brush=None, symbol="o", size=12)
        self.spot_marks = pg.ScatterPlotItem(pen=None, brush=pg.mkBrush("r"), symbol="s", size=4)
        for item in (self.dead_marks, self.spot_marks):
            item.setZValue(12)
            self.plot.addItem(item)
        self._load_dead_pixels()
        self.legend = self.plot.addLegend(offset=(-10, 10), brush=(0, 0, 0, 170), pen="w",   # top right, readable
                                          labelTextColor="w", labelTextSize="10pt")
        self._ref_items = []      # one cross per reference point
        self._refs = self._load_references()
        store = QtCore.QSettings(*self._settings)
        window = store.value("fit_window", None)
        if window:
            self.fit_window.setCurrentText(str(window))
        self._show_references()
        self._mouse_pos = None
        self.plot.scene().sigMouseMoved.connect(self._mouse_moved)

    # ---------- Camera control ----------

    def _camera_call(self, func, *args, **kwargs) -> bool:
        """Call into the camera; report a failure instead of crashing the viewer."""
        try:
            func(*args, **kwargs)
            return True
        except Exception as err:  # driver errors are RuntimeError / ValueError
            QtWidgets.QMessageBox.warning(self, "Camera", str(err))
            return False

    def set_live(self, on: bool):
        if on:
            self._camera_call(self.cam.start_live)
            self._t_frame = time.perf_counter()
            self.timer.start()
        else:
            self.timer.stop()
            self._camera_call(self.cam.stop_live)
        self.act_live.setIcon(self._icon("SP_MediaPause" if on else "SP_MediaPlay"))

    def _set_exposure(self, exposure_us: float):
        self._camera_call(self.cam.set_exposure, exposure_us)
        self.exposure.setValue(self.cam.exposure_us)  # what the camera actually set
        self._check_background_settings()

    def _set_gain(self, gain_db: float):
        self._camera_call(self.cam.set_gain, gain_db)
        self.gain.setValue(self.cam.gain_db)
        self._check_background_settings()

    def _restore_exposure_gain(self, names):
        """Set those of "exposure_us", "gain_db" in `names` to what this camera had when its live view was last
        closed (nothing the first time: the camera keeps its opening values)."""
        store = QtCore.QSettings(*self._settings)
        for name, setter in (("exposure_us", self._set_exposure), ("gain_db", self._set_gain)):
            value = store.value(name, None)
            if name in names and value is not None:
                setter(float(value))

    def _apply_roi(self):
        x, y, w, h = (spin.value() for spin in self.roi_spins)
        if self._camera_call(self.cam.set_aoi, offset_px=(x, y), width_px=w, height_px=h):
            self._aoi = self.cam.aoi
            self._set_roi(**self._aoi)            # the camera may have aligned it
            self._update_background_slice()
            self._fit_history.clear()
            self.plot.setRange(self._aoi_rect(), padding=0.05)

    def _full_frame(self):
        if self._camera_call(self.cam.reset_aoi):
            self._aoi = self.cam.aoi
            self._set_roi(**self._aoi)
            self._update_background_slice()
            self._fit_history.clear()
            self.plot.autoRange()

    # ---------- Background ----------

    def record_background(self, path: str | Path | None = None):
        """Take one snapshot as the background (asks where to save it unless path is given)."""
        if path is None:
            default = self.data_root / "background" / f"background_{datetime.now():%Y_%m_%d-%H_%M_%S}.npy"
            path, _ = QtWidgets.QFileDialog.getSaveFileName(self, "Save background as", str(default),
                                                            "NumPy array (*.npy)")
            if not path:
                return
        path = Path(path)
        stem = path.stem.removeprefix("data_")   # snapshot() names the files data_<stem>.npy etc.
        try:
            img, folder = self.cam.snapshot("background", comment="background frame",
                                            path=path.parent, filename=stem)
        except Exception as err:
            QtWidgets.QMessageBox.critical(self, "Background failed", str(err))
            return
        self._set_background(img, self.cam.aoi, folder / f"data_{stem}.npy",
                             (self.cam.exposure_us, self.cam.gain_db))

    def load_background(self, path: str | Path | None = None):
        """Use a saved data_*.npy as the background (its metadata_*.json gives the readout region)."""
        if path is None:
            path, _ = QtWidgets.QFileDialog.getOpenFileName(self, "Load background",
                                                            str(self.data_root / "background"),
                                                            "NumPy array (*.npy)")
            if not path:
                return
        path = Path(path)
        img = np.load(path)
        meta = path.with_name(path.name.replace("data_", "metadata_", 1)).with_suffix(".json")
        meta = json.loads(meta.read_text()) if meta.exists() else {}
        aoi = meta.get("aoi")
        settings = (meta["exposure_us"], meta["gain_db"]) if "exposure_us" in meta else None
        if aoi is None:  # plain array: accept the full sensor or the current readout
            h, w = img.shape
            if (w, h) == (self.cam.sensor_width, self.cam.sensor_height):
                aoi = dict(offset_x=0, offset_y=0, width=w, height=h)
            elif (w, h) == (self._aoi["width"], self._aoi["height"]):
                aoi = dict(self._aoi)
            else:
                QtWidgets.QMessageBox.warning(self, "Background", f"{path.name} is {w} × {h} px: neither the "
                                              "full sensor nor the current readout region.")
                return
        self._set_background(img, aoi, path, settings)

    def _set_background(self, img: np.ndarray, aoi: dict, path: Path, settings: tuple | None):
        self._background, self._background_aoi, self._background_path = img.astype(np.int32), aoi, Path(path)
        self._background_settings = settings
        self.bg_label.setText(path.name)
        self.bg_label.setToolTip(str(path))
        self.subtract.setEnabled(True)
        self.subtract.setChecked(True)
        self._update_background_slice()
        self._check_background_settings()

    def _check_background_settings(self):
        """Warn while the exposure or gain differs from the background's: the subtraction is then misleading."""
        text = ""
        if self._background is not None:
            if self._background_settings is None:
                text = "Exposure and gain of this background are unknown (no metadata)."
            else:
                exposure, gain = self._background_settings
                if abs(self.cam.exposure_us - exposure) > 0.5 or abs(self.cam.gain_db - gain) > 0.05:
                    text = (f"Background taken at {format_exposure(exposure)}, {gain:.1f} dB; camera now at "
                            f"{format_exposure(self.cam.exposure_us)}, {self.cam.gain_db:.1f} dB. "
                            "Subtraction is misleading: record a new background.")
        self.bg_warning.setText(text)
        self.bg_warning.setVisible(bool(text))
        if text:
            self.statusBar().showMessage(text, 10000)

    def _update_background_slice(self):
        """The part of the background covering the current readout region, or None."""
        self._bg_slice = None
        if self._background is None:
            return
        a, b = self._aoi, self._background_aoi
        x0, y0 = a["offset_x"] - b["offset_x"], a["offset_y"] - b["offset_y"]
        if x0 >= 0 and y0 >= 0 and x0 + a["width"] <= b["width"] and y0 + a["height"] <= b["height"]:
            self._bg_slice = self._background[y0:y0 + a["height"], x0:x0 + a["width"]]
        else:
            self.statusBar().showMessage("Background does not cover the current readout region: "
                                         "not subtracted", 8000)

    # ---------- ROI rectangle <-> spin boxes ----------

    def _aoi_rect(self) -> QtCore.QRectF:
        a = self._aoi
        return QtCore.QRectF(a["offset_x"], a["offset_y"], a["width"], a["height"])

    def _set_roi(self, offset_x, offset_y, width, height):
        self.roi.setPos((offset_x, offset_y), finish=False)
        self.roi.setSize((width, height), finish=False)
        self._roi_moved()  # the ROI only signals when its state changes; sync the spin boxes anyway

    def _roi_moved(self):
        values = (*self.roi.pos(), *self.roi.size())
        for spin, value in zip(self.roi_spins, values):
            spin.blockSignals(True)
            spin.setValue(int(round(value)))
            spin.blockSignals(False)

    def _spins_changed(self):
        self._set_roi(*(spin.value() for spin in self.roi_spins))

    # ---------- Display ----------

    def _set_colour_scale(self, log: bool):
        self.bar.setColorMap(colour_map(self.cam.max_value, log))

    def _mouse_moved(self, scene_pos):
        self._mouse_pos = scene_pos if self.plot.sceneBoundingRect().contains(scene_pos) else None
        self._update_readout()

    def _update_readout(self):
        """Sensor pixel under the mouse and its value in the frame on screen."""
        text = ""
        if self._mouse_pos is not None and self._last is not None:
            p = self.plot.getViewBox().mapSceneToView(self._mouse_pos)
            x, y = int(math.floor(p.x())), int(math.floor(p.y()))   # pixel i spans [i, i + 1)
            col, row = x - self._aoi["offset_x"], y - self._aoi["offset_y"]
            if 0 <= row < self._last.shape[0] and 0 <= col < self._last.shape[1]:
                text = f"pixel x = {x}, y = {y}      value = {self._last[row, col]} / {self.cam.max_value} counts"
                if self.subtract.isChecked() and self._bg_slice is not None:
                    text += "   (background subtracted)"
        self.readout.setText(text)

    def _poll(self):
        try:
            frame = self.cam.grab_latest()
        except Exception as err:      # the driver reports the link lost (Zelux: "Device Disconnected"): no frame,
            if not self._grab_failed:  # so the stall watchdog reconnects; printed once per outage
                print(f"[live view] no frame: {str(err).splitlines()[0]}")
            self._grab_failed, frame = True, None
        if frame is None:
            self._check_stalled()
            return
        self._grab_failed = False
        self._t_frame = time.perf_counter()
        self._raw_last = frame
        if self._dead_accum is not None:
            self._accumulate_dead(frame)
        if self.subtract.isChecked() and self._bg_slice is not None and self._bg_slice.shape == frame.shape:
            frame = np.clip(frame.astype(np.int32) - self._bg_slice, 0, None).astype(np.uint16)
        self.img_item.setImage(frame, autoLevels=False)
        if frame.shape != self._shape:  # new AOI: place the image in sensor coordinates
            self._shape = frame.shape
            self.img_item.setRect(self._aoi_rect())
        self._last = frame
        self._frames += 1
        self._update_readout()  # the value under a resting mouse follows the live frame
        self._show_region_peak()
        self._update_fit(frame)
        now = time.perf_counter()
        if now - self._t_status >= self.STATUS_S:
            self._update_status(now)

    # ---------- lost camera link ----------

    def _check_stalled(self):
        """Live, but no frame for STALL_S (+ 3 exposures): reconnect a camera that can (GigE cameras
        drop the host while Windows Modern Standby suspends this process, e.g. with the screen locked)."""
        now = time.perf_counter()
        if not hasattr(self.cam, "reconnect") or now < self._next_reconnect:
            return
        if now - self._t_frame < self.STALL_S + 3e-6 * self.exposure.value():   # widget: the camera may be gone
            return
        self.status.setText("No frames: camera connection lost (screen lock / standby?), reconnecting…")
        self.status.setStyleSheet("color: red; font-weight: bold")
        QtWidgets.QApplication.processEvents()
        a = dict(self._aoi)
        try:
            self.cam.reconnect()
            self.cam.set_exposure(self.exposure.value())   # restore what was set in the viewer
            self.cam.set_gain(self.gain.value())
            self.cam.set_aoi(offset_px=(a["offset_x"], a["offset_y"]), width_px=a["width"], height_px=a["height"])
            self.cam.start_live()
        except Exception as err:
            self._next_reconnect = time.perf_counter() + self.RECONNECT_S
            self.status.setText(f"Camera not back yet, retrying every {self.RECONNECT_S:.0f} s "
                                f"({type(err).__name__}: {str(err).splitlines()[0]})")
            return
        self._t_frame = time.perf_counter()
        self._aoi = self.cam.aoi
        self.statusBar().showMessage("Camera reconnected after the link was lost; exposure, gain and readout "
                                     "region restored.", 15000)

    # ---------- Gaussian fit ----------

    def _update_fit(self, frame: np.ndarray):
        """Fit the displayed frame every 1 / FIT_PER_SECOND s while the fit is on."""
        now = time.perf_counter()
        if not self.fit_on.isChecked() or now - self._fit_time < 1.0 / self.FIT_PER_SECOND:
            return
        if self.dead_ignore.isChecked() and self._dead is not None:
            frame = repair(frame, self._dead, offset=(self._aoi["offset_y"], self._aoi["offset_x"]))
        search = None
        if self.fit_in_region.isChecked():          # the spot is looked for in the orange square only
            search = self._region_box(frame.shape)
        try:
            if self.fit_in_region.isChecked() and search is None:
                raise RuntimeError("the analysis region (orange square) is outside the readout")
            fit = fit_gaussian_2d(frame, self._fit_half, search=search)
        except RuntimeError as err:
            self._fit = dict(error=str(err))
            if self._cuts is not None and self._cuts.isVisible():
                self._cuts.show_cuts(None, None)
        else:
            if self._cuts is not None and self._cuts.isVisible():   # still in the array coordinates of the frame
                self._cuts.show_cuts(frame, fit, (self._aoi["offset_x"], self._aoi["offset_y"]))
            fit["x0"] += self._aoi["offset_x"]   # array coordinates of the frame -> sensor pixels
            fit["y0"] += self._aoi["offset_y"]
            fit["ms"] = 1e3 * (time.perf_counter() - now)
            self._fit = fit
            self._fit_history.append((fit["x0"], fit["y0"]))   # log of the fitted centres (sensor pixels)
            self.power_panel.on_fit(fit)                       # a point of a running power-meter scan
            self.stability_panel.on_fit(fit)                   # and of a running stability log
        self._fit_time = time.perf_counter()   # interval counted from the end of the fit
        self._show_fit()

    def open_cuts(self):
        """Show the x / y cut window (a separate window, to put next to this one); switches the fit on."""
        if self._cuts is None:
            self._cuts = FitCutsWindow(self.cam.max_value, self, self._cut_optics())
            self._cuts.opticsChanged.connect(self._save_cut_optics)
        self.fit_on.setChecked(True)
        self._cuts.show()
        self._cuts.raise_()

    def _cut_optics(self) -> dict:
        """Imaging system of the cut window: the camera's pixel size and the launcher's optics, overridden
        by what was set in the window's Imaging system… dialog for this camera."""
        try:
            saved = json.loads(QtCore.QSettings(*self._settings).value(f"optics/{self._camera_key}", "{}") or "{}")
        except (ValueError, TypeError):
            saved = {}
        base = {"pixel_size_um": getattr(self.cam, "pixel_size_um", None), **self.optics}
        return {key: saved.get(key, base.get(key)) for key in OPTICS_FIELDS}

    def _save_cut_optics(self, optics: dict):
        QtCore.QSettings(*self._settings).setValue(
            f"optics/{self._camera_key}", json.dumps({key: optics.get(key) for key in OPTICS_FIELDS}))

    @staticmethod
    def _fit_values_text(x="—", y="—", w_major="—", w_minor="—", ellipticity="—", angle="—", unit="px") -> str:
        """Large-number row of the fit readout; the defaults are the placeholders shown while no fit succeeds."""
        big = "<span style='font-size: 15pt; font-weight: bold'>{}</span>".format
        gap = "&nbsp;&nbsp;&nbsp;|&nbsp;&nbsp;&nbsp;"
        return (f"centre x = {big(x)}, y = {big(y)} {unit}{gap}1/e² radii {big(w_major)} × {big(w_minor)} {unit}"
                f"{gap}ellipticity {big(ellipticity)}{gap}major axis {big(angle)}°")

    def _show_fit(self):
        """Readout rows and ellipse for the last fit, in the chosen units and origin."""
        on = self.fit_on.isChecked()
        self.fit_values.setVisible(on)
        self.fit_notes.setVisible(on)
        self._show_offset()
        fit = self._fit if on else None
        scale, unit = self.fit_units.currentData(), "px" if self.fit_units.currentIndex() == 0 else "µm"
        if fit is None or "error" in fit:
            self.fit_values.setText(self._fit_values_text(unit=unit))
            notes = [] if fit is None else [f"<span style='color: #c00000'>no fit: {fit['error']}</span>"]
            self._set_fit_notes(notes + self._average_text(scale, unit))
            self.fit_curve.setData([], [])
            return
        x, y = self._in_fit_frame(fit["x0"], fit["y0"])
        # ellipticity as in ISO 11146: minor / major radius (1 = round); angle of the major axis from +x
        w_major, w_minor = max(fit["wx"], fit["wy"]), min(fit["wx"], fit["wy"])
        major_deg = np.degrees(fit["theta"]) + (90 if fit["wy"] > fit["wx"] else 0)
        major_deg = (major_deg + 90) % 180 - 90
        self.fit_values.setText(self._fit_values_text(
            f"{x * scale:.2f}", f"{y * scale:.2f}", f"{w_major * scale:.2f}", f"{w_minor * scale:.2f}",
            f"{w_minor / w_major:.3f}", f"{major_deg:.0f}", unit))
        red = "<span style='color: #c00000'>{}</span>".format
        notes = [red("centre outside the readout: extrapolated from the visible part of the beam")
                 ] if fit.get("outside") else []
        if self._fit_half is not None and w_major > self._fit_half:
            notes.append(red("beam wider than the fit window: radii not measured, choose a larger window or full frame"))
        notes.append(f"fitted peak {fit['peak']:.0f} counts, {fit['ms']:.0f} ms"
                     + (f" (binned {fit['binning']}×)" if fit["binning"] > 1 else ""))
        self._set_fit_notes(notes + self._average_text(scale, unit))
        if not self.fit_ellipse.isChecked():
            self.fit_curve.setData([], [])
            return
        # ellipse and its principal axes (each as long as its 1/e² radius) in plot coordinates
        # (pixel i spans [i, i + 1), so its centre is i + 0.5)
        cx, cy = fit["x0"] + 0.5, fit["y0"] + 0.5
        t = np.linspace(0, 2 * np.pi, 73)
        ex, ey = fit["wx"] * np.cos(t), fit["wy"] * np.sin(t)
        c, s_ = np.cos(fit["theta"]), np.sin(fit["theta"])
        wx, wy = fit["wx"], fit["wy"]
        xs = np.concatenate([cx + ex * c - ey * s_, [np.nan, cx - wx * c, cx + wx * c, np.nan, cx + wy * s_, cx - wy * s_]])
        ys = np.concatenate([cy + ex * s_ + ey * c, [np.nan, cy - wx * s_, cy + wx * s_, np.nan, cy - wy * c, cy + wy * c]])
        self.fit_curve.setData(xs, ys)

    def _fit_average(self) -> dict | None:
        """Plain mean and standard deviation of the logged centres (sensor pixels), or None before 2 fits."""
        if len(self._fit_history) < 2:
            return None
        h = np.array(self._fit_history)
        mean, sd = h.mean(axis=0), h.std(axis=0, ddof=1)
        return dict(n=len(h), x0=float(mean[0]), y0=float(mean[1]), x_sd=float(sd[0]), y_sd=float(sd[1]))

    def _average_text(self, scale: float, unit: str) -> list[str]:
        """The average-centre note of the fit readout (empty list before 2 fits)."""
        avg = self._fit_average()
        if avg is None:
            return []
        x, y = self._in_fit_frame(avg["x0"], avg["y0"])
        return [f"average centre of the last {avg['n']} fits: x = <b>{x * scale:.2f}</b> ± {avg['x_sd'] * scale:.2f}, "
                f"y = <b>{y * scale:.2f}</b> ± {avg['y_sd'] * scale:.2f} {unit} (± = standard deviation)"]

    def _set_fit_notes(self, notes: list[str]):
        """Second fit row: the notes on one line; the whole line as tooltip, in case the window cuts it."""
        text = "&nbsp;&nbsp;&nbsp;|&nbsp;&nbsp;&nbsp;".join(notes)
        self.fit_notes.setText(text)
        self.fit_notes.setToolTip(text)

    def _show_offset(self):
        """Row under the image (fit on, box ticked): the fit centre minus the chosen marker, in the fit units."""
        on = self.fit_on.isChecked() and self.ref_offset_show.isChecked()
        self.offset_row.setVisible(on)
        if not on:
            return
        scale, unit = self.fit_units.currentData(), "px" if self.fit_units.currentIndex() == 0 else "µm"
        marker = next((r for r in self._refs if r["name"] == self._offset_name), None)
        fit = self._fit
        big = "<span style='font-size: 15pt; font-weight: bold'>{}</span>".format
        gap = "&nbsp;&nbsp;&nbsp;|&nbsp;&nbsp;&nbsp;"
        if marker is None:
            text = "no marker yet: add one in Settings → Reference points"
        elif fit is None or "error" in fit:
            text = f"Δx = {big('—')}, Δy = {big('—')} {unit}{gap}distance {big('—')} {unit}"
        else:
            dx, dy = (fit["x0"] - marker["x"]) * scale, (fit["y0"] - marker["y"]) * scale
            text = (f"Δx = {big(f'{dx:+.2f}')}, Δy = {big(f'{dy:+.2f}')} {unit}{gap}"
                    f"distance {big(f'{np.hypot(dx, dy):.2f}')} {unit}")
        self.offset_values.setText(text)

    def _fill_offset_menus(self):
        """Both beam − marker menus list the markers; the chosen one stays chosen while its name exists."""
        for menu in (self.ref_offset_to, self.ref_offset_menu):
            menu.blockSignals(True)
            menu.clear()
            for r in self._refs:
                menu.addItem(f"M{r['id']}  {r['name']}", r["name"])
            menu.setCurrentIndex(max(menu.findData(self._offset_name), 0))
            menu.blockSignals(False)
        self._offset_name = self.ref_offset_to.currentData() or self._offset_name

    def _offset_marker_chosen(self, menu: QtWidgets.QComboBox):
        """A marker was chosen in one of the two menus: the other follows, the row updates."""
        self._offset_name = menu.currentData() or ""
        other = self.ref_offset_menu if menu is self.ref_offset_to else self.ref_offset_to
        other.blockSignals(True)
        other.setCurrentIndex(max(other.findData(self._offset_name), 0))
        other.blockSignals(False)
        self._show_offset()

    def _fit_window_changed(self, text: str):
        """Parse the fit-window box: 'full frame', or a half-size in px ('±50 px', '50')."""
        text = text.strip().lower()
        if text.startswith("full"):
            half = None
        else:
            m = re.search(r"\d+", text)
            if m is None:
                return                                     # still typing
            half = int(np.clip(int(m.group()), 3, 5000))
        if half != self._fit_half:
            self._fit_half = half
            self._fit_history.clear()                      # a different window gives different values

    def _in_fit_frame(self, x0: float, y0: float) -> tuple[float, float]:
        """Sensor pixel coordinates -> the origin chosen in the fit menu (still in pixels)."""
        if self.fit_origin.currentIndex() == 1:       # (0, 0) at the centre of the sensor
            return x0 - (self.cam.sensor_width - 1) / 2, y0 - (self.cam.sensor_height - 1) / 2
        return x0, y0

    # ---------- reference points ----------

    # Reference points are numbered M1, M2, ... (a point keeps its number when others are removed) and drawn in
    # white, which the turbo scale does not have, each cross and number on a black edge: they stand out on every
    # colour of the image. Cycled per number; greys (e.g. "#c8c8c8") would tell them apart but read less well.
    REF_COLOURS = ("#ffffff",)

    @property
    def _camera_key(self) -> str:
        """Identifies the camera, so each camera keeps its own reference points."""
        return f"{type(self.cam).__name__}_{camera_ident(self.cam) or 'default'}"

    def _load_references(self) -> list[dict]:
        """Reference points of this camera from the settings; the old single marker becomes the first one."""
        store = QtCore.QSettings(*self._settings)
        key = f"reference_points/{self._camera_key}"
        try:
            refs = [dict(name=str(r["name"]), x=float(r["x"]), y=float(r["y"]), note=str(r.get("note", "")),
                         id=int(r.get("id") or 0)) for r in json.loads(store.value(key, "[]") or "[]")]
        except (ValueError, TypeError, KeyError, RuntimeError):
            refs = []
        if store.contains("mark"):                    # marker saved by an earlier version of the viewer
            try:
                old = store.value("mark", None)
                if old is not None and not refs:
                    refs = [dict(name=str(store.value("mark_name", "marked centre") or "marked centre"),
                                 x=float(old[0]), y=float(old[1]), note=str(store.value("mark_note", "") or ""))]
            except (RuntimeError, TypeError, ValueError, IndexError):
                pass
            for k in ("mark", "mark_name", "mark_note"):
                store.remove(k)
            store.setValue(key, json.dumps(refs))
        for r in refs:                                 # points saved before the numbering: the next free numbers
            if not r.get("id"):
                r["id"] = max(p.get("id", 0) for p in refs) + 1
        return refs

    def _save_references(self):
        QtCore.QSettings(*self._settings).setValue(f"reference_points/{self._camera_key}", json.dumps(self._refs))

    def _from_fit_frame(self, x: float, y: float) -> tuple[float, float]:
        """Coordinates in the fit menu's units and origin -> sensor pixels (inverse of _in_fit_frame)."""
        scale = self.fit_units.currentData()
        x, y = x / scale, y / scale
        if self.fit_origin.currentIndex() == 1:
            return x + (self.cam.sensor_width - 1) / 2, y + (self.cam.sensor_height - 1) / 2
        return x, y

    def add_reference(self, source: str = "current"):
        """Save a named point at the current fit centre, the averaged centre, or the typed x, y."""
        name = self.ref_name.text().strip() or f"point {len(self._refs) + 1}"
        if source == "average":
            avg = self._fit_average()
            if avg is None:
                QtWidgets.QMessageBox.information(self, "Reference point", "Fewer than 2 fits so far: switch the fit "
                                                  "on and wait a moment.")
                return
            x0, y0, note = avg["x0"], avg["y0"], f"mean of {avg['n']} fits"
        elif source == "typed":
            (x0, y0), note = self._from_fit_frame(self.ref_x.value(), self.ref_y.value()), "typed"
        else:
            if self._fit is None or "error" in self._fit:
                QtWidgets.QMessageBox.information(self, "Reference point", "No Gaussian fit yet: switch the fit on.")
                return
            x0, y0, note = self._fit["x0"], self._fit["y0"], ""
        self.add_reference_point(name, x0, y0, note)

    def add_reference_point(self, name: str, x0: float, y0: float, note: str = ""):
        """Save the point (sensor pixels) under `name`, moving an existing point of that name, and show it.
        note: how it was placed ("" = at the current fit, "mean of N fits", "typed", "power-meter maxima")."""
        names = [r["name"] for r in self._refs]
        how = note or "current fit"
        if name in names:                              # same name: move that point, it keeps its number
            i = names.index(name)
            previous, self._refs[i] = self._refs[i], dict(self._refs[i], x=float(x0), y=float(y0), note=note)
            self._log_marker("moved", self._refs[i], how, previous)
        else:                                          # a new point: the next number
            self._refs.append(dict(name=name, x=float(x0), y=float(y0), note=note,
                                   id=max((r["id"] for r in self._refs), default=0) + 1))
            self._log_marker("added", self._refs[-1], how)
        self._save_references()
        self._show_references(select=name)

    def remove_reference(self, all_points: bool = False):
        if all_points:
            if self._refs and QtWidgets.QMessageBox.question(
                    self, "Reference points", f"Remove all {len(self._refs)} reference points?") \
                    != QtWidgets.QMessageBox.StandardButton.Yes:
                return
            for r in self._refs:
                self._log_marker("removed", r, "remove all")
            self._refs = []
        elif 0 <= self.ref_list.currentIndex() < len(self._refs):
            self._log_marker("removed", self._refs.pop(self.ref_list.currentIndex()))
        self._save_references()
        self._show_references()

    def _log_marker(self, action: str, point: dict, how: str = "", previous: dict | None = None):
        """One line of the marker history (marker_history.py); a failed write is reported, never fatal."""
        try:
            self._marker_history.add(action, point, how, previous)
        except OSError as err:
            self.statusBar().showMessage(f"Marker history not written ({err})", 10000)

    def _where(self, x_px: float, y_px: float) -> str:
        """A sensor position in the fit menu's units and origin, as in the legend."""
        scale, unit = self.fit_units.currentData(), "px" if self.fit_units.currentIndex() == 0 else "µm"
        x, y = self._in_fit_frame(x_px, y_px)
        return f"x = {x * scale:.2f}, y = {y * scale:.2f} {unit}"

    def show_marker_history(self):
        """Small window with the marker history by day, oldest first (updated while open)."""
        if self._history_window is None:
            window = QtWidgets.QDialog(self)
            window.setWindowTitle(f"Marker history — {self.camera_name}")
            window.setWindowFlag(QtCore.Qt.WindowType.Tool)
            text = QtWidgets.QTextBrowser()
            text.setOpenLinks(False)
            note = QtWidgets.QLabel()
            note.setStyleSheet("color: gray")
            note.setWordWrap(True)
            note.setTextInteractionFlags(QtCore.Qt.TextInteractionFlag.TextSelectableByMouse)
            layout = QtWidgets.QVBoxLayout(window)
            layout.addWidget(text)
            layout.addWidget(note)
            window.resize(620, 420)
            window.text, window.note = text, note
            self._history_window = window
        self._refresh_marker_history()
        self._history_window.show()
        self._history_window.raise_()

    def _refresh_marker_history(self):
        window = self._history_window
        if window is None:
            return
        origin = "top-left pixel" if self.fit_origin.currentIndex() == 0 else "camera centre"
        window.text.setHtml(self._marker_history.html(self._where))
        window.text.verticalScrollBar().setValue(window.text.verticalScrollBar().maximum())   # newest at the bottom
        window.note.setText(f"Positions in the fit menu's units, (0, 0) at the {origin}. "
                            f"File: {self._marker_history.path}")

    def _reference_selected(self, index: int):
        """Copy the selected point into the name and x, y fields (to edit and re-add it)."""
        if 0 <= index < len(self._refs):
            r = self._refs[index]
            scale = self.fit_units.currentData()
            x, y = self._in_fit_frame(r["x"], r["y"])
            self.ref_name.setText(r["name"])
            self.ref_x.setValue(x * scale)
            self.ref_y.setValue(y * scale)

    def _show_references(self, select: str | None = None):
        """Crosses and legend entries for all points, the drop-down, and the unit note of the typed fields."""
        scale, unit = self.fit_units.currentData(), "px" if self.fit_units.currentIndex() == 0 else "µm"
        origin = "top-left pixel" if self.fit_origin.currentIndex() == 0 else "camera centre"
        self.ref_units.setText(f"typed x, y in {unit}, (0, 0) at the {origin}")
        for item in self._ref_items:
            self.legend.removeItem(item)
            self.plot.removeItem(item)
        self._ref_items = []
        current = select or self.ref_list.currentData()      # name of the point selected in the drop-down
        self.ref_list.blockSignals(True)
        self.ref_list.clear()
        for r in self._refs:
            label, colour = f"M{r['id']}", self.REF_COLOURS[(r["id"] - 1) % len(self.REF_COLOURS)]
            at = ([r["x"] + 0.5], [r["y"] + 0.5])            # pixel i spans [i, i + 1)
            edge = pg.ScatterPlotItem(*at, symbol="+", size=28, pen=pg.mkPen("k", width=6), brush=None, pxMode=True)
            cross = pg.ScatterPlotItem(*at, symbol="+", size=26, pen=pg.mkPen(colour, width=2.5), brush=None,
                                       pxMode=True)
            number = OutlinedText(anchor=(-0.3, 1.2), size_pt=13, edge_px=3.5)   # above right of the cross
            number.set_outlined(label, fill=colour)
            number.setPos(*(a[0] for a in at))
            for z, item in enumerate((edge, cross, number)):
                item.setZValue(13 + 0.1 * z)
                self.plot.addItem(item)
                self._ref_items.append(item)
            x, y = self._in_fit_frame(r["x"], r["y"])
            note = f" ({r['note']})" if r["note"] else ""
            self.legend.addItem(cross, f"{label} {r['name']}: x = {x * scale:.2f}, y = {y * scale:.2f} {unit}{note}")
            self.ref_list.addItem(f"{label}  {r['name']}", r["name"])
        names = [r["name"] for r in self._refs]
        if current in names:
            self.ref_list.setCurrentIndex(names.index(current))
        self.ref_list.blockSignals(False)
        self.stability_panel.set_references(self._refs)   # its "Plot relative to" menu; redrawn in these units
        self._fill_offset_menus()
        self._show_offset()
        self._refresh_marker_history()

    # ---------- dead pixels ----------

    def _load_dead_pixels(self):
        if self._dead_path.exists():
            found = load_dead_pixels(self._dead_path)
            self._set_dead_pixels(found, f"found {found['info'].get('found', '?')[:16]}")
        else:
            self._set_dead_pixels(None, "no dead-pixel map yet")

    def _set_dead_pixels(self, found: dict | None, when: str):
        self._dead = found
        have = found is not None and (len(found["ys"]) > 0 or len(found["spots"]) > 0)
        text = when if found is None else (
            f"{len(found['ys'])} dead pixels, {len(found['spots'])} dark spots "
            f"({sum(s['n_pixels'] for s in found['spots'])} px), {when}")
        self.dead_label.setText(f"{text}<br><span style='font-size: 8pt'>{self._dead_path.name}</span>")
        self.dead_label.setToolTip(str(self._dead_path))
        for w in (self.dead_ignore, self.dead_show):
            w.setEnabled(have)
        self.dead_ignore.setChecked(have)
        self._show_dead()

    def _show_dead(self):
        if self.dead_show.isChecked() and self._dead is not None:
            ys, xs = self._dead["ys"], self._dead["xs"]
            self.dead_marks.setData(xs + 0.5, ys + 0.5)   # pixel i spans [i, i + 1)
            sy, sx = all_bad_pixels(dict(ys=[], xs=[], spots=self._dead["spots"]))
            self.spot_marks.setData(sx + 0.5, sy + 0.5)
        else:
            self.dead_marks.setData([], [])
            self.spot_marks.setData([], [])

    def find_dead_pixels(self):
        """Average DEAD_PIXEL_FRAMES raw frames of the full sensor, flag the dead pixels, save the map."""
        a = self._aoi
        if a["width"] != self.cam.sensor_width or a["height"] != self.cam.sensor_height:
            QtWidgets.QMessageBox.information(self, "Dead pixels", "Read out the full sensor first ('Full sensor' button): "
                                              "the map is for the whole chip.")
            return
        if not self.timer.isActive():
            QtWidgets.QMessageBox.information(self, "Dead pixels", "Start the live stream first.")
            return
        self._dead_accum = []
        self.statusBar().showMessage(f"Averaging {self.DEAD_PIXEL_FRAMES} frames for the dead-pixel map…")

    def _accumulate_dead(self, frame: np.ndarray):
        self._dead_accum.append(frame.astype(np.float32))
        if len(self._dead_accum) < self.DEAD_PIXEL_FRAMES:
            return
        stack = np.stack(self._dead_accum)
        self._dead_accum = None
        found = find_dead_pixels(stack)
        mean = stack.mean(axis=0)
        lit = float(np.percentile(mean, 90))
        if lit < 20 * found["noise_sigma"] + 5:
            QtWidgets.QMessageBox.warning(self, "Dead pixels", "The sensor is barely lit: a dead pixel cannot be told from "
                                          "a dark one. Light the whole chip with a broad beam and try again.")
            return
        save_dead_pixels(self._dead_path, found,
                         camera=getattr(self.cam, "sensor_name", type(self.cam).__name__),
                         serial=getattr(self.cam, "serial", None),
                         sensor=[self.cam.sensor_height, self.cam.sensor_width],
                         n_frames=self.DEAD_PIXEL_FRAMES, exposure_us=self.cam.exposure_us, gain_db=self.cam.gain_db,
                         level_90th_percentile=round(lit, 1))
        self._set_dead_pixels(found, "found just now")
        self.dead_show.setChecked(True)
        self.statusBar().showMessage(
            f"{len(found['ys'])} dead pixels, {len(found['spots'])} dark spots (noise σ {found['noise_sigma']:.2f} counts) "
            f"saved to {self._dead_path}", 15000)

    def _update_status(self, now: float):
        fps = self._frames / (now - self._t_status)
        self._frames, self._t_status = 0, now
        peak = int(self._last.max())
        saturated = peak >= 0.99 * self.cam.max_value
        a = self._aoi
        text = (f"{fps:.1f} fps shown (camera {self.cam.frame_rate():.1f})   |   "
                f"peak {peak} / {self.cam.max_value}   |   mean {self._last.mean():.1f}   |   "
                f"readout {a['width']} × {a['height']} px at ({a['offset_x']}, {a['offset_y']})")
        self.status.setText(("SATURATED   |   " if saturated else "") + text)
        self.status.setStyleSheet("color: red; font-weight: bold" if saturated else "")

    # ---------- Snapshot ----------

    def save_snapshot(self):
        dialog = SnapshotDialog(self, self.experiment, self.data_root)
        if dialog.exec() == QtWidgets.QDialog.DialogCode.Accepted:
            self.take_snapshot(*dialog.values())

    def take_snapshot(self, experiment: str, data_root: Path, comment: str = ""):
        """Save one snapshot through the camera's snapshot() (pauses the stream)."""
        self.experiment, self.data_root = experiment, Path(data_root)
        self.cam.data_root = self.data_root
        try:
            img, out_dir = self.cam.snapshot(experiment, comment=comment, save_preview=True)
            self._t_frame = time.perf_counter()   # the stream was paused, not lost
        except Exception as err:
            QtWidgets.QMessageBox.critical(self, "Snapshot failed", str(err))
            return
        # The data file is always the raw frame; note which background was in use, and the analysis
        # region (centre and side in sensor pixels, top-left pixel (0, 0)) for the analyses' peak search
        for meta_path in Path(out_dir).glob("metadata_*.json"):
            meta = json.loads(meta_path.read_text())
            meta["background"] = None if self._background is None else dict(
                file=str(self._background_path), applied_to_data=False,
                shown_subtracted=self.subtract.isChecked())
            meta["analysis_region"] = self._region()
            if self.label:
                meta["camera_label"] = self.label
            meta_path.write_text(json.dumps(meta, indent=4))
        peak = int(img.max())
        warning = "   —   SATURATED, lower the exposure" if peak >= 0.99 * self.cam.max_value else ""
        self.statusBar().showMessage(f"Saved {out_dir}   (peak {peak} / {self.cam.max_value}){warning}", 15000)

    # ---------- window layout ----------

    _SHARED_SETTINGS = ("cameras-beam-profilers", "live_view")   # the one store of all cameras, before per-camera ones

    def _camera_settings(self) -> tuple[str, str]:
        """
        QSettings name of this camera's store (window layout, regions, panel fields, exposure and gain), so live
        views of several cameras at once keep their own. A new store starts as a copy of the shared one, without
        the other cameras' optics and reference points.
        """
        name = ("cameras-beam-profilers", f"live_view_{self._camera_key}")
        store = QtCore.QSettings(*name)
        if not store.allKeys():
            shared = QtCore.QSettings(*self._SHARED_SETTINGS)
            for key in shared.allKeys():
                if not key.startswith(("optics/", "reference_points/")) or key.endswith(self._camera_key):
                    store.setValue(key, shared.value(key))
        return name

    def show_remembered(self):
        """Show the window as it was closed last time (size, position, settings dock); maximised the first time."""
        store = QtCore.QSettings(*self._settings)
        geometry, state = store.value("geometry"), store.value("state")
        if geometry is not None and self.restoreGeometry(geometry):
            if state is not None:
                self.restoreState(state)
                self._dock_titles()
            self.show()
        else:
            self.showMaximized()   # fills the screen minus the taskbar, so nothing is hidden behind it

    def reset_layout(self):
        for dock in (self.dock, self.measure_dock):
            dock.setFloating(False)
            self.addDockWidget(QtCore.Qt.DockWidgetArea.LeftDockWidgetArea, dock)
            dock.show()
        self.tabifyDockWidget(self.dock, self.measure_dock)
        self.dock.raise_()
        self._dock_titles()
        self.resizeDocks([self.dock], [self._panel_width], QtCore.Qt.Orientation.Horizontal)
        self.showNormal()
        self.showMaximized()

    def closeEvent(self, event):
        store = QtCore.QSettings(*self._settings)
        store.setValue("geometry", self.saveGeometry())
        store.setValue("state", self.saveState())
        store.setValue("fit_window", self.fit_window.currentText())
        store.setValue("exposure_us", self.cam.exposure_us)    # for restore= at the next start
        store.setValue("gain_db", self.cam.gain_db)
        for key, spin in (("region_x", self.region_x), ("region_y", self.region_y), ("region_size", self.region_size)):
            store.setValue(key, spin.value())
        store.setValue("region_show", self.region_show.isChecked())
        store.setValue("region_bg", self.region_bg.isChecked())
        store.setValue("fit_in_region", self.fit_in_region.isChecked())
        store.setValue("ref_offset_show", self.ref_offset_show.isChecked())
        store.setValue("ref_offset_to", self._offset_name)
        self.power_panel.shutdown()          # releases the power meter
        self.stability_panel.shutdown()      # saves a running log
        self.set_live(False)
        self._png_pool.shutdown(wait=True)   # finish the PNGs still being drawn
        super().closeEvent(event)


LAUNCHER_ENV = "CAMERA_LAUNCHER"     # set by launcher.py in the environment of the live views it starts


class _StdinCloser(QtCore.QObject):
    close = QtCore.Signal()          # emitted from the stdin thread, received in the GUI thread


def _close_on_stdin(window: QtWidgets.QWidget):
    """
    Close `window`, as its × does, when the line "close" or the end of stdin
    arrives: how the launcher closes the live views it started, and closes
    them cleanly if the launcher itself is gone.
    """
    closer = _StdinCloser(window)
    closer.close.connect(window.close)

    def watch():
        for line in sys.stdin:
            if line.strip() == "close":
                break
        closer.close.emit()

    threading.Thread(target=watch, daemon=True).start()


def run_live_view(cam, data_root: str | Path, experiment: str = "live view", optics: dict | None = None,
                  power_meter=None, restore: tuple[str, ...] = ()) -> int:
    """
    Open the viewer on `cam` and block until the window is closed. optics
    (wavelength_nm, na, magnification) sets the first Airy zero in the cut window.
    power_meter: an open meter for the power-meter scan (power_scan.py interface;
    closed by the viewer), or None to connect one from the Measurements dock.
    restore: any of "exposure_us", "gain_db", to start with the value this camera
    had when its live view was last closed instead of the one it was opened with.
    """
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    window = LiveView(cam, data_root, experiment, optics, power_meter, restore)
    window.show_remembered()
    if os.environ.get(LAUNCHER_ENV):
        _close_on_stdin(window)
    try:
        return app.exec()
    finally:
        window.set_live(False)
