# ABOUTME: Struck-string piano model for the PSTR wave: a few unison strings per note, a felt hammer that sets
# ABOUTME: the spectrum from touch, partials that decay on their own clocks, a damper and a soundboard.
import math
from dataclasses import dataclass
from typing import Optional, Tuple

import numpy as np

from music.piano_damper import damper_reach
from music.piano_hammer import felt_cutoff, felt_slope, hammer_gain, hammer_strength

_TRANSVERSE_MOST = 32             # partials of the string's sideways motion
MAX_PARTIALS = 41                  # and room for the longitudinal and phantom ones
_CONTROL_STEP = 32                 # samples between the points where the slow motion is worked out
_NYQUIST_SHARE = 0.45
_TARGET_RMS = 0.40                 # level of a note at its start, close to the other waves
# How fast the damper takes the second partial (the nth is (n-1) times faster), by MIDI note: higher up
# the partials go well ahead of the fundamental
_DAMPER_MIDI = np.array([60.0, 72.0])
_DAMPER_SECONDS = np.array([0.35, 0.22])
_KNOCK_SECONDS = 0.08

# Inharmonicity coefficient B by MIDI note; the middle of the range follows a recording of a piano, the
# bass the usual grand: lowest around C2 to C3, rising again on the short wound strings at the bottom
_B_MIDI = np.array([21, 36, 48, 60, 72, 84, 96, 108], dtype=np.float64)
_B_VALUES = np.array([4e-4, 1.1e-4, 1.2e-4, 2.9e-4, 1e-3, 3.5e-3, 8e-3, 1.5e-2])
# Seconds the fundamental takes to fall 60 dB when the key is held
_RING_MIDI = _B_MIDI
_RING_SECONDS = np.array([48.0, 32.0, 22.0, 14.0, 8.0, 4.5, 2.2, 1.1])
# Where along the string the hammer lands, as a fraction of its length
_STRIKE_MIDI = np.array([21.0, 60.0, 108.0])
_STRIKE_POINT = np.array([0.125, 0.115, 0.085])
_KNOCK_MIDI = np.array([21.0, 60.0, 108.0])
_KNOCK_HZ = np.array([55.0, 95.0, 150.0])
_KNOCK_SCALE = np.array([1.0, 0.8, 0.45])
# How long the lowest partial takes to build up after the blow (seconds), by MIDI note: the bridge and
# soundboard have to be set moving; the high keys speak at once
_RISE_MIDI = np.array([21.0, 60.0, 108.0])
_RISE_SECONDS = np.array([0.030, 0.008, 0.001])
_RISE_FOLLOW = 2.2                 # how much longer a note takes to speak as the key slows
_RISE_LONGEST = 0.045
# A string struck hard swings wide, which adds to its tension and raises its pitch; as the swing dies
# the pitch falls back. At the strongest blow it starts this much sharp (about 9 cents), a little
# less up the keyboard, and settles over about a second (measured on a grand: Chabassier et al. 2012)
_GLIDE_MAX = 0.0052
_GLIDE_MIDI = np.array([21.0, 60.0, 73.0, 91.0, 108.0])
_GLIDE_SCALE = np.array([1.0, 0.95, 0.9, 0.55, 0.35])
_GLIDE_SECONDS = 0.35
# Above this the partials are rounded off, by MIDI note: a high string's overtones are felt-dulled and
# lost in the air, and bare they sound glassy
_ROUND_MIDI = np.array([60.0, 84.0, 108.0])
_ROUND_HZ = np.array([14000.0, 9500.0, 7500.0])
_WOOD_HZ = np.array([350.0, 600.0, 1000.0])       # the soundboard's knock, by MIDI note 21, 60, 108
_WOOD_SCALE = np.array([0.3, 0.6, 1.0])
_UNISON_CENTS = {1: (0.0,), 2: (-0.5, 0.6), 3: (-0.7, 0.0, 0.8)}
_FAST_SHARE = {1: 0.0, 2: 0.22, 3: 0.3}
_POLARISATION_SHARE = 0.12
_POLARISATION_RING_RATIO = 3.0       # the other polarisation rings this many times longer
_POLARISATION_CENTS = 0.45
# Losses that grow with frequency, on top of the fundamental's own (per second, per Hz and per Hz
# squared): a partial dies by its pitch, not its number, rising from about 1 to 12 per second over
# 0 to 10 kHz on a C#5 (Chabassier et al. 2012) and fitted to a recording in the middle range
_LOSS_PER_HZ = 4e-4
_LOSS_PER_HZ2 = 8e-8
_FAST_RING_RATIO = 0.15            # the prompt sound fades in this share of the long ring

