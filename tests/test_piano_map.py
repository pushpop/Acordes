# ABOUTME: Tests the PSTR piano's string map (desktop): lengths, the crossed bass strings, two bridges, and where
# ABOUTME: each note reaches the listener's two ears from. Run: uv run python -m pytest tests/test_piano_map.py -q
import numpy as np
import pytest

from music.piano_ears import EarState, hear
from music.piano_map import bridge_point, hammer_point, on_bass_bridge, placement, string_length
from music.soundboard import Soundboard
from tests.test_piano_string_wave import level, seconds, steady

RATE = 48000
KEYS = range(21, 109)


def test_the_strings_run_from_two_metres_to_five_centimetres():
    lengths = [string_length(n) for n in KEYS]
    assert lengths[0] == pytest.approx(2.01) and lengths[-1] == pytest.approx(0.052)
    assert all(a > b for a, b in zip(lengths, lengths[1:]))
    assert 1.7 < string_length(72) / string_length(84) < 2.1        # near halving per octave up high


def crosses(a, b):
    """Whether two strings pass over each other, seen from above."""
    def side(p, q, r):
        return np.sign((q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0]))
    p, q, r, s = hammer_point(a), bridge_point(a), hammer_point(b), bridge_point(b)
    return side(p, q, r) != side(p, q, s) and side(r, s, p) != side(r, s, q)


def test_the_bass_strings_cross_over_the_tenor_ones():
    assert crosses(30, 48)
    assert not crosses(60, 72) and not crosses(24, 36)


def test_the_bass_has_its_own_bridge():
    assert on_bass_bridge(40) and not on_bass_bridge(41)


def test_close_listening_places_nothing():
    assert placement(60, "close") is None


def test_the_player_hears_each_key_from_its_own_place():
    pans = [placement(n, "player").pan for n in KEYS]
    assert pans[0] < 0.42 and pans[-1] > 0.65
    assert all(b - a > -0.03 for a, b in zip(pans, pans[1:]))       # no leaps, not even at the break
    low, high = placement(28, "player"), placement(100, "player")
    assert low.delay_right > 0.0 == low.delay_left                  # the further ear hears it later
    assert high.delay_left > 0.0 == high.delay_right
    assert max(max(p.delay_left, p.delay_right) for p in (placement(n, "player") for n in KEYS)) <= 0.0003
    assert low.shade_right > 0.0 == low.shade_left                  # and duller, behind the head


def test_from_the_room_the_piano_is_narrower():
    for n in (28, 84):
        near, far = placement(n, "player"), placement(n, "room")
        assert abs(far.pan - 0.5) < 0.6 * abs(near.pan - 0.5)
        assert far.delay_left + far.delay_right < 0.6 * (near.delay_left + near.delay_right)


def noise(n=4096):
    return np.random.default_rng(3).standard_normal(n).astype(np.float32)


def test_the_far_ear_gets_the_note_later_and_duller_and_the_near_ear_as_it_is():
    place, x = placement(84, "player"), noise()
    left, right = hear(x, place, EarState(), RATE)
    assert np.array_equal(right, x)
    n = int(round(place.delay_left * RATE))
    assert n > 3 and np.abs(left[:n]).max() == 0.0
    assert np.corrcoef(left[n:], x[:-n])[0, 1] > 0.8
    top = lambda y: np.sum(np.abs(np.fft.rfft(y))[1200:] ** 2)
    assert top(left) < 0.8 * top(x)


def test_the_ears_carry_over_from_one_buffer_to_the_next():
    place, x = placement(84, "player"), noise()
    whole, _ = hear(x, place, EarState(), RATE)
    state = EarState()
    parts = np.concatenate([hear(x[i:i + 256], place, state, RATE)[0] for i in range(0, len(x), 256)])
    assert np.allclose(parts, whole, atol=1e-5)


# ── The soundboard's two bridges ─────────────────────────────────

def lowest_modes(notes):
    """The share of a blow's board sound that goes into the lowest modes, averaged over some keys."""
    board = Soundboard(RATE)
    low = board.freqs < 150.0
    strikes = [board.strike(n, 0.8, 0.5) ** 2 for n in notes]
    return float(np.mean([s[low].sum() / s.sum() for s in strikes]))


def test_the_bass_bridge_drives_the_lowest_board_modes_less():
    assert lowest_modes(range(34, 41)) < 0.8 * lowest_modes(range(41, 48))


# ── In the engine ────────────────────────────────────────────────

@pytest.mark.parametrize("note", [24, 36, 48, 60, 72, 84, 96, 105])
def test_a_placed_note_survives_being_summed_to_mono(note):
    engine = steady()
    engine.note_on(note, 100)
    audio = seconds(engine, 0.6)
    stereo = np.sqrt(0.5 * (level(audio[:, :1], 0.05, 0.5) ** 2 + level(audio[:, 1:], 0.05, 0.5) ** 2))
    assert 20 * np.log10(level(audio.mean(axis=1, keepdims=True), 0.05, 0.5) / stereo) > -3.0


def test_the_voice_takes_its_place_at_the_strike():
    engine = steady()
    engine.note_on(96, 100)
    seconds(engine, 0.1)
    assert any(v.ear_place == placement(96, "player") for v in engine.voices)
    close = steady(piano_listen="close")
    close.note_on(96, 100)
    seconds(close, 0.1)
    assert all(v.ear_place is None for v in close.voices)
