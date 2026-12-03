# ABOUTME: Humanize velocity: gives keyboard notes the small unevenness of a player, as a slow drift that carries
# ABOUTME: through a phrase plus a little difference between one note and the next.
import math
import time
from typing import Callable, Optional

import numpy as np

# The most a velocity is moved, in MIDI steps, by the name shown in Config
HUMANIZE_LEVELS = {"Off": 0, "Subtle": 3, "Natural": 6, "Expressive": 10}

_PHRASE_SECONDS = 2.5      # how long the drift remembers where it was
_DRIFT_SHARE = 0.75        # of the variation that carries through a phrase ...
_NOTE_SHARE = 0.66         # ... and that belongs to each note alone (their squares add to about one)
_SPREAD = 0.5              # the usual variation, as a share of the most
_SOFT_BELOW = 40.0         # under this velocity the variation shrinks with it
_SOFT_FLOOR = 0.3


class VelocityHumanizer:
    """Moves each velocity a little, remembering what the playing has been doing."""

    def __init__(self, rng: Optional[np.random.Generator] = None,
                 clock: Callable[[], float] = time.monotonic):
        self._rng = rng or np.random.default_rng()
        self._clock = clock
        self._drift = float(self._rng.standard_normal())
        self._last: Optional[float] = None

    def apply(self, velocity: int, level: str) -> int:
        """The velocity (1 to 127) as a player might have struck it; 0 is left alone."""
        most = HUMANIZE_LEVELS.get(level, 0) if isinstance(level, str) else 0
        if most == 0 or velocity <= 0:
            return velocity
        now = self._clock()
        remembered = 0.0 if self._last is None else math.exp(-(now - self._last) / _PHRASE_SECONDS)
        self._last = now
        self._drift = (remembered * self._drift
                       + math.sqrt(1.0 - remembered * remembered) * float(self._rng.standard_normal()))
        most = most * max(_SOFT_FLOOR, min(1.0, velocity / _SOFT_BELOW))
        offset = most * _SPREAD * (_DRIFT_SHARE * self._drift + _NOTE_SHARE * float(self._rng.standard_normal()))
        offset = int(round(max(-most, min(most, offset))))
        return max(1, min(127, velocity + offset))
