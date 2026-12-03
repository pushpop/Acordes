# ABOUTME: Tests the velocity recording script's counting: what a player's keyboard sends from very soft to very
# ABOUTME: hard. Run: uv run python -m pytest tests/test_velocity_log.py -q
import mido

from tools.velocity_log import PASSES, matching, report, struck, summarize


def test_only_key_presses_are_counted():
    messages = [mido.Message("note_on", note=60, velocity=40), mido.Message("note_on", note=60, velocity=0),
                mido.Message("note_off", note=60, velocity=64), mido.Message("control_change", control=1, value=9),
                mido.Message("note_on", note=48, velocity=101)]
    assert struck(messages) == [(60, 40), (48, 101)]


def test_a_pass_is_summed_up_by_where_its_velocities_lie():
    found = summarize([(60, v) for v in range(10, 111)])
    assert (found["count"], found["lowest"], found["middle"], found["highest"]) == (101, 10, 60, 110)
    assert found["low_tenth"] == 20 and found["high_tenth"] == 100
    assert summarize([]) == {"count": 0}


def test_the_report_names_every_pass():
    text = report({name: {"count": 0} for name, _ in PASSES})
    assert all(name in text for name, _ in PASSES)
    assert "no notes" in text


def test_the_keyboard_chosen_in_acordes_is_found_or_nothing_is_guessed():
    names = ["Loopback 0", "MPK mini Plus 2 1"]
    assert matching(names, "MPK mini Plus 2") == "MPK mini Plus 2 1"
    assert matching(names, "Other Keys") is None
    assert matching(names, None) is None


def test_it_asks_from_very_soft_to_very_hard():
    assert [name for name, _ in PASSES] == ["very soft", "soft", "medium", "hard", "very hard", "free playing"]
