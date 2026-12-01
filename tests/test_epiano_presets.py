# ABOUTME: Tests for the electric piano presets: files, levels, decay, release and tremolo.
# ABOUTME: Run with: uv run python -m pytest tests/test_epiano_presets.py -q
import json
from pathlib import Path

import numpy as np
import pytest

from music.preset_manager import PARAM_KEYS, PresetManager
from tests.test_voice_regression import BUFFER_SIZE, make_engine, run_buffers

PRESETS_DIR = Path(__file__).parent.parent / "presets"
NAMES = {
    "ep_mk1_mellow.json": "EP Mk1 Mellow",
    "ep_mk1_tremolo.json": "EP Mk1 Tremolo",
    "ep_mk1_bark.json": "EP Mk1 Bark",
}
RATE = 48000
CHORD = (43, 53, 59, 64, 69, 72)


def stored(filename):
    return json.loads((PRESETS_DIR / filename).read_text(encoding="utf-8"))


def engine_for(filename):
    manager = PresetManager(PRESETS_DIR)
    preset = manager.get(manager.find_index_by_filename(filename))
    return make_engine(**manager.extract_params(preset))


def render(engine, seconds):
    return run_buffers(engine, int(seconds * RATE / BUFFER_SIZE))


def loudness(audio, start, end):
    part = audio[int(start * RATE):int(end * RATE)]
    return float(np.sqrt(np.mean(part ** 2)))


def brightness(audio, start, end):
    """The centre of the spectrum between two times, in Hz."""
    part = audio.mean(axis=1)[int(start * RATE):int(end * RATE)]
    spectrum = np.abs(np.fft.rfft(part * np.hanning(len(part))))
    frequencies = np.fft.rfftfreq(len(part), 1 / RATE)
    return float((spectrum * frequencies).sum() / spectrum.sum())


@pytest.mark.parametrize("filename", NAMES)
def test_the_preset_is_complete_and_listed(filename):
    data = stored(filename)
    assert data["name"] == NAMES[filename]
    assert set(PARAM_KEYS) <= set(data)
    assert PresetManager(PRESETS_DIR).find_index_by_filename(filename) >= 0


@pytest.mark.parametrize("filename", NAMES)
def test_the_preset_uses_only_waveforms_every_build_has(filename):
    data = stored(filename)
    known = {"pure_sine", "sine", "square", "sawtooth", "triangle", "semicircle", "pointy"}
    assert {data["waveform"], data["rank2_waveform"]} <= known
    assert data["attack"] >= 0.008 and data["release"] >= 0.008
    assert data["arp_enabled"] is False and data["voice_type"] == "poly"


@pytest.mark.parametrize("filename", NAMES)
def test_a_full_chord_is_clearly_audible_and_does_not_clip(filename):
    engine = engine_for(filename)
    for note in CHORD:
        engine.note_on(note, 127)
    audio = render(engine, 1.0)
    assert 0.3 < np.abs(audio).max() < 0.99


@pytest.mark.parametrize("filename", NAMES)
def test_playing_softly_is_quieter(filename):
    levels = []
    for velocity in (35, 120):
        engine = engine_for(filename)
        engine.note_on(60, velocity)
        levels.append(loudness(render(engine, 0.5), 0.02, 0.5))
    assert levels[0] < levels[1] * 0.6


@pytest.mark.parametrize("filename", NAMES)
def test_a_held_note_starts_bright_and_dies_away(filename):
    engine = engine_for(filename)
    engine.note_on(60, 100)
    audio = render(engine, 3.0)
    assert loudness(audio, 2.5, 3.0) < loudness(audio, 0.02, 0.5) * 0.35
    assert brightness(audio, 0.01, 0.07) > brightness(audio, 1.0, 1.5) * 1.25


@pytest.mark.parametrize("filename", NAMES)
def test_a_released_note_stops(filename):
    engine = engine_for(filename)
    engine.note_on(60, 100)
    render(engine, 0.5)
    engine.note_off(60)
    audio = render(engine, 2.5)
    assert np.abs(audio[-RATE // 4:]).max() < 0.002


def tremolo_depth(filename):
    """How much a held note's level swings at the preset's LFO rate, as a ratio."""
    engine = engine_for(filename)
    engine.note_on(60, 100)
    audio = render(engine, 2.4).mean(axis=1)
    window = RATE // 50
    levels = np.array([np.sqrt(np.mean(audio[i:i + window] ** 2))
                       for i in range(RATE // 2, len(audio) - window, window)])
    # Take out the natural decay so only the faster swing remains
    times = np.arange(len(levels))
    decay = np.polyval(np.polyfit(times, np.log(levels), 2), times)
    return float(np.std(levels / np.exp(decay)))


def test_only_the_tremolo_preset_pulses():
    assert stored("ep_mk1_tremolo.json")["lfo_target"] == "vca"
    assert tremolo_depth("ep_mk1_tremolo.json") > tremolo_depth("ep_mk1_mellow.json") * 2


def test_bark_is_brighter_than_mellow():
    results = []
    for filename in ("ep_mk1_mellow.json", "ep_mk1_bark.json"):
        engine = engine_for(filename)
        engine.note_on(60, 110)
        results.append(brightness(render(engine, 0.5), 0.01, 0.2))
    assert results[1] > results[0] * 1.2


@pytest.mark.parametrize("filename, low, high", [("ep_mk1_mellow.json", 9, 12),
                                                ("ep_mk1_tremolo.json", 7, 10),
                                                ("ep_mk1_bark.json", 5, 8)])
def test_the_chorus_moves_like_a_chorus_pedal(filename, low, high):
    # Full depth moves the pitch about 19 cents at 0.7 Hz (see SynthEngine._CHORUS_SWEEP_S);
    # a Rhodes through a classic chorus pedal sits around 8 to 12 cents
    data = stored(filename)
    engine = make_engine()
    cents = (engine._CHORUS_SWEEP_S * RATE / 2 * data["chorus_depth"]
             * 2 * np.pi * data["chorus_rate"] / RATE) * 1200 / np.log(2)
    assert low <= cents <= high
