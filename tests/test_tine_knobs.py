# ABOUTME: Tests the Voicing, Bark, Knock and Thickness knobs that Synth mode shows for the tine waveform.
# ABOUTME: Run with: uv run python -m pytest tests/test_tine_knobs.py -q
import asyncio
from unittest.mock import MagicMock

import numpy as np
import pytest
from textual.app import App

from modes.synth_mode import SynthMode
from tests.test_epiano_presets import render
from tests.test_tine_waveform import PLAIN, biggest_step
from tests.test_voice_regression import make_engine

KNOBS = {"Voicing": "tine_voicing", "Bark": "tine_bark", "Knock": "tine_knock",
         "Thickness": "tine_thickness"}
TINE_ROWS = ["Wave", "Voicing", "Bark", "Knock", "Thickness", "Octave", "Drive", "P.Decay"]
USUAL_ROWS = ["Wave", "Noise", "Octave", "Drive", "P.Decay"]
USUAL_WIDGETS = ("#lbl-oscillator-1", "#noise-display", "#lbl-oscillator-shape",
                 "#waveform-shape-display")


def on_screen(check, preset="ep_tine_mellow.json", size=(160, 50)):
    """Run check(mode, pilot, engine) in a mounted Synth screen."""
    config = MagicMock()
    config.get_last_preset.return_value = preset
    config.get_synth_state.return_value = None
    config.get_bpm.return_value = 120
    engine = MagicMock()

    class SynthApp(App):
        def compose(self):
            yield SynthMode(MagicMock(), engine, config)

    async def main():
        async with SynthApp().run_test(size=size) as pilot:
            await pilot.pause(0.2)
            await check(pilot.app.query_one(SynthMode), pilot, engine)

    asyncio.run(main())


def text(mode, selector):
    return str(mode.query_one(selector).render())


def knob_ids(name):
    return f"#lbl-tine-{name.lower()}", f"#tine-{name.lower()}-bar"


async def focus(mode, pilot, name):
    mode._set_focus("oscillator", mode._params_of("oscillator").index(name))
    await pilot.pause()


def sent(engine, key):
    return [c.kwargs[key] for c in engine.update_parameters.call_args_list if key in c.kwargs]


def test_the_knobs_replace_noise_and_shape_on_tine():
    async def check(mode, pilot, engine):
        for name in KNOBS:
            for selector in knob_ids(name):
                assert mode.query_one(selector).display
        for selector in USUAL_WIDGETS:
            assert not mode.query_one(selector).display
        assert "100%" in text(mode, "#lbl-tine-voicing")
        assert "35%" in text(mode, "#lbl-tine-bark")
        assert "55%" in text(mode, "#lbl-tine-knock")
        assert mode._params_of("oscillator") == TINE_ROWS

    on_screen(check)


def test_other_waveforms_show_the_usual_controls():
    async def check(mode, pilot, engine):
        for name in KNOBS:
            for selector in knob_ids(name):
                assert not mode.query_one(selector).display
        for selector in USUAL_WIDGETS:
            assert mode.query_one(selector).display
        assert mode._params_of("oscillator") == USUAL_ROWS

    on_screen(check, preset="ep_mk1_mellow.json")


@pytest.mark.parametrize("size", [(160, 50), (200, 60)])
def test_the_oscillator_panel_is_not_cut_off_on_tine(size):
    async def check(mode, pilot, engine):
        section = mode.query_one("#oscillator-section")
        shown = [child for child in section.children if child.display]
        assert all(child.region.height > 0 for child in shown)
        assert max(c.region.bottom for c in shown) <= section.region.bottom
        assert "╰" in str(shown[-1].render())

    on_screen(check, size=size)


def cut_off(mode):
    """The panels, in either row of controls, that do not fit on screen."""
    lost = []
    for row in ("#synth-container", "#synth-container-bottom"):
        box = mode.query_one(row)
        for section in box.children:
            lines = sum(c.outer_size.height for c in section.children if c.display)
            if lines > box.region.height:
                lost.append((section.id, lines - box.region.height))
    return lost


# Alone on screen the controls get five lines fewer than the terminal has
@pytest.mark.parametrize("preset", ["ep_tine_mellow.json", "ep_mk1_mellow.json"])
@pytest.mark.parametrize("height", [43, 45, 47, 49, 60])
def test_both_rows_of_controls_fit(preset, height):
    async def check(mode, pilot, engine):
        assert cut_off(mode) == []

    on_screen(check, preset=preset, size=(160, height))


def test_a_short_screen_cuts_only_the_bottom_row():
    async def check(mode, pilot, engine):
        assert [name for name, _ in cut_off(mode)] == ["arpeggio-section"]

    on_screen(check, size=(160, 42))


def test_a_tall_screen_still_shares_the_lines_equally():
    async def check(mode, pilot, engine):
        top, bottom = (mode.query_one(row).region.height
                       for row in ("#synth-container", "#synth-container-bottom"))
        assert abs(top - bottom) <= 1

    on_screen(check, size=(160, 60))


