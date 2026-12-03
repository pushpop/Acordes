# ABOUTME: The body bloom of the PSTR piano: soundboard and case as one shared resonant space for the low and
# ABOUTME: middle range, which keeps ringing after the dampers have stopped the strings.
import numpy as np
from scipy.signal import butter, lfilter

from music.feedback_lines import QUIET, FeedbackLines

# Delay lines (samples at 48 kHz) whose echoes feed one another; no common factors, so the
# resonances crowd together and no note finds the body much louder than its neighbour
_DELAYS = (1031, 1153, 1277, 1327, 1447, 1523, 1663, 1801,
           1913, 2053, 2237, 2399, 2551, 2713, 2939, 3169)
_RING_SECONDS = 1.1            # time for the lows to fall 60 dB
_LOSS = 0.45                   # each pass loses this share of the highs, so they die sooner
_LOW_HZ, _HIGH_HZ = 55.0, 520.0   # what the bridge hands to the body
_LEVEL = 0.1                   # loudness of the bloom with Body at 0.5
_WIDTH = 0.5                   # narrow enough that no low note is thrown to the wrong side


class PianoBody:
    """The body of the instrument, driven by the piano's own sound."""

    def __init__(self, sample_rate: int):
        self._space = FeedbackLines(sample_rate, _DELAYS, _RING_SECONDS, _LOSS, _WIDTH)
        self._band = butter(2, [_LOW_HZ / (sample_rate / 2.0), _HIGH_HZ / (sample_rate / 2.0)], "bandpass")
        self.reset()

    @property
    def awake(self) -> bool:
        return self._space.awake

    def reset(self) -> None:
        self._space.reset()
        self._band_state = np.zeros(len(self._band[0]) - 1)

    def process(self, sound: np.ndarray, body: float, lean: float = 0.0):
        """The body's answer to one buffer of the piano, left and right; silence while it is still."""
        fed = bool(body > 0.0 and np.abs(sound).max() > QUIET)
        if not fed and not self.awake:
            silence = np.zeros(len(sound), dtype=np.float32)
            return silence, silence.copy()
        into, self._band_state = lfilter(*self._band, sound.astype(np.float64), zi=self._band_state)
        into *= _LEVEL * 2.0 * float(np.clip(body, 0.0, 1.0))
        left, right = self._space.process(into, fed, lean)
        if not self.awake:
            self._band_state[:] = 0.0
        return left.astype(np.float32), right.astype(np.float32)
