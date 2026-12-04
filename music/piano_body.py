# ABOUTME: The body bloom of the PSTR piano: soundboard and case as one shared resonant space for the low and
# ABOUTME: middle range ringing on after the dampers, and above it the board's shorter, fainter halo.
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

# The halo: what the thin parts of the board and the open top strings still say after a high note is
# damped. Its lines are no shorter than a usual buffer, so it costs one pass a buffer
_HALO_DELAYS = (491, 569, 631, 709, 797, 877, 967, 1061)
_HALO_RING_SECONDS = 0.7
_HALO_LOSS = 0.2
_HALO_LOW_HZ, _HALO_HIGH_HZ = 520.0, 4200.0
_HALO_LEVEL = 0.045            # loudness with Body at 0.5
_HALO_WIDTH = 0.65


class PianoBody:
    """The body of the instrument, driven by the piano's own sound."""

    def __init__(self, sample_rate: int):
        self._space = FeedbackLines(sample_rate, _DELAYS, _RING_SECONDS, _LOSS, _WIDTH)
        self._band = butter(2, [_LOW_HZ / (sample_rate / 2.0), _HIGH_HZ / (sample_rate / 2.0)], "bandpass")
        self._halo = FeedbackLines(sample_rate, _HALO_DELAYS, _HALO_RING_SECONDS, _HALO_LOSS, _HALO_WIDTH)
        self._halo_band = butter(2, [_HALO_LOW_HZ / (sample_rate / 2.0), _HALO_HIGH_HZ / (sample_rate / 2.0)],
                                 "bandpass")
        self._halo_level = _HALO_LEVEL
        self.reset()

    @property
    def awake(self) -> bool:
        return self._space.awake or self._halo.awake

    def reset(self) -> None:
        self._space.reset()
        self._halo.reset()
        self._band_state = np.zeros(len(self._band[0]) - 1)
        self._halo_state = np.zeros(len(self._halo_band[0]) - 1)

    def process(self, sound: np.ndarray, body: float, lean: float = 0.0):
        """The body's answer to one buffer of the piano, left and right; silence while it is still."""
        fed = bool(body > 0.0 and np.abs(sound).max() > QUIET)
        if not fed and not self.awake:
            silence = np.zeros(len(sound), dtype=np.float32)
            return silence, silence.copy()
        heard = sound.astype(np.float64)
        amount = 2.0 * float(np.clip(body, 0.0, 1.0))
        into, self._band_state = lfilter(*self._band, heard, zi=self._band_state)
        left, right = self._space.process(into * _LEVEL * amount, fed, lean)
        high, self._halo_state = lfilter(*self._halo_band, heard, zi=self._halo_state)
        halo_left, halo_right = self._halo.process(high * self._halo_level * amount, fed, lean)
        left += halo_left
        right += halo_right
        if not self.awake:
            self._band_state[:] = 0.0
            self._halo_state[:] = 0.0
        return left.astype(np.float32), right.astype(np.float32)
