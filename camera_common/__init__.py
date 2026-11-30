"""
What the camera drivers share (cinogy_uc480, thorlabs_zelux, allied_vision,
cinogy), needing no camera SDK: CameraBase (configuration from a dict,
snapshot()) in camera_base.py, and the preview plots of a frame in
plot_helpers.py (imported only when a preview is drawn: it loads matplotlib).
"""

from .camera_base import CameraBase

__all__ = ["CameraBase"]
