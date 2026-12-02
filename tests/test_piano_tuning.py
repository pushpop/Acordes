# ABOUTME: Tests the tuning of the PSTR piano's 88 keys: a tuner's stretched octaves or a measured Railsback
# ABOUTME: table, small fixed errors per key, and historical temperaments. Run: uv run python -m pytest tests/test_piano_tuning.py -q
import numpy as np
import pytest

from music.piano_strings import inharmonicity
from music.piano_tuning import TEMPERAMENTS, temperament_cents, tuning_table

KEYS = np.arange(21, 109)


def partial_hz(table, note, k, stiffness=0.5):
    """Where partial k of a key sounds, with its stiffness and its tuning."""
    b = inharmonicity(note, stiffness)
    return 440.0 * 2 ** ((note - 69) / 12) * 2 ** (table[note] / 1200) * k * np.sqrt(1 + b * k * k)


def cents_between(a, b):
    return 1200.0 * np.log2(a / b)


def test_the_table_covers_every_key_and_a4_stays_at_440():
    for mode in ("tuner", "railsback"):
        table = tuning_table(mode, "equal", 0)
        assert len(table) == 128
        assert table[69] == 0.0


def test_a_tuner_stretches_the_bass_flat_and_the_treble_sharp():
    table = tuning_table("tuner", "equal", 0)
    assert -45.0 < table[21] < -12.0
    assert 12.0 < table[108] < 50.0
    assert abs(table[60]) < 2.0
    smooth = np.convolve(table[KEYS], np.ones(7) / 7, mode="valid")
    assert np.all(np.diff(smooth) > -0.3)


def test_a_tuner_sets_the_upper_octaves_on_their_partials():
    # 4:2 just above the temperament octave, plain 2:1 in the high treble where the strings are stiff
    table = tuning_table("tuner", "equal", 0, irregular=False)
    for note in range(70, 85):
        assert abs(cents_between(partial_hz(table, note, 2), partial_hz(table, note - 12, 4))) < 0.3
    for note in range(85, 109):
        assert abs(cents_between(partial_hz(table, note, 1), partial_hz(table, note - 12, 2))) < 0.3


def test_the_deep_bass_is_tuned_on_wider_octaves():
    # Low down a tuner listens to the 6th partial against the 3rd of the octave above
    table = tuning_table("tuner", "equal", 0, irregular=False)
    for note in range(21, 38):
        assert abs(cents_between(partial_hz(table, note, 6), partial_hz(table, note + 12, 3))) < 0.3


def test_the_railsback_table_follows_the_measured_curve():
    table = tuning_table("railsback", "equal", 0, irregular=False)
    for note, cents in ((24, -28.0), (36, -10.0), (60, 0.0), (84, 8.0), (108, 35.0)):
        assert abs(table[note] - cents) < 1.0


def test_every_key_carries_a_small_fixed_error_like_a_real_tuning():
    plain = tuning_table("tuner", "equal", 0, irregular=False)
    real = tuning_table("tuner", "equal", 0)
    error = (real - plain)[KEYS]
    assert np.abs(error).max() < 2.5 and np.std(error) > 0.3
    assert np.array_equal(real, tuning_table("tuner", "equal", 0))       # the same piano every time


def test_the_stiffness_knob_sets_how_far_the_tuning_stretches():
    for mode in ("tuner", "railsback"):
        loose, usual, stiff = (tuning_table(mode, "equal", 0, stiffness=s, irregular=False)[108]
                               for s in (0.0, 0.5, 1.0))
        assert loose < 0.4 * usual < 0.4 * stiff


# ── Temperaments ─────────────────────────────────────────────────

def third(name, key, root):
    return 400.0 + temperament_cents(root + 4, name, key) - temperament_cents(root, name, key)


def test_equal_temperament_changes_nothing():
    assert all(temperament_cents(n, "equal", k) == 0.0 for n in range(48, 72) for k in range(12))


@pytest.mark.parametrize("name, cents", [("werckmeister3", 390.2), ("vallotti", 392.2),
                                         ("kirnberger3", 386.3), ("meantone", 386.3)])
def test_the_major_third_on_the_key_note_is_the_temperament_s_own(name, cents):
    assert third(name, 0, 60) == pytest.approx(cents, abs=0.2)


def test_the_key_moves_the_temperament():
    assert third("meantone", 0, 66) > 420.0                               # F# to A# is far out on C
    assert third("meantone", 6, 66) == pytest.approx(386.3, abs=0.2)      # and pure when built on F#


def test_a_stays_at_440_in_every_temperament_and_key():
    for name in TEMPERAMENTS:
        for key in range(12):
            assert temperament_cents(69, name, key) == 0.0
            assert tuning_table("tuner", name, key)[69] == 0.0


def test_a_temperament_is_added_to_the_stretch():
    plain = tuning_table("tuner", "equal", 0, irregular=False)
    werck = tuning_table("tuner", "werckmeister3", 0, irregular=False)
    for note in (40, 64, 88):
        assert werck[note] - plain[note] == pytest.approx(temperament_cents(note, "werckmeister3", 0), abs=1e-9)
