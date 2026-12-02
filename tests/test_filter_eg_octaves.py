# ABOUTME: Tests that the filter EG Amount sweeps the cutoff in octaves (desktop), so the same amount sounds
# ABOUTME: alike at any cutoff. Run with: uv run python -m pytest tests/test_filter_eg_octaves.py -q
import numpy as np
import pytest

from tests.test_voice_regression import BUFFER_SIZE, make_engine, run_buffers

RATE = 48000
OCTAVES_AT_FULL_AMOUNT = 6.0


def held(note=45, **settings):
    p = dict(waveform="sawtooth", resonance=0.0, hpf_cutoff=20.0, vel_depth=0.0, key_tracking=0.0,
             attack=0.005, decay=0.01, sustain=1.0, feg_attack=0.008, feg_decay=0.05, feg_sustain=1.0)
    p.update(settings)
    engine = make_engine(**p)
    run_buffers(engine, 30)
    engine.note_on(note, 100)
    return run_buffers(engine, int(1.5 * RATE / BUFFER_SIZE))[RATE:]


def spectrum(audio):
    return np.abs(np.fft.rfft(audio.mean(axis=1) * np.hanning(len(audio))))


@pytest.mark.parametrize("cutoff", [300.0, 1200.0, 4000.0])
def test_the_amount_is_an_octave_sweep_at_any_cutoff(cutoff):
    amount = 0.25                                              # 1.5 octaves
    swept = spectrum(held(cutoff=cutoff, feg_amount=amount))
    plain = spectrum(held(cutoff=cutoff * 2 ** (amount * OCTAVES_AT_FULL_AMOUNT), feg_amount=0.0))
    freqs = np.fft.rfftfreq(len(held(cutoff=cutoff)), 1 / RATE)
    band = (freqs > 100) & (freqs < 12000)
    difference = 20 * np.log10((swept[band] + 1e-9) / (plain[band] + 1e-9))
    assert abs(np.median(difference)) < 1.0
    assert np.percentile(np.abs(difference), 90) < 4.0


def test_a_negative_amount_sweeps_down_by_octaves():
    swept = spectrum(held(cutoff=4000.0, feg_amount=-0.25))
    plain = spectrum(held(cutoff=4000.0 / 2 ** 1.5, feg_amount=0.0))
    freqs = np.fft.rfftfreq(len(held(cutoff=4000.0)), 1 / RATE)
    band = (freqs > 100) & (freqs < 12000)
    assert abs(np.median(20 * np.log10((swept[band] + 1e-9) / (plain[band] + 1e-9)))) < 1.0


def test_the_same_amount_moves_a_low_and_a_high_cutoff_alike():
    def brightness_gain(cutoff):
        with_eg, without = spectrum(held(cutoff=cutoff, feg_amount=0.3)), spectrum(held(cutoff=cutoff))
        freqs = np.fft.rfftfreq(len(held(cutoff=cutoff)), 1 / RATE)
        centroid = lambda s: float((s * freqs).sum() / s.sum())
        return centroid(with_eg) / centroid(without)
    low, high = brightness_gain(300.0), brightness_gain(3000.0)
    assert low > 1.3 and high > 1.3                            # both open up clearly
    assert max(low, high) / min(low, high) < 3.0               # the old Hz sweep gave ten times or more
