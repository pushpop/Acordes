# ABOUTME: Tests the "AP Grand" presets built on the PSTR struck-string piano: complete, marked by name,
# ABOUTME: desktop only, distinct voicings, clean chords. Run: uv run python -m pytest tests/test_pstr_presets.py -q
import numpy as np
import pytest

from music import preset_manager
from music.preset_manager import PresetManager
from music.tine_rules import TINE_FIXED, TINE_HPF_MAX
from tests.test_epiano_presets import CHORD, PRESETS_DIR, RATE, brightness, engine_for, loudness, render, stored

PIANO_PRESETS = {
    "ap_grand_concert.json": "AP Grand Concert",
    "ap_grand_felt.json": "AP Grand Felt",
    "ap_grand_bright.json": "AP Grand Bright",
    "ap_grand_ballad.json": "AP Grand Ballad",
    "ap_grand_honky.json": "AP Grand Honky",
    "ap_grand_upright.json": "AP Grand Upright",
    "ap_grand_hall.json": "AP Grand Hall",
    "ap_grand_lofi.json": "AP Grand Lo-Fi",
}
KNOBS = ("piano_hardness", "piano_detune", "piano_body", "piano_stiffness")


@pytest.mark.parametrize("filename", PIANO_PRESETS)
def test_the_preset_is_complete_and_marked_by_its_name(filename):
    data = stored(filename)
    assert data["name"] == PIANO_PRESETS[filename]
    assert data["name"].startswith("AP Grand ")
    assert data["waveform"] == "piano_string"
    assert set(preset_manager.PARAM_KEYS) <= set(data)
    assert all(0.0 <= data[k] <= 1.0 for k in KNOBS)


@pytest.mark.parametrize("filename", PIANO_PRESETS)
def test_the_preset_stores_the_settings_the_piano_holds_still(filename):
    # Stored as they are heard, so the patch reads the same on every screen
    data = stored(filename)
    for name, value in TINE_FIXED.items():
        assert data[name] == value, name
    assert data["hpf_cutoff"] <= TINE_HPF_MAX


def test_every_preset_has_its_own_voicing():
    voicings = {tuple(stored(f)[k] for k in KNOBS) for f in PIANO_PRESETS}
    assert len(voicings) == len(PIANO_PRESETS)


@pytest.mark.parametrize("is_arm", [False, True])
def test_the_presets_are_listed_on_the_desktop_only(monkeypatch, is_arm):
    monkeypatch.setattr(preset_manager, "IS_ARM", is_arm)
    manager = PresetManager(PRESETS_DIR)
    listed = {name for name in PIANO_PRESETS if manager.find_index_by_filename(name) >= 0}
    assert listed == (set() if is_arm else set(PIANO_PRESETS))


@pytest.mark.parametrize("filename", PIANO_PRESETS)
def test_a_chord_is_clear_does_not_clip_and_ends(filename):
    engine = engine_for(filename)
    engine._tine_variation = 0.0
    for note in CHORD:
        engine.note_on(note, 120)
    audio = render(engine, 1.5)
    assert 0.2 < np.abs(audio).max() < 0.99
    for note in CHORD:
        engine.note_off(note)
    assert np.abs(render(engine, 5.0)[-RATE // 4:]).max() < 0.002


def played(filename, note=60, velocity=100):
    engine = engine_for(filename)
    engine._tine_variation = 0.0
    engine.note_on(note, velocity)
    return render(engine, 1.0)


def test_the_felt_is_darker_than_the_bright():
    assert brightness(played("ap_grand_felt.json"), 0.02, 0.25) < 0.6 * brightness(played("ap_grand_bright.json"), 0.02, 0.25)


def test_every_preset_is_about_as_loud_as_the_concert():
    concert = loudness(played("ap_grand_concert.json"), 0.05, 0.6)
    for filename in PIANO_PRESETS:
        level = loudness(played(filename), 0.05, 0.6)
        assert 0.35 * concert < level < 2.0 * concert, filename
