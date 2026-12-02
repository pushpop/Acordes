# ABOUTME: Tests the soundboard modes of the PSTR piano: one fixed set of board resonances, rung by the hammer's
# ABOUTME: pulse at each note's place on the bridge. Run: uv run python -m pytest tests/test_soundboard.py -q
import numpy as np

from music.soundboard import Soundboard
from music.synth_engine import SynthEngine
from tests.test_piano_string_wave import seconds, steady

RATE = 48000


def board():
    return Soundboard(RATE)


def response(sb, note=60, velocity=0.8, body=0.5, length=0.8):
    amps = sb.strike(note, velocity, body)
    return np.concatenate([sb.render(amps, i, 256) for i in range(0, int(length * RATE), 256)])


def rms(a):
    return float(np.sqrt(np.mean(a ** 2)))


def centroid(a):
    mags = np.abs(np.fft.rfft(a * np.hanning(len(a))))
    freqs = np.fft.rfftfreq(len(a), 1 / RATE)
    return float((mags * freqs).sum() / mags.sum())


def test_the_board_has_one_fixed_set_of_modes_across_the_low_and_middle_range():
    sb = board()
    assert len(sb.freqs) >= 30
    assert sb.freqs.min() >= 50.0 and sb.freqs.max() <= 2500.0
    assert np.all(np.diff(sb.freqs) > 0)
    assert np.array_equal(board().freqs, sb.freqs)            # the same board every time


def test_the_board_rings_briefly_and_dies_before_the_strings():
    a = response(board())
    assert rms(a[:int(0.1 * RATE)]) > 10.0 * rms(a[int(0.5 * RATE):int(0.6 * RATE)])
    assert np.all(board().taus < 0.5) and np.all(board().taus > 0.01)


def test_low_board_modes_ring_longer_than_high_ones():
    sb = board()
    assert sb.taus[0] > 2.0 * sb.taus[-1]


def test_a_harder_blow_is_louder_and_reaches_higher_modes():
    sb = board()
    soft, hard = response(sb, velocity=0.2), response(sb, velocity=1.0)
    assert np.abs(hard).max() > 2.0 * np.abs(soft).max()
    assert centroid(hard[:int(0.2 * RATE)]) > 1.3 * centroid(soft[:int(0.2 * RATE)])


def test_each_note_rings_the_board_from_its_own_place_on_the_bridge():
    sb = board()
    low, high = sb.strike(40, 0.8, 0.5), sb.strike(80, 0.8, 0.5)
    shape = lambda a: a / np.linalg.norm(a)
    assert np.abs(shape(low) - shape(high)).max() > 0.05
    assert np.allclose(sb.strike(40, 0.8, 0.5), low)          # a note always rings it the same way


def test_body_sets_how_loud_the_board_is():
    sb = board()
    assert np.abs(sb.strike(60, 0.8, 1.0)).sum() > 3.0 * np.abs(sb.strike(60, 0.8, 0.0)).sum()


def test_the_board_starts_from_silence_and_buffers_join_up():
    sb = board()
    amps = sb.strike(60, 1.0, 0.5)
    whole = sb.render(amps, 0, 4096)
    assert abs(whole[0]) < 1e-3 * np.abs(whole).max()
    pieces = np.concatenate([sb.render(amps, i, 256) for i in range(0, 4096, 256)])
    assert np.allclose(whole, pieces)
    assert np.all(sb.render(amps, 10 * RATE, 256) == 0.0)     # long finished


# ── In the engine ────────────────────────────────────────────────

def below_the_fundamental(note, board_on=True, body=0.5):
    engine = steady(piano_body=body)
    if not board_on:
        engine._soundboard = None
    engine.note_on(note, 110)
    audio = seconds(engine, 0.3).mean(axis=1)
    mags = np.abs(np.fft.rfft(audio * np.hanning(len(audio))))
    freqs = np.fft.rfftfreq(len(audio), 1 / RATE)
    f0 = 440.0 * 2 ** ((note - 69) / 12)
    return float((mags[(freqs > 60) & (freqs < 0.8 * f0)] ** 2).sum())


def test_a_high_note_carries_the_board_below_its_fundamental():
    assert below_the_fundamental(91) > 4.0 * below_the_fundamental(91, board_on=False)


def test_the_body_knob_turns_the_board_up():
    assert below_the_fundamental(91, body=1.0) > 2.0 * below_the_fundamental(91, body=0.1)


def test_the_arm_build_has_no_board(monkeypatch):
    monkeypatch.setattr(SynthEngine, "_IS_ARM", True)
    engine = steady()
    assert engine._soundboard is None
