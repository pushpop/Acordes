# ABOUTME: Tests that the Cutoff setting marks the filter's -3 dB point when resonance is low (desktop),
# ABOUTME: and that ARM keeps its filter. Run with: uv run python -m pytest tests/test_filter_cutoff.py -q
import numpy as np
import pytest
from scipy import signal

from music.synth_engine import SynthEngine
from tests.test_voice_regression import make_engine


def minus_3db_point(engine, cutoff, resonance):
    sos = engine._design_biquad_lpf_sos(cutoff, resonance)
    freqs, response = signal.sosfreqz(sos, worN=np.geomspace(20, 20000, 20000), fs=engine.sample_rate)
    decibels = 20 * np.log10(np.abs(response))
    return float(freqs[np.argmax(decibels < decibels[0] - 3)])


@pytest.mark.parametrize("cutoff", [300.0, 1000.0, 4000.0])
def test_the_cutoff_is_the_minus_3db_point_without_resonance(cutoff):
    assert minus_3db_point(make_engine(), cutoff, 0.0) == pytest.approx(cutoff, rel=0.02)


def test_the_resonant_peak_stays_on_the_cutoff():
    engine = make_engine()
    sos = engine._design_biquad_lpf_sos(2000.0, 0.5)
    freqs, response = signal.sosfreqz(sos, worN=np.geomspace(20, 20000, 20000), fs=engine.sample_rate)
    assert float(freqs[np.argmax(np.abs(response))]) == pytest.approx(2000.0, rel=0.06)


def test_the_calibration_fades_out_as_resonance_rises():
    engine = make_engine()
    a = engine._design_biquad_lpf_sos(1000.0, 0.1)
    b = engine._design_biquad_lpf_sos(1000.0, 0.3)
    assert np.all(np.isfinite(a)) and np.all(np.isfinite(b))
    assert SynthEngine._cutoff_calibration(0.1) == 1.0
    assert SynthEngine._cutoff_calibration(0.0) > 1.2


def test_the_arm_filter_is_unchanged(monkeypatch):
    monkeypatch.setattr(SynthEngine, "_IS_ARM", True)
    assert minus_3db_point(make_engine(), 1000.0, 0.0) == pytest.approx(802.0, rel=0.02)
