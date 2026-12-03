# ABOUTME: The felt damper of the PSTR piano: how a let-go string is stopped, softly at first and more slowly
# ABOUTME: on the long bass strings, and the faint brush of the felt landing on it.
import math

import numpy as np
from scipy.signal import butter, lfilter

_SETTLE_SECONDS = 0.04                # the felt takes about this long to sit firmly on the string
# How much longer than the Release setting says a string takes to stop, by MIDI note
_REGISTER_MIDI = np.array([21.0, 48.0, 60.0, 84.0, 108.0])
_REGISTER_SCALE = np.array([1.9, 1.45, 1.1, 0.75, 0.6])

_TOUCH_RATE = 48000
_TOUCH_SECONDS = 0.12
_TOUCH_PEAK_SECONDS = 0.015
_TOUCH_HZ = 420.0                     # felt on wire: a dull brush, nothing bright
_TOUCH_SEED = 1880


def damper_envelope(note: int, time_constant: float, times: np.ndarray) -> np.ndarray:
    """How much of a let-go string is left, `times` seconds after the key came up.

    The felt comes to rest over a few hundredths of a second, so the damping starts from
    nothing and builds to its full rate. `time_constant` is the one a middle string would
    have at that rate; the register stretches or shortens it.
    """
    tau = time_constant * float(np.interp(note, _REGISTER_MIDI, _REGISTER_SCALE))
    pressing = times - _SETTLE_SECONDS * (1.0 - np.exp(-times / _SETTLE_SECONDS))
    return np.exp(-pressing / tau)


def _touch_table() -> np.ndarray:
    t = np.arange(int(_TOUCH_SECONDS * _TOUCH_RATE)) / _TOUCH_RATE
    noise = np.random.default_rng(_TOUCH_SEED).uniform(-1.0, 1.0, len(t))
    b, a = butter(2, _TOUCH_HZ / (_TOUCH_RATE / 2.0))
    shape = (t / _TOUCH_PEAK_SECONDS) * np.exp(1.0 - t / _TOUCH_PEAK_SECONDS)
    touch = lfilter(b, a, noise) * shape * np.clip((_TOUCH_SECONDS - t) / 0.02, 0.0, 1.0)
    return (touch / np.abs(touch).max()).astype(np.float32)


_TOUCH = _touch_table()


def damper_touch(position: int, frame_count: int) -> np.ndarray:
    """One buffer of the brush, `position` samples after the key came up; its peak is 1."""
    out = np.zeros(frame_count, dtype=np.float32)
    part = _TOUCH[position:position + frame_count]
    out[:len(part)] = part
    return out
