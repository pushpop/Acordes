# ABOUTME: The feel of keyboard velocity: Humanize adds the small unevenness of a player (a drift through a phrase
# ABOUTME: and a little from note to note), Steady tames a note that jumps out far louder than the ones before it.
import math
import time
from collections import deque
from typing import Callable, Optional

import numpy as np

# The most a velocity is moved, in MIDI steps, by the name shown in Config
HUMANIZE_LEVELS = {"Off": 0, "Subtle": 3, "Natural": 6, "Expressive": 10}

# The share of a loud spike's excess that is taken back, by the name shown in Config
STEADY_LEVELS = {"Steady Light": 0.35, "Steady Strong": 0.6}
# Every choice of the Config list, in the order shown
FEEL_LEVELS = (*HUMANIZE_LEVELS, *STEADY_LEVELS)

_NEIGHBOURS = 5            # the notes just before that say what strengths are being played
_FEWEST_NEIGHBOURS = 3
_REST_SECONDS = 3.0        # after this long a rest they say nothing any more
_ALLOWED = 10              # MIDI steps a note may rise above them and be left as it is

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
        self._recent: deque = deque(maxlen=_NEIGHBOURS)     # (when, velocity as played)

    def _steadied(self, velocity: int, share: float) -> int:
        now = self._clock()
        around = [v for when, v in self._recent if now - when < _REST_SECONDS]
        self._recent.append((now, velocity))        # as played: a strength kept up is soon the usual one
        if len(around) < _FEWEST_NEIGHBOURS:
            return velocity
        # Only a jump upwards is taken for a slip: a soft note is always meant. The second loudest of
        # the notes before sets the mark, so one slip does not excuse the next
        excess = max(0.0, velocity - sorted(around)[-2] - _ALLOWED)
        return max(1, min(127, int(round(velocity - share * excess))))

    def apply(self, velocity: int, level: str) -> int:
        """The velocity (1 to 127) with the chosen feel; 0 is left alone."""
        if isinstance(level, str) and level in STEADY_LEVELS and velocity > 0:
            return self._steadied(velocity, STEADY_LEVELS[level])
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
