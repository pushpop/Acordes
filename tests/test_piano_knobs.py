# ABOUTME: Tests the Hardness, Detune, Body and Stiffness knobs and the held-still rows Synth mode shows for PSTR.
# ABOUTME: Run with: uv run python -m pytest tests/test_piano_knobs.py -q
from modes.synth_mode import SynthMode
from music.preset_manager import DEFAULT_PARAMS
from tests.test_tine_knobs import focus, knob_ids, on_screen, sent, text

KNOBS = {"Hardness": "piano_hardness", "Detune": "piano_detune", "Body": "piano_body",
         "Stiffness": "piano_stiffness"}
PIANO_ROWS = ["Wave", "Hardness", "Detune", "Body", "Stiffness", "Octave", "Drive", "P.Decay"]
TINE_KNOB_NAMES = ("Voicing", "Bark", "Knock", "Thickness")


def to_piano(mode):
    mode._apply_params({"waveform": "piano_string"})
    mode._sync_tine_rows()


def test_the_defaults_are_the_middle():
    assert all(DEFAULT_PARAMS[key] == 0.5 for key in KNOBS.values())


def test_the_piano_knobs_replace_noise_and_the_tine_knobs():
    async def check(mode, pilot, engine):
        to_piano(mode)
        await pilot.pause()
        for name in KNOBS:
            for selector in knob_ids(name):
                assert mode.query_one(selector).display
        for name in TINE_KNOB_NAMES:
            for selector in knob_ids(name):
                assert not mode.query_one(selector).display
        assert not mode.query_one("#noise-display").display
        assert mode._params_of("oscillator") == PIANO_ROWS
        assert "50%" in text(mode, "#lbl-tine-hardness")

    on_screen(check, preset="default.json")


def test_the_tine_keeps_its_own_knobs():
    async def check(mode, pilot, engine):
        for name in KNOBS:
            for selector in knob_ids(name):
                assert not mode.query_one(selector).display
        assert mode._params_of("oscillator")[1] == "Voicing"

    on_screen(check)


def test_a_knob_steps_and_is_sent_to_the_engine():
    async def check(mode, pilot, engine):
        to_piano(mode)
        await focus(mode, pilot, "Hardness")
        mode._do_adjust_tine_knob("Hardness", "up")
        assert mode.piano_hardness == 0.55 and sent(engine, "piano_hardness")[-1] == 0.55
        assert "55%" in text(mode, "#lbl-tine-hardness")
        mode._do_adjust_tine_knob("Stiffness", "down")
        assert mode.piano_stiffness == 0.45

    on_screen(check, preset="default.json")


def test_the_knobs_are_saved_with_the_patch():
    async def check(mode, pilot, engine):
        to_piano(mode)
        mode._set_tine_knob("Body", 0.2)
        assert mode._current_params()["piano_body"] == 0.2
        mode._apply_params({"piano_detune": 0.9})
        assert mode.piano_detune == 0.9

    on_screen(check, preset="default.json")


def test_the_envelope_rows_are_held_still_and_release_is_the_damper():
    async def check(mode, pilot, engine):
        to_piano(mode)
        assert "Attack" not in mode._params_of("amp_eg") and "Sustain" not in mode._params_of("amp_eg")
        assert mode._row_text("amp_eg", "Release") == "Damper"
        assert "Amount" not in mode._params_of("filter_eg")
        assert mode._params_of("mixer") == [r for r in mode._SECTION_PARAMS["mixer"] if r != "Voice Type"]

    on_screen(check, preset="default.json")


def test_the_rows_come_back_on_another_wave():
    async def check(mode, pilot, engine):
        to_piano(mode)
        mode._apply_params({"waveform": "sawtooth"})
        mode._sync_tine_rows()
        assert mode._params_of("oscillator") == mode._SECTION_PARAMS["oscillator"]
        assert mode._row_text("amp_eg", "Release") == "Release"

    on_screen(check, preset="default.json")


def test_random_all_on_the_piano_stays_on_the_piano():
    async def check(mode, pilot, engine):
        to_piano(mode)
        mode.action_randomize()
        assert mode.waveform == "piano_string"
        assert any(getattr(mode, key) != 0.5 for key in KNOBS.values())

    on_screen(check, preset="default.json")


def test_the_arm_build_keeps_its_free_rows(monkeypatch):
    monkeypatch.setattr(SynthMode, "_IS_ARM", True)

    async def check(mode, pilot, engine):
        mode.waveform = "piano_string"
        assert not mode._tine_active()
        assert mode._params_of("oscillator") == mode._SECTION_PARAMS["oscillator"]

    on_screen(check, preset="default.json")
