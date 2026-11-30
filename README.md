# cameras-beam-profilers

Python drivers and a live viewer for the yb2 lab's cameras and beam profilers: Cinogy CinCam,
Thorlabs Zelux, Allied Vision Alvium / Mako, plus a Thorlabs power meter.

It is the single camera layer shared by the lab's projects: include it as a git submodule
instead of copying camera code. Every camera has the same `snapshot()` and writes the same folder
layout. Camera configuration is slow and happens once, at construction. Snapshots are fast and never
re-query the hardware.

## Contents

1. [Quick tutorial](#quick-tutorial)
2. [Installation](#installation)
3. Reference
   - [Supported cameras](#supported-cameras)
   - [Using the cameras from Python](#using-the-cameras-from-python)
   - [Troubleshooting](#troubleshooting)
   - [Using this repo as a submodule](#using-this-repo-as-a-submodule)
   - [Known constraints](#known-constraints)

## Quick tutorial

**Launcher.** Start it from the repo folder:

```powershell
.\.venv\Scripts\python.exe examples\launcher.py
```

![Launcher](docs/images/launcher.png)

It lists every connected camera with its serial number and status:

| Status | Meaning |
|---|---|
| free | Available. *Open live view* opens it in its own window and process. |
| open here | Shown in a live view started from this launcher. |
| in use | Held by another program (ThorCam, Vimba X Viewer, another script or PC). |
| seen by Windows only | Plugged in, but no driver reaches it. The driver is missing, or another program hides the camera. |

**Labels.** Double-click a camera's *Label* cell to name it (e.g. "North Zelux"). Labels are stored
by serial number in `camera_live_view/camera_labels.json`, and appear in the live view's title and
in the snapshot metadata.

**Live view.**

![Live view](docs/images/live_view.png)

- **Toolbar:** live on / pause, save snapshot, show or hide the panels; the camera's label and
  serial number on the right.
- **Settings:** exposure, gain, background subtraction, Gaussian fit of the spot, numbered
  reference markers, readout region. Sections fold.
- **Measurements:** focal-plane scan, PSF vs target and camera position, power-meter scan,
  position stability log.
- **Image:** log colour scale. The mouse wheel zooms and right-drag pans. The orange square is the
  analysis region, with its peak count written above it. Below the image: the Gaussian fit (centre,
  1/e² radii, ellipticity, axis angle) and the frame rate.
- Each camera keeps its own settings and window layout between sessions.

Details of every panel: [examples/README.md](examples/README.md).

## Installation

Requirements: Windows, git, and a 64-bit Python ≥ 3.11.

```powershell
git clone git@github.com:Kgamlin/cameras-beam-profilers.git
```

Then run **`setup\INSTALL_DRIVERS.bat`**. It asks before every step:

1. **Drivers.** It checks each vendor driver, and for every missing one asks whether to install
   it. Install only the drivers for the devices this PC uses, and keep the default install folder:
   the code looks for the drivers there. The script runs the installer if it's in
   `setup\installers\`, and otherwise opens the vendor's download page.

   | Driver | Required for |
   |---|---|
   | ThorCam (Thorlabs) | CinCam, Zelux |
   | Vimba X (Allied Vision) | Alvium, Mako |
   | Optical Power Monitor (Thorlabs) | Thorlabs power meter |

2. **Python environment.** It creates a project virtual environment, `.venv\`, and installs
   `requirements.txt` into it. Nothing is installed globally.

Run the script again whenever a new kind of device is added: it skips whatever is already
installed. In VS Code, select `.venv` as the interpreter (*Python: Select Interpreter*).

**Manual setup** (or Linux): install the drivers above, then

```powershell
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

`requirements.txt` installs this repo in editable mode with the live viewer. For the CinCam through
the RayCi driver, install `-e ".[live,ueye]"` instead.

## Supported cameras

| Package | Camera | Driver |
|---|---|---|
| `cinogy_uc480` | Cinogy CinCam CMOS 1201, live mode | ThorCam (uc480). No RayCi needed. [Notes](cinogy_uc480/README.md) |
| `cinogy` | Cinogy CinCam CMOS 1201 | RayCi (IDS uEye), `pyueye`. [Notes](cinogy/README.md) |
| `thorlabs_zelux` | Thorlabs Zelux CS165MU1, live mode | ThorCam or ThorImageCAM |
| `allied_vision` | Allied Vision Alvium G1, Mako G-131B / G-319B | Vimba X |
| `thorlabs_power_meter` | Thorlabs power meters | Optical Power Monitor (TLPM) |
| `camera_live_view` | Launcher and live viewer for any camera with a live mode | – |
| `camera_common` | Shared base class (`CameraBase`) and plotting helpers | – |

Example scripts for every camera are in [examples/](examples/README.md).

## Using the cameras from Python

```python
from allied_vision import AlviumG1

cam = AlviumG1({"data_root": "data", "exposure_us": 6000})
try:
    img, out_dir = cam.snapshot(experiment_name="alignment", comment="after realigning L3")
finally:
    cam.close()          # an unclosed camera stays locked until the process exits
```

All cameras share this interface (`camera_common.CameraBase`): `snapshot()`, `capture_frame()`
(in memory only), `set_exposure()`, `set_gain()`, `close()`. `img` is a `uint16` array. Each
snapshot is saved as:

```
<data_root>/<experiment_name>/snapshot_<YYYY_MM_DD-HH_MM_SS>/
├── data_<stamp>.npy        raw frame
├── preview_<stamp>.png     optional
└── metadata_<stamp>.json   camera settings, readout region, comment
```

Configuration options of each camera: the `CONFIG` dicts in [examples/](examples/README.md).

## Troubleshooting

| Symptom | Fix |
|---|---|
| Camera *in use* or won't open | Close ThorCam, RayCi, ThorImageCAM, Vimba X Viewer, or a crashed Python process. |
| *seen by Windows only* | Driver missing: run `setup\INSTALL_DRIVERS.bat`. |
| `ModuleNotFoundError` | Not running in `.venv`: use `.venv\Scripts\python.exe` or select it in VS Code. |
| *running scripts is disabled* when activating the venv | Call `.venv\Scripts\python.exe` directly, or run `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned` once. |
| Allied Vision camera not found | Test the SDK alone: `& "$env:VIMBA_X_HOME\bin\ListCameras_VmbC.exe"`. Nothing found: cable (USB3), Vimba X driver component, GigE firewall / subnet. |
| Allied Vision frames are synthetic | A Vimba simulator enumerated first: set `camera_id`. |
| Mako over GigE: incomplete frames | Set `"packet_size": 1500`, or enable jumbo frames on the adapter. |

## Using this repo as a submodule

Each project pins its own commit, so an update here never changes an experiment already run.

```bash
# add to a project
git submodule add git@github.com:Kgamlin/cameras-beam-profilers.git external/cameras_beam_profilers
pip install -e external/cameras_beam_profilers

# clone a project that uses it (a plain clone leaves the folder empty)
git clone --recurse-submodules <project-url>

# move a project to the latest camera code
git submodule update --remote external/cameras_beam_profilers
git add external/cameras_beam_profilers && git commit -m "Bump cameras-beam-profilers"
```

- Before editing the camera code from inside a project, run `git checkout main` in the submodule
  (it starts on a detached HEAD), and push the submodule before the parent.
- After an update that adds a package, re-run `pip install -e external/cameras_beam_profilers`.

## Known constraints

- Mono (greyscale) formats only.
- One camera per instance; a camera can be open in only one program at a time.
- Allied Vision frame timeout is fixed at 2000 ms.
- Status messages go to stdout (`print`), not `logging`.

Originally extracted from `hardware/camera/` in [UCBoulder/DMD](https://github.com/UCBoulder/DMD).
