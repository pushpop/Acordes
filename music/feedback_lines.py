# ABOUTME: A bank of delay lines that feed one another, the resonant space behind the PSTR piano's body and the
# ABOUTME: small room around the player. Nothing goes in, nothing comes out, and it falls asleep.
import math

import numpy as np
from scipy.linalg import hadamard
from scipy.signal import lfilter

QUIET = 1e-5
_LEAN_PUSH = 1.5       # a space blurs where a sound came from; the ring-out leans a little further to keep it


def lean_of(left: np.ndarray, right: np.ndarray) -> float:
    """Which side a stereo sound is on: -1 all right, 0 the middle, 1 all left."""
    l, r = math.sqrt(float(np.mean(left ** 2))), math.sqrt(float(np.mean(right ** 2)))
    return (l - r) / (l + r) if l + r > QUIET else 0.0


class FeedbackLines:
    """Delay lines mixed into each other on every trip, with the highs dying first."""

    def __init__(self, sample_rate: int, delays, ring_seconds: float, loss: float, width: float = 1.0):
        """`delays` are in samples at 48 kHz, a power of two of them; `ring_seconds` is the time
        for the lows to fall 60 dB and `loss` the share of the highs each pass takes. `width` is
        how different the two ears are: 0 the same, 1 as different as the lines make them."""
        self._delays = np.array([int(round(d * sample_rate / 48000.0)) for d in delays])
        self._sample_rate = sample_rate
        self.set_ring(ring_seconds)
        # A Hadamard mix: every line passes an equal share to every other and no energy is made
        self._mix = hadamard(len(delays)) / math.sqrt(len(delays))
        self._loss = loss
        self._width = width
        self._size = 1 << int(math.ceil(math.log2(self._delays.max() * 2)))
        # Which lines each ear hears, and with what sign
        self._left = np.tile([1.0, -1.0], len(delays) // 2)
        self._right = np.tile([1.0, 1.0, -1.0, -1.0], len(delays) // 4)
        self.reset()

    def set_ring(self, ring_seconds: float) -> None:
        """Change how long the lows take to fall 60 dB; what is ringing carries on from where it is."""
        self._gain = 10.0 ** (-3.0 * self._delays / (self._sample_rate * ring_seconds))

    def set_width(self, width: float) -> None:
        """Change how different the two ears are."""
        self._width = width

    def reset(self) -> None:
        self._lines = np.zeros((len(self._delays), self._size))
        self._smooth = np.zeros(len(self._delays))
        self._write = 0
        self._quiet_for = 0
        self._lean = 0.0
        self.awake = False

    def process(self, into: np.ndarray, fed: bool, lean: float = 0.0):
        """The lines' answer to one buffer of what goes in, left and right. `fed` says whether
        anything worth hearing is going in, and `lean` which side it comes from (-1 right, 1 left);
        what rings on after it stays on that side."""
        frames = len(into)
        left, right = np.zeros(frames), np.zeros(frames)
        if not fed and not self.awake:
            return left, right
        rows = np.arange(len(self._delays))[:, None]
        step = int(self._delays.min())     # a chunk no longer than this reads only what is already written
        loudest = 0.0
        for start in range(0, frames, step):
            part = into[start:start + step]
            n = len(part)
            at = self._write + np.arange(n)
            back = self._lines[rows, (at[None, :] - self._delays[:, None]) % self._size]
            dulled, after = lfilter([1.0 - self._loss], [1.0, -self._loss], back, axis=1,
                                    zi=(self._loss * self._smooth)[:, None])
            self._smooth = after[:, 0] / self._loss
            fresh = self._mix @ (self._gain[:, None] * dulled) + part[None, :]
            self._lines[:, at % self._size] = fresh
            self._write = (self._write + n) % self._size
            left[start:start + n] = self._left @ back
            right[start:start + n] = self._right @ back
            loudest = max(loudest, float(np.abs(back).max()), float(np.abs(fresh).max()))
        # Asleep only once a whole trip round the longest line is quiet
        self._quiet_for = 0 if (fed or loudest > QUIET) else self._quiet_for + frames
        if self._quiet_for > 2 * self._delays.max():
            self.reset()
        else:
            self.awake = True
        middle, side = 0.5 * (left + right), 0.5 * self._width * (left - right)
        left, right = middle + side, middle - side
        aim = float(np.clip(lean, -1.0, 1.0)) if fed else self._lean
        reached = 0.6 * self._lean + 0.4 * aim
        across = np.clip(_LEAN_PUSH * np.linspace(self._lean, reached, frames), -0.8, 0.8)   # no step between buffers
        self._lean = reached if self.awake else 0.0
        return left * (1.0 + across), right * (1.0 - across)
