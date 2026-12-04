# ABOUTME: Tests Binaural listening on PSTR (desktop, headphones): a round head between the ears sets the time,
# ABOUTME: level and brightness each hears. Run: uv run python -m pytest tests/test_piano_binaural.py -q
import numpy as np
import pytest

from music.piano_ears import EarState, hear
from music.piano_map import placement
from music.piano_seat import LISTENS, PlayerSeat
from music.synth_engine import SynthEngine
from tests.test_piano_seat import impulse, noise, run
from tests.test_piano_string_wave import level, seconds, steady

RATE = 48000


def test_binaural_is_a_fourth_place_to_listen_from():
    assert list(LISTENS) == ["close", "player", "room", "binaural"]
    assert LISTENS["binaural"] == "Binaural"
    seat = PlayerSeat(RATE)
    seat.set_position("binaural")
    assert seat.position == "binaural" and seat.thump > 0.0


def test_the_head_delays_the_further_ear_by_a_real_head_s_time():
    low, middle, high = (placement(n, "binaural") for n in (28, 64, 100))
    assert 0.0002 < low.delay_right < 0.00065 and low.delay_left == 0.0
    assert 0.0002 < high.delay_left < 0.00065 and high.delay_right == 0.0
    assert middle.delay_left < 0.00003 and middle.delay_right < 0.00003
    assert low.delay_right > 2.0 * placement(28, "player").delay_right


def test_the_nearer_ear_hears_brighter_and_the_further_duller():
    low, middle, high = (placement(n, "binaural") for n in (28, 64, 100))
    assert low.bright_left > 1.2 and low.bright_right < 0.7
    assert high.bright_right > 1.3 and high.bright_left < 0.5
    assert abs(middle.bright_left - 1.0) < 0.08 and abs(middle.bright_right - 1.0) < 0.05
    assert low.pan == high.pan == 0.5                       # the head, not a pan control, sets left and right


def sine(hz, n=RATE // 2):
    return (0.3 * np.sin(2 * np.pi * hz * np.arange(n) / RATE)).astype(np.float32)


def ears_apart(hz, note=28):
    left, right = hear(sine(hz), placement(note, "binaural"), EarState(), RATE)
    return 20 * np.log10(level(left, 0.1, 0.4) / level(right, 0.1, 0.4))


def test_the_head_shades_the_highs_and_lets_the_lows_round():
    assert abs(ears_apart(100.0)) < 1.5
    assert ears_apart(8000.0) > 8.0
    assert ears_apart(8000.0, 100) < -8.0


def test_the_ears_carry_over_from_one_buffer_to_the_next():
    place, x = placement(100, "binaural"), noise(0.2)
    whole = hear(x, place, EarState(), RATE)
    state = EarState()
    parts = [hear(x[i:i + 256], place, state, RATE) for i in range(0, len(x), 256)]
    for ear in (0, 1):
        assert np.allclose(np.concatenate([p[ear] for p in parts]), whole[ear], atol=1e-5)


def seated(position, x):
    seat = PlayerSeat(RATE)
    seat.set_position(position)
    return run(x, seat=seat)


def test_the_walls_answer_each_ear_from_their_own_directions():
    left, right = seated("binaural", impulse())
    player_left, _ = seated("player", impulse())
    early = slice(30, int(0.035 * RATE))
    assert not np.allclose(left[early], right[early], atol=1e-3)
    assert not np.allclose(left[early], player_left[early], atol=1e-3)


@pytest.mark.parametrize("first, then", [("player", "binaural"), ("binaural", "close"), ("binaural", "room")])
def test_changing_place_while_a_note_sounds_does_not_click(first, then):
    x = sine(220.0, RATE)
    seat = PlayerSeat(RATE)
    seat.set_position(first)
    a, _ = run(x[:RATE // 2], seat=seat)
    seat.set_position(then)
    b, _ = run(x[RATE // 2:], seat=seat)
    joined = np.concatenate([a, b])
    assert np.abs(np.diff(joined[RATE // 4:])).max() < 2.0 * np.abs(np.diff(x)).max()


# ── In the engine ────────────────────────────────────────────────

def played(listen, *notes, velocity=100):
    engine = steady(piano_listen=listen)
    for note in notes:
        engine.note_on(note, velocity)
    return engine, seconds(engine, 0.8)


@pytest.mark.parametrize("note", [28, 48, 64, 84, 100])
def test_binaural_is_about_as_loud_as_the_player_s_seat(note):
    def loud(listen):
        audio = played(listen, note)[1]
        return np.sqrt(level(audio[:, :1], 0.05, 0.7) ** 2 + level(audio[:, 1:], 0.05, 0.7) ** 2)
    assert abs(20 * np.log10(loud("binaural") / loud("player"))) < 3.0


def test_each_voice_takes_its_place_around_the_head():
    engine, audio = played("binaural", 28)
    assert any(v.ear_place == placement(28, "binaural") for v in engine.voices)
    left, right = audio[int(0.05 * RATE):, 0], audio[int(0.05 * RATE):, 1]
    spectrum = lambda x: np.abs(np.fft.rfft(x)) ** 2
    f = np.fft.rfftfreq(len(left), 1 / RATE)
    highs = (f > 1500) & (f < 6000)
    assert spectrum(left)[highs].sum() > 2.0 * spectrum(right)[highs].sum()


def test_two_chords_never_clip_binaurally():
    audio = played("binaural", 36, 48, 55, 60, 64, 67, 96, velocity=127)[1]
    assert np.abs(audio).max() < 0.99


def test_the_arm_build_has_no_binaural(monkeypatch):
    monkeypatch.setattr(SynthEngine, "_IS_ARM", True)
    engine, _ = played("binaural", 60)
    assert all(v.ear_place is None for v in engine.voices)


@pytest.mark.parametrize("note", [28, 40])
def test_a_bass_note_leans_left_and_its_lows_stay_near_even(note):
    audio = played("binaural", note)[1][int(0.05 * RATE):]
    power = [np.abs(np.fft.rfft(audio[:, ear] * np.hanning(len(audio)))) ** 2 for ear in (0, 1)]
    f = np.fft.rfftfreq(len(audio), 1 / RATE)
    lean = lambda a, b: 10 * np.log10(power[0][(f >= a) & (f < b)].sum() / power[1][(f >= a) & (f < b)].sum())
    assert lean(1000, 9000) > 1.5
    assert abs(lean(20, 400)) < 2.5
