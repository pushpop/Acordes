# ABOUTME: Where the PSTR piano is heard from: close to the strings, at the player's seat (a spread blow, early
# ABOUTME: reflections for each ear, a small room, the thump of the keys on their bed) or further off in the room.
import functools
from typing import NamedTuple

import numpy as np
from scipy.signal import butter, lfilter

from music.feedback_lines import QUIET, FeedbackLines, lean_of
from music.piano_hammer import hammer_gain, hammer_strength

# All-pass delays (samples at 48 kHz): the parts of a two metre board are not all the same distance
# away, so a blow arrives smeared over a few thousandths of a second. Both ears hear it alike; the
# width of the piano is already in the notes, and what differs between the ears is what bounces back
_SPREAD = (37, 89, 151)
_SPREAD_GAIN = 0.45
# Early reflections per ear, (seconds after the direct sound, strength): keybed, music desk and lid,
# floor, then the nearer walls
_REFLECTIONS = (((0.0009, 0.15), (0.0027, -0.12), (0.0063, 0.10), (0.0117, -0.08), (0.0191, 0.065), (0.0269, -0.05)),
                ((0.0013, 0.135), (0.0034, 0.11), (0.0071, -0.095), (0.0139, 0.075), (0.0223, -0.065), (0.0313, 0.045)))
_REFLECTION_HZ = 4500.0              # what bounces back is duller than what comes straight
_AIR_HZ = 6000.0                     # above this the player, off the strings' axis, hears a little less
_AIR_SHARE = 0.32                    # how much of that top is lost
_ROOM_DELAYS = (1423, 1759, 2081, 2467, 2819, 3217, 3623, 4051)
_ROOM_LOSS = 0.5
_ROOM_LOW_HZ, _ROOM_HIGH_HZ = 120.0, 5000.0
_ROOM_WIDTH = 0.7


class _Place(NamedTuple):
    seated: float         # 0 the bare piano, 1 what arrives through the air
    direct: float         # strength of the sound that comes straight
    reflections: float    # the early reflections, against those at the seat
    room: float           # how much goes into the room
    air: float            # share of the far top that is lost
    ring: float           # seconds the room takes to fall 60 dB
    thump: float          # the keybed, against how the player hears it


_PLACES = {
    "close": _Place(0.0, 0.93, 1.0, 0.0, 0.32, 0.55, 0.0),
    "player": _Place(1.0, 0.93, 1.0, 0.035, 0.32, 0.55, 1.0),    # direct: about as loud as the bare piano
    "room": _Place(1.0, 0.66, 1.4, 0.06, 0.5, 1.2, 0.35),
}
# Names shown on the Synth screen
LISTENS = {"close": "Close", "player": "Player", "room": "Room"}

_THUMP_SECONDS = 0.08
_THUMP_HZ = 105.0
_THUMP_LEVEL = 0.07                  # peak at the hardest blow
_THUMP_SEED = 1881


