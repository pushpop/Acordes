# ABOUTME: Tests the PSTR hammer (desktop): one law from key velocity to hammer speed, loudness spread over
# ABOUTME: the keys, felt that hardens with speed, and no second velocity curve. Run: uv run python -m pytest tests/test_piano_hammer.py -q
import numpy as np
import pytest

from music.piano_hammer import (SOFTEST_SPEED, FASTEST_SPEED, felt_cutoff, felt_slope, hammer_gain,
                                hammer_speed, hammer_strength)
from music.synth_engine import SynthEngine
from tests.test_piano_string_wave import level, seconds, steady

RATE = 48000


def db(x):
    return 20.0 * np.log10(x)


def test_the_key_sets_the_hammer_s_speed_by_equal_ratios():
    assert hammer_speed(0.0) == pytest.approx(SOFTEST_SPEED)
    assert hammer_speed(1.0) == pytest.approx(FASTEST_SPEED)
    steps = [hammer_speed(v + 0.25) / hammer_speed(v) for v in (0.0, 0.25, 0.5, 0.75)]
    assert np.ptp(steps) < 1e-9
    assert hammer_strength(1.0) == pytest.approx(1.0) and 0.0 < hammer_strength(0.2) < 0.15


def test_the_loudness_falls_quickest_just_below_a_full_blow():
    levels = [db(hammer_gain(v / 4)) for v in range(5)]
    assert levels[-1] == pytest.approx(0.0)
    assert levels[0] == pytest.approx(-50.0)
    assert np.all(np.diff(levels) > 8.0)                   # every quarter of the keys still counts
    assert np.all(np.diff(np.diff(levels)) > 0.0)


def test_the_velocity_depth_scales_that_one_law():
    assert db(hammer_gain(0.0, 0.5)) == pytest.approx(-25.0)
    assert hammer_gain(0.1, 0.0) == pytest.approx(1.0)


def test_faster_felt_is_harder_and_more_so_up_the_keyboard():
    soft, usual, hard = (felt_cutoff(60, v) for v in (0.1, 0.8, 1.0))
    assert usual == pytest.approx(6800.0, rel=0.02)        # the voicing a firm blow has always had
    assert hard > 1.4 * usual > 1.4 * 4.0 * soft
    assert felt_cutoff(96, 1.0) / felt_cutoff(96, 0.3) > felt_cutoff(33, 1.0) / felt_cutoff(33, 0.3)
    assert felt_slope(0.8) == pytest.approx(1.2)
    assert felt_slope(0.0) > felt_slope(0.8) > felt_slope(1.0)


# ── In the engine ────────────────────────────────────────────────

def played(velocity, note=60, **settings):
    engine = steady(vel_depth=1.0, **settings)
    engine._piano_seat = engine._piano_body = None
    engine.note_on(note, velocity)
    return seconds(engine, 0.4)


def loudness(velocity, **settings):
    return db(level(played(velocity, **settings), 0.03, 0.35))


def test_the_whole_keyboard_range_spans_a_piano_s_dynamics():
    assert 45.0 < loudness(127) - loudness(1) < 62.0


def test_the_soft_half_of_the_keys_is_no_longer_flat():
    assert loudness(64) - loudness(20) > 11.0
    assert loudness(20) - loudness(1) > 5.0


def test_a_soft_touch_is_far_rounder_than_a_hard_one():
    def highs(velocity):
        part = played(velocity)[int(0.03 * RATE):int(0.35 * RATE)].mean(axis=1)
        power = np.abs(np.fft.rfft(part * np.hanning(len(part)))) ** 2
        return float(power[np.fft.rfftfreq(len(part), 1 / RATE) > 1200.0].sum() / power.sum())
    assert highs(127) > 6.0 * highs(20)


def test_the_arm_build_keeps_its_velocity_law(monkeypatch):
    monkeypatch.setattr(SynthEngine, "_IS_ARM", True)
    assert steady()._velocity_level(0.5, 1.0) == pytest.approx(0.15 + 0.85 * 0.5 ** 1.3)


def test_the_other_waves_keep_their_velocity_law():
    assert steady(waveform="sawtooth")._velocity_level(0.5, 1.0) == pytest.approx(0.15 + 0.85 * 0.5 ** 1.3)
    assert steady()._velocity_level(0.5, 1.0) == 1.0
