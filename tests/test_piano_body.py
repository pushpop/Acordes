# ABOUTME: Tests the body bloom of the PSTR piano: board and case ringing on, low and middle range longest,
# ABOUTME: in stereo, then falling silent. Run: uv run python -m pytest tests/test_piano_body.py -q
import numpy as np

from music.piano_body import PianoBody

RATE = 48000


def run(sound, body=0.5, block=256, instrument=None):
    instrument = instrument or PianoBody(RATE)
    parts = [instrument.process(sound[i:i + block], body) for i in range(0, len(sound), block)]
    return np.concatenate([p[0] for p in parts]), np.concatenate([p[1] for p in parts])


def burst(hz, length=3.0, on=0.2):
    t = np.arange(int(length * RATE)) / RATE
    return (0.3 * np.sin(2 * np.pi * hz * t) * (t < on)).astype(np.float32)


def rms(a, start, end):
    return float(np.sqrt(np.mean(a[int(start * RATE):int(end * RATE)] ** 2)))


def test_it_rings_on_after_the_sound_has_stopped_then_dies():
    left, _ = run(burst(131.0))
    assert rms(left, 0.35, 0.45) > 0.1 * rms(left, 0.1, 0.2)
    assert rms(left, 1.9, 2.0) < 0.01 * rms(left, 0.1, 0.2)


def test_the_low_range_blooms_far_more_than_the_highs():
    low, _ = run(burst(150.0))
    high, _ = run(burst(4000.0))
    assert rms(low, 0.25, 0.5) > 3.0 * rms(high, 0.25, 0.5)      # the highs leave only the fainter halo


def test_every_low_note_is_answered_much_alike():
    # A real body has its own peaks and dips; no note may stand far out of the rest
    def note(n):
        f = 440.0 * 2 ** ((n - 69) / 12)
        return sum(burst(f * k, 0.5, 0.5) / k for k in range(1, 6)).astype(np.float32)
    levels = np.array([rms(run(note(n))[0], 0.3, 0.5) for n in range(36, 61)])
    assert np.std(20 * np.log10(levels)) < 4.5
    assert levels.max() < 7.0 * levels.min()


def test_the_two_sides_are_not_the_same():
    left, right = run(burst(220.0))
    # Wide enough to have room in it, narrow enough that a note stays where it was struck
    assert np.corrcoef(left[:RATE], right[:RATE])[0, 1] < 0.95


def test_no_body_no_sound():
    left, right = run(burst(131.0), body=0.0)
    assert not left.any() and not right.any()


def test_it_goes_to_sleep_and_can_be_silenced():
    instrument = PianoBody(RATE)
    run(burst(131.0, 4.0), instrument=instrument)
    assert not instrument.awake
    run(burst(131.0, 0.2), instrument=instrument)
    assert instrument.awake
    instrument.reset()
    assert not instrument.awake
    assert not instrument.process(np.zeros(256, np.float32), 0.5)[0].any()


def test_the_buffer_size_does_not_change_the_sound():
    a, _ = run(burst(131.0, 0.5), block=256)
    b, _ = run(burst(131.0, 0.5), block=1024)
    assert np.allclose(a[:len(b)], b[:len(a)], atol=1e-6)


def test_the_bloom_leans_to_the_side_the_note_is_on():
    def sides(lean):
        instrument = PianoBody(RATE)
        x = burst(131.0, 1.0, 0.5)
        parts = [instrument.process(x[i:i + 256], 0.5, lean) for i in range(0, len(x), 256)]
        return [rms(np.concatenate([p[ear] for p in parts]), 0.3, 0.9) for ear in (0, 1)]
    left, right = sides(0.3)
    plain_left, plain_right = sides(0.0)
    assert left / right > 1.5 * plain_left / plain_right