# A string also stretches along its length; struck hard, a thick one sounds at the sums of pairs of
# its partials ("phantom" partials): the strongest few of them, from the lowest partials
_PHANTOM_FROM = 8
# The string's own longitudinal vibration: a plain harmonic series starting about 14 times above the
# note (measured on a grand: D#1, C2, F3, C#5 in Chabassier et al. 2012). Its wave travels ten to
# twenty times faster than the sideways one, so it reaches the bridge first (the "precursor")
_LONG_MIDI = np.array([27.0, 36.0, 53.0, 73.0])
_LONG_RATIO = np.array([13.9, 12.8, 15.0, 13.9])
_LONG_MOST = 3
_LONG_LEVEL = 0.3
_LONG_RISE = 0.0005
_LONG_TAU = 0.12
_LONG_HIGHEST_HZ = 6000.0
_PHANTOM_MOST = 6
_PHANTOM_LEVEL = 0.35
_GLIDE_SETTLED = 1e-5              # radians a buffer: below this the pitch has settled

_STEPS = np.arange(_CONTROL_STEP)
_ALONG = (_STEPS / _CONTROL_STEP).astype(np.float32)     # how far into a stretch each sample is


@dataclass(frozen=True)
class StringStrike:
    """What one blow of the hammer set going."""
    freq_scale: np.ndarray       # partial frequencies, as multiples of the fundamental
    amps: np.ndarray             # strength of each partial at the start
    fast_tau: np.ndarray         # seconds (time constants) of the prompt and the long ring
    slow_tau: np.ndarray
    fast_share: np.ndarray       # how much of each partial is the prompt sound (the strings moving together)
    pol_share: float             # how much is the strings' other polarisation, which couples to the board weakly
    pol_tau: np.ndarray          # and so rings much longer
    pol_phase: np.ndarray
    string_cents: np.ndarray     # tuning of each unison string against the note
    string_weights: np.ndarray
    string_phase: np.ndarray     # (strings, partials) where each string's partial starts
    start_phase: np.ndarray      # where each partial's oscillator starts: a struck string leaves its rest point
    rise_tau: np.ndarray         # seconds each partial takes to build up
    glide: float                 # how far sharp the pitch starts (a fraction), settling over glide_tau seconds
    glide_tau: float
    strike_point: float
    pan: float                   # 0 left, 1 right: bass to the left, treble to the right
    stiffness: float = 0.0       # the inharmonicity coefficient B the partials were stretched with
    beat_scale: Optional[np.ndarray] = None   # how fast each partial's unison strings beat, against its pitch
    phantoms: int = 0            # the last this many partials are phantom ones (sums of pairs)
    longitudinal: int = 0        # and just before them this many are the string's longitudinal series
    damper_seconds: float = 0.35  # how fast the damper takes the second partial; infinite without a damper


def _damper_seconds(note: int) -> float:
    reach = damper_reach(note)
    return float(np.interp(note, _DAMPER_MIDI, _DAMPER_SECONDS)) / reach if reach > 0.0 else math.inf


def inharmonicity(note: int, stiffness: float = 0.5) -> float:
    """The inharmonicity coefficient B of a key's strings; the Stiffness knob (0.5 usual) scales it."""
    return float(np.interp(note, _B_MIDI, _B_VALUES)) * 2.0 ** ((stiffness - 0.5) * 4.0)


def string_count(note: int) -> int:
    """Strings struck together: one wound string in the deep bass, two below, three above."""
    return 1 if note < 30 else (2 if note < 46 else 3)


def body_gain(frequencies: np.ndarray) -> np.ndarray:
    """The soundboard: little below the lowest strings' reach, a few broad resonances, a soft top."""
    f = np.maximum(np.asarray(frequencies, dtype=np.float64), 1.0)
    thin = 1.0 / np.sqrt(1.0 + (80.0 / f) ** 4)
    octaves = np.log2(f)
    bumps = (1.0 + 0.35 * np.exp(-((octaves - math.log2(300.0)) ** 2) / (2 * 0.6 ** 2))
             + 0.25 * np.exp(-((octaves - math.log2(1200.0)) ** 2) / (2 * 0.5 ** 2))
             + 0.15 * np.exp(-((octaves - math.log2(3100.0)) ** 2) / (2 * 0.4 ** 2)))
    soft_top = 1.0 / np.sqrt(1.0 + (f / 9000.0) ** 2)
    return thin * bumps * soft_top


