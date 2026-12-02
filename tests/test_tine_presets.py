# ABOUTME: Tests the character of each "tine" electric piano preset, and that they respect the tine's fixed controls.
# ABOUTME: Run with: uv run python -m pytest tests/test_tine_presets.py -q
import numpy as np
import pytest

from music.tine_beam import tine_geometry
from music.tine_rules import TINE_FIXED, TINE_HPF_MAX
from tests.test_epiano_presets import RATE, brightness, engine_for, loudness, render, stored, tremolo_depth
from tests.test_tine_waveform import TINE_PRESETS, decibels, frequency

NEW = {
    "ep_tine_stage.json": "EP Tine Stage",
    "ep_tine_suitcase.json": "EP Tine Suitcase",
    "ep_tine_ballad.json": "EP Tine Ballad",
    "ep_tine_funk.json": "EP Tine Funk",
    "ep_tine_bell.json": "EP Tine Bell",
}


def steady(filename):
    engine = engine_for(filename)
    engine._tine_variation = 0.0
    engine._tine_rng = np.random.default_rng(4)
    return engine


def note(filename, key=60, velocity=105, hold=0.5, after=0.0):
    engine = steady(filename)
    engine.note_on(key, velocity)
    held = render(engine, hold)
    engine.note_off(key)
    return np.concatenate([held, render(engine, after)]) if after else held


def bright(filename):
    return brightness(note(filename, velocity=110, hold=0.4), 0.01, 0.3)


def test_the_new_presets_are_listed_with_the_others():
    assert set(NEW) <= set(TINE_PRESETS)
    for filename, name in NEW.items():
        assert TINE_PRESETS[filename] == name


@pytest.mark.parametrize("filename", TINE_PRESETS)
def test_a_preset_stores_what_the_tine_holds_still(filename):
    data = stored(filename)
    for name, value in TINE_FIXED.items():
        assert data[name] == value, name
    assert data["hpf_cutoff"] <= TINE_HPF_MAX
    assert data["rank2_enabled"] is False and data["arp_enabled"] is False


def test_no_two_presets_set_the_tine_alike():
    knobs = [tuple(stored(f)[k] for k in ("tine_voicing", "tine_bark", "tine_knock",
                                          "tine_thickness"))
             for f in TINE_PRESETS]
    assert len(set(knobs)) == len(knobs)


def test_stage_is_dry_and_brighter_than_mellow():
    data = stored("ep_tine_stage.json")
    assert data["lfo_depth"] == 0.0 and data["delay_mix"] == 0.0
    assert bright("ep_tine_stage.json") > bright("ep_tine_mellow.json") * 1.1


def test_suitcase_is_a_warm_tremolo():
    data = stored("ep_tine_suitcase.json")
    assert 3.0 <= data["lfo_freq"] <= 6.0 and data["lfo_shape"] == "sine"
    assert tremolo_depth("ep_tine_suitcase.json") > tremolo_depth("ep_tine_stage.json") * 2
    assert bright("ep_tine_suitcase.json") < bright("ep_tine_stage.json")


def test_ballad_is_soft_and_echoes():
    assert bright("ep_tine_ballad.json") < bright("ep_tine_mellow.json")
    echoed, plain = (note(f, hold=0.4, after=1.0) for f in ("ep_tine_ballad.json",
                                                            "ep_tine_mellow.json"))
    after = (0.4 + 0.35, 0.4 + 0.7)
    assert loudness(echoed, *after) > loudness(plain, *after) * 3


def test_funk_is_short_driven_and_knocks_hard():
    data = stored("ep_tine_funk.json")
    assert data["tine_knock"] >= 0.9 and data["filter_drive"] > 1.5
    assert bright("ep_tine_funk.json") > bright("ep_tine_stage.json")
    short, long = (note(f, hold=0.4, after=0.6) for f in ("ep_tine_funk.json",
                                                          "ep_tine_mellow.json"))
    window = (0.4 + 0.05, 0.4 + 0.15)
    assert (loudness(short, *window) / loudness(short, 0.3, 0.4)
            < loudness(long, *window) / loudness(long, 0.3, 0.4) * 0.6)


def test_bell_rings_its_metal_with_little_growl():
    f = frequency(72)
    results = {}
    for filename in ("ep_tine_bell.json", "ep_tine_mellow.json", "ep_tine_bark.json"):
        ratio = tine_geometry(72, round(stored(filename)["tine_thickness"], 2)).overtone_ratio
        audio = note(filename, key=72, velocity=110, hold=0.5)
        results[filename] = (decibels(audio, ratio * f, 0.01, 0.06, f),
                             decibels(audio, 2 * f, 0.1, 0.4, f))
    bell, mellow, bark = (results[f] for f in ("ep_tine_bell.json", "ep_tine_mellow.json",
                                               "ep_tine_bark.json"))
    # Each note's resonance ramps up from zero in its first few milliseconds, which
    # opens the cutoff calibration briefly and lifts the mellow tine in this window
    assert bell[0] > mellow[0] + 1.5
    assert bell[1] < bark[1] - 6


@pytest.mark.parametrize("filename", NEW)
def test_soft_playing_is_quieter_and_rounder(filename):
    soft, hard = (note(filename, velocity=v, hold=0.5) for v in (35, 120))
    # Funk is driven into the output saturation, which evens out its dynamics
    # as an overdriven amp would; it still plays clearly softer
    limit = 0.75 if filename == "ep_tine_funk.json" else 0.6
    assert loudness(soft, 0.02, 0.5) < loudness(hard, 0.02, 0.5) * limit
    # Rounder means less of the growl: a weaker second harmonic, measured once
    # the knock (which is relatively louder on soft notes) has passed
    f = frequency(60)
    assert decibels(soft, 2 * f, 0.08, 0.4, f) < decibels(hard, 2 * f, 0.08, 0.4, f)
