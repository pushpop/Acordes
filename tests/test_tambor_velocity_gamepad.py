# ABOUTME: Tests changing a Tambor step's velocity with the gamepad's left stick.
# ABOUTME: Run with: uv run python -m pytest tests/test_tambor_velocity_gamepad.py -q
import pytest

from gamepad.actions import GP
from modes.tambor import tambor_mode
from modes.tambor.components.fill_selector import FillSelectorScreen
from tests.test_tambor_gamepad import isolated_cwd, run_with_pad, top  # noqa: F401


def step(mode):
    return mode.patterns[mode.current_pattern][mode.cursor_drum][mode.cursor_step]


async def push(pilot, pad, y, axis=GP.AXIS_LY, release=True):
    """Push the left stick, then let it return to the centre. Positive y is up."""
    sign = tambor_mode.STICK_UP if axis == GP.AXIS_LY else 1
    pad.handler._on_axis(axis, y * sign)
    await pilot.pause(0.15)
    if release:
        pad.handler._on_axis(axis, 0.0)
        await pilot.pause(0.1)


def test_left_stick_up_and_down_change_the_velocity_by_ten():
    async def scenario(pilot, pad, mode, context):
        await pad.press(GP.CONFIRM)
        await push(pilot, pad, 1.0)
        assert step(mode)["velocity"] == 110
        await push(pilot, pad, -1.0)
        await push(pilot, pad, -1.0)
        assert step(mode)["velocity"] == 90

    run_with_pad(scenario)


def test_one_push_changes_the_velocity_once():
    async def scenario(pilot, pad, mode, context):
        await pad.press(GP.CONFIRM)
        for value in (0.75, 0.9, 1.0, 0.8, 0.5, 0.9):
            await push(pilot, pad, value, release=False)
        assert step(mode)["velocity"] == 110
        await push(pilot, pad, 0.1, release=False)
        await push(pilot, pad, 0.9, release=False)
        assert step(mode)["velocity"] == 120

    run_with_pad(scenario)


@pytest.mark.parametrize("y, axis", [(0.6, GP.AXIS_LY), (1.0, GP.AXIS_LX), (-1.0, GP.AXIS_LX)])
def test_a_small_or_sideways_push_changes_nothing(y, axis):
    async def scenario(pilot, pad, mode, context):
        await pad.press(GP.CONFIRM)
        await push(pilot, pad, y, axis=axis)
        assert step(mode)["velocity"] == 100

    run_with_pad(scenario)


def test_the_stick_leaves_an_inactive_step_alone():
    async def scenario(pilot, pad, mode, context):
        await push(pilot, pad, 1.0)
        assert step(mode)["velocity"] == 100
        assert not step(mode)["active"]

    run_with_pad(scenario)


def test_the_stick_works_again_after_a_dialog():
    async def scenario(pilot, pad, mode, context):
        await pad.press(GP.CONFIRM)
        await push(pilot, pad, 1.0, release=False)
        mode.action_open_fill_selector()
        await pilot.pause(0.3)
        assert top(pilot) is FillSelectorScreen
        # Let go while the dialog is open: Tambor never hears about it
        await push(pilot, pad, 0.0)
        assert step(mode)["velocity"] == 110
        await pad.press(GP.BACK)
        await pilot.pause(0.3)
        await push(pilot, pad, 1.0)
        assert step(mode)["velocity"] == 120

    run_with_pad(scenario)


def test_arm_tambor_ignores_the_left_stick(monkeypatch):
    monkeypatch.setattr(tambor_mode.TamborMode, "_IS_ARM", True)

    async def scenario(pilot, pad, mode, context):
        await pad.press(GP.CONFIRM)
        assert GP.AXIS_LY not in pad.handler._axis_cbs
        await push(pilot, pad, 1.0)
        assert step(mode)["velocity"] == 100

    run_with_pad(scenario)
