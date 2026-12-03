# ABOUTME: Tests the Personal velocity curve, built from a recording of the player's own keyboard: from very soft
# ABOUTME: to very hard mapped to where a piano hammer should be. Run: uv run python -m pytest tests/test_personal_curve.py -q
import json

import numpy as np
import pytest

from music import personal_curve
from music.personal_curve import build_curve, personal_table
from music.velocity_curves import apply_curve


def passes(**medians):
    names = {"very_soft": "very soft", "soft": "soft", "medium": "medium", "hard": "hard",
             "very_hard": "very hard"}
    return {"notes": {names[k]: [[60, v + d] for d in (-4, 0, 4)] for k, v in medians.items()}}


MINE = passes(very_soft=41, soft=37, medium=64, hard=84, very_hard=101)
MINE["notes"]["free playing"] = [[60, 8], [60, 127]]


def test_each_strength_of_the_player_lands_where_the_hammer_should_be():
    table = build_curve(MINE)
    for raw, wanted in ((8, 12), (39, 35), (64, 65), (84, 90), (101, 110), (127, 127)):
        assert abs(table[raw] - wanted) <= 1, raw


def test_the_curve_rises_all_the_way_and_keeps_to_the_midi_range():
    table = build_curve(MINE)
    assert len(table) == 128 and table[0] == 0
    assert all(b >= a for a, b in zip(table, table[1:]))
    assert min(table[1:]) >= 1 and table[127] == 127


def test_the_busy_middle_is_spread_wider():
    table = build_curve(MINE)
    assert table[92] - table[60] > 1.15 * (92 - 60)


def test_strengths_that_do_not_separate_are_left_out():
    table = build_curve(passes(very_soft=50, soft=50, medium=40, hard=90, very_hard=85))
    assert all(b >= a for a, b in zip(table, table[1:]))


@pytest.mark.parametrize("log", [{}, {"notes": {}}, {"notes": {"free playing": [[60, 60]]}}, passes(medium=64)])
def test_too_little_playing_makes_no_curve(log):
    assert build_curve(log) is None


def use(tmp_path, monkeypatch, content):
    path = tmp_path / "velocity_log.json"
    if content is not None:
        path.write_text(content, encoding="utf-8")
    monkeypatch.setattr(personal_curve, "LOG_PATH", path)
    return path


def test_the_curve_is_read_from_the_recording(tmp_path, monkeypatch):
    use(tmp_path, monkeypatch, json.dumps(MINE))
    assert personal_table() == build_curve(MINE)
    assert apply_curve(64, "Personal") == build_curve(MINE)[64]


@pytest.mark.parametrize("content", [None, "not json", "[1, 2]"])
def test_without_a_good_recording_personal_plays_as_linear(tmp_path, monkeypatch, content):
    use(tmp_path, monkeypatch, content)
    assert personal_table() is None
    assert apply_curve(64, "Personal") == 64


def test_a_new_recording_is_picked_up(tmp_path, monkeypatch):
    path = use(tmp_path, monkeypatch, json.dumps(MINE))
    first = personal_table()
    path.write_text(json.dumps(passes(medium=50, hard=70, very_hard=90, soft=20)), encoding="utf-8")
    assert personal_table() != first


def test_the_arm_build_has_no_personal_curve(tmp_path, monkeypatch):
    use(tmp_path, monkeypatch, json.dumps(MINE))
    monkeypatch.setattr(personal_curve, "IS_ARM", True)
    assert personal_table() is None
