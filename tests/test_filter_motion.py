# ABOUTME: Tests that the filter follows its envelope and LFO closely (every 64 samples, desktop) without
# ABOUTME: clicks, and that a still filter costs one pass per buffer. Run: uv run python -m pytest tests/test_filter_motion.py -q
import math

import numpy as np
import pytest

from tests.test_tine_waveform import biggest_step
from tests.test_voice_regression import BUFFER_SIZE, make_engine, run_buffers

RATE = 48000
ACID = dict(waveform="sawtooth", cutoff=300.0, resonance=0.3, key_tracking=0.0, sustain=1.0,
            attack=0.005, feg_attack=0.003, feg_decay=0.18, feg_sustain=0.0, feg_amount=0.35)


def cutoffs_over_time(**settings):
    """(time in seconds, cutoff) of every low-pass the filter is built with, for one note."""
    e = make_engine(**settings)
    seen = []
    design = e._design_biquad_lpf_sos
    clock = {"buffer": 0, "calls": 0}

    def spy(cutoff, resonance):
        seen.append(cutoff)
        return design(cutoff, resonance)
    e._design_biquad_lpf_sos = spy
    run_buffers(e, 30)            # let the settings settle, as they have long before a note
    seen.clear()
    e.note_on(60, 100)
    marks = []
    for b in range(int(0.4 * RATE / BUFFER_SIZE)):
        start = len(seen)
        run_buffers(e, 1)
        n = len(seen) - start
        for i in range(n):
            marks.append(((b + (i + 0.5) / n) * BUFFER_SIZE / RATE, seen[start + i]))
    return marks


def at(marks, t):
    return min(marks, key=lambda m: abs(m[0] - t))[1]


def resting(**settings):
    """How the filter scales a still cutoff (its level-dependent shading), as a factor."""
    marks = cutoffs_over_time(**{**settings, "feg_amount": 0.0})
    return marks[-1][1] / settings["cutoff"]


def test_a_fast_filter_envelope_reaches_its_peak():
    marks = cutoffs_over_time(**ACID)
    peak = 300.0 * 2 ** (0.35 * 6.0) * resting(**ACID)       # the amount is octaves
    # The decay is a curve that falls straight after the 3 ms attack, so the peak is brief
    assert max(c for t, c in marks if t < 0.02) > 0.8 * peak


@pytest.mark.parametrize("t", [0.04, 0.08, 0.12])
def test_the_filter_follows_the_envelope_decay(t):
    marks = cutoffs_over_time(**ACID)
    level = math.exp(-(t - 0.003) / 0.18 * math.log(1000.0))      # the decay is exponential
    ideal = 300.0 * 2 ** (2.1 * level) * resting(**ACID)
    assert at(marks, t) == pytest.approx(ideal, rel=0.08)


def test_a_slow_filter_attack_is_followed_too():
    slow = {**ACID, "feg_attack": 0.1, "feg_decay": 1.0, "feg_sustain": 1.0}
    marks = cutoffs_over_time(**slow)
    assert at(marks, 0.05) == pytest.approx(300.0 * 2 ** (2.1 * 0.5) * resting(**slow), rel=0.08)


def test_an_lfo_on_the_filter_moves_smoothly():
    marks = cutoffs_over_time(waveform="sawtooth", cutoff=1200.0, resonance=0.3, key_tracking=0.0,
                              sustain=1.0, lfo_freq=6.0, lfo_depth=0.8, lfo_target="vcf")
    cut = np.array([c for t, c in marks if t > 0.1])
    assert np.abs(np.diff(np.log(cut))).max() < np.log(1.06)


def test_a_fast_sweep_with_resonance_does_not_click():
    def note(**settings):
        e = make_engine(**{**ACID, "resonance": 0.8, **settings})
        e.note_on(48, 110)
        return run_buffers(e, int(0.4 * RATE / BUFFER_SIZE))
    moving = note()
    still = note(feg_amount=0.0, cutoff=3100.0)
    assert np.isfinite(moving).all() and np.abs(moving).max() < 0.99
    assert biggest_step(moving, 0.01, 0.35) <= biggest_step(still, 0.01, 0.35) * 1.3


def test_a_still_filter_is_built_once_per_buffer():
    e = make_engine(waveform="sawtooth", cutoff=1500.0, resonance=0.3, sustain=1.0)
    calls = []
    design = e._design_biquad_lpf_sos
    e._design_biquad_lpf_sos = lambda c, r: calls.append(c) or design(c, r)
    e.note_on(60, 100)
    run_buffers(e, 20)
    calls.clear()
    run_buffers(e, 10)
    assert len(calls) == 10


@pytest.mark.parametrize("settings", [ACID, dict(waveform="sawtooth", cutoff=1200.0, resonance=0.3,
                                                   sustain=1.0, lfo_freq=6.0, lfo_depth=0.8,
                                                   lfo_target="vcf")])
def test_a_moving_filter_is_rebuilt_before_it_moves_audibly(settings):
    # Builds come at most every 64 samples, and often enough that the cutoff never
    # jumps by a semitone (6%) between them, once past an attack faster than one step
    marks = cutoffs_over_time(**settings)
    cut = np.array([c for t, c in marks if t > 0.01])
    assert np.abs(np.diff(np.log(cut))).max() < np.log(1.06)
    per_buffer = len(marks) / (0.4 * RATE / BUFFER_SIZE)
    assert 1.0 < per_buffer <= math.ceil(BUFFER_SIZE / 64)


def test_a_slow_lfo_needs_few_builds():
    marks = cutoffs_over_time(waveform="sawtooth", cutoff=1200.0, resonance=0.3, sustain=1.0,
                              lfo_freq=1.0, lfo_depth=0.5, lfo_target="vcf")
    assert len(marks) / (0.4 * RATE / BUFFER_SIZE) <= 2.5


def test_turning_the_cutoff_knob_still_glides():
    # The knob and key tracking keep their slower glide, which stops resonant clicks
    e = make_engine(waveform="sawtooth", cutoff=400.0, resonance=0.7, sustain=1.0, key_tracking=0.0)
    seen = []
    design = e._design_biquad_lpf_sos
    e._design_biquad_lpf_sos = lambda c, r: seen.append(c) or design(c, r)
    e.note_on(60, 100)
    run_buffers(e, 20)
    e.update_parameters(cutoff=4000.0)
    seen.clear()
    run_buffers(e, 3)
    assert seen[0] < 2000.0 and seen[-1] > seen[0]
