# ABOUTME: Tests the sustain pedal (MIDI CC 64): notes ring on after their keys are let go until the pedal is lifted.
# ABOUTME: Run with: uv run python -m pytest tests/test_sustain_pedal.py -q
import numpy as np
import pytest

from music.synth_engine import SynthEngine
from tests.test_epiano_presets import loudness, render
from tests.test_tine_knobs import on_screen, sent
from tests.test_tine_waveform import PLAIN, biggest_step
from tests.test_voice_regression import make_engine


def tine(**overrides):
    engine = make_engine(**{**PLAIN, **overrides})
    engine._tine_rng = np.random.default_rng(2)
    engine._tine_variation = 0.0
    return engine


def sounding(engine):
    return sorted(v.midi_note for v in engine.voices if v.note_active or v.is_releasing)


# ── Engine ───────────────────────────────────────────────────────

def test_a_note_rings_on_after_its_key_is_let_go():
    engine = tine()
    engine.sustain_pedal_change(True)
    engine.note_on(60, 100)
    before = render(engine, 0.4)
    engine.note_off(60)
    after = render(engine, 0.8)
    assert loudness(after, 0.6, 0.8) > loudness(before, 0.2, 0.4) * 0.6
    assert sounding(engine) == [60]


def test_lifting_the_pedal_stops_the_note():
    engine = tine()
    engine.sustain_pedal_change(True)
    engine.note_on(60, 100)
    render(engine, 0.4)
    engine.note_off(60)
    held = render(engine, 0.5)
    engine.sustain_pedal_change(False)
    lifted = render(engine, 1.0)
    assert loudness(lifted, 0.3, 0.5) < loudness(held, 0.3, 0.5) * 0.01
    assert sounding(engine) == []


def test_a_key_still_down_when_the_pedal_lifts_keeps_sounding():
    engine = tine()
    engine.sustain_pedal_change(True)
    engine.note_on(60, 100)
    engine.note_on(64, 100)
    render(engine, 0.3)
    engine.note_off(60)
    render(engine, 0.3)
    engine.sustain_pedal_change(False)
    render(engine, 0.8)
    assert sounding(engine) == [64]
    engine.note_off(64)
    render(engine, 1.0)
    assert sounding(engine) == []


def test_a_note_already_let_go_is_not_brought_back():
    engine = tine()
    engine.note_on(60, 100)
    render(engine, 0.3)
    engine.note_off(60)
    render(engine, 0.02)
    engine.sustain_pedal_change(True)
    assert loudness(render(engine, 0.6), 0.4, 0.6) < 0.003


def test_the_pedal_follows_the_order_of_events_within_a_buffer():
    early = tine()
    early.note_on(60, 100)
    render(early, 0.3)
    early.note_off(60)                 # let go before the pedal goes down
    early.sustain_pedal_change(True)
    render(early, 0.5)
    assert sounding(early) == []

    late = tine()
    late.note_on(60, 100)
    render(late, 0.3)
    late.sustain_pedal_change(True)
    late.note_off(60)
    late.sustain_pedal_change(False)   # down and up again before the next buffer
    render(late, 1.0)
    assert sounding(late) == []


def test_order_is_kept_when_many_notes_arrive_at_once():
    engine = tine()
    for key in (48, 52, 55, 59, 62):
        engine.note_on(key, 90)
    engine.sustain_pedal_change(True)
    for key in (48, 52, 55, 59, 62):
        engine.note_off(key)
    render(engine, 0.5)
    assert sounding(engine) == [48, 52, 55, 59, 62]
    engine.sustain_pedal_change(False)
    render(engine, 1.0)
    assert sounding(engine) == []


def test_striking_a_sustained_key_again_strikes_the_same_tine_without_a_click():
    engine = tine()
    engine.sustain_pedal_change(True)
    engine.note_on(55, 100)
    first = render(engine, 0.6)
    engine.note_off(55)
    middle = render(engine, 0.4)
    engine.note_on(55, 100)
    again = render(engine, 0.6)
    assert sounding(engine) == [55]
    audio = np.concatenate([first, middle, again])
    assert biggest_step(audio, 0.98, 1.1) <= biggest_step(audio, 0.0, 0.1) * 1.3
    assert loudness(again, 0.05, 0.3) > loudness(middle, 0.2, 0.4) * 1.1


def test_notes_held_only_by_the_pedal_are_taken_before_keys_that_are_down():
    engine = tine()
    engine.note_on(36, 100)                         # held all through
    engine.sustain_pedal_change(True)
    keys = list(range(40, 40 + len(engine.voices) + 4))
    for key in keys:
        engine.note_on(key, 90)
        render(engine, 0.01)
        engine.note_off(key)
    render(engine, 0.05)
    assert 36 in [v.midi_note for v in engine.voices if v.note_active]
    assert keys[-1] in sounding(engine)


