# ABOUTME: Tests the electric piano "tine" waveform: tone, velocity, decay, clicks, UI and presets.
# ABOUTME: Run with: uv run python -m pytest tests/test_tine_waveform.py -q
from pathlib import Path

import numpy as np
import pytest
from scipy.signal import butter, sosfilt

from modes.synth_mode import SynthMode
from music import preset_manager
from music.preset_manager import DEFAULT_PARAMS, PresetManager
from tests.test_epiano_presets import (
    CHORD, PRESETS_DIR, RATE, brightness, engine_for, loudness, render, stored,
)
from tests.test_voice_regression import make_engine

PLAIN = dict(
    waveform="tine", cutoff=12000.0, resonance=0.0, key_tracking=0.0,
    attack=0.008, decay=0.01, sustain=1.0, release=0.12, vel_depth=0.0,
    partial_decay=0.5, tine_bark=0.5, tine_knock=0.0, amp_level=0.9,
)
TINE_PRESETS = {
    "ep_tine_mellow.json": "EP Tine Mellow",
    "ep_tine_tremolo.json": "EP Tine Tremolo",
    "ep_tine_bark.json": "EP Tine Bark",
    "ep_tine_stage.json": "EP Tine Stage",
    "ep_tine_suitcase.json": "EP Tine Suitcase",
    "ep_tine_ballad.json": "EP Tine Ballad",
    "ep_tine_funk.json": "EP Tine Funk",
    "ep_tine_bell.json": "EP Tine Bell",
}


def frequency(note):
    return 440.0 * 2 ** ((note - 69) / 12)


def play(note=60, velocity=100, seconds=1.0, **overrides):
    engine = make_engine(**{**PLAIN, **overrides})
    engine._tine_rng = np.random.default_rng(7)     # the same knock in every run
    engine._tine_variation = 0.0                    # tested in test_tine_variation.py
    engine.note_on(note, velocity)
    return render(engine, seconds)


def level_at(audio, hz, start, end, width=25.0):
    """The strongest spectrum value near hz between two times."""
    part = audio.mean(axis=1)[int(start * RATE):int(end * RATE)]
    spectrum = np.abs(np.fft.rfft(part * np.hanning(len(part))))
    frequencies = np.fft.rfftfreq(len(part), 1 / RATE)
    return float(spectrum[np.abs(frequencies - hz) <= width].max())


def decibels(audio, hz, start, end, reference):
    return 20 * np.log10(level_at(audio, hz, start, end) / level_at(audio, reference, start, end) + 1e-9)


# ── Tone ─────────────────────────────────────────────────────────

