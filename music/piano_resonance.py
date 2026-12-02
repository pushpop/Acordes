# ABOUTME: Sympathetic strings for the PSTR wave: with the sustain pedal down the undamped strings ring in
# ABOUTME: answer to whatever is played, each strongest where the sound holds one of its own harmonics.
import math

import numpy as np
from scipy.signal import lfilter

# One string for each pitch class, low in the bass: each rings at its fundamental and at all its
# harmonics, so it answers the notes and the overtones that share its pitch in any octave
_STRING_MIDI = np.arange(36, 48)
_RING_SECONDS = 3.0          # time to fall 60 dB with the pedal down
_DAMPED_SECONDS = 0.06       # and with the dampers on the strings
_DRIVE = 0.006               # how much of the sound reaches the strings through the board
_LOSS = 0.35                 # each pass the string loses this share of its highs (a soft top)


class SympatheticStrings:
    """A dozen feedback strings (delay lines) driven by the piano's own sound."""

    def __init__(self, sample_rate: int):
        self.sample_rate = sample_rate
        hz = 440.0 * 2.0 ** ((_STRING_MIDI - 69) / 12.0)
        self._delay = sample_rate / hz                       # samples per trip, a fraction
        whole = int(math.ceil(self._delay.max())) + 4
        self._size = 1 << int(math.ceil(math.log2(whole * 4)))
        self._lines = np.zeros((len(hz), self._size), dtype=np.float64)
        self._smooth = np.zeros(len(hz))
        self._write = 0
        self._awake = False

    def _feedback(self, seconds: float) -> np.ndarray:
        return 10.0 ** (-3.0 * self._delay / (self.sample_rate * seconds))

    def reset(self) -> None:
        self._lines[:] = 0.0
        self._smooth[:] = 0.0
        self._awake = False

    def process(self, sound: np.ndarray, pedal_down: bool) -> np.ndarray:
        """The strings' answer to one buffer of the sound; silence while they are still.

        Each string reads itself one trip back (between two samples, for the exact pitch), dulls it a
        little and adds the sound coming in. With the pedal up the dampers sit on the strings: nothing
        comes in and what is there dies away within a few hundredths of a second.
        """
        frames = len(sound)
        if not pedal_down and not self._awake:
            return np.zeros(frames, dtype=np.float32)
        gain = self._feedback(_RING_SECONDS if pedal_down else _DAMPED_SECONDS)
        drive = _DRIVE if pedal_down else 0.0
        out = np.zeros(frames)
        # The shortest trip is longer than a buffer chunk of this size, so a chunk reads only what
        # was written before it and can be worked out in one go
        step = int(self._delay.min()) - 2
        for start in range(0, frames, step):
            part = sound[start:start + step].astype(np.float64)
            n = len(part)
            position = (self._write + np.arange(n))[None, :] - self._delay[:, None]
            low = np.floor(position).astype(int)
            fraction = position - low
            low %= self._size
            high = (low + 1) % self._size
            rows = np.arange(len(self._delay))[:, None]
            back = (1.0 - fraction) * self._lines[rows, low] + fraction * self._lines[rows, high]
            # A one-pole low-pass on what comes back: the high harmonics die sooner
            dulled, after = lfilter([1.0 - _LOSS], [1.0, -_LOSS], back, axis=1,
                                    zi=(_LOSS * self._smooth)[:, None])
            self._smooth = after[:, 0] / _LOSS
            fresh = gain[:, None] * dulled + drive * part[None, :]
            columns = (self._write + np.arange(n)) % self._size
            self._lines[:, columns] = fresh
            self._write = (self._write + n) % self._size
            out[start:start + n] = fresh.sum(axis=0)
        self._awake = bool(np.abs(self._lines).max() > 1e-7)
        if not self._awake:
            self._lines[:] = 0.0
            self._smooth[:] = 0.0
        return out.astype(np.float32)
