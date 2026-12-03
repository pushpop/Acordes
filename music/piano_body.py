# ABOUTME: The body bloom of the PSTR piano: soundboard and case as one shared resonant space for the low and
# ABOUTME: middle range, which keeps ringing after the dampers have stopped the strings.
import math

import numpy as np
from scipy.linalg import hadamard
from scipy.signal import butter, lfilter

# Delay lines (samples at 48 kHz) whose echoes feed one another; no common factors, so the
# resonances crowd together and no note finds the body much louder than its neighbour
_DELAYS = (1031, 1153, 1277, 1327, 1447, 1523, 1663, 1801,
           1913, 2053, 2237, 2399, 2551, 2713, 2939, 3169)
_RING_SECONDS = 1.1            # time for the lows to fall 60 dB
_LOSS = 0.45                   # each pass loses this share of the highs, so they die sooner
_LOW_HZ, _HIGH_HZ = 55.0, 520.0   # what the bridge hands to the body
_LEVEL = 0.1                   # loudness of the bloom with Body at 0.5
_QUIET = 1e-5
# Which lines each ear hears, and with what sign
_LEFT = np.tile([1.0, -1.0], 8)
_RIGHT = np.tile([1.0, 1.0, -1.0, -1.0], 4)


class PianoBody:
    """Sixteen feedback delay lines, mixed into each other, driven by the piano's own sound."""

    def __init__(self, sample_rate: int):
        scale = sample_rate / 48000.0
        self._delays = np.array([int(round(d * scale)) for d in _DELAYS])
        self._gain = 10.0 ** (-3.0 * self._delays / (sample_rate * _RING_SECONDS))
        # A Hadamard mix: every line passes an equal share to every other and no energy is made
        self._mix = hadamard(len(_DELAYS)) / math.sqrt(len(_DELAYS))
        self._size = 1 << int(math.ceil(math.log2(self._delays.max() * 2)))
        self._band = butter(2, [_LOW_HZ / (sample_rate / 2.0), _HIGH_HZ / (sample_rate / 2.0)], "bandpass")
        self.reset()

    def reset(self) -> None:
        self._lines = np.zeros((len(self._delays), self._size))
        self._smooth = np.zeros(len(self._delays))
        self._band_state = np.zeros(len(self._band[0]) - 1)
        self._write = 0
        self._quiet_for = 0
        self.awake = False

    def process(self, sound: np.ndarray, body: float):
        """The body's answer to one buffer of the piano, left and right; silence while it is still."""
        frames = len(sound)
        fed = bool(body > 0.0 and np.abs(sound).max() > _QUIET)
        if not fed and not self.awake:
            silence = np.zeros(frames, dtype=np.float32)
            return silence, silence.copy()
        into, self._band_state = lfilter(*self._band, sound.astype(np.float64), zi=self._band_state)
        into *= _LEVEL * 2.0 * float(np.clip(body, 0.0, 1.0))
        lines = len(self._delays)
        rows = np.arange(lines)[:, None]
        left, right = np.zeros(frames), np.zeros(frames)
        step = int(self._delays.min())     # a chunk no longer than this reads only what is already written
        loudest = 0.0
        for start in range(0, frames, step):
            part = into[start:start + step]
            n = len(part)
            at = self._write + np.arange(n)
            back = self._lines[rows, (at[None, :] - self._delays[:, None]) % self._size]
            dulled, after = lfilter([1.0 - _LOSS], [1.0, -_LOSS], back, axis=1,
                                    zi=(_LOSS * self._smooth)[:, None])
            self._smooth = after[:, 0] / _LOSS
            self._lines[:, at % self._size] = self._mix @ (self._gain[:, None] * dulled) + part[None, :]
            self._write = (self._write + n) % self._size
            left[start:start + n] = _LEFT @ back
            right[start:start + n] = _RIGHT @ back
            loudest = max(loudest, float(np.abs(back).max()), float(np.abs(self._lines[:, at % self._size]).max()))
        # Asleep only once a whole trip round the longest line is quiet
        self._quiet_for = 0 if (fed or loudest > _QUIET) else self._quiet_for + frames
        if self._quiet_for > 2 * self._delays.max():
            self.reset()
        else:
            self.awake = True
        return left.astype(np.float32), right.astype(np.float32)
