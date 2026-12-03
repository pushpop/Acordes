# ABOUTME: Tests the PSTR piano heard from the player's seat (desktop): spread attack, early reflections, a small
# ABOUTME: room, the keybed thump, and the engine around them. Run: uv run python -m pytest tests/test_piano_seat.py -q
import numpy as np
import pytest
from scipy.signal import butter, lfilter

from music.piano_seat import LISTENS, PlayerSeat, keybed_thump
from music.synth_engine import SynthEngine
from tests.test_piano_string_wave import level, seconds, steady

RATE = 48000


def run(left, right=None, block=256, seat=None):
    seat = seat or PlayerSeat(RATE)
    right = left if right is None else right
    parts = [seat.process(left[i:i + block], right[i:i + block]) for i in range(0, len(left), block)]
    return np.concatenate([p[0] for p in parts]), np.concatenate([p[1] for p in parts])


def impulse(length=2.0):
    x = np.zeros(int(length * RATE), np.float32)
    x[0] = 1.0
    return x


def rms(a, start, end):
    return float(np.sqrt(np.mean(a[int(start * RATE):int(end * RATE)] ** 2)))


def noise(length=2.0, seed=3):
    return np.random.default_rng(seed).uniform(-0.2, 0.2, int(length * RATE)).astype(np.float32)


def test_one_click_arrives_spread_over_a_few_hundredths_of_a_second():
    left, _ = run(impulse())
    energy = left ** 2
    assert energy[0] < 0.7 * energy.sum()
    assert energy[int(0.001 * RATE):int(0.03 * RATE)].sum() > 0.08 * energy.sum()


def test_each_ear_gets_its_own_reflections():
    left, right = run(impulse())
    early = slice(int(0.001 * RATE), int(0.04 * RATE))
    apart = left[early] - right[early]
    assert np.sqrt(np.mean(apart ** 2)) > 0.15 * np.sqrt(np.mean(left[early] ** 2))


def test_the_room_is_small():
    left, _ = run(impulse())
    assert rms(left, 0.15, 0.25) > 0.0
    assert rms(left, 0.9, 1.0) < 0.01 * rms(left, 0.05, 0.15)


def test_the_loudness_stays_about_the_same():
    # A piano's weight of sound: mostly below 2 kHz
    x = lfilter(*butter(2, 2000.0 / (RATE / 2)), noise()).astype(np.float32)
    left, _ = run(x)
    assert 0.85 < rms(left, 0.5, 2.0) / rms(x, 0.5, 2.0) < 1.2


def test_the_far_end_of_the_strings_loses_a_little_of_its_top():
    def gain(low, high):
        x = noise(4.0)
        left, _ = run(x)
        f = np.fft.rfftfreq(len(x), 1 / RATE)
        band = (f >= low) & (f < high)
        return float(np.sqrt((np.abs(np.fft.rfft(left))[band] ** 2).sum()
                             / (np.abs(np.fft.rfft(x))[band] ** 2).sum()))
    assert 0.55 < gain(9000, 14000) / gain(400, 1500) < 0.9


def test_it_sleeps_when_quiet_and_can_be_silenced():
    seat = PlayerSeat(RATE)
    run(np.concatenate([noise(0.2), np.zeros(3 * RATE, np.float32)]), seat=seat)
    assert not seat.awake
    run(noise(0.2), seat=seat)
    assert seat.awake
    seat.reset()
    left, right = seat.process(np.zeros(256, np.float32), np.zeros(256, np.float32))
    assert not seat.awake and not left.any() and not right.any()


def test_the_buffer_size_does_not_change_the_sound():
    x = noise(0.5)
    a, _ = run(x, block=256)
    b, _ = run(x, block=1024)
    assert np.allclose(a[:len(b)], b[:len(a)], atol=1e-6)


# ── The keybed ───────────────────────────────────────────────────

def test_the_key_lands_on_its_bed_with_a_low_thump_louder_when_struck_harder():
    soft, hard = keybed_thump(0.3, RATE), keybed_thump(1.0, RATE)
    assert np.abs(hard).max() > 3.0 * np.abs(soft).max() > 0.0
    assert np.abs(hard).max() < 0.15
    assert abs(hard[0]) < 0.001 and np.abs(hard[-200:]).max() < 0.001
    spectrum = np.abs(np.fft.rfft(hard, 8192)) ** 2
    f = np.fft.rfftfreq(8192, 1 / RATE)
    assert spectrum[f < 300].sum() > 0.85 * spectrum.sum()


