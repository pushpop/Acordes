# ABOUTME: Tests that the Release setting is the time the sound takes to fall 60 dB (desktop), for the amp
# ABOUTME: and the filter EG, and that ARM and drums keep their time constant. Run: uv run python -m pytest tests/test_release_time.py -q
import numpy as np
import pytest

from music.synth_engine import SynthEngine, Voice
from tests.test_voice_regression import BUFFER_SIZE, make_engine, run_buffers

RATE = 48000


def fall_times(release, **settings):
    """Seconds after note-off until the level has fallen 20, 40 and 60 dB."""
    p = dict(waveform="sine", cutoff=20000.0, resonance=0.0, vel_depth=0.0, attack=0.008, decay=0.01,
             sustain=1.0, release=release, amp_level=0.5)
    p.update(settings)
    engine = make_engine(**p)
    run_buffers(engine, 30)
    engine.note_on(69, 100)
    run_buffers(engine, int(0.3 * RATE / BUFFER_SIZE))
    held = run_buffers(engine, 4)
    reference = float(np.abs(held).max())
    engine.note_off(69, 64)
    tail = run_buffers(engine, int((release * 1.6 + 0.5) * RATE / BUFFER_SIZE))
    window = RATE // 200
    level = np.array([np.abs(tail[i:i + window]).max() for i in range(0, len(tail) - window, window)])
    decibels = 20 * np.log10(np.maximum(level, 1e-9) / reference)
    return [float(np.argmax(decibels <= -db) * window / RATE) for db in (20, 40, 60)]


@pytest.mark.parametrize("release", [0.5, 2.0])
def test_the_release_is_the_time_to_fall_60_db(release):
    twenty, forty, sixty = fall_times(release)
    assert sixty == pytest.approx(release, rel=0.15)
    assert twenty == pytest.approx(release / 3, rel=0.2)
    assert forty == pytest.approx(release * 2 / 3, rel=0.2)


def test_the_arm_release_keeps_its_time_constant(monkeypatch):
    monkeypatch.setattr(SynthEngine, "_IS_ARM", True)
    twenty, _, _ = fall_times(0.5)
    assert twenty == pytest.approx(0.5 * np.log(10), rel=0.25)      # 20 dB is 2.3 time constants


def test_the_filter_eg_release_is_the_time_to_fall_60_db():
    engine = make_engine()
    voice = Voice(RATE)
    voice.feg_is_releasing, voice.feg_release_start, voice.feg_release_level = True, 0.0, 1.0
    engine.feg_release = 1.5
    level = float(engine._feg_levels_at(voice, np.array([1.5]))[0])
    assert level == pytest.approx(0.001, rel=0.05)


def test_a_drum_hit_keeps_its_own_release_scale():
    engine = make_engine(waveform="sine", cutoff=20000.0, resonance=0.0)
    voice = Voice(RATE)
    voice.drum_env = (0.001, 0.1, 0.0, 0.2)
    voice.note_active, voice.velocity = True, 1.0
    voice.release(0.001, 0.1, 0.0, 1.0)
    voice.release_start_level = 1.0
    out = engine._apply_envelope(voice, np.ones(4800, dtype=np.float32), 4800)
    # 0.1 s into a 0.2 s time constant, as before
    assert float(out[-1]) == pytest.approx(np.exp(-0.1 / 0.2), rel=0.1)
