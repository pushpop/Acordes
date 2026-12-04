# ABOUTME: The listener's two ears for one PSTR voice: the ear further from the note hears it a fraction of a
# ABOUTME: millisecond later and duller, behind the head; the nearer one hears it as it is.
import math
from typing import Tuple

import numpy as np
from scipy.signal import lfilter

from music.piano_map import Placement

_HELD = 64                 # samples kept for the later ear, more than the longest delay at any rate used
_SHADOW_HZ = 2500.0


class EarState:
    """What the later ear still has coming, from one buffer to the next."""

    def __init__(self):
        self.held = np.zeros(_HELD, dtype=np.float32)
        self.dull = np.zeros(1)

    def reset(self):
        self.held[:] = 0.0
        self.dull[:] = 0.0

    def copy_from(self, other: "EarState"):
        self.held[:] = other.held
        self.dull[:] = other.dull


def hear(samples: np.ndarray, place: Placement, state: EarState,
         sample_rate: int) -> Tuple[np.ndarray, np.ndarray]:
    """One buffer of a voice as it reaches the left and the right ear (before their levels)."""
    left_is_far = place.delay_left > 0.0 or place.shade_left > 0.0
    seconds, shade = ((place.delay_left, place.shade_left) if left_is_far
                      else (place.delay_right, place.shade_right))
    late = min(_HELD, int(round(seconds * sample_rate)))
    joined = np.concatenate([state.held, samples.astype(np.float32)])
    far = joined[_HELD - late:_HELD - late + len(samples)]
    state.held = joined[-_HELD:]
    if shade > 0.0:
        keep = math.exp(-2.0 * math.pi * _SHADOW_HZ / sample_rate)
        dulled, state.dull = lfilter([1.0 - keep], [1.0, -keep], far, zi=state.dull)
        far = (far + shade * (dulled - far)).astype(np.float32)
    return (far, samples) if left_is_far else (samples, far)
