# ABOUTME: Tests the PSTR wave inside the engine (desktop): a note rings by itself, unison beats, damper on
# ABOUTME: release, pedal, pan by pitch, ARM unchanged. Run: uv run python -m pytest tests/test_piano_string_wave.py -q
import numpy as np
import pytest

from music.synth_engine import SynthEngine
from tests.test_voice_regression import BUFFER_SIZE, make_engine, run_buffers

RATE = 48000
PIANO = dict(waveform="piano_string", cutoff=20000.0, resonance=0.0, hpf_cutoff=20.0, key_tracking=0.0,
             attack=0.008, decay=0.01, sustain=1.0, release=0.4, vel_depth=0.5, partial_decay=0.5,
             amp_level=0.5, lfo_depth=0.0)


def steady(**settings):
    engine = make_engine(**{**PIANO, **settings})
    engine._tine_variation = 0.0
    engine._tine_rng = np.random.default_rng(7)
    run_buffers(engine, 30)
    return engine


def seconds(engine, s):
    return run_buffers(engine, int(s * RATE / BUFFER_SIZE))


def level(audio, start, end):
    part = audio[int(start * RATE):int(end * RATE)]
    return float(np.sqrt(np.mean(part ** 2)))


def test_a_held_note_fades_by_itself_even_with_a_full_sustain():
    engine = steady()
    engine.note_on(60, 100)
    audio = seconds(engine, 5.0)
    assert level(audio, 0.1, 0.4) > level(audio, 4.0, 4.5) * 3.0
    assert level(audio, 4.0, 4.5) > 0.002


def test_a_harder_key_is_brighter_and_louder():
    def play(velocity):
        engine = steady()
        engine.note_on(60, velocity)
        return seconds(engine, 0.6)
    soft, hard = play(30), play(120)
    def centroid(a):
        part = a[int(0.05 * RATE):int(0.5 * RATE)].mean(axis=1)
        spec = np.abs(np.fft.rfft(part * np.hanning(len(part))))
        return float((spec * np.fft.rfftfreq(len(part), 1 / RATE)).sum() / spec.sum())
    assert centroid(hard) > centroid(soft) * 1.3
    assert level(hard, 0.05, 0.5) > level(soft, 0.05, 0.5) * 1.5


def test_letting_go_damps_the_note_and_the_pedal_keeps_it():
    def tail(pedal):
        engine = steady(release=0.3)
        engine.note_on(60, 100)
        seconds(engine, 1.0)
        if pedal:
            engine.sustain_pedal_change(127)
        engine.note_off(60, 64)
        return level(seconds(engine, 2.0), 1.0, 1.9)
    assert tail(pedal=False) < tail(pedal=True) * 0.1


def test_the_low_notes_sit_left_and_the_high_notes_right():
    def balance(note):
        engine = steady()
        engine.note_on(note, 100)
        audio = seconds(engine, 0.5)
        return level(audio[:, :1], 0.05, 0.4) / level(audio[:, 1:], 0.05, 0.4)
    assert balance(36) > 1.1 > 1.0 > balance(96)   # the stereo spread blurs the pan a little


def test_two_chords_never_clip():
    engine = steady(amp_level=0.95)
    for n in (36, 48, 55, 60, 64, 67):
        engine.note_on(n, 127)
    assert np.abs(seconds(engine, 1.0)).max() < 0.99


def test_a_new_strike_on_a_ringing_note_does_not_click():
    engine = steady()
    engine.note_on(60, 100)
    seconds(engine, 0.7)
    engine.note_off(60, 64)
    seconds(engine, 0.05)
    engine.note_on(60, 100)
    audio = seconds(engine, 0.3).mean(axis=1)
    assert np.abs(np.diff(audio)).max() < 0.25


def test_the_arm_wave_stays_the_original_eight_partials(monkeypatch):
    monkeypatch.setattr(SynthEngine, "_IS_ARM", True)
    engine = steady()
    engine.note_on(60, 100)
    audio = seconds(engine, 3.0)
    # The original wave follows the amp envelope, so a full sustain does not fade it
    assert level(audio, 2.5, 3.0) > level(audio, 0.1, 0.4) * 0.3


