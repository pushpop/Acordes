# ABOUTME: Tests the PSTR felt damper (desktop): it lands softly, takes longer in the bass, brushes the string,
# ABOUTME: and works inside the engine with the body bloom. Run: uv run python -m pytest tests/test_piano_damper.py -q
import numpy as np

from music.piano_damper import damper_envelope, damper_touch
from music.synth_engine import SynthEngine
from tests.test_piano_string_wave import level, seconds, steady

RATE = 48000


def curve(note=60, tau=0.05, length=1.0):
    return damper_envelope(note, tau, np.arange(int(length * RATE)) / RATE)


def seconds_to_fall(note, db=-40.0, tau=0.05):
    return float(np.argmax(curve(note, tau, 3.0) < 10 ** (db / 20))) / RATE


def test_the_felt_lands_softly():
    gain = curve()
    assert gain[0] == 1.0
    assert gain[int(0.005 * RATE)] > 0.99          # barely felt at first
    assert np.all(np.diff(gain) <= 0.0)
    assert gain[-1] < 0.001


def test_the_bass_strings_take_longer_to_stop_than_the_treble():
    assert seconds_to_fall(36) > 1.3 * seconds_to_fall(60) > 1.3 * 1.3 * seconds_to_fall(96)


def test_the_release_setting_scales_the_damper():
    assert seconds_to_fall(60, tau=0.1) > 1.6 * seconds_to_fall(60, tau=0.05)


def test_the_damper_brushes_the_string_briefly():
    whole = damper_touch(0, RATE // 4)
    assert 0.0 < np.abs(whole).max() <= 1.0
    assert abs(whole[0]) < 0.05                     # no click
    assert np.abs(whole[int(0.15 * RATE):]).max() == 0.0
    pieces = np.concatenate([damper_touch(i, 256) for i in range(0, RATE // 4, 256)])
    assert np.allclose(pieces[:len(whole)], whole)


# ── In the engine ────────────────────────────────────────────────

def tap(note=48, held=0.08, after=2.5, **settings):
    engine = steady(release=0.35, **settings)
    engine.note_on(note, 100)
    before = seconds(engine, held)
    engine.note_off(note, 64)
    audio = np.concatenate([before, seconds(engine, after)]).mean(axis=1)
    return audio, len(before) / RATE


def below_peak(audio, off, after):
    peak = max(level(audio, s / 100, s / 100 + 0.02) for s in range(0, 20))
    return 20 * np.log10(level(audio, off + after - 0.025, off + after + 0.025) / peak + 1e-9)


def test_a_short_tap_leaves_the_instrument_ringing_after_the_damper():
    audio, off = tap()
    assert -34.0 < below_peak(audio, off, 0.4) < -16.0
    assert below_peak(audio, off, 2.0) < -55.0


def test_the_body_knob_sets_how_much_rings_on():
    dry, off = tap(piano_body=0.0)
    full, _ = tap(piano_body=1.0)
    assert below_peak(full, off, 0.5) > below_peak(dry, off, 0.5) + 8.0


def test_letting_go_brushes_the_string():
    engine = steady()
    engine.note_on(48, 100)
    seconds(engine, 0.3)
    engine.note_off(48, 64)
    seconds(engine, 0.02)
    assert any(v.damper_level > 0.0 for v in engine.voices)


def test_all_notes_off_silences_the_body():
    engine = steady()
    engine.note_on(48, 100)
    seconds(engine, 0.5)
    engine.all_notes_off()
    assert level(seconds(engine, 0.5), 0.2, 0.45) == 0.0


def test_the_body_rings_out_even_when_the_effects_have_gone_quiet():
    engine = steady()
    engine.note_on(48, 100)
    seconds(engine, 0.3)
    engine._fx_tail_samples = 0
    engine.note_off(48, 64)
    audio = seconds(engine, 4.0)
    assert level(audio, 0.5, 0.55) > 0.0005
    assert level(audio, 3.5, 3.9) == 0.0


def test_the_arm_build_has_neither(monkeypatch):
    monkeypatch.setattr(SynthEngine, "_IS_ARM", True)
    engine = steady()
    assert engine._piano_body is None