@pytest.mark.parametrize("note", [36, 60, 84])
def test_the_note_is_audible_at_its_own_pitch(note):
    audio = play(note=note)
    assert np.isfinite(audio).all()
    assert np.abs(audio).max() > 0.1
    part = audio.mean(axis=1)[RATE // 2:]
    spectrum = np.abs(np.fft.rfft(part * np.hanning(len(part))))
    strongest = np.fft.rfftfreq(len(part), 1 / RATE)[spectrum.argmax()]
    assert strongest == pytest.approx(frequency(note), rel=0.02)


def test_playing_harder_changes_the_tone_not_only_the_volume():
    soft, hard = (play(velocity=v, seconds=0.4) for v in (30, 125))
    f = frequency(60)
    assert decibels(hard, 2 * f, 0.05, 0.3, f) > decibels(soft, 2 * f, 0.05, 0.3, f) + 15
    assert brightness(hard, 0.05, 0.3) > brightness(soft, 0.05, 0.3) * 1.15


def test_a_hard_note_has_a_strong_second_harmonic():
    audio = play(velocity=125, seconds=0.4)
    f = frequency(60)
    assert decibels(audio, 2 * f, 0.05, 0.3, f) > -12


def test_the_brightness_fades_while_the_note_is_held():
    audio = play(velocity=120, seconds=2.0)
    assert brightness(audio, 0.05, 0.25) > brightness(audio, 1.6, 1.9) * 1.15


def test_a_gentle_metallic_strike_sounds_only_at_the_start():
    audio = play(velocity=120, seconds=1.0)
    f = frequency(60)
    tink = 7.11 * f
    assert -48 < decibels(audio, tink, 0.01, 0.05, f) < -32
    assert decibels(audio, tink, 0.6, 0.9, f) < -50


def edge(audio, start, end):
    """The share of the level between two times that lies well above the note."""
    mono = audio.mean(axis=1)
    cut = butter(4, 5 * frequency(60), "highpass", fs=RATE, output="sos")
    first, last = int(start * RATE), int(end * RATE)
    high = sosfilt(cut, mono)[first:last]
    return float(np.sqrt(np.mean(high ** 2) / np.mean(mono[first:last] ** 2)))


def test_the_brightness_eases_in_instead_of_snapping():
    audio = play(velocity=120, seconds=0.2)
    assert edge(audio, 0.002, 0.010) < edge(audio, 0.025, 0.045) * 0.8


def test_low_notes_ring_longer_than_high_notes():
    kept = []
    for note in (36, 60, 90):
        audio = play(note=note, seconds=2.5)
        kept.append(loudness(audio, 2.0, 2.5) / loudness(audio, 0.05, 0.3))
    assert kept[0] > kept[1] * 1.2 > kept[2] * 1.44
    assert kept[0] > 0.6 and kept[2] < 0.35


def test_partial_decay_sets_how_fast_the_brightness_fades():
    slow, fast = (brightness(play(velocity=120, partial_decay=p, seconds=0.8), 0.45, 0.7)
                  for p in (0.0, 1.0))
    assert slow > fast * 1.1


def test_bark_makes_the_tone_brighter():
    dull, bright = (brightness(play(velocity=110, tine_bark=b, seconds=0.4), 0.05, 0.3)
                    for b in (0.0, 1.0))
    assert bright > dull * 1.25


def test_very_high_notes_stay_clean():
    audio = play(note=100, velocity=127, tine_bark=1.0, seconds=0.5)
    f = frequency(100)
    part = audio.mean(axis=1)[RATE // 10:]
    spectrum = np.abs(np.fft.rfft(part * np.hanning(len(part))))
    frequencies = np.fft.rfftfreq(len(part), 1 / RATE)
    below = (frequencies > 100) & (frequencies < f * 0.9)
    assert spectrum[below].max() < spectrum.max() * 0.01


# ── Pickup ───────────────────────────────────────────────────────

@pytest.mark.parametrize("note", [76, 88])
def test_high_notes_keep_a_pickup_bite_when_played_hard(note):
    f = frequency(note)
    audio = play(note=note, velocity=127, seconds=0.4)
    assert decibels(audio, 2 * f, 0.08, 0.35, f) > -13
    assert decibels(audio, 3 * f, 0.08, 0.35, f) > -30


def test_a_soft_note_is_nearly_pure():
    f = frequency(60)
    audio = play(velocity=25, seconds=0.4)
    assert decibels(audio, 2 * f, 0.08, 0.35, f) < -22
    assert decibels(audio, 3 * f, 0.08, 0.35, f) < -30


def test_a_ringing_note_cleans_up_as_the_swing_shrinks():
    f = frequency(76)
    audio = play(note=76, velocity=127, seconds=3.0)
    assert decibels(audio, 2 * f, 2.6, 2.95, f) < decibels(audio, 2 * f, 0.08, 0.35, f) - 7


@pytest.mark.parametrize("note", [60, 84, 93, 100, 108])
def test_hard_high_notes_add_no_tones_between_the_harmonics(note):
    f = frequency(note)
    audio = play(note=note, velocity=127, tine_bark=1.0, seconds=0.6)
    part = audio.mean(axis=1)[int(0.2 * RATE):]
    spectrum = np.abs(np.fft.rfft(part * np.blackman(len(part))))
    frequencies = np.fft.rfftfreq(len(part), 1 / RATE)
    between = frequencies > 100
    for multiple in range(1, int(RATE / 2 / f) + 1):
        between &= np.abs(frequencies - multiple * f) > 60
    assert spectrum[between].max() < spectrum.max() * 0.003


def test_bark_does_not_change_the_volume_much():
    quiet, loud = (loudness(play(velocity=110, tine_bark=b, seconds=0.4), 0.08, 0.35)
                   for b in (0.0, 1.0))
    assert loud == pytest.approx(quiet, rel=0.2)


# ── Voicing ──────────────────────────────────────────────────────

def second_harmonic(voicing, velocity=90, note=72):
    f = frequency(note)
    audio = play(note=note, velocity=velocity, tine_voicing=voicing, seconds=0.4)
    return decibels(audio, 2 * f, 0.08, 0.35, f)


def test_a_warm_voicing_is_much_purer_than_a_barky_one():
    barky, usual, warm = (second_harmonic(v) for v in (0.0, 0.33, 1.0))
    assert barky > usual + 3
    assert usual > warm + 10
    assert warm < -22


def test_a_warm_voicing_still_gets_some_bite_when_played_hard():
    assert second_harmonic(1.0, velocity=127) > second_harmonic(1.0, velocity=50) + 6
    assert second_harmonic(1.0, velocity=127) > -28


def test_voicing_does_not_change_the_volume_much():
    barky, warm = (loudness(play(velocity=100, tine_voicing=v, seconds=0.4), 0.08, 0.35)
                   for v in (0.0, 1.0))
    assert warm == pytest.approx(barky, rel=0.2)


def test_a_barky_voicing_adds_no_tones_between_the_harmonics():
    f = frequency(93)
    audio = play(note=93, velocity=127, tine_bark=1.0, tine_voicing=0.0, seconds=0.6)
    part = audio.mean(axis=1)[int(0.2 * RATE):]
    spectrum = np.abs(np.fft.rfft(part * np.blackman(len(part))))
    frequencies = np.fft.rfftfreq(len(part), 1 / RATE)
    between = frequencies > 100
    for multiple in range(1, int(RATE / 2 / f) + 1):
        between &= np.abs(frequencies - multiple * f) > 60
    assert spectrum[between].max() < spectrum.max() * 0.003


def test_voicing_is_a_preset_parameter():
    assert DEFAULT_PARAMS["tine_voicing"] == 0.33
    engine = make_engine(tine_voicing=0.8)
    assert engine.tine_voicing == 0.8
    assert engine.get_current_params()["tine_voicing"] == 0.8
    assert make_engine(tine_voicing=3.0).tine_voicing == 1.0


@pytest.mark.parametrize("filename", TINE_PRESETS)
def test_tine_presets_have_at_most_a_gentle_chorus(filename):
    # Stage and Funk are dry by character; the others get a light stereo chorus,
    # well short of the old chorus's pitch flutter
    data = stored(filename)
    if filename in ("ep_tine_stage.json", "ep_tine_funk.json"):
        assert data["chorus_mix"] == 0.0
        return
    cents = (make_engine()._CHORUS_SWEEP_S * RATE / 2 * data["chorus_depth"]
             * 2 * np.pi * data["chorus_rate"] / RATE) * 1200 / np.log(2)
    assert 0.1 <= data["chorus_mix"] <= 0.25
    assert 3.5 <= cents <= 7.5


def test_the_mellow_preset_is_warm():
    engine = engine_for("ep_tine_mellow.json")
    engine.note_on(72, 80)
    audio = render(engine, 0.4)
    f = frequency(72)
    assert decibels(audio, 2 * f, 0.1, 0.35, f) < -22


# ── Clicks and levels ────────────────────────────────────────────

def biggest_step(audio, start=0.0, end=None):
    part = audio[int(start * RATE):None if end is None else int(end * RATE)]
    return float(np.abs(np.diff(part, axis=0)).max())


def test_playing_a_released_note_again_does_not_click():
    engine = make_engine(**PLAIN)
    engine.note_on(60, 110)
    first = render(engine, 1.5)
    engine.note_off(60)
    released = render(engine, 0.05)
    engine.note_on(60, 110)
    joined = np.concatenate([first, released, render(engine, 0.3)])
    assert biggest_step(joined, 1.54, 1.65) <= biggest_step(first, 0.0, 0.2) * 1.3


def test_releasing_a_note_stops_it():
    engine = make_engine(**PLAIN)
    engine.note_on(60, 100)
    render(engine, 0.5)
    engine.note_off(60)
    assert np.abs(render(engine, 2.0)[-RATE // 4:]).max() < 0.002


def test_every_new_note_starts_with_a_fresh_strike():
    engine = make_engine(**PLAIN)
    engine._tine_variation = 0.0
    strikes = []
    for _ in range(3):
        engine.note_on(60, 120)
        note = render(engine, 0.5)
        strikes.append(brightness(note, 0.02, 0.2))
        assert strikes[-1] > brightness(note, 0.3, 0.45) * 1.07
        engine.note_off(60)
        render(engine, 2.0)
    assert strikes[2] == pytest.approx(strikes[1], rel=0.05)


@pytest.mark.parametrize("sine_mix", [0.0, 0.5])
def test_the_sine_mix_control_works_with_tine(sine_mix):
    assert np.abs(play(sine_mix=sine_mix, seconds=0.2)).max() > 0.1


# ── Hammer and wooden key knock ──────────────────────────────────

def knock(note=60, velocity=100, seconds=0.3, amount=1.0):
    """What the knock adds to a note, and the note without it."""
    plain = play(note, velocity, seconds, tine_knock=0.0)
    return play(note, velocity, seconds, tine_knock=amount) - plain, plain


def test_a_knock_is_heard_only_at_the_strike():
    added, plain = knock()
    assert loudness(added, 0.0, 0.03) > loudness(plain, 0.0, 0.03) * 0.08
    assert np.abs(added[int(0.1 * RATE):]).max() < 0.002


def test_a_hard_knock_is_louder_and_firmer_than_a_soft_one():
    soft, hard = (knock(velocity=v, seconds=0.1)[0] for v in (35, 120))
    assert loudness(hard, 0.0, 0.05) > loudness(soft, 0.0, 0.05) * 2.5
    assert brightness(hard, 0.0, 0.05) > brightness(soft, 0.0, 0.05) * 1.15


def test_the_knock_stands_out_more_on_high_notes():
    shares = []
    for note in (48, 96):
        added, plain = knock(note=note, seconds=0.1)
        shares.append(loudness(added, 0.0, 0.03) / loudness(plain, 0.0, 0.03))
    assert shares[1] > shares[0] * 1.3


def test_the_knock_does_not_swamp_the_note():
    for note in (36, 60, 96):
        added, plain = knock(note=note, velocity=127, seconds=0.1)
        assert loudness(added, 0.0, 0.05) < loudness(plain, 0.0, 0.05) * 0.7


def test_the_knock_amount_scales_the_knock():
    half, full = (knock(amount=a, seconds=0.1)[0] for a in (0.5, 1.0))
    assert 0.3 < loudness(half, 0.0, 0.05) / loudness(full, 0.0, 0.05) < 0.7


def test_the_knock_starts_without_a_click():
    added, _ = knock(velocity=127, seconds=0.1)
    assert np.abs(added[:RATE // 2000]).max() < np.abs(added).max() * 0.15


def test_no_two_knocks_are_the_same():
    engine = make_engine(**{**PLAIN, "tine_knock": 1.0})
    engine._tine_rng = np.random.default_rng(7)
    strikes = []
    for _ in range(3):
        engine.note_on(84, 100)
        strikes.append(render(engine, 0.05))
        engine.note_off(84)
        render(engine, 2.0)
    first, second, third = strikes
    assert np.abs(second - third).max() > 0.003
    assert loudness(third, 0.0, 0.05) == pytest.approx(loudness(second, 0.0, 0.05), rel=0.2)


def test_playing_a_released_note_again_knocks_again():
    results = []
    for amount in (0.0, 1.0):
        engine = make_engine(**{**PLAIN, "tine_knock": amount})
        engine._tine_rng = np.random.default_rng(7)
        engine.note_on(60, 110)
        render(engine, 0.5)
        engine.note_off(60)
        render(engine, 0.05)
        engine.note_on(60, 110)
        results.append(render(engine, 0.1))
    assert loudness(results[1] - results[0], 0.0, 0.05) > loudness(results[0], 0.0, 0.05) * 0.05


@pytest.mark.parametrize("filename", TINE_PRESETS)
def test_the_knock_can_be_heard_on_high_notes_in_the_presets(filename):
    results = []
    for amount in (0.0, stored(filename)["tine_knock"]):
        engine = engine_for(filename)
        engine.update_parameters(tine_knock=amount)
        engine._tine_rng = np.random.default_rng(7)
        engine.note_on(88, 100)
        results.append(render(engine, 0.04))
    plain, knocked = results
    share = loudness(knocked - plain, 0.0, 0.04) / loudness(plain, 0.0, 0.04)
    assert 0.12 < share < 0.6


def test_knock_is_a_preset_parameter():
    assert DEFAULT_PARAMS["tine_knock"] == 0.5
    engine = make_engine(tine_knock=0.8)
    assert engine.tine_knock == 0.8
    assert engine.get_current_params()["tine_knock"] == 0.8


# ── Parameters, screen and presets ───────────────────────────────

def test_bark_is_a_preset_parameter():
    assert DEFAULT_PARAMS["tine_bark"] == 0.5
    engine = make_engine(tine_bark=0.8)
    assert engine.tine_bark == 0.8
    assert engine.get_current_params()["tine_bark"] == 0.8


@pytest.mark.parametrize("is_arm, offered", [(False, True), (True, False)])
def test_the_waveform_is_offered_on_the_desktop_only(monkeypatch, is_arm, offered):
    monkeypatch.setattr(SynthMode, "_IS_ARM", is_arm)
    screen = SynthMode.__new__(SynthMode)
    screen.waveform = "tine"
    assert ("tine" in screen._waveform_choices()) is offered
    assert ("TINE" in screen._fmt_waveform()) is offered


def test_the_synth_screen_keeps_a_presets_bark_when_saving():
    screen = SynthMode.__new__(SynthMode)
    for name in preset_manager.PARAM_KEYS:
        setattr(screen, name, DEFAULT_PARAMS[name])
    screen.master_volume = 1.0
    screen.tine_bark = 0.8
    screen.tine_knock = 0.7
    screen.tine_voicing = 0.9
    assert screen._current_params()["tine_bark"] == 0.8
    assert screen._current_params()["tine_knock"] == 0.7
    assert screen._current_params()["tine_voicing"] == 0.9


@pytest.mark.parametrize("is_arm", [False, True])
def test_tine_presets_are_listed_on_the_desktop_only(monkeypatch, is_arm):
    monkeypatch.setattr(preset_manager, "IS_ARM", is_arm)
    manager = PresetManager(PRESETS_DIR)
    listed = {name for name in TINE_PRESETS if manager.find_index_by_filename(name) >= 0}
    assert listed == (set() if is_arm else set(TINE_PRESETS))
    assert manager.find_index_by_filename("ep_mk1_mellow.json") >= 0


@pytest.mark.parametrize("filename", TINE_PRESETS)
def test_tine_presets_are_complete_and_play_cleanly(filename):
    data = stored(filename)
    assert data["name"] == TINE_PRESETS[filename]
    assert data["waveform"] == "tine"
    assert data["attack"] >= 0.008
    assert set(preset_manager.PARAM_KEYS) <= set(data)
    engine = engine_for(filename)
    for note in CHORD:
        engine.note_on(note, 127)
    audio = render(engine, 1.0)
    assert 0.3 < np.abs(audio).max() < 0.99
    for note in CHORD:
        engine.note_off(note)
    assert np.abs(render(engine, 2.5)[-RATE // 4:]).max() < 0.002
