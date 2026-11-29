# ABOUTME: Tests for playing Tambor fills on demand: the clock, the engine link, keys, labels and gamepad.
# ABOUTME: Run with: uv run python -m pytest tests/test_tambor_fills.py -q
from multiprocessing.shared_memory import SharedMemory

import numpy as np
import pytest

from gamepad.actions import GP
from main import TamborHelpBar
from music.drum_clock import DrumClock, FILL_IDLE, FILL_QUEUED, FILL_PLAYING
from music.engine_proxy import SynthEngineProxy
from modes.tambor import tambor_mode
from modes.tambor.tambor_mode import TamborMode
from tests.test_tambor_gamepad import count_calls, flick, run_with_pad
from tests.test_tambor_timing import (
    STEP_SAMPLES_120, hat_hit, isolated_cwd, numbered_steps, onsets,  # noqa: F401
    run_clock, run_screen, sequence,
)
from tests.test_voice_regression import make_engine, run_buffers, BUFFER_SIZE

STEPS = 4
CYCLE = STEP_SAMPLES_120 * STEPS


def with_fill():
    return sequence(numbered_steps(STEPS), fill=numbered_steps(STEPS, base=100))


def started_clock():
    clock = DrumClock()
    clock.start(with_fill())
    return clock


def first_notes(fired):
    """The note on the first step of each cycle: 0 for the pattern, 100 for the fill."""
    return [hits[0][0] for _, step, hits in fired if step == 0]


# ── Clock ────────────────────────────────────────────────────────

def test_a_fill_does_not_play_unless_asked_for():
    assert first_notes(run_clock(started_clock(), CYCLE * 4)) == [0, 0, 0, 0]


def test_a_requested_fill_plays_once_from_the_next_cycle():
    clock = started_clock()
    before = run_clock(clock, STEP_SAMPLES_120 * 2)
    clock.toggle_fill()
    fired = before + run_clock(clock, CYCLE * 4 - STEP_SAMPLES_120 * 2)
    assert first_notes(fired) == [0, 100, 0, 0]
    notes = [hits[0][0] for _, _, hits in fired]
    assert notes[:12] == [0, 1, 2, 3, 100, 101, 102, 103, 0, 1, 2, 3]


def test_a_fill_requested_on_the_last_step_plays_next():
    clock = started_clock()
    run_clock(clock, CYCLE)
    clock.toggle_fill()
    assert first_notes(run_clock(clock, CYCLE * 2)) == [100, 0]


def test_asking_again_before_it_starts_cancels_the_fill():
    clock = started_clock()
    run_clock(clock, STEP_SAMPLES_120)
    clock.toggle_fill()
    clock.toggle_fill()
    assert clock.fill_state == FILL_IDLE
    assert first_notes(run_clock(clock, CYCLE * 3)) == [0, 0, 0]


def test_asking_while_a_fill_plays_queues_one_more():
    clock = started_clock()
    clock.toggle_fill()
    run_clock(clock, STEP_SAMPLES_120)  # the first step is already the fill
    clock.toggle_fill()
    assert clock.fill_state == FILL_QUEUED
    assert first_notes(run_clock(clock, CYCLE * 2)) == [100, 0]


def test_fill_state_goes_from_queued_to_playing_to_idle():
    clock = started_clock()
    run_clock(clock, STEP_SAMPLES_120)
    assert clock.fill_state == FILL_IDLE
    clock.toggle_fill()
    assert clock.fill_state == FILL_QUEUED
    run_clock(clock, CYCLE)
    assert clock.fill_state == FILL_PLAYING
    run_clock(clock, CYCLE)
    assert clock.fill_state == FILL_IDLE


def test_nothing_is_queued_while_stopped():
    clock = DrumClock()
    clock.toggle_fill()
    assert clock.fill_state == FILL_IDLE
    clock.start(with_fill())
    clock.stop()
    clock.toggle_fill()
    assert clock.fill_state == FILL_IDLE


