# ABOUTME: Tests that the Drive setting reaches the engine (desktop) and drives the output saturation:
# ABOUTME: louder and richer as it rises. Run with: uv run python -m pytest tests/test_filter_drive.py -q
import numpy as np
import pytest

from music.synth_engine import SynthEngine
from tests.test_voice_regression import BUFFER_SIZE, make_engine, run_buffers

RATE = 48000


def note(drive, notes=(60,)):
    e = make_engine(waveform="sawtooth", cutoff=1500.0, resonance=0.2, sustain=1.0, attack=0.005,
                    filter_drive=drive)
    run_buffers(e, 30)
    for n in notes:
        e.note_on(n, 100)
    return e, run_buffers(e, int(1.0 * RATE / BUFFER_SIZE))[RATE // 2:]


def rms(a):
    return float(np.sqrt(np.mean(a ** 2)))


def test_the_drive_setting_reaches_the_engine():
    e, _ = note(2.5)
    assert e.filter_drive == 2.5
    assert e.filter_drive_current == pytest.approx(2.5)
    assert e.get_current_params()["filter_drive"] == 2.5


def test_more_drive_is_louder_until_it_saturates():
    levels = [rms(note(d)[1]) for d in (1.0, 1.5, 3.0)]
    assert levels[0] < levels[1] < levels[2]
    assert levels[1] > levels[0] * 1.15         # a loud note already meets the saturation


def test_heavy_drive_adds_harmonics():
    def high_share(a):
        spec = np.abs(np.fft.rfft(a.mean(axis=1) * np.hanning(len(a)))) ** 2
        freq = np.fft.rfftfreq(len(a), 1 / RATE)
        return spec[freq > 3000].sum() / spec.sum()
    clean, driven = note(1.0, notes=(48, 55, 60, 64))[1], note(6.0, notes=(48, 55, 60, 64))[1]
    assert high_share(driven) > high_share(clean) * 2
    assert np.abs(driven).max() < 1.0


def test_the_arm_engine_still_ignores_drive(monkeypatch):
    monkeypatch.setattr(SynthEngine, "_IS_ARM", True)
    e = make_engine(filter_drive=3.0)
    e._process_midi_events()
    assert e.filter_drive_current == 1.0