def strike_model(note: int, velocity: float, frequency: float, partial_decay: float,
                 sample_rate: int, rng: np.random.Generator, variation: float = 1.0,
                 hardness: float = 0.5, detune: float = 0.5, body: float = 0.5,
                 stiffness: float = 0.5, tune_cents: Optional[float] = None,
                 vel_depth: float = 1.0) -> StringStrike:
    """Work out one strike: strings, spectrum from the touch, and how each partial rings.

    The four voicing knobs run 0 to 1 and sound as before at 0.5: felt hardness, how far
    the unison strings are out of tune, how much the soundboard colours the tone, and
    how stiff the strings are (how far the partials stretch above exact multiples).
    `tune_cents` is where the key is tuned against equal temperament (see piano_tuning);
    without it the key is tuned as a tuner would, in equal temperament. `vel_depth` is how much
    the key's velocity sets the loudness (see piano_hammer).
    """
    velocity = float(np.clip(velocity, 0.0, 1.0))
    strings = string_count(note)
    jitter = lambda spread: 1.0 + spread * variation * rng.uniform(-1.0, 1.0)

    # Inharmonic partials below Nyquist
    if tune_cents is None:
        from music.piano_tuning import tuning_table
        tune_cents = float(tuning_table("tuner", "equal", 0, stiffness)[int(np.clip(note, 0, 127))])
    stiffness = inharmonicity(note, stiffness)
    n = np.arange(1, _TRANSVERSE_MOST + 1, dtype=np.float64)
    scale = n * np.sqrt(1.0 + stiffness * n * n)
    scale = scale * 2.0 ** (tune_cents / 1200.0)
    count = int(np.count_nonzero(frequency * scale < _NYQUIST_SHARE * sample_rate))
    count = max(1, count)
    n, scale = n[:count], scale[:count]
    hz = frequency * scale

    # Spectrum: the hammer's place on the string, the felt (softer playing is duller), the soundboard
    point = float(np.interp(note, _STRIKE_MIDI, _STRIKE_POINT)) * jitter(0.06)
    felt_hz = felt_cutoff(note, velocity) * 2.0 ** ((hardness - 0.5) * 3.0)
    amps = (np.abs(np.sin(math.pi * n * point)) / n ** 0.85
            / (1.0 + (hz / felt_hz) ** 2) ** felt_slope(velocity) * body_gain(hz) ** (2.0 * body))
    amps = amps / (1.0 + (hz / float(np.interp(note, _ROUND_MIDI, _ROUND_HZ))) ** 2)
    amps = amps * np.exp(0.12 * variation * rng.uniform(-1.0, 1.0, count))
    # A soft key is not only duller but far quieter
    touch = hammer_gain(velocity, vel_depth)
    amps *= touch * _TARGET_RMS * math.sqrt(2.0) / math.sqrt(float(np.sum(amps ** 2)) + 1e-12)
    keep = amps >= 0.01 * amps.max()
    last = int(np.nonzero(keep)[0][-1]) + 1
    n, scale, amps = n[:last], scale[:last], amps[:last]

    # Ring: the fundamental's own ring, and losses that climb with each partial's frequency; the
    # Partial Decay control sets how steeply, and a thick (wound bass) string loses its highs sooner
    ring = float(np.interp(note, _RING_MIDI, _RING_SECONDS)) * jitter(0.08)
    thick = float(np.clip((64.0 - note) / 36.0, 0.0, 1.0))
    steep = (0.1 + 1.9 * float(np.clip(partial_decay, 0.0, 1.0))) * (1.0 + thick)
    hz = frequency * scale
    loss = math.log(1000.0) / ring + steep * (_LOSS_PER_HZ * hz + _LOSS_PER_HZ2 * hz * hz)
    slow_tau = np.maximum(1.0 / loss, 0.06 / math.log(1000.0))
    fast_tau = slow_tau * _FAST_RING_RATIO
    pol_tau = slow_tau * _POLARISATION_RING_RATIO
    pol_phase = 2.0 * math.pi * rng.uniform(0.0, 1.0, last) * variation
    fast_share = np.full(last, _FAST_SHARE[strings])

    # Unison strings are never quite in tune, and start nearly together
    cents = (np.array(_UNISON_CENTS[strings]) + 0.8 * variation * rng.normal(size=strings) * (strings > 1)) * (2.0 * detune)
    weights = (1.0 + 0.15 * variation * rng.uniform(-1.0, 1.0, strings)) / math.sqrt(strings)
    phase = 1.2 * variation * rng.uniform(-1.0, 1.0, (strings, last))
    pan = 0.5 + 0.22 * float(np.clip((note - 60) / 36.0, -1.0, 1.0))
    start = -0.5 * math.pi + 1.0 * variation * rng.uniform(-1.0, 1.0, last)
    # A slow hammer stays on the string longer, so the note speaks more slowly
    rise = min(float(np.interp(note, _RISE_MIDI, _RISE_SECONDS)) * 0.66 * math.exp(_RISE_FOLLOW * (0.8 - velocity)),
               _RISE_LONGEST)
    rise_tau = rise / n ** 0.7
    glide = _GLIDE_MAX * float(np.interp(note, _GLIDE_MIDI, _GLIDE_SCALE)) * hammer_strength(velocity) ** 1.5
    # The bridge pulls the unison strings' higher partials towards each other, so they beat
    # more slowly than the strings' small mistuning alone would make them
    beat_scale = 1.0 / np.sqrt(n)

    # The longitudinal series of a thick string struck hard: it swings with the square of the blow
    long_count = 0
    long_level = _LONG_LEVEL * thick * hammer_strength(velocity) ** 1.5
    if long_level > 0.02:
        ratio = float(np.interp(note, _LONG_MIDI, _LONG_RATIO))
        series = ratio * np.arange(1, _LONG_MOST + 1)
        series = series[frequency * series < min(_LONG_HIGHEST_HZ, _NYQUIST_SHARE * sample_rate)]
        long_count = len(series)
    if long_count:
        order = np.arange(1, long_count + 1, dtype=np.float64)
        loudest = float(amps.max())
        scale = np.concatenate([scale, series])
        amps = np.concatenate([amps, long_level * loudest / order])
        long_tau = _LONG_TAU / order
        slow_tau = np.concatenate([slow_tau, long_tau])
        fast_tau = np.concatenate([fast_tau, long_tau * _FAST_RING_RATIO])
        pol_tau = np.concatenate([pol_tau, long_tau])
        fast_share = np.concatenate([fast_share, np.zeros(long_count)])
        pol_phase = np.concatenate([pol_phase, 2.0 * math.pi * rng.uniform(0.0, 1.0, long_count) * variation])
        phase = np.concatenate([phase, np.zeros((strings, long_count))], axis=1)
        start = np.concatenate([start, np.full(long_count, -0.5 * math.pi)])
        rise_tau = np.concatenate([rise_tau, np.full(long_count, _LONG_RISE)])
        beat_scale = np.concatenate([beat_scale, np.zeros(long_count)])

    # Phantom partials of a thick string struck hard, at sums of pairs of its sideways partials
    found = []
    level = _PHANTOM_LEVEL * thick * hammer_strength(velocity) ** 1.5
    if level > 0.02:
        top = min(_PHANTOM_FROM, last)
        for i in range(top):
            for j in range(i, top):
                total = scale[i] + scale[j]
                if (frequency * total < _NYQUIST_SHARE * sample_rate
                        and np.min(np.abs(scale - total)) > 1e-5):
                    found.append((amps[i] * amps[j], total, i, j))
        found = sorted(found, key=lambda f: -f[0])[:max(0, min(_PHANTOM_MOST, MAX_PARTIALS - len(scale)))]
    if found:
        loudest = float(amps.max())
        pair_tau = np.array([min(slow_tau[i], slow_tau[j]) * 0.5 for _, _, i, j in found])
        pair_n = np.array([float(i + j + 2) for _, _, i, j in found])
        scale = np.concatenate([scale, [f[1] for f in found]])
        amps = np.concatenate([amps, [level * f[0] / loudest for f in found]])
        slow_tau = np.concatenate([slow_tau, pair_tau])
        fast_tau = np.concatenate([fast_tau, pair_tau * _FAST_RING_RATIO])
        pol_tau = np.concatenate([pol_tau, pair_tau * _POLARISATION_RING_RATIO])
        fast_share = np.concatenate([fast_share, np.full(len(found), _FAST_SHARE[strings])])
        pol_phase = np.concatenate([pol_phase, 2.0 * math.pi * rng.uniform(0.0, 1.0, len(found)) * variation])
        phase = np.concatenate([phase, 1.2 * variation * rng.uniform(-1.0, 1.0, (strings, len(found)))], axis=1)
        start = np.concatenate([start, -0.5 * math.pi + variation * rng.uniform(-1.0, 1.0, len(found))])
        rise_tau = np.concatenate([rise_tau, rise / pair_n ** 0.7])
        beat_scale = np.concatenate([beat_scale, np.full(len(found), beat_scale[-1])])
    return StringStrike(scale, amps, fast_tau, slow_tau, fast_share, _POLARISATION_SHARE, pol_tau, pol_phase,
                        cents, weights, phase, start, rise_tau,
                        glide, _GLIDE_SECONDS, point, pan,
                        stiffness=stiffness, beat_scale=beat_scale, phantoms=len(found),
                        longitudinal=long_count, damper_seconds=_damper_seconds(note))


