# ABOUTME: Tests the PSTR wave inside the engine (desktop): a note rings by itself, unison beats, damper on
# ABOUTME: release, pedal, pan by pitch, ARM unchanged. Run: uv run python -m pytest tests/test_piano_string_wave.py -q
import numpy as np
import pytest

from music.synth_engine import SynthEngine
from tests.test_voice_regression import BUFFER_SIZE, make_engine, run_buffers

RATE = 48000
PIANO = dict(waveform="piano_string", cutoff=20000.0, resonance=0.0, hpf_cutoff=20.0, key_tracking=0.0,
             attack=0.008, decay=0.01, sustain=1.0, release=0.4, vel_depth=0.5, partial_decay=0.5,
             amp_level=0.5, lfo_depth=0.0)


def steady(**settings):
    engine = make_engine(**{**PIANO, **settings})
    engine._tine_variation = 0.0
    engine._tine_rng = np.random.default_rng(7)
    run_buffers(engine, 30)
    return engine


def seconds(engine, s):
    return run_buffers(engine, int(s * RATE / BUFFER_SIZE))


def level(audio, start, end):
    part = audio[int(start * RATE):int(end * RATE)]
    return float(np.sqrt(np.mean(part ** 2)))


def test_a_held_note_fades_by_itself_even_with_a_full_sustain():
    engine = steady()
    engine.note_on(60, 100)
    audio = seconds(engine, 5.0)
    assert level(audio, 0.1, 0.4) > level(audio, 4.0, 4.5) * 3.0
    assert level(audio, 4.0, 4.5) > 0.002


def test_a_harder_key_is_brighter_and_louder():
    def play(velocity):
        engine = steady()
        engine.note_on(60, velocity)
        return seconds(engine, 0.6)
    soft, hard = play(30), play(120)
    def centroid(a):
        part = a[int(0.05 * RATE):int(0.5 * RATE)].mean(axis=1)
        spec = np.abs(np.fft.rfft(part * np.hanning(len(part))))
        return float((spec * np.fft.rfftfreq(len(part), 1 / RATE)).sum() / spec.sum())
    assert centroid(hard) > centroid(soft) * 1.3
    assert level(hard, 0.05, 0.5) > level(soft, 0.05, 0.5) * 1.5


def test_letting_go_damps_the_note_and_the_pedal_keeps_it():
    def tail(pedal):
        engine = steady(release=0.3)
        engine.note_on(60, 100)
        seconds(engine, 1.0)
        if pedal:
            engine.sustain_pedal_change(127)
        engine.note_off(60, 64)
        return level(seconds(engine, 2.0), 1.0, 1.9)
    assert tail(pedal=False) < tail(pedal=True) * 0.1


def test_the_low_notes_sit_left_and_the_high_notes_right():
    def balance(note):
        engine = steady()
        engine.note_on(note, 100)
        audio = seconds(engine, 0.5)
        return level(audio[:, :1], 0.05, 0.4) / level(audio[:, 1:], 0.05, 0.4)
    assert balance(36) > 1.1 > 0.9 > balance(96)


def test_two_chords_never_clip():
    engine = steady(amp_level=0.95)
    for n in (36, 48, 55, 60, 64, 67):
        engine.note_on(n, 127)
    assert np.abs(seconds(engine, 1.0)).max() < 0.99


def test_a_new_strike_on_a_ringing_note_does_not_click():
    engine = steady()
    engine.note_on(60, 100)
    seconds(engine, 0.7)
    engine.note_off(60, 64)
    seconds(engine, 0.05)
    engine.note_on(60, 100)
    audio = seconds(engine, 0.3).mean(axis=1)
    assert np.abs(np.diff(audio)).max() < 0.25


def test_the_arm_wave_stays_the_original_eight_partials(monkeypatch):
    monkeypatch.setattr(SynthEngine, "_IS_ARM", True)
    engine = steady()
    engine.note_on(60, 100)
    audio = seconds(engine, 3.0)
    # The original wave follows the amp envelope, so a full sustain does not fade it
    assert level(audio, 2.5, 3.0) > level(audio, 0.1, 0.4) * 0.3


def test_a_voice_that_is_reused_for_the_other_waves_has_no_stale_strings():
    engine = steady()
    engine.note_on(60, 100)
    seconds(engine, 0.3)
    engine.all_notes_off()
    seconds(engine, 1.0)
    engine.update_parameters(waveform="sine")
    engine._process_midi_events()
    engine.note_on(60, 100)
    assert level(seconds(engine, 0.4), 0.1, 0.4) > 0.02