def test_switching_the_waveform_swaps_the_controls():
    async def check(mode, pilot, engine):
        await focus(mode, pilot, "Wave")
        await pilot.press("e")                       # tine is last, so this wraps round
        assert mode.waveform == "pure_sine"
        assert mode.query_one("#noise-display").display
        assert not mode.query_one("#tine-bark-bar").display
        await pilot.press("q")
        assert mode.waveform == "tine"
        assert mode.query_one("#tine-bark-bar").display

    on_screen(check)


@pytest.mark.parametrize("name", KNOBS)
def test_q_and_e_turn_a_knob(name):
    key = KNOBS[name]

    async def check(mode, pilot, engine):
        setattr(mode, key, 0.5)
        await focus(mode, pilot, name)
        await pilot.press("e")
        assert getattr(mode, key) == pytest.approx(0.55)
        assert sent(engine, key)[-1] == pytest.approx(0.55)
        assert "55%" in text(mode, knob_ids(name)[0])
        assert mode._dirty
        await pilot.press("q", "q")
        assert getattr(mode, key) == pytest.approx(0.45)
        for _ in range(15):
            await pilot.press("q")
        assert getattr(mode, key) == 0.0
        assert "0%" in text(mode, knob_ids(name)[0])

    on_screen(check)


def test_moving_down_steps_through_the_rows_on_screen():
    async def check(mode, pilot, engine):
        await focus(mode, pilot, "Wave")
        seen = ["Wave"]
        for _ in range(len(TINE_ROWS) - 1):
            mode.action_nav_down()
            seen.append(mode._params_of("oscillator")[mode._focus_param])
        assert seen == TINE_ROWS

    on_screen(check)


@pytest.mark.parametrize("name, start", [("Voicing", 0.33), ("Bark", 0.5), ("Knock", 0.5),
                                         ("Thickness", 0.5)])
def test_r_puts_a_knob_back_to_its_starting_value(name, start):
    async def check(mode, pilot, engine):
        setattr(mode, KNOBS[name], 0.9)
        await focus(mode, pilot, name)
        await pilot.press("r")
        assert getattr(mode, KNOBS[name]) == start

    on_screen(check)


@pytest.mark.parametrize("name", KNOBS)
def test_a_knob_can_be_randomized(name):
    async def check(mode, pilot, engine):
        await focus(mode, pilot, name)
        values = set()
        for _ in range(8):
            await pilot.press("underscore")
            values.add(getattr(mode, KNOBS[name]))
        assert len(values) > 2 and all(0.0 <= v <= 1.0 for v in values)
        assert sent(engine, KNOBS[name])[-1] == getattr(mode, KNOBS[name])

    on_screen(check)


@pytest.mark.parametrize("name", KNOBS)
def test_a_midi_knob_turns_the_focused_knob(name):
    async def check(mode, pilot, engine):
        await focus(mode, pilot, name)
        mode._on_control_change(75, 127)
        await pilot.pause(0.5)
        assert getattr(mode, KNOBS[name]) == 1.0
        assert "100%" in text(mode, knob_ids(name)[0])

    on_screen(check)


def test_loading_presets_updates_the_knobs_and_keeps_focus_on_a_real_row():
    async def check(mode, pilot, engine):
        await focus(mode, pilot, "P.Decay")
        for filename, rows in (("ep_mk1_mellow.json", USUAL_ROWS), ("ep_tine_bark.json", TINE_ROWS)):
            index = mode.preset_manager.find_index_by_filename(filename)
            mode._preset_index = index
            mode._load_preset_at_index(index)
            await pilot.pause()
            assert mode._params_of("oscillator") == rows
            assert mode._focus_param < len(rows)
        assert "33%" in text(mode, "#lbl-tine-voicing")
        assert "85%" in text(mode, "#lbl-tine-knock")

    on_screen(check)


def test_the_arm_screen_has_no_tine_knobs(monkeypatch):
    monkeypatch.setattr(SynthMode, "_IS_ARM", True)

    async def check(mode, pilot, engine):
        assert not mode.query("#tine-bark-bar")
        assert mode.query_one("#noise-display").display

    on_screen(check, preset="ep_mk1_mellow.json")


# ── Sound ────────────────────────────────────────────────────────

def test_turning_the_voicing_under_a_held_note_does_not_click():
    engine = make_engine(**{**PLAIN, "tine_voicing": 0.0})
    engine.note_on(60, 110)
    first = render(engine, 1.0)
    engine.update_parameters(tine_voicing=1.0)
    joined = np.concatenate([first, render(engine, 0.3)])
    assert biggest_step(joined, 0.98, 1.1) <= biggest_step(first, 0.5, 1.0) * 1.15


def test_noise_is_not_added_to_the_tine():
    quiet, noisy = (make_engine(**{**PLAIN, "noise_level": n}) for n in (0.0, 0.8))
    for engine in (quiet, noisy):
        engine._tine_variation = 0.0
        engine.note_on(60, 100)
    assert np.abs(render(noisy, 0.3) - render(quiet, 0.3)).max() < 1e-4