def hammer_knock(note: int, velocity: float, sample_rate: int, rng: np.random.Generator,
                 variation: float = 1.0, body: float = 0.5, vel_depth: float = 1.0) -> np.ndarray:
    """The felt landing on the strings and the key reaching its bed: a low thump and a dull burst."""
    velocity = float(np.clip(velocity, 0.0, 1.0))
    t = np.arange(int(_KNOCK_SECONDS * sample_rate)) / sample_rate
    hz = float(np.interp(note, _KNOCK_MIDI, _KNOCK_HZ)) * (1.0 + 0.1 * variation * rng.uniform(-1, 1))
    thump = np.sin(2.0 * math.pi * hz * t) * np.exp(-t / 0.012)
    cutoff = 700.0 + 2500.0 * velocity ** 2
    kernel = np.exp(-2.0 * math.pi * cutoff * np.arange(64) / sample_rate)
    noise = np.convolve(rng.standard_normal(len(t) + 63), kernel, mode="valid")[:len(t)]
    noise = noise / (np.abs(noise).max() + 1e-9) * np.exp(-t / 0.005)
    # The soundboard answering the felt: a short burst of wood around a few hundred hertz
    wood_hz = float(np.interp(note, _KNOCK_MIDI, _WOOD_HZ))
    wood = rng.standard_normal(len(t)) * np.exp(-t / 0.012) * np.cos(2.0 * math.pi * wood_hz * t)
    wood = wood / (np.abs(wood).max() + 1e-9) * float(np.interp(note, _KNOCK_MIDI, _WOOD_SCALE))
    sound = thump + 0.8 * noise + 3.0 * wood
    sound *= 1.0 - np.exp(-t / 0.0015)                          # starts from silence
    sound *= np.linspace(1.0, 0.0, len(t)) ** 0.25              # and ends there
    # The thud follows the blow, and falls away a little faster than the strings do
    loudest = (0.32 * hammer_gain(velocity, vel_depth) * hammer_strength(velocity) * float(np.interp(note, _KNOCK_MIDI, _KNOCK_SCALE))
               * (1.0 + 0.15 * variation * rng.uniform(-1, 1)) * (0.2 + 1.6 * body))
    return (sound * loudest / (np.abs(sound).max() + 1e-9)).astype(np.float32)


