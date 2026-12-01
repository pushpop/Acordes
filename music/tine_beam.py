# ABOUTME: The geometry of an electric piano tine, a rod clamped at one end with a weight at its tip.
# ABOUTME: Turns a note and a thickness into overtone pitches and strengths, swing and ring time.
import math
from functools import lru_cache
from typing import NamedTuple

# A rod's pitch goes with its thickness and falls with the square of its length,
# so a note and a thickness fix the length. Everything here is relative to the
# tine of middle C at the usual thickness.
_REFERENCE_NOTE = 60
_THINNEST, _THICKEST = 0.7, 1.3           # relative thickness at settings 0.0 and 1.0
_REFERENCE_OVERTONE = 7.11                # the reference tine's second mode
# How far along the reference tine the hammer lands, from the clamp. Shorter tines
# are struck relatively further out.
_STRIKE_POINT = 0.2
_STRIKE_POINT_LIMITS = (0.1, 0.3)
# These shape how strongly the geometry is heard; they were tuned, not measured
_SWING_BY_LENGTH = 0.18
_SWING_BY_THICKNESS = -0.7
_RING_BY_THICKNESS = 0.8
_STRENGTH_LIMITS = (0.4, 2.0)


class TineGeometry(NamedTuple):
    """One tine, relative to the tine of middle C at the usual thickness."""
    length: float
    overtone_ratio: float      # second mode as a multiple of the note's frequency
    overtone_strength: float
    clank_ratio: float         # third mode as a multiple of the note's frequency
    clank_strength: float      # 1.0 for the longest tines, falling towards the treble
    swing: float               # how far it swings in front of the pickup
    ring: float                # how long it rings


def _frequency_equation(root: float, weight: float) -> float:
    """Zero where a clamped rod with a tip weight (share of its own mass) can vibrate."""
    cos, sin = math.cos(root), math.sin(root)
    cosh, sinh = math.cosh(root), math.sinh(root)
    return 1.0 + cos * cosh + weight * root * (cos * sinh - sin * cosh)


def _first_roots(weight: float, count: int = 3) -> list:
    roots, step, low = [], 0.05, 0.5
    while len(roots) < count:
        high = low + step
        if _frequency_equation(low, weight) * _frequency_equation(high, weight) < 0:
            a, b = low, high
            for _ in range(50):
                middle = 0.5 * (a + b)
                if _frequency_equation(a, weight) * _frequency_equation(middle, weight) <= 0:
                    b = middle
                else:
                    a = middle
            roots.append(0.5 * (a + b))
        low = high
    return roots


@lru_cache(maxsize=1024)
def mode_ratios(weight: float) -> tuple:
    """The second and third modes as multiples of the first."""
    first, second, third = _first_roots(weight)
    return (second / first) ** 2, (third / first) ** 2


def _weight_giving(overtone: float) -> float:
    low, high = 0.0, 2.0
    for _ in range(40):
        middle = 0.5 * (low + high)
        if mode_ratios(middle)[0] < overtone:
            low = middle
        else:
            high = middle
    return 0.5 * (low + high)


# The tuning spring, as a share of the reference tine's mass
_REFERENCE_WEIGHT = _weight_giving(_REFERENCE_OVERTONE)


def _mode_shape(root: float, x: float) -> float:
    """How far a clamped rod moves at x (0 clamp, 1 tip) in the mode with this root."""
    slant = (math.cosh(root) + math.cos(root)) / (math.sinh(root) + math.sin(root))
    return (math.cosh(root * x) - math.cos(root * x)
            - slant * (math.sinh(root * x) - math.sin(root * x)))


def _overtone_share(length: float) -> float:
    """How much of a hammer blow goes into the second mode compared with the first."""
    x = min(max(_STRIKE_POINT / math.sqrt(length), _STRIKE_POINT_LIMITS[0]),
            _STRIKE_POINT_LIMITS[1])
    first, second = _first_roots(0.0, 2)
    return abs(_mode_shape(second, x) / _mode_shape(first, x)) * (first / second) ** 2


@lru_cache(maxsize=4096)
def tine_geometry(note: int, thickness: float) -> TineGeometry:
    """The tine that sounds this MIDI note at this thickness (0.0 thin, 1.0 thick)."""
    thick = _THINNEST + (_THICKEST - _THINNEST) * min(max(thickness, 0.0), 1.0)
    pitch = 2.0 ** ((note - _REFERENCE_NOTE) / 12.0)
    length = math.sqrt(thick / pitch)
    # The same spring weighs more on a short or thin tine
    weight = _REFERENCE_WEIGHT / (thick ** 2 * length)
    overtone, clank = mode_ratios(round(weight, 4))
    strength = _overtone_share(length) / _overtone_share(1.0)
    return TineGeometry(
        length=length,
        overtone_ratio=overtone,
        overtone_strength=min(max(strength, _STRENGTH_LIMITS[0]), _STRENGTH_LIMITS[1]),
        clank_ratio=clank,
        clank_strength=min(1.0, length / 2.0) ** 2,
        swing=length ** _SWING_BY_LENGTH * thick ** _SWING_BY_THICKNESS
              / thick ** (0.5 * _SWING_BY_LENGTH),
        ring=thick ** _RING_BY_THICKNESS,
    )
