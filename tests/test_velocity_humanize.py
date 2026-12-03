# ABOUTME: Tests Humanize velocity: slow phrasing drift plus small per-note differences on keyboard input, chosen
# ABOUTME: in Config under the velocity curve (desktop). Run: uv run python -m pytest tests/test_velocity_humanize.py -q
import asyncio
from unittest.mock import MagicMock

import numpy as np
import pytest
from textual.app import App
from textual.widgets import ListView

from config_manager import ConfigManager
from midi import input_handler
from midi.input_handler import MIDIInputHandler
from modes.config_mode import ConfigMode
from music import personal_curve
from music.humanize import FEEL_LEVELS, HUMANIZE_LEVELS, STEADY_LEVELS, VelocityHumanizer


class Clock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now


def humanizer(seed=5):
    clock = Clock()
    return VelocityHumanizer(np.random.default_rng(seed), clock), clock


def played(level="Natural", velocity=80, count=2000, gap=0.25, seed=5):
    h, clock = humanizer(seed)
    out = []
    for _ in range(count):
        clock.now += gap
        out.append(h.apply(velocity, level))
    return np.array(out)


def test_there_are_four_levels():
    assert HUMANIZE_LEVELS == {"Off": 0, "Subtle": 3, "Natural": 6, "Expressive": 10}


@pytest.mark.parametrize("level", ["Off", "nonsense"])
def test_off_changes_nothing(level):
    assert np.all(played(level, count=50) == 80)


@pytest.mark.parametrize("level", ["Subtle", "Natural", "Expressive"])
def test_it_varies_within_its_level_and_centres_on_what_was_played(level):
    out = played(level)
    most = HUMANIZE_LEVELS[level]
    assert np.abs(out - 80).max() <= most
    assert 0.3 * most < out.std() < 0.65 * most
    assert abs(out.mean() - 80) < 0.25 * most


def test_notes_close_in_time_lean_the_same_way_like_a_phrase():
    def alike(gap):
        offsets = played(gap=gap, count=4000) - 80.0
        return np.corrcoef(offsets[:-1], offsets[1:])[0, 1]
    assert alike(0.1) > 0.35 > 0.15 > abs(alike(30.0))


def test_the_notes_of_a_chord_are_not_all_alike():
    h, _ = humanizer()
    chords = [[h.apply(80, "Natural") for _ in range(4)] for _ in range(100)]
    assert np.mean([len(set(c)) > 1 for c in chords]) > 0.9


def test_soft_playing_stays_soft_and_the_range_is_kept():
    assert np.abs(played(velocity=8) - 8).max() <= 2
    assert played(velocity=1).min() >= 1 and played("Expressive", velocity=127).max() <= 127
    h, _ = humanizer()
    assert h.apply(0, "Expressive") == 0                  # a note-off stays one


# ── Config and keyboard input ────────────────────────────────────

def test_the_config_remembers_the_setting():
    config = ConfigManager.__new__(ConfigManager)      # without touching the real config.json
    config.config = config._default_config()
    config.save_config = lambda: None
    assert config.get_velocity_humanize() == "Off"
    config.set_velocity_humanize("Subtle")
    assert config.get_velocity_humanize() == "Subtle"


def heard(level, arm=False, monkeypatch=None):
    config = MagicMock()
    config.get_velocity_curve.return_value = "Linear"
    config.get_velocity_humanize.return_value = level
    if arm:
        monkeypatch.setattr(input_handler, "IS_ARM", True)
    handler = MIDIInputHandler(config)
    got = []
    handler.set_callbacks(note_on=lambda note, velocity: got.append(velocity), note_off=lambda *a: None)
    for _ in range(60):
        handler._handle_note_on(60, 80)
    return got


def test_keyboard_notes_are_humanized_when_chosen():
    assert set(heard("Off")) == {80}
    assert len(set(heard("Natural"))) > 3


def test_the_arm_build_is_left_as_it_was(monkeypatch):
    assert set(heard("Expressive", arm=True, monkeypatch=monkeypatch)) == {80}


def on_config_screen(check, arm, monkeypatch):
    monkeypatch.setattr(ConfigMode, "_IS_ARM", arm)
    if arm:
        monkeypatch.setattr(ConfigMode, "_LIST_IDS", tuple(i for i in ConfigMode._LIST_IDS
                                                           if i not in ("#humanize-list", "#oversample-list")))
    config = MagicMock()
    config.get_velocity_curve.return_value = "Linear"
    config.get_velocity_humanize.return_value = "Off"
    config.get_buffer_size.return_value = 512
    config.get_audio_device_index.return_value = None
    config.get_audio_backend.return_value = None
    config.get_oversampling_enabled.return_value = True
    devices = MagicMock()
    devices.get_input_devices.return_value = []
    devices.get_selected_device.return_value = None
    devices.last_error = None
    config.get_audio_device_name.return_value = None

    class ConfigApp(App):
        def on_mount(self):
            self.push_screen(ConfigMode(devices, config))

    async def main():
        async with ConfigApp().run_test(size=(160, 50)) as pilot:
            await pilot.pause(0.3)
            await check(pilot.app.screen, pilot, config)

    asyncio.run(main())