def _sum_partials(gain: np.ndarray, phases: np.ndarray, tables: "_Motion", gliding: Optional[np.ndarray],
                  frame_count: int) -> np.ndarray:
    """All partials added together, each turning at its own rate while its gain moves from point to point.

    Sample j of a stretch is where a partial stood at the start of the stretch, turned j samples
    further. So only those two small sets of turns are needed, and adding the partials up is two
    matrix products instead of an oscillator per partial and sample. What the pitch glide adds is
    known at every control point (`gliding`) and drawn straight in between, like the gain.
    """
    standing = tables.stretches * np.exp(1j * phases)[:, None]
    if gliding is None or np.abs(gliding[:, -1]).max() < _GLIDE_SETTLED:
        first, last = gain[:, :-1] * standing, gain[:, 1:] * standing
    else:
        carried = np.exp(1j * gliding)
        first, last = gain[:, :-1] * standing * carried[:, :-1], gain[:, 1:] * standing * carried[:, 1:]
    level = first.astype(np.complex64)
    slope = (last - first).astype(np.complex64)
    out = (level.T @ tables.within).real + (slope.T @ tables.within).real * _ALONG
    return out.reshape(-1)[:frame_count]


class _Motion:
    """What stays the same from one buffer of a note to the next, worked out once.

    Every decay and every beat is an exponential of the age, so its course across a buffer is one
    table made here, turned or scaled by a single value per partial wherever the buffer starts.
    """

    def __init__(self, model: StringStrike, frequency: float, frame_count: int, sample_rate: int):
        count = len(model.amps)
        self.key = (frequency, frame_count, sample_rate)
        self.nodes = -(-frame_count // _CONTROL_STEP) + 1
        self.local = np.arange(self.nodes) * _CONTROL_STEP / sample_rate
        self.samples = np.append(np.arange(self.nodes) * _CONTROL_STEP, frame_count) / sample_rate
        self.hz = frequency * model.freq_scale
        apart = self.hz[None, :] * (2.0 ** (model.string_cents / 1200.0) - 1.0)[:, None]     # (strings, partials)
        if model.beat_scale is not None:
            apart = apart * model.beat_scale[None, :]
        self.apart = 2.0 * math.pi * apart
        self.strings = model.string_weights[:, None, None] * np.exp(
            1j * (self.apart[:, :, None] * self.local[None, None, :] + model.string_phase[:, :, None]))
        self.other = 2.0 * math.pi * self.hz * (2.0 ** (_POLARISATION_CENTS / 1200.0) - 1.0)
        course = lambda tau: np.exp(-self.local[None, :] / tau[:, None])
        amps = model.amps[:, None]
        self.prompt = model.fast_share[:, None] * amps * course(model.fast_tau)
        self.slow = (1.0 - model.fast_share - model.pol_share)[:, None] * amps * course(model.slow_tau)
        self.polarised = (model.pol_share * amps * course(model.pol_tau)
                          * np.exp(1j * (self.other[:, None] * self.local[None, :] + model.pol_phase[:, None])))
        self.rise = course(model.rise_tau)
        self.damper = np.exp(-self.local[None, :] * np.arange(count)[:, None] / model.damper_seconds)
        self.increments = 2.0 * math.pi * self.hz / sample_rate
        self.stretches = np.exp(1j * self.increments[:, None] * (_CONTROL_STEP * np.arange(self.nodes - 1)))
        self.within = np.exp(1j * self.increments[:, None] * _STEPS[None, :]).astype(np.complex64)


def _motion(model: StringStrike, frequency: float, frame_count: int, sample_rate: int) -> _Motion:
    """The tables for this note at this pitch and buffer size, kept with the strike; a bent note remakes them."""
    known = model.__dict__.get("_tables")
    if known is None or known.key != (frequency, frame_count, sample_rate):
        known = _Motion(model, frequency, frame_count, sample_rate)
        object.__setattr__(model, "_tables", known)
    return known


def render_strings(model: StringStrike, frequency: float, age: float, frame_count: int,
                   sample_rate: int, phases: np.ndarray,
                   since_release: Optional[float] = None) -> Tuple[np.ndarray, np.ndarray]:
    """One buffer of the note, `age` seconds after the strike, and the phases to carry on from.

    Each partial is one oscillator. How loud it is (its two-stage ring) and how the unison
    strings beat against each other change slowly, so they are worked out every few samples
    and drawn straight in between. After the key is let go (`since_release` seconds ago) the
    damper takes the higher partials first.
    """
    count = len(model.amps)
    tables = _motion(model, frequency, frame_count, sample_rate)
    fallen = lambda tau: np.exp(-age / tau)[:, None]
    beating = (tables.strings * np.exp(1j * tables.apart * age)[:, :, None]).sum(axis=0)
    # The strings moving together lose their energy to the board fast and do not beat; what is left
    # is the strings pulling against each other, which beat, and the other polarisation, which lasts
    gain = (tables.prompt * fallen(model.fast_tau)
            + tables.slow * fallen(model.slow_tau) * beating
            + tables.polarised * (np.exp(-age / model.pol_tau + 1j * tables.other * age))[:, None])
    gain *= 1.0 - tables.rise * fallen(model.rise_tau)
    if since_release is not None:
        gain *= tables.damper * np.exp(-since_release * np.arange(count) / model.damper_seconds)[:, None]

    # How far the settling pitch has carried each partial on, at every control point and at the end
    gliding = None
    drift = 0.0
    if model.glide > 0.0:
        left = model.glide * model.glide_tau * math.exp(-age / model.glide_tau)
        lift = left * (1.0 - np.exp(-tables.samples / model.glide_tau))
        gliding = 2.0 * math.pi * tables.hz[:, None] * lift[None, :]
        drift = gliding[:, -1]
        gliding = gliding[:, :-1]
    signal = _sum_partials(gain, phases[:count], tables, gliding, frame_count)
    ahead = phases.copy()
    ahead[:count] = np.mod(phases[:count] + tables.increments * frame_count + drift, 2.0 * math.pi)
    return signal, ahead
