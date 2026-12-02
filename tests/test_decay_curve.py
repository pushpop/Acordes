# ABOUTME: Tests that Decay falls exponentially toward the sustain level (desktop), for the amp and the filter
# ABOUTME: EG, and that ARM and drums keep the straight line. Run: uv run python -m pytest tests/test_decay_curve.py -q
import numpy as np
import pytest

from music.synth_engine import SynthEngine, Voice
from tests.test_voice_regression import BUFFER_SIZE, make_engine, run_buffers

RATE = 48000
SETTLE = np.exp(-np.log(1000.0))              # what is left of the gap at the end of the Decay time


def levels(decay, sustain, **settings):
    p = dict(waveform="sine", cutoff=20000.0, resonance=0.0, vel_depth=0.0, attack=0.008, decay=decay,
             sustain=sustain, release=0.3, amp_level=0.1, key_tracking=0.0)
    p.update(settings)
    engine = make_engine(**p)
    run_buffers(engine, 30)
    engine.note_on(69, 127)
    audio = run_buffers(engine, int((decay * 1.6 + 0.3) * RATE / BUFFER_SIZE))
    window = RATE // 200
    return np.array([np.abs(audio[i:i + window]).max() for i in range(0, len(audio) - window, window)])


def at(envelope, seconds):
    return envelope[int(seconds * 200)]


def test_the_decay_settles_on_the_sustain_level_at_the_decay_time(monkeypatch):
    envelope = levels(0.6, 0.2)
    sustain = envelope[-5:].mean()
    assert at(envelope, 0.008 + 0.6) == pytest.approx(sustain, rel=0.12)
    # The output stage bends the level a little, so the curved and the straight decay are
    # compared with each other: both end on the same sustain level
    monkeypatch.setattr(SynthEngine, "_IS_ARM", True)
    straight = levels(0.6, 0.2)
    assert sustain / envelope.max() == pytest.approx(straight[-5:].mean() / straight.max(), rel=0.1)


def test_the_decay_is_a_curve_not_a_line():
    envelope = levels(1.0, 0.0)
    peak = envelope.max()
    # A third of the way through the time, an exponential has already lost most of the gap
    assert at(envelope, 0.008 + 1.0 / 3) < peak * 0.25
    assert at(envelope, 0.008 + 2.0 / 3) < peak * 0.05


def test_the_filter_eg_decay_is_exponential_too():
    engine = make_engine()
    voice = Voice(RATE)
    engine.feg_attack, engine.feg_decay, engine.feg_sustain = 0.01, 1.0, 0.25
    middle = float(engine._feg_levels_at(voice, np.array([0.01 + 0.5]))[0])
    assert middle == pytest.approx(0.25 + 0.75 * np.exp(-0.5 * np.log(1000.0)), rel=0.02)
    assert float(engine._feg_levels_at(voice, np.array([0.01 + 1.0]))[0]) == pytest.approx(0.25, abs=0.01)


def test_the_arm_decay_stays_a_straight_line(monkeypatch):
    monkeypatch.setattr(SynthEngine, "_IS_ARM", True)
    envelope = levels(1.0, 0.0)
    peak = envelope.max()
    middle = at(envelope, 0.008 + 0.5)
    assert 0.25 * peak < middle < 0.6 * peak          # a line is about half way; the curve is near 0.03


def test_a_drum_hit_keeps_its_straight_decay():
    engine = make_engine(waveform="sine", cutoff=20000.0, resonance=0.0)
    voice = Voice(RATE)
    voice.drum_env = (0.001, 0.4, 0.0, 0.2)
    voice.note_active, voice.velocity = True, 1.0
    out = engine._apply_envelope(voice, np.ones(RATE, dtype=np.float32), RATE)
    assert float(out[int(0.2 * RATE)]) == pytest.approx(0.5, rel=0.1)
