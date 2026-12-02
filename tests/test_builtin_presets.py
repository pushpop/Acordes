# ABOUTME: Tests the built-in presets that were redesigned to sound like their names: complete settings,
# ABOUTME: level, release, and the character each name promises. Run: uv run python -m pytest tests/test_builtin_presets.py -q
import json
from pathlib import Path

import numpy as np
import pytest

from music import preset_manager
from music.preset_manager import PARAM_KEYS, PresetManager
from tests.test_voice_regression import BUFFER_SIZE, make_engine, run_buffers

RATE = 48000
PRESETS_DIR = Path(__file__).parent.parent / "presets"
REDESIGNED = {
    "vintage_synth.json": "Vintage Synth", "poly_brass.json": "Poly Brass",
    "church_organ.json": "Church Organ", "glass_bells.json": "Glass Bells",
    "soft_strings.json": "Soft Strings", "warm_pad.json": "Warm Pad",
    "plucky_square.json": "Plucky Square",
}


def stored(filename):
    return json.loads((PRESETS_DIR / filename).read_text(encoding="utf-8"))


def play(filename, notes=(60,), hold=1.2, after=0.0, velocity=100):
    engine = make_engine(**{k: stored(filename)[k] for k in PARAM_KEYS})
    run_buffers(engine, 30)
    for n in notes:
        engine.note_on(n, velocity)
    held = run_buffers(engine, int(hold * RATE / BUFFER_SIZE))
    if not after:
        return held
    for n in notes:
        engine.note_off(n, 64)
    return held, run_buffers(engine, int(after * RATE / BUFFER_SIZE))


def rms(a, start, end):
    part = a[int(start * RATE):int(end * RATE)]
    return float(np.sqrt(np.mean(part ** 2)))


def brightness(a, start, end):
    part = a[int(start * RATE):int(end * RATE)].mean(axis=1)
    spec = np.abs(np.fft.rfft(part * np.hanning(len(part))))
    freq = np.fft.rfftfreq(len(part), 1 / RATE)
    return float((spec * freq).sum() / spec.sum())


# ── Every redesigned preset ──────────────────────────────────────

@pytest.mark.parametrize("filename", REDESIGNED)
def test_the_preset_is_complete_built_in_and_named(filename):
    data = stored(filename)
    assert data["name"] == REDESIGNED[filename]
    assert set(PARAM_KEYS) <= set(data)
    assert filename in preset_manager._BUILTIN_FILENAMES
    manager = PresetManager(PRESETS_DIR)
    preset = manager.get(manager.find_index_by_filename(filename))
    assert preset.origin == "built-in"


@pytest.mark.parametrize("filename", REDESIGNED)
def test_a_note_and_a_chord_are_clear_and_do_not_clip(filename):
    assert rms(play(filename), 0.6, 1.2) > 0.03
    assert np.abs(play(filename, notes=(48, 55, 60, 64))).max() < 0.98


@pytest.mark.parametrize("filename", REDESIGNED)
def test_the_sound_ends_after_release(filename):
    data = stored(filename)
    limit = 6 * data["release"] + 0.3 + (2.5 if data["delay_mix"] > 0 else 0.0)
    _, tail = play(filename, after=limit + 0.5)
    assert np.abs(tail[int(limit * RATE):]).max() < 0.004


# ── What each name promises ──────────────────────────────────────

def wide(filename):
    a = play(filename, notes=(48, 55, 60, 64), hold=2.0)[RATE:]
    return np.corrcoef(a[:, 0], a[:, 1])[0, 1] < 0.9


def test_vintage_synth_is_two_detuned_oscillators_in_a_wide_chorus():
    data = stored("vintage_synth.json")
    assert data["rank2_enabled"] and data["rank2_detune"] != 0 and data["chorus_mix"] >= 0.3
    assert wide("vintage_synth.json")


def test_poly_brass_is_detuned_saws_with_a_filter_bloom():
    data = stored("poly_brass.json")
    assert data["waveform"] == data["rank2_waveform"] == "sawtooth" and data["rank2_enabled"]
    a = play("poly_brass.json", hold=1.4)
    assert brightness(a, 0.1, 0.4) > brightness(a, 1.0, 1.35) * 1.1


def test_the_church_organ_stacks_an_octave_and_holds_steady():
    data = stored("church_organ.json")
    assert data["rank2_enabled"] and data["rank2_detune"] == 1200.0
    assert data["vel_depth"] == 0.0                     # an organ does not follow touch
    a = play("church_organ.json", hold=2.5)
    assert rms(a, 2.0, 2.4) > rms(a, 0.3, 0.7) * 0.9
    soft, hard = play("church_organ.json", velocity=30), play("church_organ.json", velocity=127)
    assert rms(soft, 0.5, 1.0) == pytest.approx(rms(hard, 0.5, 1.0), rel=0.05)


def test_glass_bells_ring_with_an_inharmonic_partial_and_die_away():
    data = stored("glass_bells.json")
    assert data["rank2_enabled"] and data["rank2_detune"] % 1200 != 0
    a = play("glass_bells.json", hold=3.0)
    assert rms(a, 2.6, 3.0) < rms(a, 0.02, 0.3) * 0.2


def test_soft_strings_are_detuned_saws_in_an_ensemble_that_swell_in():
    data = stored("soft_strings.json")
    assert data["waveform"] == data["rank2_waveform"] == "sawtooth" and data["rank2_enabled"]
    assert wide("soft_strings.json")
    a = play("soft_strings.json", hold=1.5)
    assert rms(a, 0.0, 0.08) < rms(a, 1.0, 1.4) * 0.5


def test_the_warm_pad_swells_slowly_and_keeps_moving():
    data = stored("warm_pad.json")
    assert data["lfo_target"] == "vcf" and data["lfo_depth"] > 0
    a = play("warm_pad.json", hold=2.0)
    assert rms(a, 0.0, 0.1) < rms(a, 1.5, 2.0) * 0.3


def test_plucky_square_plucks_with_its_filter():
    data = stored("plucky_square.json")
    assert data["waveform"] == "square" and data["feg_amount"] > 0
    a = play("plucky_square.json", hold=0.6)
    assert brightness(a, 0.005, 0.04) > brightness(a, 0.25, 0.45) * 1.3


@pytest.mark.parametrize("filename", ["vintage_synth.json", "poly_brass.json", "soft_strings.json",
                                      "warm_pad.json", "glass_bells.json"])
def test_rich_presets_reach_the_usual_level(filename):
    # Detuned layers and chorus used to leave these well below the other presets;
    # a little drive brings them up to about 0.2 RMS on a held note
    data = stored(filename)
    a = play(filename, hold=1.2)
    window = (0.02, 0.3) if data["sustain"] == 0 else (0.6, 1.2)
    assert rms(a, *window) > 0.17
