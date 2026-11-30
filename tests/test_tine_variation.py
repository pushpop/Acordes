# ABOUTME: Tests that tine notes differ a little on every strike and move gently while held.
# ABOUTME: Run with: uv run python -m pytest tests/test_tine_variation.py -q
import numpy as np
import pytest
from scipy.signal import butter, sosfiltfilt

from tests.test_epiano_presets import RATE, loudness, render
from tests.test_tine_waveform import PLAIN, biggest_step, decibels, frequency
from tests.test_voice_regression import make_engine


def tine(seed=5, variation=1.0, **overrides):
    engine = make_engine(**{**PLAIN, **overrides})
    engine._tine_rng = np.random.default_rng(seed)
    engine._tine_variation = variation
    return engine


def strikes(count=6, note=72, velocity=100, seconds=1.5, **settings):
    """The same key struck again and again, each time from silence."""
    engine = tine(**settings)
    notes = []
    for _ in range(count):
        engine.note_on(note, velocity)
        notes.append(render(engine, seconds))
        engine.note_off(note)
        render(engine, 2.0)
    return notes


def pitch_of(audio, hz):
    """The strongest frequency near hz, in cents away from it."""
    part = audio.mean(axis=1)[RATE // 10:]
    size = 1 << 20
    spectrum = np.log(np.abs(np.fft.rfft(part * np.hanning(len(part)), size)) + 1e-12)
    centre, reach = int(hz * size / RATE), int(hz * 0.02 * size / RATE)
    i = centre - reach + spectrum[centre - reach:centre + reach].argmax()
    a, b, c = spectrum[i - 1:i + 2]
    found = (i + 0.5 * (a - c) / (a - 2 * b + c)) * RATE / size
    return 1200 * np.log2(found / hz)


def movement(audio, hz):
    """How far a partial strays from a smooth fade (dB rms), and how fast (Hz)."""
    cut = butter(4, [hz * 0.94, hz * 1.06], "bandpass", fs=RATE, output="sos")
    part = sosfiltfilt(cut, audio.mean(axis=1))[int(0.3 * RATE):int(-0.2 * RATE)]
    window, hop = RATE // 50, RATE // 200
    level = 20 * np.log10(np.array([np.sqrt(np.mean(part[i:i + window] ** 2))
                                    for i in range(0, len(part) - window, hop)]) + 1e-12)
    times = np.arange(len(level))
    rest = level - np.polyval(np.polyfit(times, level, 2), times)
    spectrum = np.abs(np.fft.rfft(rest * np.hanning(len(rest)), 8192))
    rates = np.fft.rfftfreq(8192, hop / RATE)
    audible = rates > 0.25
    return float(rest.std()), float(rates[audible][spectrum[audible].argmax()])


def test_variation_is_on_by_default():
    assert make_engine()._tine_variation == 1.0


def test_no_two_strikes_are_the_same():
    notes = strikes(count=4, seconds=0.4)
    for first, second in zip(notes[1:], notes[2:]):
        assert np.abs(first - second).max() > 0.01


def test_without_variation_strikes_repeat():
    notes = strikes(count=3, seconds=0.4, variation=0.0)
    assert np.abs(notes[1] - notes[2]).max() < 0.005


def test_strikes_stay_close_in_volume_and_tone():
    notes = strikes(count=8, seconds=0.5)
    f = frequency(72)
    levels = [20 * np.log10(loudness(n, 0.05, 0.45)) for n in notes]
    bites = [decibels(n, 2 * f, 0.05, 0.45, f) for n in notes]
    assert 0.1 < np.ptp(levels) < 1.5
    assert 0.2 < np.ptp(bites) < 3.0


def test_each_strike_is_tuned_a_hair_differently():
    f = frequency(72)
    cents = [pitch_of(n, f) for n in strikes(count=8)]
    assert max(abs(c) for c in cents) < 2.5
    assert np.ptp(cents) > 0.5


@pytest.mark.parametrize("note", [48, 60, 72, 84])
def test_a_held_note_moves_gently_and_slowly(note):
    f = frequency(note)
    for seed in (1, 2, 3):
        engine = tine(seed=seed)
        engine.note_on(note, 90)
        depth, rate = movement(render(engine, 4.0), f)
        assert 0.12 < depth < 0.7
        assert rate < 1.3


def test_the_harmonics_do_not_flutter():
    engine = tine(tine_voicing=1.0)
    engine.note_on(72, 100)
    audio = render(engine, 4.0)
    depth, rate = movement(audio, 2 * frequency(72))
    assert depth < 1.2 and rate < 1.3


def test_notes_of_a_chord_move_independently():
    engine = tine()
    chord = (60, 64, 67, 71)
    for note in chord:
        engine.note_on(note, 90)
    rates = [round(v.tine_strike.movement_rate, 3)
             for v in engine.voices if v.midi_note in chord and v.tine_strike]
    render(engine, 0.1)
    rates = [round(v.tine_strike.movement_rate, 3)
             for v in engine.voices if v.midi_note in chord and v.tine_strike]
    assert len(rates) == 4 and len(set(rates)) == 4


@pytest.mark.parametrize("voice_type", ["poly", "mono"])
def test_playing_a_released_note_again_does_not_click(voice_type):
    for seed in range(5):
        engine = tine(seed=seed, voice_type=voice_type)
        engine.note_on(60, 110)
        first = render(engine, 1.5)
        engine.note_off(60)
        released = render(engine, 0.05)
        engine.note_on(60, 110)
        joined = np.concatenate([first, released, render(engine, 0.3)])
        assert biggest_step(joined, 1.54, 1.65) <= biggest_step(first, 0.0, 0.2) * 1.35


def test_a_held_note_does_not_step_between_buffers():
    engine = tine()
    engine.note_on(60, 110)
    audio = render(engine, 4.0)
    assert biggest_step(audio, 1.0, 4.0) <= biggest_step(audio, 0.05, 0.3) * 1.1


def test_the_same_seed_gives_the_same_playing():
    first, second = (strikes(count=2, seconds=0.3, seed=9) for _ in range(2))
    assert np.array_equal(first[1], second[1])