def test_humanize_is_chosen_under_the_velocity_curve(monkeypatch):
    async def check(screen, pilot, config):
        curve, chooser = screen.query_one("#curve-list"), screen.query_one("#humanize-list", ListView)
        assert chooser.parent is curve.parent and chooser.region.y > curve.region.y
        assert chooser.region.bottom <= screen.size.height
        curve.focus()
        await pilot.pause()
        screen.action_toggle_list_focus()
        await pilot.pause()
        assert screen.focused is chooser
        chooser.index = 2
        screen.action_select_item()
        config.set_velocity_humanize.assert_called_with("Natural")

    on_config_screen(check, False, monkeypatch)


def test_the_arm_config_screen_has_no_humanize(monkeypatch):
    async def check(screen, pilot, config):
        assert not screen.query("#humanize-list")

    on_config_screen(check, True, monkeypatch)


# ── Steadying ────────────────────────────────────────────────────

def phrase(velocities, level, gap=0.25, seed=5):
    h, clock = humanizer(seed)
    out = []
    for v in velocities:
        clock.now += gap
        out.append(h.apply(v, level))
    return out


def test_steadying_sits_in_the_same_list_after_humanize():
    assert STEADY_LEVELS == {"Steady Light": 0.35, "Steady Strong": 0.6}
    assert list(FEEL_LEVELS) == ["Off", "Subtle", "Natural", "Expressive", "Steady Light", "Steady Strong"]


@pytest.mark.parametrize("level, share", STEADY_LEVELS.items())
def test_a_loud_spike_is_drawn_towards_the_notes_before_it(level, share):
    assert phrase([70, 70, 70, 70, 120], level)[-1] == round(120 - share * (50 - 10))


@pytest.mark.parametrize("level", STEADY_LEVELS)
def test_a_soft_note_is_always_played_as_meant(level):
    assert phrase([90, 95, 88, 92, 90, 40], level)[-1] == 40
    assert phrase([90, 95, 88, 92, 90, 8], level)[-1] == 8


def test_coming_back_from_a_soft_passage_is_no_spike():
    assert phrase([90, 90, 40, 40, 40, 90], "Steady Strong")[-1] == 90


def test_one_spike_does_not_excuse_the_next():
    assert phrase([60, 60, 60, 60, 120, 60, 120], "Steady Strong")[-1] < 120


def test_ordinary_unevenness_is_left_alone():
    played_ones = [70, 74, 66, 77, 63, 70, 75]
    assert phrase(played_ones, "Steady Strong") == played_ones


def test_a_new_strength_that_is_kept_up_is_soon_taken_as_meant():
    out = phrase([40, 40, 40, 40, 100, 100, 100, 100, 100], "Steady Strong")
    assert out[4] < 75 and out[-1] == 100


def test_after_a_rest_nothing_is_held_against_the_next_note():
    h, clock = humanizer()
    for v in (40, 40, 40, 40):
        clock.now += 0.2
        h.apply(v, "Steady Strong")
    clock.now += 10.0
    assert h.apply(110, "Steady Strong") == 110


def test_the_first_notes_of_all_are_left_alone():
    assert phrase([20, 120], "Steady Strong") == [20, 120]


# ── The Config screen ────────────────────────────────────────────

def curves_shown(screen):
    return [str(item.query_one("Label").render()) for item in screen.query_one("#curve-list", ListView).children]


@pytest.mark.parametrize("recorded, arm", [(True, False), (False, False), (True, True)])
def test_personal_is_offered_only_with_a_recording_on_the_desktop(tmp_path, monkeypatch, recorded, arm):
    path = tmp_path / "velocity_log.json"
    if recorded:
        path.write_text('{"notes": {"soft": [[60, 30]], "medium": [[60, 64]], "hard": [[60, 90]]}}')
    monkeypatch.setattr(personal_curve, "LOG_PATH", path)
    monkeypatch.setattr(personal_curve, "IS_ARM", arm)

    async def check(screen, pilot, config):
        await pilot.pause()
        assert any("Personal" in text for text in curves_shown(screen)) == (recorded and not arm)

    on_config_screen(check, arm, monkeypatch)


def test_steadying_can_be_chosen_in_config(monkeypatch):
    async def check(screen, pilot, config):
        chooser = screen.query_one("#humanize-list", ListView)
        assert len(chooser.children) == len(FEEL_LEVELS)
        chooser.focus()
        await pilot.pause()
        chooser.index = list(FEEL_LEVELS).index("Steady Light")
        screen.action_select_item()
        config.set_velocity_humanize.assert_called_with("Steady Light")

    on_config_screen(check, False, monkeypatch)
