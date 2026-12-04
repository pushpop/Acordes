# ABOUTME: The soundboard of the PSTR piano: one fixed set of board resonances, rung by the hammer's pulse
# ABOUTME: through one of two bridges. They colour the attack (most of all in the treble) and die before the strings.
import math

import numpy as np

from music.piano_hammer import hammer_gain
from music.piano_map import FIRST_LONG_BRIDGE_KEY, on_bass_bridge

_MODES = 40
_LOWEST_HZ, _HIGHEST_HZ = 60.0, 2000.0
# Time constants of the modes: the low ones are lightly damped, the high ones die fast
_TAU_LOW, _TAU_HIGH = 0.12, 0.025
_SECONDS = 0.8                    # long enough for the slowest mode to be gone
# How long the hammer stays on the string (seconds) by MIDI note; a harder blow is shorter
_CONTACT_MIDI = np.array([21.0, 60.0, 108.0])
_CONTACT_SECONDS = np.array([0.004, 0.002, 0.0007])
_LEVEL = 0.15                     # a moderate blow with Body at 0.5 rings the board this loud
_SEED = 1879                      # the board is the same instrument every time
# The short bass bridge sits near the rim, where the board moves its lowest modes less freely
_RIM_SHARE, _RIM_FREE_HZ = 0.5, 300.0


class Soundboard:
    """A board's resonances, worked out once, and how each strike rings them."""

    def __init__(self, sample_rate: int):
        rng = np.random.default_rng(_SEED)
        spacing = (math.log(_HIGHEST_HZ) - math.log(_LOWEST_HZ)) / (_MODES - 1)
        logs = math.log(_LOWEST_HZ) + spacing * (np.arange(_MODES) + 0.35 * rng.uniform(-1.0, 1.0, _MODES))
        self.freqs = np.sort(np.clip(np.exp(logs), _LOWEST_HZ, _HIGHEST_HZ))
        where = (np.log(self.freqs) - math.log(_LOWEST_HZ)) / (math.log(_HIGHEST_HZ) - math.log(_LOWEST_HZ))
        self.taus = _TAU_LOW * (_TAU_HIGH / _TAU_LOW) ** where
        self._weight = np.exp(0.3 * rng.uniform(-1.0, 1.0, _MODES))     # no two modes radiate alike
        self._shape_phase = rng.uniform(0.0, math.pi, _MODES)
        self._bass_shape_phase = rng.uniform(0.0, math.pi, _MODES)
        self._rim = np.interp(self.freqs, [_LOWEST_HZ, _RIM_FREE_HZ], [_RIM_SHARE, 1.0])
        t = np.arange(int(_SECONDS * sample_rate)) / sample_rate
        # Each mode starts from rest (a sine) and dies away on its own clock
        self._table = (np.sin(2.0 * math.pi * self.freqs[:, None] * t[None, :])
                       * np.exp(-t[None, :] / self.taus[:, None])).astype(np.float32)

    def strike(self, note: int, velocity: float, body: float, vel_depth: float = 1.0) -> np.ndarray:
        """How strongly one blow rings each mode.

        The hammer's pulse is shorter (so reaches higher modes) on a harder blow and in the
        treble; each note meets the board at its own place on its bridge, where some modes
        move a lot and others hardly at all.
        """
        velocity = float(np.clip(velocity, 0.0, 1.0))
        contact = float(np.interp(note, _CONTACT_MIDI, _CONTACT_SECONDS)) * (1.6 - 0.9 * velocity)
        pulse = 1.0 / np.sqrt(1.0 + (self.freqs * contact * 1.3) ** 4)
        bass = on_bass_bridge(note)
        first, last, phase = ((21, FIRST_LONG_BRIDGE_KEY - 1, self._bass_shape_phase) if bass
                              else (FIRST_LONG_BRIDGE_KEY, 108, self._shape_phase))
        # Along a bridge, in proportion to its share of the keyboard
        place = 0.08 + float(np.clip((note - first) / 87.0, 0.0, (last - first) / 87.0)) * 0.84
        shape = 0.35 + 0.65 * np.abs(np.sin(math.pi * (np.arange(_MODES) + 1) * place * 1.7 + phase))
        amps = self._weight * pulse * shape * (self._rim if bass else 1.0)
        touch = hammer_gain(velocity, vel_depth)
        return (amps / np.sqrt(np.sum(amps ** 2)) * _LEVEL * touch * (0.1 + 1.8 * body)).astype(np.float32)

    def render(self, amps: np.ndarray, position: int, frame_count: int) -> np.ndarray:
        """One buffer of the board's ringing, `position` samples after the blow."""
        out = np.zeros(frame_count, dtype=np.float32)
        length = self._table.shape[1]
        if position >= length:
            return out
        part = self._table[:, position:position + frame_count]
        out[:part.shape[1]] = amps @ part
        return out

    @property
    def length(self) -> int:
        return self._table.shape[1]