def test_a_voice_that_is_reused_for_the_other_waves_has_no_stale_strings():
    engine = steady()
    engine.note_on(60, 100)
    seconds(engine, 0.3)
    engine.all_notes_off()
    seconds(engine, 1.0)
    engine.update_parameters(waveform="sine")
    engine._process_midi_events()
    engine.note_on(60, 100)
    assert level(seconds(engine, 0.4), 0.1, 0.4) > 0.02


def brightness(audio):
    part = audio[int(0.02 * RATE):int(0.25 * RATE)]           # the strike, where the hammer shows
    mags = np.abs(np.fft.rfft(part[:, 0] * np.hanning(len(part))))
    freqs = np.fft.rfftfreq(len(part), 1 / RATE)
    return float((mags * freqs).sum() / mags.sum())


def test_the_voicing_knobs_reach_the_strike():
    heard = {}
    for hardness in (0.1, 0.9):
        engine = steady(piano_hardness=hardness)
        engine.note_on(60, 100)
        heard[hardness] = brightness(seconds(engine, 0.7))
    assert heard[0.9] > heard[0.1] * 1.3
    engine = steady(piano_detune=0.0, piano_stiffness=1.0, piano_body=0.2)
    state = engine.get_state() if hasattr(engine, "get_state") else None
    assert (engine.piano_detune, engine.piano_stiffness, engine.piano_body) == (0.0, 1.0, 0.2)
    assert state is None or state["piano_hardness"] == 0.5


def test_the_voicing_knobs_are_clamped():
    engine = steady(piano_hardness=3.0, piano_detune=-1.0)
    assert engine.piano_hardness == 1.0 and engine.piano_detune == 0.0


def test_the_envelope_settings_the_piano_holds_still_do_not_change_the_sound():
    heard = []
    for sustain, decay in ((1.0, 0.01), (0.1, 3.0)):
        engine = steady(sustain=sustain, decay=decay)
        engine.note_on(60, 100)
        heard.append(level(seconds(engine, 1.5), 0.5, 1.5))
    assert heard[0] == pytest.approx(heard[1], rel=0.02)


def test_the_arm_build_still_uses_the_envelope_settings(monkeypatch):
    monkeypatch.setattr(SynthEngine, "_IS_ARM", True)
    assert SynthEngine._tine_overrides(steady(sustain=0.1)) == {}


def correlation(audio):
    return float(np.corrcoef(audio[:, 0], audio[:, 1])[0, 1])


def test_a_note_is_spread_across_the_stereo_field_not_one_point():
    engine = steady()
    engine.note_on(60, 100)
    audio = seconds(engine, 1.0)
    assert 0.3 < correlation(audio[int(0.1 * RATE):]) < 0.85


def test_the_spread_keeps_low_notes_left_and_high_notes_right():
    low, high = steady(), steady()
    low.note_on(36, 100)
    high.note_on(96, 100)
    a, b = seconds(low, 0.6), seconds(high, 0.6)
    assert level(a[:, 0:1].reshape(-1), 0.1, 0.6) > level(a[:, 1:2].reshape(-1), 0.1, 0.6)
    assert level(b[:, 1:2].reshape(-1), 0.1, 0.6) > level(b[:, 0:1].reshape(-1), 0.1, 0.6)


def test_the_arm_build_keeps_the_piano_in_one_place(monkeypatch):
    monkeypatch.setattr(SynthEngine, "_IS_ARM", True)
    engine = steady()
    engine.note_on(60, 100)
    assert correlation(seconds(engine, 1.0)[int(0.1 * RATE):]) > 0.99


def tuned_cents(engine, note):
    engine.note_on(note, 100)
    seconds(engine, 0.05)
    voice = next(v for v in engine.voices if v.midi_note == note and v.note_active)
    model = voice.tine_shape
    return 1200.0 * np.log2(model.freq_scale[0] / np.sqrt(1.0 + model.stiffness))


def test_the_engine_tunes_each_key_by_its_tuning_and_temperament():
    from music.piano_tuning import tuning_table
    engine = steady(piano_tuning="railsback", piano_temperament="meantone", piano_key=2)
    expected = tuning_table("railsback", "meantone", 2, 0.5)
    for note in (30, 64, 100):
        assert tuned_cents(engine, note) == pytest.approx(expected[note], abs=1e-6)


def test_the_tuning_settings_are_checked():
    engine = steady(piano_tuning="nonsense", piano_temperament="nonsense", piano_key=14)
    assert (engine.piano_tuning, engine.piano_temperament, engine.piano_key) == ("tuner", "equal", 2)
