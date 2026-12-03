# ABOUTME: The PSTR piano's hammer: the one law that turns a key's velocity into the hammer's speed, and from
# ABOUTME: that how loud the blow is and how hard the felt behaves.
import numpy as np

SOFTEST_SPEED, FASTEST_SPEED = 0.35, 5.5   # metres per second, the barely sounding blow and the hardest
_RANGE_DB = 50.0                           # between those two, at full velocity depth
_UPPER_SHARE = 0.35                        # how much steeper the loudness falls in the upper keys

_REFERENCE = 0.8                           # a firm blow: the felt's voicing is set here
_REFERENCE_HZ = 6800.0                     # where the felt's pulse starts losing the highs on it
# How strongly the felt's hardness follows the hammer's speed, by MIDI note: the small hard
# hammers of the treble change more than the big soft ones of the bass
_FOLLOW_MIDI = np.array([21.0, 60.0, 108.0])
_FOLLOW = np.array([0.88, 1.0, 1.1])
_SOFT_FOLLOW = 1.3                 # below the reference the felt softens faster than it hardens above
_LOWEST_HZ = 350.0


def _unit(velocity: float) -> float:
    return float(np.clip(velocity, 0.0, 1.0))


def hammer_speed(velocity: float) -> float:
    """Metres per second: equal steps of key velocity are equal ratios of speed."""
    return SOFTEST_SPEED * (FASTEST_SPEED / SOFTEST_SPEED) ** _unit(velocity)


def hammer_strength(velocity: float) -> float:
    """The hammer's speed as a share of the fastest."""
    return hammer_speed(velocity) / FASTEST_SPEED


def hammer_gain(velocity: float, depth: float = 1.0) -> float:
    """How loud the blow is against the hardest, in decibels spread over the keys.

    Easing off from a full blow loses loudness quickly, so a half press is clearly softer; towards
    the softest keys the steps get smaller. `depth` is the Velocity Depth control: 0 makes every
    key as loud as the hardest.
    """
    eased = 1.0 - _unit(velocity)
    fallen = eased * (1.0 + _UPPER_SHARE * (1.0 - eased))
    return 10.0 ** (-_RANGE_DB * float(np.clip(depth, 0.0, 1.0)) * fallen / 20.0)


def felt_cutoff(note: int, velocity: float) -> float:
    """Where the hammer's pulse starts losing the highs.

    Felt stiffens as it is squeezed, so a faster hammer leaves the string sooner and the shorter
    pulse reaches further up the partials.
    """
    follow = float(np.interp(note, _FOLLOW_MIDI, _FOLLOW))
    ratio = hammer_speed(velocity) / hammer_speed(_REFERENCE)
    if ratio < 1.0:
        follow *= _SOFT_FOLLOW
    return max(_LOWEST_HZ, _REFERENCE_HZ * ratio ** follow)


def felt_slope(velocity: float) -> float:
    """How steeply the highs fall past that: soft felt rounds off more sharply than packed felt."""
    below = _REFERENCE - _unit(velocity)
    return 1.2 + (0.65 if below > 0.0 else 0.35) * below
