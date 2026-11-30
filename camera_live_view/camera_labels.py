"""
Names for the lab's cameras ("North Zelux", "South Zelux"), keyed by serial
number (Allied Vision: Vimba ID), in camera_labels.json next to this file.
Set them in the launcher (double-click the label) or edit the file. The live
view shows the label in its title and saves it in the snapshot metadata.
"""

import json
from pathlib import Path

LABELS_FILE = Path(__file__).with_name("camera_labels.json")


def camera_ident(cam) -> str | None:
    """Serial number of an open camera, or its camera_id when the driver has none (Allied Vision: Vimba ID)."""
    ident = getattr(cam, "serial", None) or getattr(cam, "camera_id", None)
    return None if ident is None else str(ident)


def load_labels() -> dict[str, str]:
    try:
        return json.loads(LABELS_FILE.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return {}


def label_of(ident: str | None) -> str:
    return load_labels().get(ident, "") if ident else ""


def save_label(ident: str, label: str):
    """Set (or, with an empty label, remove) the label of camera `ident`."""
    labels = load_labels()
    if label.strip():
        labels[ident] = label.strip()
    else:
        labels.pop(ident, None)
    LABELS_FILE.write_text(json.dumps(labels, indent=4, ensure_ascii=False) + "\n", encoding="utf-8")
