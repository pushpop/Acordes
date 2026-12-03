# ABOUTME: Tests how the PSTR piano (desktop) answers the speed of a key: a half press sits well below a full
# ABOUTME: one, and a slow strike also speaks more slowly, rounder and with less knock. Run: uv run python -m pytest tests/test_piano_touch.py -q
import numpy as np
import pytest

from music.piano_hammer import felt_cutoff, felt_slope, hammer_gain
from music.piano_seat import keybed_thump
from music.piano_strings import hammer_knock, strike_model
from tests.test_epiano_presets import engine_for, loudness, render

RATE = 48000


def db(x):
    return 20.0 * np.log10(x)


def felt(velocity):
    """Loudness of middle C on AP Grand Felt once its controls have settled, in decibels."""
    engine = engine_for("ap_grand_felt.json")
    engine._tine_variation = 0.0
    render(engine, 0.3)
    engine.note_on(60, velocity)
    return db(loudness(render(engine, 0.4), 0.0, 0.3))


def test_a_half_press_sits_well_below_a_full_one():
    full = felt(127)
    assert 16.0 < full - felt(64) < 21.0
    assert 26.0 < full - felt(20) < 40.0


def strike(velocity, note=60):
    return strike_model(note, velocity, 440.0 * 2 ** ((note - 69) / 12), 0.5, RATE,
                        np.random.default_rng(1), 0.0)


def test_a_slow_strike_speaks_much_more_slowly():
    assert strike(0.2).rise_tau[0] > 3.5 * strike(0.8).rise_tau[0]
    assert strike(0.5).rise_tau[0] > 2.4 * strike(1.0).rise_tau[0]
    assert strike(0.8).rise_tau[0] == pytest.approx(0.008 * 0.66)      # a firm blow starts as it always has
    assert strike(0.0, note=24).rise_tau[0] <= 0.045                   # and the bass never turns into a swell


def test_the_felt_keeps_changing_through_the_upper_half_of_the_keys():
    assert felt_cutoff(60, 0.8) == pytest.approx(6800.0, rel=0.02)
    assert felt_cutoff(60, 1.0) > 5.0 * felt_cutoff(60, 0.5)
    assert felt_slope(0.8) == pytest.approx(1.2)
    assert felt_slope(0.5) - felt_slope(1.0) > 0.25


@pytest.mark.parametrize("thud", [
    lambda v: hammer_knock(60, v, RATE, np.random.default_rng(2), 0.0),
    lambda v: keybed_thump(v, RATE),
])
def test_a_slow_key_knocks_far_less_than_it_sings(thud):
    softer_by = np.abs(thud(1.0)).max() / np.abs(thud(0.5)).max()
    assert db(softer_by) > db(hammer_gain(1.0) / hammer_gain(0.5)) + 10.0
