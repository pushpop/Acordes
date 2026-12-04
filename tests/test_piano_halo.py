# ABOUTME: Tests the soundboard halo of the PSTR piano (desktop): the short ring that higher notes leave behind
# ABOUTME: once the damper has taken the string. Run: uv run python -m pytest tests/test_piano_halo.py -q
import numpy as np
import pytest

from music.piano_body import PianoBody
from tests.test_piano_body import RATE, burst, rms, run
from tests.test_piano_string_wave import level, seconds, steady


@pytest.mark.parametrize("hz", [700.0, 1500.0, 3000.0])
def test_a_high_sound_leaves_a_short_ring_behind(hz):
    left, _ = run(burst(hz))
    sounding = rms(left, 0.1, 0.2)
    assert rms(left, 0.25, 0.35) > 0.12 * sounding
    assert rms(left, 1.3, 1.4) < 0.01 * sounding


def test_the_halo_is_shorter_than_the_low_bloom():
    def kept(hz):
        left, _ = run(burst(hz))
        return rms(left, 0.7, 0.8) / rms(left, 0.25, 0.35)
    assert kept(1500.0) < 0.5 * kept(150.0)


def test_every_high_note_is_answered_much_alike():
    def note(n):
        f = 440.0 * 2 ** ((n - 69) / 12)
        return sum(burst(f * k, 0.5, 0.2) / k for k in range(1, 4)).astype(np.float32)
    levels = np.array([rms(run(note(n))[0], 0.25, 0.4) for n in range(72, 90)])
    assert np.std(20 * np.log10(levels)) < 4.5


def test_the_halo_s_two_sides_differ_and_it_can_be_silenced():
    left, right = run(burst(1500.0, 1.0))
    assert np.corrcoef(left, right)[0, 1] < 0.95
    instrument = PianoBody(RATE)
    run(burst(1500.0, 0.2), instrument=instrument)
    assert instrument.awake
    instrument.reset()
    assert not instrument.process(np.zeros(256, np.float32), 0.5)[0].any()


def halo_alone(note):
    """What the halo adds to a tapped note, in decibels against the note while its key is down."""
    def tap(halo):
        engine = steady(release=0.35)
        engine._piano_seat = None
        if not halo:
            engine._piano_body._halo_level = 0.0
        engine.note_on(note, 100)
        held = seconds(engine, 0.2)
        engine.note_off(note, 64)
        return held, seconds(engine, 2.0)

    (held, tail), (dry_held, dry_tail) = tap(True), tap(False)
    ref = level(dry_held, 0.05, 0.2)
    at = lambda audio, a, b: 20 * np.log10(level(audio, a, b) / ref + 1e-9)
    added = tail - dry_tail
    return at(held - dry_held, 0.05, 0.2), at(added, 0.3, 0.4), at(added, 1.4, 1.6)


@pytest.mark.parametrize("note", [76, 79, 84, 87])
def test_a_damped_high_note_leaves_something_behind(note):
    held, soon, late = halo_alone(note)
    assert held < -9.0                    # it surrounds the note, it does not swamp it
    assert -50.0 < soon < -24.0           # still there a third of a second after the damper
    assert late < -65.0                   # and soon gone
