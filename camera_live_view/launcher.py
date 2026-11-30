"""
Camera launcher: a small window listing the cameras this PC sees through every
camera SDK installed (Thorlabs Zelux, uc480 / CinCam, Allied Vision over Vimba X),
with their labels, and a button per camera that opens its live view. Each live
view runs in a process of its own, so several cameras stream at once on
separate CPU cores, and one camera's crash leaves the others running.

    from camera_live_view.launcher import run_launcher
    run_launcher(lambda driver, camera_id: [sys.executable, "-u", "live_view.py", KINDS[driver], "--id", camera_id])

The function gives the command that starts the live view of one camera: driver
is "zelux", "uc480" or "alvium", camera_id what that driver opens (the serial
number, or the Vimba ID for Allied Vision). The live views' output is printed
in the launcher's terminal, each line headed by the camera's label.

Status of each camera:
  free                  ready to open
  open here             a live view of this launcher shows it
  in use                another program has it (a vendor viewer, another script,
                        another PC on a shared GigE network)
  seen by Windows only  Device Manager lists the USB camera but no SDK reaches it:
                        held by a program that hides it, or its driver is missing.
                        (GigE cameras are not listed by Windows.)

Double-click a label to name a camera ("North Zelux"); see camera_labels.py.
Closing the launcher closes its live views, after asking: it sends "close" to
their stdin, and they close as if their × was clicked (settings saved, camera
released). They also close if the launcher dies.
"""

import json
import re
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from importlib import import_module

from pyqtgraph.Qt import QtCore, QtGui, QtWidgets

from .camera_labels import load_labels, save_label
from .live_view import LAUNCHER_ENV

FREE, OPEN_HERE, IN_USE, WINDOWS_ONLY = "free", "open here", "in use", "seen by Windows only"
_STATUS_ORDER = {FREE: 0, OPEN_HERE: 1, IN_USE: 2, WINDOWS_ONLY: 3}
_STATUS_COLOURS = {FREE: "#2e7d32", OPEN_HERE: "#1565c0", IN_USE: "#e65100", WINDOWS_ONLY: "#757575"}

# Device Manager names of each driver's USB cameras
_WINDOWS_NAMES = {"zelux": r"^Thorlabs Camera", "uc480": r"^uc480 (?!boot)", "alvium": r"Allied Vision|Alvium"}
_reported = set()        # SDKs whose failure was already printed


def windows_cameras() -> dict[str, list[str]]:
    """Device Manager names of the connected USB cameras of each driver, whatever their state."""
    pattern = "|".join(f"({p})" for p in _WINDOWS_NAMES.values())
    command = ("ConvertTo-Json -InputObject @(Get-PnpDevice -PresentOnly | "
               f"Where-Object {{ $_.FriendlyName -match '{pattern}' }} | ForEach-Object {{ $_.FriendlyName }})")
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-Command", command], capture_output=True, text=True,
                             timeout=30, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
        names = json.loads(out or "[]")
    except (OSError, subprocess.SubprocessError, ValueError):
        return {}
    return {driver: [n for n in names if re.search(p, n)] for driver, p in _WINDOWS_NAMES.items()}


def find_cameras(skip=(), include_simulators: bool = False) -> list[dict]:
    """
    Every camera the installed SDKs see (dicts: driver, camera_id, model,
    status), plus one entry per USB camera Device Manager lists beyond those.
    skip: camera IDs open in our live views, which the Zelux check would
    otherwise try to open. The SDKs are asked in parallel (Vimba waits ~4 s
    for GigE cameras); one that is not installed is left out.
    """
    listers = {
        "zelux": lambda: import_module("thorlabs_zelux").list_cameras(skip=skip),
        "uc480": lambda: import_module("cinogy_uc480").list_cameras(),
        "alvium": lambda: import_module("allied_vision").list_cameras(include_simulators=include_simulators),
    }
    found = []
    with ThreadPoolExecutor(len(listers) + 1) as pool:
        jobs = {driver: pool.submit(lister) for driver, lister in listers.items()}
        windows = pool.submit(windows_cameras)
        for driver, job in jobs.items():
            try:
                found += job.result()
            except Exception as err:      # SDK not installed (ImportError, DLL not found) or failing
                if driver not in _reported:
                    _reported.add(driver)
                    print(f"[launcher] {driver}: not listed ({type(err).__name__}: {str(err).splitlines()[0]})")
        for driver, names in windows.result().items():
            extra = len(names) - sum(c["driver"] == driver for c in found)
            found += [dict(driver=driver, camera_id=None, model=name, status=WINDOWS_ONLY)
                      for name in names[:max(extra, 0)]]
    return found


