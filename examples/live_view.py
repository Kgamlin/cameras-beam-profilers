"""
Live view of a beam-profiler camera: image on a logarithmic turbo
colour scale, exposure and gain sliders, zoom (wheel) and pan (right-drag),
the camera readout region (yellow rectangle, "Apply to camera"), background
subtraction, live 2D Gaussian fit, dead-pixel map, alignment helpers, and a
save button that writes the same snapshot folders as snapshot.py.

Pick the camera in CONFIG or on the command line:

    python examples/live_view.py            # CONFIG["camera"]
    python examples/live_view.py cincam     # Cinogy CinCam through the Thorlabs uc480 driver
    python examples/live_view.py alvium     # Allied Vision (Alvium, Mako over GigE) through Vimba X
    python examples/live_view.py zelux      # Thorlabs Zelux through the ThorImageCAM / ThorCam SDK
    python examples/live_view.py zelux --id 34041   # one camera of several, by serial number (Vimba ID)

To pick cameras from a list, several at once, run examples/launcher.py.
Close the vendor's own viewer first (ThorCam / ThorImageCAM / RayCi / Vimba X Viewer): only
one program can hold a camera. Allied Vision settings are in cameras.py.
"""

import argparse

from camera_live_view import run_live_view
from cameras import DATA_ROOT, open_camera

CONFIG = {
    "camera": "zelux",          # "cincam", "alvium" or "zelux" (cincam_ueye has no live mode)
    "exposure_us": None,         # µs; None = what this camera had when its live view was last closed
    "gain_db": None,             # dB; None = likewise
    "experiment": "live view",   # default experiment name in the save dialog
}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Live view of one camera; CONFIG gives the defaults.")
    parser.add_argument("camera", nargs="?", default=CONFIG["camera"], help="cincam, alvium or zelux")
    parser.add_argument("--id", default=None, help="serial number (Allied Vision: Vimba ID)")
    args = parser.parse_args()
    cam = open_camera(args.camera, DATA_ROOT, CONFIG["exposure_us"], CONFIG["gain_db"], args.id)
    try:
        run_live_view(cam, DATA_ROOT, experiment=CONFIG["experiment"],
                      restore=[k for k in ("exposure_us", "gain_db") if CONFIG[k] is None])
    finally:
        cam.close()