def test_nothing_is_queued_without_a_fill():
    clock = DrumClock()
    clock.start(sequence(numbered_steps(STEPS)))
    clock.toggle_fill()
    assert clock.fill_state == FILL_IDLE


def test_stopping_clears_a_queued_fill():
    clock = started_clock()
    run_clock(clock, STEP_SAMPLES_120)
    clock.toggle_fill()
    clock.stop()
    assert clock.fill_state == FILL_IDLE


def test_removing_the_fill_clears_the_queue():
    clock = started_clock()
    run_clock(clock, STEP_SAMPLES_120)
    clock.toggle_fill()
    clock.update(sequence(numbered_steps(STEPS)))
    assert clock.fill_state == FILL_IDLE
    clock.update(with_fill())
    assert first_notes(run_clock(clock, CYCLE * 2)) == [0, 0]


# ── Engine ───────────────────────────────────────────────────────

def test_engine_plays_a_requested_fill_once():
    engine = make_engine()
    silent = [[]] * STEPS
    fill = [[hat_hit()]] + [[]] * (STEPS - 1)
    engine.drum_clock_start(sequence(silent, fill=fill))
    run_buffers(engine, 2)
    engine.drum_clock_toggle_fill()
    audio = run_buffers(engine, 4 * CYCLE // BUFFER_SIZE)
    found = onsets(audio)
    assert len(found) == 1
    assert found[0] == pytest.approx(CYCLE - 2 * BUFFER_SIZE, abs=48)


def test_engine_reports_the_fill_state():
    engine = make_engine()
    engine.drum_clock_start(with_fill())
    run_buffers(engine, 1)
    assert engine.get_drum_clock_fill_state() == FILL_IDLE
    engine.drum_clock_toggle_fill()
    run_buffers(engine, 1)
    assert engine.get_drum_clock_fill_state() == FILL_QUEUED


def test_proxy_reads_the_fill_state_the_engine_writes():
    shm = SharedMemory(create=True, size=SynthEngineProxy.SHM_SIZE)
    try:
        engine = make_engine()
        engine._level_shm = shm
        proxy = SynthEngineProxy.__new__(SynthEngineProxy)
        proxy._level_shm = shm
        engine.drum_clock_start(with_fill())
        engine.drum_clock_toggle_fill()
        run_buffers(engine, 1)
        assert proxy.get_drum_clock_fill_state() == FILL_PLAYING
        assert proxy.get_drum_clock_position() == engine.get_drum_clock_position()
        engine.drum_clock_stop()
        run_buffers(engine, 1)
        assert proxy.get_drum_clock_fill_state() == FILL_IDLE
    finally:
        engine._level_shm = None
        shm.close()
        shm.unlink()


def test_proxy_sends_the_fill_command():
    proxy = SynthEngineProxy.__new__(SynthEngineProxy)
    sent = []
    proxy._cmd_queue = type("Q", (), {"put": lambda self, msg: sent.append(msg)})()
    proxy.drum_clock_toggle_fill()
    assert sent == [{"type": "drum_clock_toggle_fill"}]


# ── Screen ───────────────────────────────────────────────────────

def label(mode):
    return str(mode.control_panel.query_one("#fill-label").render())


def kinds(engine):
    return [kind for kind, _ in engine.commands]


def test_g_asks_the_engine_for_the_fill():
    async def scenario(pilot, mode, engine, config):
        mode._on_fill_selected(1)
        await pilot.press("space")
        await pilot.pause(0.1)
        await pilot.press("g")
        assert kinds(engine) == ["start", "fill"]
        await pilot.press("space")

    run_screen(scenario)


def test_a_fill_chosen_just_before_g_reaches_the_engine_first():
    async def scenario(pilot, mode, engine, config):
        await pilot.press("space")
        await pilot.pause(0.1)
        mode._stop_update_timer()
        mode._on_fill_selected(1)
        await pilot.press("g")
        assert kinds(engine) == ["start", "update", "fill"]
        assert engine.commands[1][1]["fill"]
        await pilot.press("space")

    run_screen(scenario)


@pytest.mark.parametrize("fill_id, playing", [(1, False), (None, True)])
def test_g_does_nothing_when_stopped_or_without_a_fill(fill_id, playing):
    async def scenario(pilot, mode, engine, config):
        mode._on_fill_selected(fill_id)
        if playing:
            await pilot.press("space")
        await pilot.press("g")
        assert "fill" not in kinds(engine)

    run_screen(scenario)


def test_label_shows_whether_the_fill_is_next_or_playing():
    async def scenario(pilot, mode, engine, config):
        mode._on_fill_selected(6)
        await pilot.press("space")
        await pilot.pause(0.1)
        assert label(mode) == "Fill: 6"
        for state, expected in ((FILL_QUEUED, "Fill: 6 (next)"),
                                (FILL_PLAYING, "Fill: 6 (playing)"),
                                (FILL_IDLE, "Fill: 6")):
            engine.fill_state = state
            await pilot.pause(0.1)
            assert label(mode) == expected
        engine.fill_state = FILL_QUEUED
        await pilot.pause(0.1)
        await pilot.press("space")
        assert label(mode) == "Fill: 6"

    run_screen(scenario)


def test_g_plays_the_fill_through_a_real_engine():
    async def scenario(pilot, mode, engine, config):
        mode._on_fill_selected(1)
        await pilot.press("space")
        await pilot.pause(0.1)
        # An empty pattern is silent until its fill is asked for
        assert np.abs(run_buffers(engine, 50)).max() < 0.001
        await pilot.press("g")
        run_buffers(engine, 1)
        await pilot.pause(0.1)
        assert label(mode) == "Fill: 1 (next)"
        audio = run_buffers(engine, 250)  # into the fill
        await pilot.pause(0.1)
        assert np.abs(audio).max() > 0.05
        run_buffers(engine, 400)  # past its end
        await pilot.pause(0.1)
        assert label(mode) == "Fill: 1"
        run_buffers(engine, 100)
        assert np.abs(run_buffers(engine, 200)).max() < 0.001
        await pilot.press("space")

    run_screen(scenario, engine=make_engine())


def test_arm_tambor_ignores_the_fill_key(monkeypatch):
    monkeypatch.setattr(TamborMode, "_IS_ARM", True)

    async def scenario(pilot, mode, engine, config):
        mode._on_fill_selected(1)
        await pilot.press("space", "g")
        assert engine.commands == []
        assert label(mode) == "Fill: 1"
        await pilot.press("space")

    run_screen(scenario)


@pytest.mark.parametrize("is_arm, listed", [(False, True), (True, False)])
def test_help_bar_lists_the_fill_key_on_the_desktop(monkeypatch, is_arm, listed):
    monkeypatch.setattr(tambor_mode, "IS_ARM", is_arm)
    assert ("F/G: Fill/Play" in TamborHelpBar().render()) is listed


# ── Gamepad ──────────────────────────────────────────────────────

def test_right_stick_down_asks_for_the_fill_once_per_push():
    async def scenario(pilot, pad, mode, context):
        calls = count_calls(mode, "action_trigger_fill")
        pad.handler._on_axis(GP.AXIS_RY, -0.8 * tambor_mode.STICK_UP)
        await pilot.pause(0.1)
        for value in (0.9, 1.0, 0.75):
            pad.handler._on_axis(GP.AXIS_RY, -value * tambor_mode.STICK_UP)
        await pilot.pause(0.25)
        assert len(calls) == 1
        await flick(pilot, pad)
        await flick(pilot, pad, y=-1.0)
        assert len(calls) == 2
        await flick(pilot, pad, y=-0.6)
        assert len(calls) == 2

    run_with_pad(scenario)
