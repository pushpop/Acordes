# ABOUTME: Tests that Tambor says which randomize strategy it applied, and to which drum.
# ABOUTME: Run with: uv run python -m pytest tests/test_tambor_randomize.py -q
from modes.tambor.tambor_mode import TamborMode
from tests.test_tambor_timing import isolated_cwd, run_screen  # noqa: F401


def focus_label(mode):
    return str(mode.control_panel.query_one("#focus-label").render())


def test_r_names_the_drum_and_the_strategy_applied():
    async def scenario(pilot, mode, engine, config):
        shown = []
        for _ in range(len(mode._randomization_strategies) + 1):
            await pilot.press("r")
            await pilot.pause(0.05)
            shown.append(focus_label(mode))
        expected = [f"Randomized Kick: {name}" for name in mode._randomization_strategies]
        assert shown == expected + expected[:1]

    run_screen(scenario)


def test_the_message_names_the_drum_under_the_cursor():
    async def scenario(pilot, mode, engine, config):
        await pilot.press("down", "down", "r")
        await pilot.pause(0.05)
        assert focus_label(mode) == "Randomized Closed HH: Light Random (30%)"

    run_screen(scenario)


def test_moving_the_cursor_brings_the_focus_back():
    async def scenario(pilot, mode, engine, config):
        await pilot.press("r", "right")
        await pilot.pause(0.05)
        assert focus_label(mode).startswith("Focus: Kick Step 02")

    run_screen(scenario)


def test_undoing_the_randomize_removes_its_message():
    async def scenario(pilot, mode, engine, config):
        await pilot.press("r", "ctrl+z")
        await pilot.pause(0.2)
        assert focus_label(mode).startswith("Focus: Kick Step 01")

    run_screen(scenario)


def test_arm_tambor_keeps_showing_the_focus(monkeypatch):
    monkeypatch.setattr(TamborMode, "_IS_ARM", True)

    async def scenario(pilot, mode, engine, config):
        before = focus_label(mode)
        await pilot.press("r")
        await pilot.pause(0.05)
        assert focus_label(mode) == before

    run_screen(scenario)
