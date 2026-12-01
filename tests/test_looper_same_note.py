# ABOUTME: Tests playing by hand a pitch the loop also plays: each keeps its own voice (desktop).
# ABOUTME: Run with: uv run python -m pytest tests/test_looper_same_note.py -q
import numpy as np

from music.synth_engine import SynthEngine
from tests.test_voice_regression import BUFFER_SIZE, make_engine, run_buffers

RATE = 48000
LOOP = 96000                                     # one bar at 120 BPM


def at(engine, seconds):
    return run_buffers(engine, max(1, int(seconds * RATE / BUFFER_SIZE)))


def loop_engine(**settings):
    """A loop playing C from 0 to 1 s of every 2 s bar."""
    engine = make_engine(**{"waveform": "sawtooth", "release": 0.05, "arp_bpm": 120.0,
                            **settings})
    looper = engine._looper
    looper.loop_length_samples, looper.total_bars = LOOP, 1
    looper.state = looper.STATE_PLAYING
    looper._store(0, {'type': 'note_on', 'note': 60, 'velocity': 0.8})
    looper._store(48000, {'type': 'note_off', 'note': 60, 'velocity': 0.0})
    return engine


def sounding(engine):
    return [v.midi_note for v in engine.voices if v.note_active]


def test_the_loop_letting_go_does_not_silence_the_key_held():
    engine = loop_engine()
    at(engine, 0.5)
    engine.note_on(60, 100)
    at(engine, 0.7)                              # the loop's C has ended
    assert sounding(engine) == [60]
    engine.note_off(60)
    at(engine, 0.3)
    assert sounding(engine) == []


def test_the_loop_strikes_its_own_voice_beside_the_key_held():
    engine = loop_engine()
    at(engine, 1.5)
    engine.note_on(60, 100)
    at(engine, 0.6)                              # the loop's C has begun again
    assert sounding(engine) == [60, 60]
    engine.note_off(60)
    at(engine, 0.2)
    assert sounding(engine) == [60]               # the loop's C goes on to 1 s
    at(engine, 0.8)
    assert sounding(engine) == []


def test_the_key_held_does_not_restart_when_the_loop_strikes():
    engine = loop_engine()
    at(engine, 1.5)
    engine.note_on(60, 100)
    at(engine, 0.3)
    mine = next(v for v in engine.voices if v.note_active)
    time_before = mine.envelope_time
    at(engine, 0.3)                              # the loop strikes at 2.0 s
    assert mine.note_active and mine.envelope_time > time_before


def test_stopping_the_loop_leaves_the_same_pitch_held_by_hand():
    engine = loop_engine()
    at(engine, 0.2)
    engine.note_on(60, 100)
    at(engine, 0.2)
    engine.midi_event_queue.put({'type': 'looper_stop'})
    at(engine, 0.3)
    assert sounding(engine) == [60]


def test_a_key_struck_again_still_reuses_its_voice():
    engine = loop_engine()
    engine._looper.cmd_clear()
    engine.sustain_pedal_change(True)
    engine.note_on(64, 100)
    at(engine, 0.3)
    engine.note_off(64)
    at(engine, 0.1)
    engine.note_on(64, 100)
    at(engine, 0.2)
    assert sounding(engine) == [64]


def test_the_arm_engine_keeps_one_voice_per_pitch(monkeypatch):
    monkeypatch.setattr(SynthEngine, "_IS_ARM", True)
    engine = loop_engine()
    at(engine, 1.5)
    engine.note_on(60, 100)
    at(engine, 0.6)
    assert sounding(engine) == [60]
