# ABOUTME: Tests editing a Tambor step's velocity: keys, grid colours, status text, saving and sound.
# ABOUTME: Run with: uv run python -m pytest tests/test_tambor_velocity.py -q
import json
from pathlib import Path

import numpy as np
import pytest

from main import TamborHelpBar
from modes.tambor import tambor_mode
from modes.tambor.tambor_mode import GridCell, TamborMode
from tests.test_tambor_timing import isolated_cwd, run_screen  # noqa: F401
from tests.test_voice_regression import make_engine, run_buffers


def step(mode, drum=0, index=0):
    return mode.patterns[mode.current_pattern][drum][index]


def cell(mode, drum=0, index=0):
    return mode.drum_rows[drum].cells[index]


def level_of(grid_cell):
    return [name for name in ("soft", "accent") if grid_cell.has_class(name)]


def focus_label(mode):
    return str(mode.control_panel.query_one("#focus-label").render())


def test_shift_up_and_down_change_the_velocity_by_ten():
    async def scenario(pilot, mode, engine, config):
        await pilot.press("enter", "shift+up")
        assert step(mode)["velocity"] == 110
        await pilot.press("shift+down", "shift+down")
        assert step(mode)["velocity"] == 90
        assert (mode.cursor_drum, mode.cursor_step) == (0, 0)

    run_screen(scenario)


def test_velocity_stays_between_1_and_127():
    async def scenario(pilot, mode, engine, config):
        await pilot.press("enter", *["shift+up"] * 5)
        assert step(mode)["velocity"] == 127
        await pilot.press(*["shift+down"] * 15)
        assert step(mode)["velocity"] == 1

    run_screen(scenario)


def test_v_cycles_soft_normal_and_accent():
    async def scenario(pilot, mode, engine, config):
        await pilot.press("enter")
        seen = []
        for _ in range(4):
            await pilot.press("v")
            seen.append(step(mode)["velocity"])
        assert seen == [127, 60, 100, 127]

    run_screen(scenario)


@pytest.mark.parametrize("before, after", [(40, 60), (93, 100), (110, 127)])
def test_v_moves_an_in_between_velocity_to_the_next_level_up(before, after):
    async def scenario(pilot, mode, engine, config):
        await pilot.press("enter")
        step(mode)["velocity"] = before
        await pilot.press("v")
        assert step(mode)["velocity"] == after

    run_screen(scenario)


@pytest.mark.parametrize("velocity, expected", [
    (1, ["soft"]), (84, ["soft"]), (85, []), (114, []), (115, ["accent"]), (127, ["accent"]),
])
def test_active_cells_show_their_level(velocity, expected):
    async def scenario(pilot, mode, engine, config):
        await pilot.press("enter")
        step(mode)["velocity"] = velocity
        mode.drum_rows[0].set_pattern(mode.patterns[mode.current_pattern][0])
        assert level_of(cell(mode)) == expected

    run_screen(scenario)


def test_each_level_has_its_own_colour_and_the_cursor_stays_yellow():
    async def scenario(pilot, mode, engine, config):
        await pilot.press("enter", "right", "enter", "right", "enter", "right")
        for index, velocity in enumerate((60, 100, 127)):
            step(mode, 0, index)["velocity"] = velocity
        mode.drum_rows[0].set_pattern(mode.patterns[mode.current_pattern][0])
        await pilot.pause(0.1)
        colours = {cell(mode, 0, i).styles.border_top[1].hex for i in range(3)}
        assert len(colours) == 3
        await pilot.press("left")
        await pilot.pause(0.1)
        assert cell(mode, 0, 2).styles.border_top[1].hex.startswith("#FFFF00")

    run_screen(scenario)


def test_inactive_steps_are_not_changed_or_coloured():
    async def scenario(pilot, mode, engine, config):
        await pilot.press("shift+up", "v")
        assert step(mode)["velocity"] == 100
        assert not mode.pattern_dirty
        await pilot.press("enter", "v", "enter")
        assert level_of(cell(mode)) == []
        await pilot.press("enter")
        assert step(mode)["velocity"] == 127
        assert level_of(cell(mode)) == ["accent"]

    run_screen(scenario)


