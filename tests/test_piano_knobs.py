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


# ── Tuning panel, where the Filter EG sits on other waves ────────

TUNING_ROWS = ["Tuning", "Temper", "Key", "Listen"]
TUNING_IDS = [f"#{kind}-piano-{name.lower()}" for name in TUNING_ROWS for kind in ("lbl", "value")]
FEG_IDS = ["#lbl-filter-eg-0", "#feg-attack-display", "#lbl-filter-eg-4", "#feg-amount-display"]


def test_the_tuning_defaults():
    assert (DEFAULT_PARAMS["piano_tuning"], DEFAULT_PARAMS["piano_temperament"],
            DEFAULT_PARAMS["piano_key"]) == ("tuner", "equal", 0)


def test_the_tuning_panel_takes_the_place_of_the_filter_envelope():
    async def check(mode, pilot, engine):
        to_piano(mode)
        await pilot.pause()
        assert mode._params_of("filter_eg") == TUNING_ROWS
        assert all(mode.query_one(i).display for i in TUNING_IDS)
        assert not any(mode.query_one(i).display for i in FEG_IDS)
        assert "TUNING" in text(mode, "#hdr-filter-eg")
        assert "Tuner" in text(mode, "#value-piano-tuning")
        assert "Equal" in text(mode, "#value-piano-temper")
        assert " C " in text(mode, "#value-piano-key")
        mode._apply_params({"waveform": "sawtooth"})
        mode._sync_tine_rows()
        await pilot.pause()
        assert not any(mode.query_one(i).display for i in TUNING_IDS)
        assert all(mode.query_one(i).display for i in FEG_IDS)
        assert "FILTER EG" in text(mode, "#hdr-filter-eg")

    on_screen(check, preset="default.json")


def test_the_tine_keeps_its_held_filter_envelope():
    async def check(mode, pilot, engine):
        assert mode._params_of("filter_eg") == []
        assert not any(mode.query_one(i).display for i in TUNING_IDS)
        assert all(mode.query_one(i).display for i in FEG_IDS)
        assert "FILTER EG" in text(mode, "#hdr-filter-eg")

    on_screen(check)


def test_the_tuning_rows_step_through_their_choices_and_reach_the_engine():
    async def check(mode, pilot, engine):
        to_piano(mode)
        await pilot.pause()
        mode._set_focus("filter_eg", 0)
        mode._adjust_focused_param("up")
        assert mode.piano_tuning == "railsback" and sent(engine, "piano_tuning")[-1] == "railsback"
        assert "Railsback" in text(mode, "#value-piano-tuning")
        mode._set_focus("filter_eg", 1)
        mode._adjust_focused_param("down")
        assert mode.piano_temperament == "meantone"
        assert "Meantone" in text(mode, "#value-piano-temper")
        mode._set_focus("filter_eg", 2)
        mode._adjust_focused_param("down")
        assert mode.piano_key == 11 and sent(engine, "piano_key")[-1] == 11
        assert " B " in text(mode, "#value-piano-key")

    on_screen(check, preset="default.json")


def test_the_listen_row_moves_the_listener_and_is_kept_with_the_patch():
    async def check(mode, pilot, engine):
        to_piano(mode)
        await pilot.pause()
        assert DEFAULT_PARAMS["piano_listen"] == "player"
        assert "Player" in text(mode, "#value-piano-listen")
        mode._set_focus("filter_eg", 3)
        mode._adjust_focused_param("up")
        assert mode.piano_listen == "room" and sent(engine, "piano_listen")[-1] == "room"
        assert "Room" in text(mode, "#value-piano-listen")
        assert mode._current_params()["piano_listen"] == "room"
        mode.action_randomize()
        assert mode.piano_listen == "room"
        mode._set_focus("filter_eg", 3)
        mode.action_reset_focused_param()
        assert mode.piano_listen == "player"
        mode._apply_params({"piano_listen": "close"})
        assert mode.piano_listen == "close"

    on_screen(check, preset="default.json")


def test_the_tuning_is_saved_reset_and_left_alone_by_the_dice():
    async def check(mode, pilot, engine):
        mode._apply_params({"waveform": "piano_string", "piano_tuning": "railsback",
                            "piano_temperament": "vallotti", "piano_key": 7})
        mode._sync_tine_rows()
        await pilot.pause()
        saved = mode._current_params()
        assert (saved["piano_tuning"], saved["piano_temperament"], saved["piano_key"]) == ("railsback", "vallotti", 7)
        mode._set_focus("filter_eg", 1)
        attack = mode.feg_attack
        mode.action_randomize_focused()
        mode.action_randomize()
        assert (mode.piano_temperament, mode.piano_key, mode.feg_attack) == ("vallotti", 7, attack)
        mode._set_focus("filter_eg", 1)
        mode.action_reset_focused_param()
        assert mode.piano_temperament == "equal"

    on_screen(check, preset="default.json")