class PlayerSeat:
    """One stage for the whole instrument, between the piano and the listener."""

    def __init__(self, sample_rate: int):
        scale = sample_rate / 48000.0
        nyquist = sample_rate / 2.0
        self._spread = []
        for delay in _SPREAD:
            n = int(round(delay * scale))
            b, a = np.zeros(n + 1), np.zeros(n + 1)
            b[0], b[n], a[0], a[n] = _SPREAD_GAIN, 1.0, 1.0, _SPREAD_GAIN
            self._spread.append((b, a))
        self._taps = [[(int(round(seconds * sample_rate)), gain) for seconds, gain in ear] for ear in _REFLECTIONS]
        self._longest = max(delay for ear in self._taps for delay, _ in ear)
        self._dull = butter(1, _REFLECTION_HZ / nyquist)
        self._air = butter(1, _AIR_HZ / nyquist, "highpass")
        self._room_band = butter(1, [_ROOM_LOW_HZ / nyquist, _ROOM_HIGH_HZ / nyquist], "bandpass")
        self.position = "player"
        self._room = FeedbackLines(sample_rate, _ROOM_DELAYS, _PLACES[self.position].ring, _ROOM_LOSS,
                                   _ROOM_WIDTH)
        self._now = _PLACES[self.position]         # moves to the chosen place over one buffer
        self.awake = False
        self.reset()

    @property
    def thump(self) -> float:
        """How strongly the keybed is heard from the chosen place."""
        return _PLACES[self.position].thump

    def set_position(self, position: str) -> None:
        self.position = position if position in _PLACES else "player"
        self._room.set_ring(_PLACES[self.position].ring)
        if not self.awake:
            self._now = _PLACES[self.position]

    def reset(self) -> None:
        self._spread_state = [[np.zeros(len(a) - 1) for _, a in self._spread] for _ in range(2)]
        self._past = [np.zeros(self._longest) for _ in self._taps]
        self._dull_state = [np.zeros(1), np.zeros(1)]
        self._air_state = [np.zeros(1), np.zeros(1)]
        self._room_state = np.zeros(len(self._room_band[0]) - 1)
        self._room.reset()
        self._quiet_for = 0
        self._now = _PLACES[self.position]
        self.awake = False

    def process(self, left: np.ndarray, right: np.ndarray):
        """One buffer of the piano's two sides as they reach the two ears from the chosen place."""
        frames = len(left)
        aim = _PLACES[self.position]
        fed = bool(max(np.abs(left).max(), np.abs(right).max()) > QUIET)
        close = aim.seated == 0.0 and self._now.seated == 0.0
        if not self.awake and (close or not fed):
            self._now = aim
            if close:
                return left.copy(), right.copy()
            silence = np.zeros(frames, dtype=np.float32)
            return silence, silence.copy()
        # Every strength glides from where it was to where it is wanted: moving never clicks
        glide = {name: np.linspace(was, will, frames + 1)[1:]
                 for name, was, will in zip(_Place._fields, self._now, aim)}
        self._now = aim
        ears = []
        for ear, sound in enumerate((left, right)):
            bare = sound.astype(np.float64)
            if close:
                ears.append(bare)
                continue
            direct = bare
            for stage, (b, a) in enumerate(self._spread):
                direct, self._spread_state[ear][stage] = lfilter(b, a, direct, zi=self._spread_state[ear][stage])
            top, self._air_state[ear] = lfilter(*self._air, direct, zi=self._air_state[ear])
            direct = direct - glide["air"] * top
            dull, self._dull_state[ear] = lfilter(*self._dull, bare, zi=self._dull_state[ear])
            line = np.concatenate([self._past[ear], dull])
            bounced = np.zeros(frames)
            for delay, gain in self._taps[ear]:
                bounced += gain * line[self._longest - delay:self._longest - delay + frames]
            self._past[ear] = line[-self._longest:]
            seated = glide["direct"] * (direct + glide["reflections"] * bounced)
            ears.append(bare + glide["seated"] * (seated - bare))
        into, self._room_state = lfilter(*self._room_band, 0.5 * (left + right).astype(np.float64),
                                         zi=self._room_state)
        entering = bool(fed and not close and aim.room > 0.0)
        room_left, room_right = self._room.process(into * glide["room"], entering, lean_of(left, right))
        out_left, out_right = ears[0] + room_left, ears[1] + room_right
        if close:
            # Only the room's last sound is left; once it has gone the piano passes untouched
            if not self._room.awake:
                self.reset()
            else:
                self.awake = True
        else:
            loudest = max(np.abs(out_left).max(), np.abs(out_right).max())
            self._quiet_for = 0 if (fed or loudest > QUIET) else self._quiet_for + frames
            if self._quiet_for > self._longest and not self._room.awake:
                self.reset()
            else:
                self.awake = True
        return out_left.astype(np.float32), out_right.astype(np.float32)


def keybed_thump(velocity: float, sample_rate: int, vel_depth: float = 1.0) -> np.ndarray:
    """The key coming to rest on its bed, close to the player: a short, low, wooden thud."""
    velocity = float(np.clip(velocity, 0.0, 1.0))
    loudest = _THUMP_LEVEL * hammer_gain(velocity, vel_depth) * hammer_strength(velocity) ** 0.6
    return (_thud_shape(sample_rate) * loudest).astype(np.float32)


@functools.lru_cache(maxsize=4)
def _thud_shape(sample_rate: int) -> np.ndarray:
    """The thud at full scale: every key lands the same way, only harder or softer."""
    t = np.arange(int(_THUMP_SECONDS * sample_rate)) / sample_rate
    noise = np.random.default_rng(_THUMP_SEED).uniform(-1.0, 1.0, len(t))
    b, a = butter(2, 220.0 / (sample_rate / 2.0))
    wood = lfilter(b, a, noise)
    thud = np.sin(2.0 * np.pi * _THUMP_HZ * t) + 1.5 * wood / np.abs(wood).max()
    shape = np.minimum(t / 0.004, 1.0) * np.exp(-t / 0.014) * np.clip((_THUMP_SECONDS - t) / 0.01, 0.0, 1.0)
    thud = thud * shape
    thud /= np.abs(thud).max()
    thud.setflags(write=False)
    return thud
