# ABOUTME: Tests the sympathetic strings: with the pedal down undamped strings ring in answer to what is played.
# ABOUTME: Run: uv run python -m pytest tests/test_piano_resonance.py -q
import math

import numpy as np

from music.piano_resonance import CrossedStrings, SympatheticStrings
from music.synth_engine import SynthEngine
from tests.test_piano_string_wave import level, seconds, steady

RATE = 48000
BLOCK = 256


def tone(hz, s):
    return np.sin(2 * np.pi * hz * np.arange(int(s * RATE)) / RATE).astype(np.float32)


def run(strings, signal, pedal):
    return np.concatenate([strings.process(signal[i:i + BLOCK], pedal) for i in range(0, len(signal), BLOCK)])


def after_a_tone(hz, pedal):
    strings = SympatheticStrings(RATE)
    run(strings, tone(hz, 1.0), True)
    return run(strings, np.zeros(RATE, np.float32), pedal)


def rms(a):
    return float(np.sqrt(np.mean(a ** 2)))


def test_a_string_rings_on_after_the_sound_that_woke_it():
    assert rms(after_a_tone(220.0, True)[RATE // 2:]) > 0.02


def test_a_pitch_no_string_has_wakes_much_less():
    between = 220.0 * 2 ** (0.5 / 12)
    assert rms(after_a_tone(between, True)) < 0.4 * rms(after_a_tone(220.0, True))


def test_the_dampers_stop_the_strings():
    assert rms(after_a_tone(220.0, False)[RATE // 2:]) < 0.002


def test_silence_stays_silent_and_the_level_is_bounded():
    strings = SympatheticStrings(RATE)
    assert np.all(run(strings, np.zeros(4096, np.float32), True) == 0.0)
    assert np.abs(run(strings, tone(220.0, 4.0), True)).max() < 1.2


def test_reset_silences_it():
    strings = SympatheticStrings(RATE)
    run(strings, tone(220.0, 1.0), True)
    strings.reset()
    assert rms(run(strings, np.zeros(4096, np.float32), True)) == 0.0


def played(pedal, resonance=True):
    engine = steady()
    if not resonance:
        engine._sympathetic = None
    engine.sustain_pedal_change(pedal)
    engine.note_on(57, 110)
    return seconds(engine, 1.5)


def test_the_pedal_wakes_the_other_strings_in_the_engine():
    with_strings, without = played(True), played(True, resonance=False)
    difference = with_strings - without
    assert level(difference, 0.5, 1.5) > 0.05 * level(without, 0.5, 1.5)
    assert np.abs(with_strings).max() < 0.99


def test_without_the_pedal_nothing_changes():
    assert np.allclose(played(False), played(False, resonance=False), atol=1e-6)


def test_the_arm_build_has_no_sympathetic_strings(monkeypatch):
    monkeypatch.setattr(SynthEngine, "_IS_ARM", True)
    assert np.allclose(played(True), played(True, resonance=False), atol=1e-6)


# ── Two groups of strings, one on each bridge ────────────────────

def crossed(hz, on_bass_bridge=True, s=1.0, pedal=True):
    """The two bridges' answer after a tone that comes in over one of them: (left, right)."""
    strings = CrossedStrings(RATE)
    quiet = np.zeros(int(s * RATE), np.float32)
    sound = np.concatenate([tone(hz, s), quiet])
    still = np.zeros_like(sound)
    bass, others = (sound, still) if on_bass_bridge else (still, sound)
    parts = [strings.process(bass[i:i + BLOCK], others[i:i + BLOCK], pedal) for i in range(0, len(sound), BLOCK)]
    return tuple(np.concatenate([p[ear] for p in parts])[int(s * RATE):] for ear in (0, 1))


def test_the_wound_bass_strings_answer_their_own_deep_notes():
    e1 = 440.0 * 2 ** ((28 - 69) / 12)
    assert rms(sum(crossed(e1))) > 4.0 * rms(2 * after_a_tone(e1, True))


def test_a_string_group_is_driven_most_through_its_own_bridge():
    e1 = 440.0 * 2 ** ((28 - 69) / 12)
    assert rms(sum(crossed(e1, True))) > 1.5 * rms(sum(crossed(e1, False)))


def test_the_bass_strings_cross_to_the_right_of_the_tenor_ones():
    def lean(on_bass_bridge):
        left, right = crossed(220.0, on_bass_bridge)
        return rms(right) / rms(left)
    assert lean(True) > 1.15 * lean(False)


def test_the_two_groups_together_are_about_as_loud_as_before():
    for hz in (130.8, 220.0, 440.0):
        left, right = crossed(hz, False)
        old = rms(after_a_tone(hz, True))
        assert 0.6 * old < math.sqrt(0.5 * (rms(left) ** 2 + rms(right) ** 2)) < 1.6 * old


def test_the_dampers_stop_both_groups_and_reset_silences_them():
    left, right = crossed(220.0, pedal=False)
    assert not left.any() and not right.any()
    strings = CrossedStrings(RATE)
    strings.process(tone(220.0, 0.5), tone(220.0, 0.5), True)
    strings.reset()
    left, right = strings.process(np.zeros(BLOCK, np.float32), np.zeros(BLOCK, np.float32), True)
    assert not left.any() and not right.any()


def test_in_the_engine_a_bass_note_s_answer_sits_right_of_a_tenor_note_s():
    def lean(note):
        def go(resonance):
            engine = steady()
            engine._piano_body = engine._piano_seat = None
            if not resonance:
                engine._sympathetic = None
            engine.sustain_pedal_change(True)
            engine.note_on(note, 110)
            return seconds(engine, 1.5)
        added = go(True) - go(False)
        return level(added[:, 1:], 0.5, 1.5) / level(added[:, :1], 0.5, 1.5)
    assert lean(28) > 1.15 * lean(52)