# The desktop piano string rings and fades on its own; its pedal is covered in test_piano_string_wave.py
@pytest.mark.parametrize("waveform", ["sawtooth"])
def test_other_waveforms_hold_their_sustain_level(waveform):
    engine = make_engine(waveform=waveform, sustain=0.7, release=0.1)
    engine.sustain_pedal_change(True)
    engine.note_on(60, 100)
    before = render(engine, 0.5)
    engine.note_off(60)
    after = render(engine, 0.5)
    assert loudness(after, 0.3, 0.5) > loudness(before, 0.3, 0.5) * 0.5
    engine.sustain_pedal_change(False)
    assert loudness(render(engine, 1.0), 0.8, 1.0) < 0.003


def test_lifting_the_pedal_drops_the_dampers_with_a_thud():
    results = []
    for knock in (0.0, 0.8):
        engine = tine(tine_knock=knock)
        engine.sustain_pedal_change(True)
        engine.note_on(43, 100)
        render(engine, 0.3)
        engine.note_off(43)
        render(engine, 0.3)
        engine.update_parameters(tine_knock=knock)
        engine.sustain_pedal_change(False)
        results.append(render(engine, 0.1))
    assert np.abs(results[1] - results[0]).max() > 0.004


def test_mono_and_unison_ignore_the_pedal():
    for voice_type in ("mono", "unison"):
        engine = make_engine(waveform="sawtooth", voice_type=voice_type, release=0.05)
        engine.sustain_pedal_change(True)
        engine.note_on(60, 100)
        render(engine, 0.3)
        engine.note_off(60)
        assert loudness(render(engine, 1.0), 0.8, 1.0) < 0.003, voice_type


def test_the_arpeggiator_ignores_the_pedal():
    engine = make_engine(waveform="sawtooth", arp_enabled=True, release=0.05)
    engine.sustain_pedal_change(True)
    engine.note_on(60, 100)
    render(engine, 0.6)
    engine.note_off(60)
    assert loudness(render(engine, 1.5), 1.3, 1.5) < 0.003


def test_all_notes_off_lifts_the_pedal():
    engine = tine()
    engine.sustain_pedal_change(True)
    engine.all_notes_off()
    render(engine, 0.05)
    engine.note_on(60, 100)
    render(engine, 0.3)
    engine.note_off(60)
    render(engine, 1.0)
    assert sounding(engine) == []


def test_the_arm_engine_has_no_pedal(monkeypatch):
    monkeypatch.setattr(SynthEngine, "_IS_ARM", True)
    engine = make_engine(waveform="sawtooth", release=0.05)
    engine.sustain_pedal_change(True)
    engine.note_on(60, 100)
    render(engine, 0.3)
    engine.note_off(60)
    assert loudness(render(engine, 1.0), 0.8, 1.0) < 0.003


# ── Synth screen ─────────────────────────────────────────────────

def test_the_screen_sends_controller_64_to_the_pedal():
    async def check(mode, pilot, engine):
        before = mode._current_params()
        for value, down in ((127, True), (64, True), (63, False), (0, False)):
            mode._on_control_change(64, value)
            assert engine.sustain_pedal_change.call_args.args == (down,)
        assert mode._current_params() == before
        assert not mode._dirty

    on_screen(check)


def test_leaving_synth_mode_lifts_the_pedal():
    async def check(mode, pilot, engine):
        mode._on_control_change(64, 127)
        mode.on_mode_pause()
        assert engine.sustain_pedal_change.call_args.args == (False,)

    on_screen(check)


@pytest.mark.parametrize("waveform, resonance", [("sawtooth", 0.0), ("sawtooth", 0.8),
                                                  ("square", 0.5), ("piano_string", 0.0)])
def test_striking_a_sustained_note_again_is_no_harsher_than_the_first_strike(waveform, resonance):
    engine = make_engine(waveform=waveform, resonance=resonance, cutoff=1500.0,
                         sustain=0.7, attack=0.01)
    engine.sustain_pedal_change(True)
    engine.note_on(55, 100)
    first = render(engine, 0.6)
    engine.note_off(55)
    middle = render(engine, 0.4)
    engine.note_on(55, 100)
    audio = np.concatenate([first, middle, render(engine, 0.4)])
    # A piano string struck again adds the hammer to a string still ringing, so it may step a little more
    allowed = 1.6 if waveform == "piano_string" else 1.25
    assert biggest_step(audio, 0.98, 1.1) <= biggest_step(audio, 0.0, 0.1) * allowed