# ── Where one listens from ───────────────────────────────────────

def placed(position, x):
    seat = PlayerSeat(RATE)
    seat.set_position(position)
    return run(x, seat=seat)


def test_there_are_three_places_to_listen_from():
    assert list(LISTENS) == ["close", "player", "room"]
    assert PlayerSeat(RATE).position == "player"
    seat = PlayerSeat(RATE)
    seat.set_position("nowhere")
    assert seat.position == "player"


def test_close_leaves_the_sound_as_it_comes():
    x = noise(0.5)
    left, right = placed("close", x)
    assert np.array_equal(left, x) and np.array_equal(right, x)


def test_the_room_is_further_off_than_the_seat():
    burst = np.concatenate([noise(0.3), np.zeros(2 * RATE, np.float32)])
    near, _ = placed("player", burst)
    far, _ = placed("room", burst)
    assert rms(far, 0.7, 0.9) > 3.0 * rms(near, 0.7, 0.9)
    x = lfilter(*butter(2, 2000.0 / (RATE / 2)), noise()).astype(np.float32)
    assert 0.7 < rms(placed("room", x)[0], 0.5, 2.0) / rms(placed("player", x)[0], 0.5, 2.0) < 1.3
    click_far, click_near = placed("room", impulse())[0], placed("player", impulse())[0]
    assert abs(click_far[0]) < abs(click_near[0])


@pytest.mark.parametrize("first, then", [("player", "close"), ("close", "player"), ("player", "room")])
def test_moving_while_a_note_sounds_does_not_click(first, then):
    t = np.arange(RATE) / RATE
    x = (0.3 * np.sin(2 * np.pi * 220 * t)).astype(np.float32)
    seat = PlayerSeat(RATE)
    seat.set_position(first)
    a, _ = run(x[:RATE // 2], seat=seat)
    seat.set_position(then)
    b, _ = run(x[RATE // 2:], seat=seat)
    joined = np.concatenate([a, b])
    assert np.abs(np.diff(joined[RATE // 4:])).max() < 2.0 * np.abs(np.diff(x)).max()


def test_moving_close_lets_the_room_die_away():
    seat = PlayerSeat(RATE)
    run(noise(0.3), seat=seat)
    seat.set_position("close")
    left, _ = run(np.zeros(3 * RATE, np.float32), seat=seat)
    assert rms(left, 0.05, 0.1) > 0.0
    assert not left[-RATE // 4:].any() and not seat.awake


# ── In the engine ────────────────────────────────────────────────

def test_the_engine_moves_the_listener():
    def heard(**settings):
        engine = steady(**settings)
        engine.note_on(60, 100)
        return seconds(engine, 0.5)

    bare = steady()
    bare._piano_seat = None
    bare.note_on(60, 100)
    assert np.array_equal(heard(piano_listen="close"), seconds(bare, 0.5))
    assert not np.array_equal(heard(piano_listen="room"), heard(piano_listen="player"))
    assert steady(piano_listen="nowhere").piano_listen == "player"

def played(waveform="piano_string", seated=True):
    engine = steady(waveform=waveform)
    if not seated:
        engine._piano_seat = None
    engine.note_on(60, 100)
    return seconds(engine, 0.5)


def test_the_piano_is_heard_from_the_seat():
    assert level(played() - played(seated=False), 0.0, 0.4) > 0.005


def test_the_other_waves_are_left_alone():
    assert np.array_equal(played("sawtooth"), played("sawtooth", seated=False))


def test_all_notes_off_empties_the_room():
    engine = steady()
    engine.note_on(60, 100)
    seconds(engine, 0.3)
    engine.all_notes_off()
    assert level(seconds(engine, 0.5), 0.2, 0.45) == 0.0


def test_the_arm_build_has_no_seat(monkeypatch):
    monkeypatch.setattr(SynthEngine, "_IS_ARM", True)
    assert steady()._piano_seat is None
