# ABOUTME: Tests the varicap shading of the filter (desktop): a hard-hit note darkens the cutoff a little
# ABOUTME: at its attack and recovers; soft notes and held notes sit at the cutoff set.
import numpy as np
import pytest

from tests.test_voice_regression import BUFFER_SIZE, make_engine, run_buffers

RATE = 48000


def cutoffs(velocity, notes=(60,), seconds=1.5):
    """The low-pass cutoff used in each buffer of one note (or chord) at the given velocity."""
    e = make_engine(waveform="sawtooth", cutoff=2000.0, resonance=0.2, key_tracking=0.0,
                    sustain=1.0, attack=0.005)
    seen = []
    design = e._design_biquad_lpf_sos
    e._design_biquad_lpf_sos = lambda c, r: seen.append(c) or design(c, r)
    run_buffers(e, 30)
    seen.clear()
    for n in notes:
        e.note_on(n, velocity)
    per_buffer = []
    for _ in range(int(seconds * RATE / BUFFER_SIZE)):
        start = len(seen)
        run_buffers(e, 1)
        per_buffer.append(np.mean(seen[start:]) / len(notes) * len(notes) if seen[start:] else None)
    return np.array(per_buffer, dtype=float)


def test_a_hard_note_darkens_the_filter_a_little_at_its_attack():
    cut = cutoffs(127)
    assert 0.86 * 2000 < cut[1] < 0.94 * 2000


def test_the_darkening_fades_away():
    cut = cutoffs(127)
    assert cut[-1] == pytest.approx(2000, rel=0.01)
    assert cut[int(0.3 * RATE / BUFFER_SIZE)] > cut[1]


def test_a_soft_note_is_barely_touched():
    assert cutoffs(30)[1] > 0.99 * 2000


def test_a_held_note_sits_at_the_cutoff_set():
    for velocity in (30, 127):
        assert cutoffs(velocity)[-1] == pytest.approx(2000, rel=0.01)


def test_a_loud_chord_is_shaded_like_its_notes():
    single, chord = cutoffs(127)[1], cutoffs(127, notes=(48, 52, 55, 60, 64, 67))[1]
    assert chord == pytest.approx(single, rel=0.02)
