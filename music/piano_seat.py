# ABOUTME: The PSTR piano as the player hears it: the sound of a large board arriving spread out, softened at the
# ABOUTME: top, with early reflections for each ear, a small room, and the thump of the keys on their bed.
import numpy as np
from scipy.signal import butter, lfilter

from music.feedback_lines import QUIET, FeedbackLines, lean_of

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
_ROOM_SECONDS = 0.55                 # time for the room to fall 60 dB
_ROOM_LOSS = 0.5
_ROOM_LOW_HZ, _ROOM_HIGH_HZ = 120.0, 5000.0
_ROOM_LEVEL = 0.035
_ROOM_WIDTH = 0.7
_DRY = 0.93                          # keeps the whole about as loud as the bare piano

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
        self._room = FeedbackLines(sample_rate, _ROOM_DELAYS, _ROOM_SECONDS, _ROOM_LOSS, _ROOM_WIDTH)
        self.reset()

    def reset(self) -> None:
        self._spread_state = [[np.zeros(len(a) - 1) for _, a in self._spread] for _ in range(2)]
        self._past = [np.zeros(self._longest) for _ in self._taps]
        self._dull_state = [np.zeros(1), np.zeros(1)]
        self._air_state = [np.zeros(1), np.zeros(1)]
        self._room_state = np.zeros(len(self._room_band[0]) - 1)
        self._room.reset()
        self._quiet_for = 0
        self.awake = False

    def process(self, left: np.ndarray, right: np.ndarray):
        """One buffer of the piano's two sides as they reach the player's two ears."""
        frames = len(left)
        fed = bool(max(np.abs(left).max(), np.abs(right).max()) > QUIET)
        if not fed and not self.awake:
            silence = np.zeros(frames, dtype=np.float32)
            return silence, silence.copy()
        ears = []
        for ear, sound in enumerate((left, right)):
            direct = sound.astype(np.float64)
            for stage, (b, a) in enumerate(self._spread):
                direct, self._spread_state[ear][stage] = lfilter(b, a, direct, zi=self._spread_state[ear][stage])
            top, self._air_state[ear] = lfilter(*self._air, direct, zi=self._air_state[ear])
            direct = direct - _AIR_SHARE * top
            dull, self._dull_state[ear] = lfilter(*self._dull, sound.astype(np.float64), zi=self._dull_state[ear])
            line = np.concatenate([self._past[ear], dull])
            for delay, gain in self._taps[ear]:
                direct += gain * line[self._longest - delay:self._longest - delay + frames]
            self._past[ear] = line[-self._longest:]
            ears.append(_DRY * direct)
        into, self._room_state = lfilter(*self._room_band, 0.5 * (left + right).astype(np.float64),
                                         zi=self._room_state)
        room_left, room_right = self._room.process(into * _ROOM_LEVEL, fed, lean_of(left, right))
        out_left, out_right = ears[0] + room_left, ears[1] + room_right
        loudest = max(np.abs(out_left).max(), np.abs(out_right).max())
        self._quiet_for = 0 if (fed or loudest > QUIET) else self._quiet_for + frames
        if self._quiet_for > self._longest and not self._room.awake:
            self.reset()
        else:
            self.awake = True
        return out_left.astype(np.float32), out_right.astype(np.float32)


def keybed_thump(velocity: float, sample_rate: int) -> np.ndarray:
    """The key coming to rest on its bed, close to the player: a short, low, wooden thud."""
    velocity = float(np.clip(velocity, 0.0, 1.0))
    t = np.arange(int(_THUMP_SECONDS * sample_rate)) / sample_rate
    noise = np.random.default_rng(_THUMP_SEED).uniform(-1.0, 1.0, len(t))
    b, a = butter(2, 220.0 / (sample_rate / 2.0))
    wood = lfilter(b, a, noise)
    thud = np.sin(2.0 * np.pi * _THUMP_HZ * t) + 1.5 * wood / np.abs(wood).max()
    shape = np.minimum(t / 0.004, 1.0) * np.exp(-t / 0.014) * np.clip((_THUMP_SECONDS - t) / 0.01, 0.0, 1.0)
    thud = thud * shape
    return (thud / np.abs(thud).max() * _THUMP_LEVEL * velocity ** 1.6).astype(np.float32)
