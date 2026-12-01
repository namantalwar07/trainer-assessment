"""Pick one recording per session from a folder listing (folder links only; nothing else is filtered).

Zoom saves several files for one meeting (screen with speaker, gallery view, active speaker, shared screen), and
folders often hold copies ("name (1).mp4", "Mentor(1)/..."). The skipped files are shown to the user, who can still
queue any of them.
"""

from __future__ import annotations

import re

_ZOOM = re.compile(r"GMT(\d{8}-\d{6})", re.I)
_COPY = re.compile(r"\s*\(\d+\)(?=\.[A-Za-z0-9]+$)")


def session_key(f: dict) -> tuple:
    """Files with the same key are the same session."""
    if m := _ZOOM.search(f["name"]):  # Zoom names carry the meeting start time, to the second
        return ("zoom", m.group(1))
    return ("file", _COPY.sub("", f["name"]).lower(), f.get("size", 0))  # otherwise only true copies match


def _preference(f: dict) -> tuple:
    """Lower is better: shared screen with the speaker, then gallery, active speaker, screen only; originals first."""
    name = f["name"].lower()
    view = 1 if "_gvo_" in name else 2 if "_avo_" in name else 3 if "_as_" in name else 0
    path = f.get("path", f["name"])
    return (view, bool(_COPY.search(f["name"])), -f.get("size", 0), len(path), path)


def pick_recordings(files: list[dict]) -> tuple[list[dict], list[dict]]:
    """Return (one file per session in the original order, the files skipped as duplicates)."""
    best: dict[tuple, dict] = {}
    for f in files:
        k = session_key(f)
        if k not in best or _preference(f) < _preference(best[k]):
            best[k] = f
    chosen = {id(f) for f in best.values()}
    return [f for f in files if id(f) in chosen], [f for f in files if id(f) not in chosen]