class _Finder(QtCore.QObject):
    found = QtCore.Signal(list)     # emitted from the search thread, received in the GUI thread


class Launcher(QtWidgets.QMainWindow):
    """The camera table, with a button per camera that opens or closes its live view."""

    COLUMNS = ("Label", "Camera", "Serial / ID", "Status", "")
    KILL_AFTER_MS = 10000           # a live view that has not closed this long after being asked is killed

    def __init__(self, viewer_command, include_simulators: bool = False):
        super().__init__()
        self.setWindowTitle("Cameras")
        self._viewer_command, self._include_simulators = viewer_command, include_simulators
        self._cameras = []          # last find_cameras() result
        self._viewers = {}          # camera_id -> QProcess of its live view
        self._partial = {}          # camera_id -> output line not finished yet
        self._labels = load_labels()
        self._searching = self._search_again = self._closing = False
        self._finder = _Finder()
        self._finder.found.connect(self._show_cameras)

        self.table = QtWidgets.QTableWidget(0, len(self.COLUMNS))
        self.table.setHorizontalHeaderLabels(self.COLUMNS)
        self.table.verticalHeader().hide()
        self.table.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.NoSelection)
        self.table.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.DoubleClicked)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.itemChanged.connect(self._label_edited)

        self.refresh_button = QtWidgets.QPushButton("Refresh")
        self.refresh_button.clicked.connect(self.refresh)
        hint = QtWidgets.QLabel("Double-click a label to name a camera. Each live view runs in its own process.")
        hint.setStyleSheet("color: gray")
        bottom = QtWidgets.QHBoxLayout()
        bottom.addWidget(hint, 1)
        bottom.addWidget(self.refresh_button)
        central = QtWidgets.QWidget()
        layout = QtWidgets.QVBoxLayout(central)
        layout.addWidget(self.table)
        layout.addLayout(bottom)
        self.setCentralWidget(central)
        self.resize(820, 320)
        self.refresh()

    # ---------- camera list ----------

    def refresh(self):
        if self._searching:             # one search at a time; repeat once it is done
            self._search_again = True
            return
        self._searching = True
        self.refresh_button.setEnabled(False)
        self.statusBar().showMessage("Looking for cameras…")
        skip = tuple(self._viewers)
        threading.Thread(target=lambda: self._finder.found.emit(find_cameras(skip, self._include_simulators)),
                         daemon=True).start()

    def _show_cameras(self, cameras: list):
        self._searching = False
        if self._closing:
            return
        self._cameras = cameras
        self._fill_table()
        self.refresh_button.setEnabled(True)
        free = sum(self._status(c) == FREE for c in cameras)
        self.statusBar().showMessage(f"{len(cameras)} camera(s) found, {free} free")
        if self._search_again:
            self._search_again = False
            self.refresh()

    def _status(self, cam: dict) -> str:
        return OPEN_HERE if cam["camera_id"] in self._viewers else cam["status"]

    def _fill_table(self):
        rows = sorted(self._cameras, key=lambda c: (_STATUS_ORDER.get(self._status(c), 9), c["model"]))
        self.table.blockSignals(True)
        self.table.setRowCount(0)       # also drops the old buttons
        self.table.setRowCount(len(rows))
        for r, cam in enumerate(rows):
            cid, status = cam["camera_id"], self._status(cam)
            items = [QtWidgets.QTableWidgetItem(text) for text in
                     (self._labels.get(cid, "") if cid else "", cam["model"], cid or "–", status)]
            items[0].setData(QtCore.Qt.ItemDataRole.UserRole, cid)
            for item in items[1:] + ([items[0]] if cid is None else []):
                item.setFlags(item.flags() & ~QtCore.Qt.ItemFlag.ItemIsEditable)
            items[3].setForeground(QtGui.QColor(_STATUS_COLOURS.get(status, "black")))
            for c, item in enumerate(items):
                self.table.setItem(r, c, item)
            if status in (FREE, OPEN_HERE):
                button = QtWidgets.QPushButton("Open live view" if status == FREE else "Close live view")
                button.clicked.connect(partial(self.open_viewer, cam) if status == FREE
                                       else partial(self.close_viewer, cid))
                self.table.setCellWidget(r, 4, button)
        self.table.blockSignals(False)
        self.table.resizeColumnsToContents()

    def _label_edited(self, item: QtWidgets.QTableWidgetItem):
        cid = item.data(QtCore.Qt.ItemDataRole.UserRole)
        if item.column() == 0 and cid is not None:
            save_label(cid, item.text())
            self._labels = load_labels()

    def _name(self, cid: str) -> str:
        return self._labels.get(cid) or cid

    # ---------- live views ----------

    def open_viewer(self, cam: dict):
        cid = cam["camera_id"]
        command = self._viewer_command(cam["driver"], cid)
        proc = QtCore.QProcess(self)
        env = QtCore.QProcessEnvironment.systemEnvironment()
        env.insert("PYTHONIOENCODING", "utf-8")      # µ, ± … in its output
        env.insert("PYTHONUNBUFFERED", "1")
        env.insert(LAUNCHER_ENV, "1")                # it closes on "close" sent to its stdin
        proc.setProcessEnvironment(env)
        proc.setProcessChannelMode(QtCore.QProcess.ProcessChannelMode.MergedChannels)
        proc.readyReadStandardOutput.connect(partial(self._relay, proc, cid))
        proc.finished.connect(partial(self._viewer_closed, cid))
        self._viewers[cid] = proc
        print(f"[launcher] opening the live view of {self._name(cid)} ({cam['model']})")
        proc.start(command[0], command[1:])
        self._fill_table()

    def close_viewer(self, cid: str):
        """Ask the live view to close (it saves its settings and releases the camera); kill it if it hangs."""
        proc = self._viewers.get(cid)
        if proc is not None:
            proc.write(b"close\n")      # not terminate(): a venv's python.exe is a stub without the window
            QtCore.QTimer.singleShot(self.KILL_AFTER_MS, partial(self._kill_if_running, proc))

    @staticmethod
    def _kill_if_running(proc: QtCore.QProcess):
        try:
            if proc.state() != QtCore.QProcess.ProcessState.NotRunning:
                proc.kill()
        except RuntimeError:            # already deleted
            pass

    def _relay(self, proc: QtCore.QProcess, cid: str):
        """Print the live view's output in this terminal, line by line, headed by the camera's label."""
        text = self._partial.pop(cid, "") + bytes(proc.readAllStandardOutput()).decode("utf-8", errors="replace")
        *lines, self._partial[cid] = text.split("\n")
        for line in lines:
            print(f"[{self._name(cid)}] {line.rstrip()}", flush=True)

    def _viewer_closed(self, cid: str, code: int, _status):
        self._viewers.pop(cid, None)
        rest = self._partial.pop(cid, "").strip()
        if rest:
            print(f"[{self._name(cid)}] {rest}")
        print(f"[launcher] live view of {self._name(cid)} closed" + (f" (exit code {code})" if code else ""))
        if not self._closing:
            self._fill_table()
            QtCore.QTimer.singleShot(1000, self.refresh)   # the camera needs a moment to be free again

    def closeEvent(self, event):
        running = [p for p in self._viewers.values() if p.state() != QtCore.QProcess.ProcessState.NotRunning]
        if running:
            answer = QtWidgets.QMessageBox.question(
                self, "Cameras", f"Close the {len(running)} open live view(s) as well?",
                QtWidgets.QMessageBox.StandardButton.Yes | QtWidgets.QMessageBox.StandardButton.Cancel)
            if answer != QtWidgets.QMessageBox.StandardButton.Yes:
                event.ignore()
                return
        self._closing = True
        for proc in running:
            proc.write(b"close\n")
        for proc in running:
            if not proc.waitForFinished(self.KILL_AFTER_MS):
                proc.kill()
                proc.waitForFinished(3000)
        super().closeEvent(event)


def run_launcher(viewer_command, include_simulators: bool = False) -> int:
    """
    Open the launcher and block until it is closed. viewer_command(driver,
    camera_id) -> [program, *arguments] starts the live view of one camera.
    include_simulators: also list the Vimba X camera simulators.
    """
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")   # a console that cannot print µ gets ? instead of a crash
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    window = Launcher(viewer_command, include_simulators)
    window.show()
    return app.exec()