def test_nothing_changes_on_the_mute_button():
    async def scenario(pilot, mode, engine, config):
        await pilot.press("enter", "left")
        assert mode.cursor_focus != "grid"
        await pilot.press("shift+up", "v")
        assert step(mode)["velocity"] == 100

    run_screen(scenario)


def test_the_status_bar_shows_the_velocity_of_active_steps():
    async def scenario(pilot, mode, engine, config):
        assert "Vel" not in focus_label(mode)
        await pilot.press("enter")
        assert focus_label(mode).startswith("Focus: Kick Step 01 Vel 100")
        await pilot.press("shift+up")
        assert "Vel 110" in focus_label(mode)
        await pilot.press("right")
        assert "Vel" not in focus_label(mode)
        await pilot.press("left")
        assert "Vel 110" in focus_label(mode)
        await pilot.press("enter")
        assert "Vel" not in focus_label(mode)

    run_screen(scenario)


def test_a_velocity_change_marks_the_pattern_and_is_saved():
    async def scenario(pilot, mode, engine, config):
        await pilot.press("enter")
        mode._auto_save_periodic()
        assert not mode.pattern_dirty
        await pilot.press("v")
        assert mode.current_pattern in mode.pattern_dirty
        mode._auto_save_periodic()
        mode._pattern_saver.wait_for_saves()
        saved = json.loads(Path("presets/tambor/pattern_01.json").read_text(encoding="utf-8"))
        assert saved["drums"][0]["steps"][0]["velocity"] == 127

    run_screen(scenario)


def test_loaded_velocities_are_shown():
    async def scenario(pilot, mode, engine, config):
        await pilot.press("enter", "v")
        mode._select_pattern(2)
        await pilot.pause(0.2)
        assert level_of(cell(mode)) == []
        mode._select_pattern(1)
        await pilot.pause(0.2)
        assert level_of(cell(mode)) == ["accent"]

    run_screen(scenario)


def test_steps_added_by_a_longer_pattern_show_their_level():
    async def scenario(pilot, mode, engine, config):
        await pilot.press(*["right"] * 15, "enter", "v", "minus", "plus")
        await pilot.pause(0.2)
        assert level_of(cell(mode, 0, 15)) == ["accent"]

    run_screen(scenario)


def test_a_change_during_playback_reaches_the_clock():
    async def scenario(pilot, mode, engine, config):
        await pilot.press("enter", "space")
        await pilot.press("v")
        await pilot.pause(0.2)
        kind, seq = engine.commands[-1]
        assert kind == "update"
        assert seq["steps"][0][0][1] == 127
        await pilot.press("space")

    run_screen(scenario)


def test_velocity_changes_how_loud_the_step_plays():
    peaks = {}
    engine = make_engine()

    async def scenario(pilot, mode, engine, config):
        await pilot.press("enter")
        for velocity in (60, 127):
            step(mode)["velocity"] = velocity
            engine.drum_clock_start(mode._build_sequence())
            peaks[velocity] = np.abs(run_buffers(engine, 40)).max()
            engine.drum_clock_stop()
            run_buffers(engine, 600)

    run_screen(scenario, engine=engine)
    assert peaks[127] > peaks[60] * 1.5


def test_arm_tambor_has_no_velocity_editing(monkeypatch):
    monkeypatch.setattr(TamborMode, "_IS_ARM", True)

    async def scenario(pilot, mode, engine, config):
        await pilot.press("enter", "shift+up", "v")
        assert step(mode)["velocity"] == 100
        step(mode)["velocity"] = 127
        mode.drum_rows[0].set_pattern(mode.patterns[mode.current_pattern][0])
        assert all(level_of(c) == [] for c in mode.query(GridCell))
        await pilot.press("right", "left")
        assert "Vel" not in focus_label(mode)

    run_screen(scenario)


@pytest.mark.parametrize("is_arm, listed", [(False, True), (True, False)])
def test_help_bar_lists_the_velocity_keys_on_the_desktop(monkeypatch, is_arm, listed):
    monkeypatch.setattr(tambor_mode, "IS_ARM", is_arm)
    text = TamborHelpBar().render()
    first_line = text.splitlines()[0]
    assert ("V: Velocity" in first_line) is listed
    assert len(first_line) <= 120
