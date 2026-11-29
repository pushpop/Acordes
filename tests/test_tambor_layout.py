# ABOUTME: Tests that Tambor's status bar and a 32-step grid fit a 120-column desktop terminal.
# ABOUTME: Run with: uv run python -m pytest tests/test_tambor_layout.py -q
import pytest
from textual.geometry import Region

from main import TamborHelpBar
from modes.tambor.tambor_mode import GridCell, TamborMode
from tests.test_tambor_gamepad import run_with_pad
from tests.test_tambor_timing import isolated_cwd, run_screen  # noqa: F401

NARROW = (120, 50)
STATUS_LINES = (
    ("bpm-label", "pattern-label", "state-label", "step-label", "pre-scale-label"),
    ("humanize-label", "fill-label", "focus-label"),
)


def fill_the_status_bar(mode):
    """Give every status label about the longest text it shows."""
    panel = mode.control_panel
    panel.update_bpm(300)
    panel.update_pattern(64, is_dirty=True)
    panel.update_state("PLAYING")
    panel.update_step(31)
    panel.update_humanize_info("Humanize: ON (30%)")
    panel.update_fill_info("Fill: 16 (playing)")
    panel.update_focus_info("Closed HH", "Step 32 (Tight Closed)")


def grow_to_32_steps(mode):
    while mode.current_step_count < 32:
        mode.action_increase_step_count()


def assert_label_fully_visible(mode, label_id):
    panel = mode.control_panel.content_region
    label = mode.control_panel.query_one(f"#{label_id}")
    assert label.region.width == len(str(label.render())), label_id
    assert panel.contains_region(label.region), (label_id, label.region, panel)


def test_every_status_label_fits_in_120_columns_on_two_lines():
    async def scenario(pilot, mode, engine, config):
        fill_the_status_bar(mode)
        await pilot.pause(0.2)
        rows = []
        for line in STATUS_LINES:
            for label_id in line:
                assert_label_fully_visible(mode, label_id)
            ys = {mode.control_panel.query_one(f"#{i}").region.y for i in line}
            assert len(ys) == 1
            rows.append(ys.pop())
        assert rows[1] == rows[0] + 1

    run_screen(scenario, size=NARROW)


def test_a_randomize_message_fits_the_second_line():
    async def scenario(pilot, mode, engine, config):
        fill_the_status_bar(mode)
        for _ in mode._randomization_strategies:
            mode.action_randomize_drum()
            await pilot.pause(0.05)
            assert_label_fully_visible(mode, "focus-label")

    run_screen(scenario, size=NARROW)


def test_all_32_steps_fit_in_120_columns():
    async def scenario(pilot, mode, engine, config):
        grow_to_32_steps(mode)
        await pilot.pause(0.5)
        for row in mode.drum_rows:
            cells = list(row.query(GridCell))
            assert len(cells) == 32
            inside = row.content_region
            for cell in cells:
                assert cell.region.width == 3
                assert inside.x <= cell.region.x and cell.region.right <= inside.right

    run_screen(scenario, size=NARROW)


def test_drum_names_are_shown_in_full():
    async def scenario(pilot, mode, engine, config):
        for row, name in zip(mode.drum_rows, mode.DRUM_SOUNDS):
            label = row.query_one("#drum-label")
            assert label.content_region.width >= len(name)
            assert label.region.height >= 1

    run_screen(scenario, size=NARROW)


def test_arm_tambor_keeps_its_layout(monkeypatch):
    monkeypatch.setattr(TamborMode, "_IS_ARM", True)

    async def scenario(pilot, mode, engine, config):
        labels = [i for line in STATUS_LINES for i in line]
        widgets = [mode.control_panel.query_one(f"#{i}") for i in labels]
        assert len({w.region.y for w in widgets}) == 1
        assert all(w.parent is mode.control_panel for w in widgets)
        assert mode.drum_rows[0].query_one("#drum-label").region.width == 20

    run_screen(scenario, size=NARROW)


def test_each_help_bar_line_fits_in_120_columns():
    async def scenario(pilot, pad, mode, context):
        await pilot.resize_terminal(*NARROW)
        await pilot.pause(0.5)
        bar = pilot.app.screen.query_one(TamborHelpBar)
        drawn = [strip.text.strip()
                 for strip in bar.render_lines(Region(0, 0, bar.region.width, bar.region.height))]
        assert len(drawn) == 3  # the border and two lines of keys
        assert drawn[1].startswith("↑↓: Drums") and drawn[1].endswith("V: Velocity")
        assert drawn[2].startswith("R: Random") and drawn[2].endswith(",/.: Tempo")

    run_with_pad(scenario)
