"""
History of the reference points (markers M1, M2, ...) of one camera: every
point added, moved or removed, with the time, how it was placed (current fit,
average of N fits, typed, power-meter maxima) and where, appended to a JSON
file kept with the data, <data root>/marker_history/<camera>.json, so it is
backed up with the data and survives a reset of the viewer's settings.

The file is one list of entries, oldest first:

    {"time": "2026-11-29T14:03:12", "action": "added", "marker": "M1", "name": "optical axis",
     "x_px": 512.31, "y_px": 400.12, "how": "current fit"}

("moved" entries also have x_from_px, y_from_px). Positions are sensor pixels,
(0, 0) the centre of the top-left pixel.

    history = MarkerHistory(path)
    history.add("added", point, how="typed")      # point: dict(id, name, x, y)
    history.html(where)                           # by day, where(x_px, y_px) -> "x = ..., y = ... µm"
"""

import json
from datetime import datetime
from html import escape
from pathlib import Path


class MarkerHistory:
    def __init__(self, path: str | Path):
        self.path = Path(path)

    def entries(self) -> list[dict]:
        try:
            entries = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        return entries if isinstance(entries, list) else []

    def add(self, action: str, point: dict, how: str = "", previous: dict | None = None):
        """Append one entry: `action` ("added", "moved", "removed") of `point`; `previous` (a moved point's old
        dict) gives where it was."""
        entry = dict(time=datetime.now().isoformat(timespec="seconds"), action=action, marker=f"M{point['id']}",
                     name=point["name"], x_px=round(float(point["x"]), 3), y_px=round(float(point["y"]), 3), how=how)
        if previous is not None:
            entry.update(x_from_px=round(float(previous["x"]), 3), y_from_px=round(float(previous["y"]), 3))
        entries = self.entries() + [entry]
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".tmp")       # a crash mid-write never leaves half a file
        temporary.write_text(json.dumps(entries, indent=1, ensure_ascii=False), encoding="utf-8")
        temporary.replace(self.path)

    def html(self, where) -> str:
        """The history by day, oldest first; where(x_px, y_px) writes a position in the viewer's units."""
        lines, day = [], None
        for e in self.entries():
            try:
                t = datetime.fromisoformat(e["time"])
            except (KeyError, ValueError):
                continue
            if t.date() != day:
                day = t.date()
                lines.append(f"<p style='margin: 10px 0 2px 0'><b>{t:%A %d %B %Y}</b></p>")
            how = f" ({escape(e['how'])})" if e.get("how") else ""
            at = where(e["x_px"], e["y_px"])
            if e["action"] == "moved" and "x_from_px" in e:
                at = f"from {where(e['x_from_px'], e['y_from_px'])} to {at}"
            elif e["action"] == "removed":
                at = f"was at {at}"
            else:
                at = f"at {at}"
            lines.append(f"<div style='margin-left: 12px'>{t:%H:%M:%S}&nbsp;&nbsp;<b>{escape(e['marker'])}</b> "
                         f"{escape(e['name'])}: {escape(e['action'])}{how} {at}</div>")
        return "".join(lines) or "<p>No marker added yet.</p>"
