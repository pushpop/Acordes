# ABOUTME: Tests the stereo chorus: width, no stuck sweep, chorus-sized pitch movement, mono sum, ARM unchanged.
# ABOUTME: Run with: uv run python -m pytest tests/test_chorus.py -q
import numpy as np
import pytest

from music.synth_engine import SynthEngine
from tests.test_tine_waveform import biggest_step
from tests.test_voice_regression import BUFFER_SIZE, make_engine, run_buffers

RATE = 48000


def through(seconds=4.0, **chorus):
    """A plain 440 Hz sine through the chorus, from half a second in."""
    e = make_engine(**{"waveform": "pure_sine", "cutoff": 20000.0, "attack": 0.005,
                       "sustain": 1.0, "chorus_voices": 2, **chorus})
    e.note_on(69, 100)
    return run_buffers(e, int(seconds * RATE / BUFFER_SIZE))[RATE // 2:]


def pitch_track(x, hop=480, win=4096):
    out = []
    for s in range(0, len(x) - win, hop):
        spec = np.abs(np.fft.rfft(x[s:s + win] * np.hanning(win), 8 * win))
        i = int(spec.argmax())
        a, b, c = np.log(spec[i - 1:i + 2] + 1e-12)
        out.append((i + 0.5 * (a - c) / (a - 2 * b + c)) * RATE / (8 * win))
    return 1200 * np.log2(np.array(out) / 440.0)


def tap_delays(depth, rate=0.7, voices=1):
    """Tap delays (samples) of the first voice over one LFO cycle, left and right."""
    e = make_engine()
    phases = np.linspace(0.0, 2.0 * np.pi, 400, dtype=np.float32)
    depth_ramp = np.full(400, depth, dtype=np.float32)
    return e._chorus_tap_delays(phases, depth_ramp, rate)


def test_the_chorus_is_wide():
    wet = through(chorus_mix=1.0, chorus_depth=0.5, chorus_rate=0.7)
    assert np.corrcoef(wet[:, 0], wet[:, 1])[0, 1] < 0.9


def test_left_and_right_sweep_against_each_other_over_the_same_range():
    left, right = tap_delays(0.6)
    assert np.corrcoef(left, right)[0, 1] < -0.6
    assert abs(left.min() - right.min()) < 1 and abs(left.max() - right.max()) < 1


@pytest.mark.parametrize("voices", [1, 2, 3, 4])
def test_the_chorus_is_wide_with_any_number_of_voices(voices):
    wet = through(chorus_mix=1.0, chorus_depth=0.5, chorus_rate=0.7, chorus_voices=voices)
    assert np.corrcoef(wet[:, 0], wet[:, 1])[0, 1] < 0.9


@pytest.mark.parametrize("depth", [0.1, 0.5, 1.0])
def test_the_delay_never_sits_on_its_floor(depth):
    left, right = tap_delays(depth)
    floor = 0.006 * RATE
    assert left.min() > floor and right.min() > floor
    assert np.all(np.abs(np.diff(left)) > 0) or depth == 0.0


@pytest.mark.parametrize("depth, rate, low, high", [(1.0, 0.7, 12, 30), (0.5, 0.7, 5, 16),
                                                    (0.18, 0.7, 1, 6)])
def test_the_pitch_moves_like_a_chorus_not_a_vibrato(depth, rate, low, high):
    cents = pitch_track(through(chorus_mix=1.0, chorus_depth=depth, chorus_rate=rate,
                                chorus_voices=1)[:, 0])
    assert low < np.abs(cents).max() < high


def test_no_depth_means_no_pitch_movement():
    cents = pitch_track(through(chorus_mix=1.0, chorus_depth=0.0, chorus_rate=0.7,
                                chorus_voices=1)[:, 0])
    assert np.abs(cents).max() < 0.5


@pytest.mark.parametrize("waveform", ["pure_sine", "sawtooth"])
def test_playing_in_mono_loses_little_against_one_side(waveform):
    # The wet/dry blend itself lowers the level (as it always did); what matters
    # for mono is that adding the two sides does not cancel much more
    def rms(x):
        return float(np.sqrt(np.mean(x ** 2)))
    e = make_engine(waveform=waveform, cutoff=6000.0, attack=0.005, sustain=1.0,
                    chorus_mix=0.5, chorus_depth=0.6, chorus_rate=0.7, chorus_voices=2)
    e.note_on(57, 100)
    wet = run_buffers(e, int(4 * RATE / BUFFER_SIZE))[RATE // 2:]
    assert rms(wet.mean(axis=1)) > 0.85 * rms(wet[:, 0])


def test_turning_the_chorus_on_under_a_note_does_not_click():
    e = make_engine(waveform="sawtooth", cutoff=3000.0, attack=0.005, sustain=1.0)
    e.note_on(57, 100)
    first = run_buffers(e, 50)
    e.update_parameters(chorus_mix=0.5, chorus_depth=0.8, chorus_rate=1.0)
    audio = np.concatenate([first, run_buffers(e, 30)])
    edge = 50 * BUFFER_SIZE / RATE
    assert biggest_step(audio, edge - 0.01, edge + 0.2) <= biggest_step(audio, 0.1, edge - 0.01) * 1.2


def test_the_arm_chorus_is_unchanged(monkeypatch):
    monkeypatch.setattr(SynthEngine, "_IS_ARM", True)
    wet = through(chorus_mix=1.0, chorus_depth=0.5, chorus_rate=0.7)
    assert np.array_equal(wet[:, 0], wet[:, 1]) or np.corrcoef(wet[:, 0], wet[:, 1])[0, 1] > 0.999
