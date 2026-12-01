# ABOUTME: Tests the felt dampers that stop a tine when its key is released.
# ABOUTME: Run with: uv run python -m pytest tests/test_tine_dampers.py -q
import numpy as np
import pytest

from music.synth_engine import SynthEngine
from tests.test_epiano_presets import RATE, loudness, render
from tests.test_tine_waveform import PLAIN, biggest_step, decibels, frequency
from tests.test_voice_regression import make_engine

HELD = 0.6


def tine(seed=7, **overrides):
    engine = make_engine(**{**PLAIN, **overrides})
    engine._tine_rng = np.random.default_rng(seed)
    engine._tine_variation = 0.0
    return engine


def released(note=60, velocity=100, lift=0, after=1.2, **overrides):
    """A note held for HELD seconds, then let go."""
    engine = tine(**overrides)
    engine.note_on(note, velocity)
    held = render(engine, HELD)
    engine.note_off(note, lift)
    return np.concatenate([held, render(engine, after)])


def seconds_to_fall(audio, decibels_down=30.0):
    """How long after the release the sound takes to drop this far."""
    let_go = len(render_length(HELD))
    window = RATE // 100
    before = loudness(audio, HELD - 0.1, HELD)
    for start in range(let_go, len(audio) - window, window // 2):
        level = np.sqrt(np.mean(audio[start:start + window] ** 2))
        if level < before * 10 ** (-decibels_down / 20):
            return (start - let_go) / RATE
    return float("inf")


def render_length(seconds):
    from tests.test_voice_regression import BUFFER_SIZE
    return range(int(seconds * RATE / BUFFER_SIZE) * BUFFER_SIZE)


def test_high_notes_stop_faster_than_low_ones():
    low, middle, high = (seconds_to_fall(released(note=n)) for n in (33, 60, 93))
    assert low > middle * 1.3 and middle > high * 1.5


@pytest.mark.parametrize("note", [24, 33, 48, 60, 72, 84, 96, 108])
def test_every_note_is_stopped_soon(note):
    audio = released(note=note)
    assert np.isfinite(audio).all()
    assert seconds_to_fall(audio, 40.0) < 0.6
    assert np.abs(audio[-RATE // 10:]).max() < 1e-3


def test_the_brightness_dies_before_the_note():
    f = frequency(48)
    settings = dict(note=48, velocity=125, tine_voicing=0.0)
    let_go = released(**settings)
    engine = tine(tine_voicing=0.0)
    engine.note_on(48, 125)
    held = render(engine, HELD + 0.2)
    window = (HELD + 0.04, HELD + 0.12)
    assert (decibels(let_go, 2 * f, *window, f)
            < decibels(held, 2 * f, *window, f) - 4)


def test_the_release_control_sets_how_firm_the_dampers_are():
    firm, usual, loose = (seconds_to_fall(released(release=r)) for r in (0.05, 0.12, 0.6))
    assert firm < usual * 0.7 and loose > usual * 2.5


def test_lifting_the_key_quickly_stops_the_note_sooner():
    slow, fast = (seconds_to_fall(released(note=40, lift=v)) for v in (15, 127))
    assert fast < slow * 0.75


def test_a_keyboard_without_release_velocity_lifts_at_a_middle_speed():
    unknown, middle = (seconds_to_fall(released(note=40, lift=v)) for v in (0, 64))
    assert unknown == pytest.approx(middle, abs=0.02)


def thud(seed=7, note=43, knock=0.8):
    """What the thud adds to a release: the same release without it, taken away."""
    with_it = released(seed=seed, note=note, tine_knock=knock)
    engine = tine(seed=seed, note=note, tine_knock=knock)
    engine.note_on(note, 100)
    start = render(engine, HELD)
    engine.tine_knock = 0.0
    engine.note_off(note)
    without = np.concatenate([start, render(engine, 1.2)])
    return (with_it - without)[len(start):]


def test_the_damper_lands_with_a_faint_thud():
    added = thud()
    loudest = np.abs(added).max()
    assert 0.004 < loudest < 0.06
    assert np.abs(added[:int(0.05 * RATE)]).max() == loudest
    assert np.abs(added[int(0.12 * RATE):]).max() < loudest * 0.05


def test_the_thud_is_dull_and_stronger_in_the_bass():
    low, high = thud(note=36), thud(note=96)
    assert np.abs(low).max() > np.abs(high).max() * 1.5
    part = low.mean(axis=1)[:int(0.1 * RATE)]
    spectrum = np.abs(np.fft.rfft(part)) ** 2
    frequencies = np.fft.rfftfreq(len(part), 1 / RATE)
    assert spectrum[frequencies < 1000].sum() > spectrum.sum() * 0.9


def test_no_knock_means_no_thud():
    assert np.abs(thud(knock=0.0)).max() == 0.0


def test_no_two_thuds_are_the_same():
    engine = tine(tine_knock=0.8)
    tails = []
    for _ in range(3):
        engine.note_on(43, 100)
        render(engine, HELD)
        engine.note_off(43)
        tails.append(render(engine, 0.2))
        render(engine, 1.5)
    assert np.abs(tails[1] - tails[2]).max() > 0.001


@pytest.mark.parametrize("note", [31, 60, 91])
def test_letting_go_does_not_click(note):
    audio = released(note=note, velocity=120, tine_knock=0.8)
    held_step = biggest_step(audio, HELD - 0.2, HELD - 0.01)
    assert biggest_step(audio, HELD - 0.005, HELD + 0.1) <= held_step * 1.2


def test_striking_a_key_again_while_it_is_being_damped():
    engine = tine()                           # a knock would hide a click
    engine.note_on(48, 110)
    first = render(engine, 0.5)
    engine.note_off(48)
    damping = render(engine, 0.03)
    engine.note_on(48, 110)
    again = render(engine, 0.6)
    audio = np.concatenate([first, damping, again])
    assert biggest_step(audio, 0.52, 0.6) <= biggest_step(audio, 0.0, 0.08) * 1.15
    assert loudness(again, 0.3, 0.5) > loudness(first, 0.3, 0.5) * 0.8


def test_other_waveforms_release_as_before():
    times = [seconds_to_fall(released(note=n, waveform="sine", release=0.2))
             for n in (45, 93)]
    assert times[0] == pytest.approx(times[1], abs=0.03)


def test_the_arm_version_has_no_dampers(monkeypatch):
    # The whole engine has to be built as an ARM one, or it renders nothing
    monkeypatch.setattr(SynthEngine, "_IS_ARM", True)
    times = []
    for note in (45, 93):
        engine = tine()
        engine.note_on(note, 100)
        held = render(engine, HELD)
        assert loudness(held, HELD - 0.1, HELD) > 0.05
        engine.note_off(note)
        times.append(seconds_to_fall(np.concatenate([held, render(engine, 1.2)]), 20.0))
    assert max(times) < 1.2 and max(times) < min(times) * 1.35
