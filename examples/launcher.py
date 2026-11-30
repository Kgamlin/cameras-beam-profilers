"""
Camera launcher: lists the cameras connected to this PC (free, in use by
another program, or seen by Windows only) with their serial numbers and
labels, and opens a live view of each one you pick, each in its own process,
so several cameras stream side by side.

    python examples/launcher.py        (or ▶ in VS Code)

The live view each camera opens is CONFIG["viewer"]: Objective-testing's
scripts/live_view.py (its data folder, optics and the analysis of the "PSF vs
target and camera position" experiment), or examples/live_view.py on a PC
without it. Either way with that script's CONFIG (exposure and gain None: the
values the camera had when its live view was last closed); their output shows
up in this terminal, each line headed by the camera's label.

Double-click a label to name a camera ("North Zelux"); see examples/README.md.
"""

import sys
from pathlib import Path

from camera_live_view.launcher import run_launcher

CONFIG = {
    "show_simulators": False,   # also list the Vimba X camera simulators (to try it without hardware)
    "viewer": Path(r"C:\Users\kaiga\Documents\User\PhD\Coding-projects\Objective-testing\scripts\live_view.py"),
                                # live view each camera opens; examples/live_view.py if this file is missing (or None)
}

EXAMPLE_VIEWER = Path(__file__).with_name("live_view.py")
VIEWER = CONFIG["viewer"] if CONFIG["viewer"] and Path(CONFIG["viewer"]).is_file() else EXAMPLE_VIEWER
# launcher driver -> camera name on that viewer's command line
KINDS = ({"zelux": "zelux", "uc480": "cincam", "alvium": "alvium"} if VIEWER == EXAMPLE_VIEWER
         else {"zelux": "zelux", "uc480": "cincam_uc480", "alvium": "alvium"})   # Objective-testing's names


def viewer_command(driver: str, camera_id: str) -> list[str]:
    return [sys.executable, "-u", str(VIEWER), KINDS[driver], "--id", camera_id]


if __name__ == "__main__":
    print(f"live view: {VIEWER}")
    run_launcher(viewer_command, include_simulators=CONFIG["show_simulators"])
