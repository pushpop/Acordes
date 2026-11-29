# ABOUTME: Tests that Tambor keeps long memory cleanups from stalling the playhead during playback.
# ABOUTME: Run with: uv run python -m pytest tests/test_tambor_gc.py -q
import gc

import pytest

from modes.tambor.tambor_mode import TamborMode
from tests.test_tambor_timing import isolated_cwd, run_screen  # noqa: F401


def set_aside() -> bool:
    """Whether the app's objects are set aside from memory cleanup.

    Python itself keeps a few hundred of its never-freed objects there after a cleanup.
    """
    return gc.get_freeze_count() > 10_000


@pytest.fixture(autouse=True)
def unfrozen_heap():
    gc.unfreeze()
    yield
    gc.unfreeze()


def test_nothing_is_set_aside_before_playing():
    async def scenario(pilot, mode, engine, config):
        assert not set_aside()

    run_screen(scenario)


def test_existing_objects_are_set_aside_only_while_playing():
    async def scenario(pilot, mode, engine, config):
        for _ in range(2):
            await pilot.press("space")
            assert set_aside()
            await pilot.press("space")
            assert not set_aside()

    run_screen(scenario)


@pytest.mark.parametrize("leave", ["action_stop_playback", "on_mode_pause", "remove"])
def test_every_way_of_stopping_releases_them(leave):
    async def scenario(pilot, mode, engine, config):
        await pilot.press("space")
        assert set_aside()
        if leave == "remove":
            await mode.remove()
        else:
            getattr(mode, leave)()
        assert not set_aside()

    run_screen(scenario)


def test_playhead_follows_the_clock_while_objects_are_set_aside():
    async def scenario(pilot, mode, engine, config):
        await pilot.press("space")
        engine.position = (1, 3)
        await pilot.pause(0.1)
        assert mode.playhead_step == 3
        await pilot.press("space")

    run_screen(scenario)


def test_arm_tambor_leaves_memory_cleanup_alone(monkeypatch):
    monkeypatch.setattr(TamborMode, "_IS_ARM", True)

    async def scenario(pilot, mode, engine, config):
        await pilot.press("space")
        assert not set_aside()
        await pilot.press("space")

    run_screen(scenario)
