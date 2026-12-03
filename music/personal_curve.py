# ABOUTME: The "Personal" velocity curve, built from a recording of the player's own keyboard (tools/velocity_log.py):
# ABOUTME: each strength they play, from very soft to very hard, is mapped to where a piano hammer should be.
import json
import platform
from pathlib import Path
from typing import List, Optional

import numpy as np
from scipy.interpolate import PchipInterpolator

LOG_PATH = Path(__file__).resolve().parent.parent / "tools" / "velocity_log.json"
IS_ARM = platform.machine() in ("armv7l", "aarch64")

# What each strength should become. Very soft and soft are taken together: on many keyboards,
# short-keyed ones above all, a player cannot tell the two apart
_STRENGTHS = ((("very soft", "soft"), 35), (("medium",), 65), (("hard",), 90), (("very hard",), 110))
_FLOOR_BECOMES = 12                # the lightest touch the keyboard ever sent
_FEWEST_STRENGTHS = 3

_read: dict = {}                   # path -> (when it was written, the table)


def build_curve(log: dict) -> Optional[List[int]]:
    """A 128-entry velocity table from a recording, or None if it holds too little playing."""
    notes = log.get("notes") or {}
    played = [velocity for taken in notes.values() for _, velocity in taken]
    anchors = []
    for names, becomes in _STRENGTHS:
        velocities = [velocity for name in names for _, velocity in notes.get(name, [])]
        if velocities:
            anchors.append((float(np.median(velocities)), becomes))
    if len(anchors) < _FEWEST_STRENGTHS:
        return None
    points = [(0.0, 0.0), (float(max(1, min(played))), float(_FLOOR_BECOMES))]
    for raw, becomes in anchors:
        # A strength that did not come out above the one before says nothing about the curve
        if points[-1][0] + 2.0 <= raw <= 125.0:
            points.append((raw, float(becomes)))
    points.append((127.0, 127.0))
    raw, becomes = zip(*points)
    # Joined smoothly without ever turning back
    table = PchipInterpolator(raw, becomes)(np.arange(128))
    return [0] + [int(min(127, max(1, round(float(v))))) for v in table[1:]]


def personal_table() -> Optional[List[int]]:
    """The curve of the recording on disk, read again whenever it is recorded anew."""
    if IS_ARM:
        return None
    try:
        written = LOG_PATH.stat().st_mtime_ns, LOG_PATH.stat().st_size
        known = _read.get(LOG_PATH)
        if known is None or known[0] != written:
            known = written, build_curve(json.loads(LOG_PATH.read_text(encoding="utf-8")))
            _read[LOG_PATH] = known
        return known[1]
    except (OSError, ValueError, TypeError, AttributeError):
        return None
