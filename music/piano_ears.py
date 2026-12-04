# ABOUTME: The listener's two ears for one PSTR voice: the ear further from the note hears it a fraction of a
# ABOUTME: millisecond later and duller, behind the head. Binaural listening shapes both ears around a round head.
import math
from typing import Tuple

import numpy as np
from scipy.signal import lfilter

from music.piano_map import HeadPlacement, Placement

_HELD = 64                 # samples kept for the later ear, more than the longest delay at any rate used
_SHADOW_HZ = 2500.0
_HEAD_CORNER = 2.0 * 343.0 / 0.0875      # rad/s where a head this size starts to matter


class EarState:
    """What the later ear still has coming, from one buffer to the next."""

    def __init__(self):
        self.held = np.zeros(_HELD, dtype=np.float32)
        self.dull = np.zeros(1)
        self.head = [np.zeros(1), np.zeros(1)]

    def reset(self):
        self.held[:] = 0.0
        self.dull[:] = 0.0
        for state in self.head:
            state[:] = 0.0

    def copy_from(self, other: "EarState"):
        self.held[:] = other.held
        self.dull[:] = other.dull
        for mine, theirs in zip(self.head, other.head):
            mine[:] = theirs


def _late(samples: np.ndarray, seconds: float, state: EarState, sample_rate: int) -> np.ndarray:
    """The buffer as the later ear gets it, and what that ear has still coming kept for next time."""
    late = min(_HELD, int(round(seconds * sample_rate)))
    joined = np.concatenate([state.held, samples.astype(np.float32)])
    state.held = joined[-_HELD:]
    return joined[_HELD - late:_HELD - late + len(samples)]


def _round_the_head(samples: np.ndarray, place: HeadPlacement, state: EarState,
                    sample_rate: int) -> Tuple[np.ndarray, np.ndarray]:
    """Both ears of a round head: one hears later, and each has its own share of the highs. The lows
    pass round the head alike (a first order head shadow, after Brown and Duda)."""
    left_is_far = place.delay_left > 0.0
    far = _late(samples, place.delay_left if left_is_far else place.delay_right, state, sample_rate)
    ears = (far, samples) if left_is_far else (samples, far)
    turn = 2.0 * sample_rate
    out = []
    for ear, bright in enumerate((place.bright_left, place.bright_right)):
        b = [(_HEAD_CORNER + bright * turn) / (_HEAD_CORNER + turn),
             (_HEAD_CORNER - bright * turn) / (_HEAD_CORNER + turn)]
        a = [1.0, (_HEAD_CORNER - turn) / (_HEAD_CORNER + turn)]
        shaped, state.head[ear] = lfilter(b, a, ears[ear], zi=state.head[ear])
        out.append(shaped.astype(np.float32))
    return out[0], out[1]


def hear(samples: np.ndarray, place, state: EarState, sample_rate: int) -> Tuple[np.ndarray, np.ndarray]:
    """One buffer of a voice as it reaches the left and the right ear (before their levels)."""
    if isinstance(place, HeadPlacement):
        return _round_the_head(samples, place, state, sample_rate)
    left_is_far = place.delay_left > 0.0 or place.shade_left > 0.0
    seconds, shade = ((place.delay_left, place.shade_left) if left_is_far
                      else (place.delay_right, place.shade_right))
    far = _late(samples, seconds, state, sample_rate)
    if shade > 0.0:
        keep = math.exp(-2.0 * math.pi * _SHADOW_HZ / sample_rate)
        dulled, state.dull = lfilter([1.0 - keep], [1.0, -keep], far, zi=state.dull)
        far = (far + shade * (dulled - far)).astype(np.float32)
    return (far, samples) if left_is_far else (samples, far)
