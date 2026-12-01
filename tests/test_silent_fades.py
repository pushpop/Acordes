# ABOUTME: Tests that the engine's short fades (soft silence, randomize, preset change) still finish
# ABOUTME: when nothing is sounding, so the next note plays whole. Run: uv run python -m pytest tests/test_silent_fades.py -q
import numpy as np
import pytest

from tests.test_epiano_presets import loudness
from tests.test_tine_waveform import biggest_step
from tests.test_voice_regression import BUFFER_SIZE, make_engine, run_buffers

RATE = 48000
SOUND = dict(waveform="sawtooth", cutoff=4000.0, attack=0.005, sustain=0.8, release=0.05)
OTHER = dict(SOUND, waveform="square", cutoff=1200.0)


def seconds(engine, length):
    return run_buffers(engine, max(1, int(length * RATE / BUFFER_SIZE)))


def first_note(engine):
    engine.note_on(60, 100)
    return seconds(engine, 0.4)


def silent_engine(**settings):
    """An engine that played a note long ago and is now quite silent."""
    engine = make_engine(**{**SOUND, **settings})
    engine.note_on(48, 100)
    seconds(engine, 0.1)
    engine.note_off(48)
    seconds(engine, 3.0)
    assert not any(v.note_active or v.is_releasing for v in engine.voices)
    # The engine keeps working for 10 s after the last note so effect tails can
    # finish; after that it is idle. Jump to then instead of waiting.
    engine._fx_tail_samples = 0
    seconds(engine, 0.05)
    return engine


def fresh(**settings):
    return first_note(make_engine(**{**SOUND, **settings}))


@pytest.mark.parametrize("wait", [0.0, 0.2])
def test_a_note_after_a_soft_silence_in_silence_plays(wait):
    engine = silent_engine()
    engine.soft_all_notes_off()
    seconds(engine, 0.01)
    seconds(engine, wait)
    audio = first_note(engine)
    assert loudness(audio, 0.0, 0.1) > loudness(fresh(), 0.0, 0.1) * 0.9
    assert loudness(audio, 0.3, 0.4) > loudness(fresh(), 0.3, 0.4) * 0.9


def test_a_note_after_randomize_in_silence_starts_whole():
    engine = silent_engine()
    engine.midi_event_queue.put({'type': 'mute_gate'})
    seconds(engine, 0.05)
    audio = first_note(engine)
    assert loudness(audio, 0.0, 0.03) > loudness(fresh(), 0.0, 0.03) * 0.9


def test_a_preset_loaded_in_silence_takes_effect_without_a_note():
    engine = silent_engine()
    engine.midi_event_queue.put({'type': 'preset_change', 'params': OTHER})
    seconds(engine, 0.05)
    assert engine.waveform == "square"
    assert engine.cutoff_target == 1200.0


def test_the_first_note_after_loading_a_preset_in_silence_plays_whole():
    engine = silent_engine()
    engine.midi_event_queue.put({'type': 'preset_change', 'params': OTHER})
    seconds(engine, 0.05)
    audio = first_note(engine)
    expected = fresh(**OTHER)
    for start, end in ((0.0, 0.1), (0.3, 0.4)):
        assert loudness(audio, start, end) == pytest.approx(loudness(expected, start, end),
                                                            rel=0.1)
    assert 60 in [v.midi_note for v in engine.voices if v.note_active]


def test_a_note_in_the_same_buffer_as_the_preset_change_still_crossfades():
    engine = silent_engine()
    engine.midi_event_queue.put({'type': 'preset_change', 'params': OTHER})
    engine.note_on(60, 100)
    audio = seconds(engine, 0.5)
    assert np.isfinite(audio).all()
    assert engine.waveform == "square"


def test_a_soft_silence_over_sound_still_fades():
    engine = make_engine(**SOUND)
    engine.note_on(60, 110)
    before = seconds(engine, 0.3)
    engine.soft_all_notes_off()
    after = seconds(engine, 0.2)
    audio = np.concatenate([before, after])
    assert biggest_step(audio, 0.29, 0.33) <= biggest_step(audio, 0.1, 0.29) * 1.2
    assert not any(v.note_active for v in engine.voices)
