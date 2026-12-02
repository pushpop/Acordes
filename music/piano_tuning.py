# ABOUTME: Tuning of the PSTR piano's 88 keys: stretched octaves as a tuner sets them on stiff strings, or a
# ABOUTME: measured Railsback curve, with small fixed errors per key and a choice of historical temperaments.
import functools
import math

import numpy as np

LOWEST_KEY, HIGHEST_KEY = 21, 108
_A4 = 69

# Names shown on the Synth screen
TEMPERAMENTS = {
    "equal": "Equal",
    "werckmeister3": "Werck III",
    "vallotti": "Vallotti",
    "kirnberger3": "Kirnb III",
    "meantone": "Meantone",
}
TUNINGS = {"tuner": "Tuner", "railsback": "Railsback"}
KEY_NAMES = ("C", "C#", "D", "Eb", "E", "F", "F#", "G", "G#", "A", "Bb", "B")

# Each pitch class against equal temperament in cents, with the key note on C. The fifths are
# tempered by fractions of the Pythagorean (PC) or syntonic (SC) comma
_TEMPERAMENT_CENTS = {
    "equal": np.zeros(12),
    # 1/4 PC on C-G, G-D, D-A and B-F#, the other fifths pure
    "werckmeister3": np.array([0.0, -9.775, -7.820, -5.865, -9.775, -1.955,
                               -11.730, -3.910, -7.820, -11.730, -3.910, -7.820]),
    # 1/6 PC on F-C-G-D-A-E-B, the other fifths pure
    "vallotti": np.array([0.0, -5.865, -3.910, -1.955, -7.820, 1.955,
                          -7.820, -1.955, -3.910, -5.865, 0.0, -9.775]),
    # 1/4 SC on C-G-D-A-E, a pure C-E third, the rest pure but for a schisma
    "kirnberger3": np.array([0.0, -9.775, -6.843, -5.865, -13.686, -1.955,
                             -9.775, -3.422, -7.820, -10.265, -3.910, -11.731]),
    # 1/4 SC on every fifth from Eb to G#: pure major thirds in the near keys, a wolf on G#-Eb
    "meantone": np.array([0.0, -23.950, -6.843, 10.265, -13.686, 3.422,
                          -20.529, -3.422, -27.372, -10.265, 6.843, -17.108]),
}

# The Railsback curve: how far a well-tuned grand sits from equal temperament, by MIDI note
_RAILSBACK_MIDI = np.array([21.0, 24.0, 36.0, 48.0, 60.0, 72.0, 84.0, 96.0, 108.0])
_RAILSBACK_CENTS = np.array([-34.0, -28.0, -10.0, -3.0, 0.0, 2.0, 8.0, 19.0, 35.0])

# The partials a tuner listens to when setting an octave from the one already tuned:
# (partial of the key being tuned, partial of the key it is tuned to)
_UP_WIDE_TO = 84           # above A4 up to here 4:2 octaves, then plain 2:1 (the strings stiffen fast)
_DOWN_PLAIN_TO = 50        # below A3 down to here 2:1, then 4:2,
_DOWN_SIXTH_BELOW = 38     # and below here 6:3

_ERROR_SPREAD = 0.7        # cents: how far a real tuning wanders from its plan, key by key
_ERROR_MOST = 2.2
_ERROR_SEED = 88


def temperament_cents(note: int, temperament: str, key: int) -> float:
    """How far a note sits from equal temperament in a temperament built on `key` (0 = C).

    The whole temperament is moved so that A stays where it is: A4 is always 440 Hz.
    """
    offsets = _TEMPERAMENT_CENTS.get(temperament, _TEMPERAMENT_CENTS["equal"])
    of = lambda n: float(offsets[(n - key) % 12])
    return of(note) - of(_A4)


def _inharmonicity(note: int, stiffness: float) -> float:
    from music.piano_strings import inharmonicity
    return inharmonicity(note, stiffness)


def _matched(cents_of_other: float, note: int, other: int, mine: int, theirs: int, stiffness: float) -> float:
    """Cents for `note` so that its partial `mine` sounds with partial `theirs` of `other`."""
    b, b_other = _inharmonicity(note, stiffness), _inharmonicity(other, stiffness)
    ratio = (theirs * math.sqrt(1.0 + b_other * theirs * theirs)
             / (mine * math.sqrt(1.0 + b * mine * mine)))
    equal = 2.0 ** ((other - note) / 12.0)
    return cents_of_other + 1200.0 * math.log2(equal * ratio)


def _tuner_stretch(stiffness: float) -> np.ndarray:
    cents = np.zeros(128)
    # The temperament octave, A3 to A4, is set by beats of fifths and fourths: close to the plan
    for note in range(_A4 + 1, HIGHEST_KEY + 1):
        if note <= _UP_WIDE_TO:
            cents[note] = _matched(cents[note - 12], note, note - 12, 2, 4, stiffness)
        else:
            cents[note] = _matched(cents[note - 12], note, note - 12, 1, 2, stiffness)
    for note in range(_A4 - 13, LOWEST_KEY - 1, -1):
        if note >= _DOWN_PLAIN_TO:
            cents[note] = _matched(cents[note + 12], note, note + 12, 2, 1, stiffness)
        elif note >= _DOWN_SIXTH_BELOW:
            cents[note] = _matched(cents[note + 12], note, note + 12, 4, 2, stiffness)
        else:
            cents[note] = _matched(cents[note + 12], note, note + 12, 6, 3, stiffness)
    return cents


def _railsback_stretch(stiffness: float) -> np.ndarray:
    notes = np.arange(128, dtype=np.float64)
    return np.interp(notes, _RAILSBACK_MIDI, _RAILSBACK_CENTS) * 2.0 * float(np.clip(stiffness, 0.0, 1.0))


@functools.lru_cache(maxsize=64)
def _table(mode: str, temperament: str, key: int, stiffness: float, irregular: bool) -> np.ndarray:
    stretch = _railsback_stretch(stiffness) if mode == "railsback" else _tuner_stretch(stiffness)
    # Keys off the keyboard follow the nearest key on it
    stretch[:LOWEST_KEY] = stretch[LOWEST_KEY]
    stretch[HIGHEST_KEY + 1:] = stretch[HIGHEST_KEY]
    temper = np.array([temperament_cents(n, temperament, key) for n in range(128)])
    table = stretch + temper
    if irregular:
        rng = np.random.default_rng(_ERROR_SEED)
        error = np.clip(rng.normal(0.0, _ERROR_SPREAD, 128), -_ERROR_MOST, _ERROR_MOST)
        error[_A4] = 0.0                        # the fork it was all tuned from
        table = table + error
    table[_A4] = 0.0
    table.setflags(write=False)
    return table


def tuning_table(mode: str, temperament: str, key: int, stiffness: float = 0.5,
                 irregular: bool = True) -> np.ndarray:
    """Cents from equal temperament for every MIDI note (0 to 127), A4 kept at 440 Hz.

    mode "tuner" works the stretch out as a tuner does, octave by octave from the A4 fork, on
    the partials of our own strings (the Stiffness knob sets how stiff they are); "railsback"
    follows a measured curve, scaled by the same knob. `irregular` adds the small fixed error
    every real tuning has, the same for each key every time.
    """
    return _table(mode, temperament, int(key) % 12, round(float(stiffness), 3), bool(irregular))
