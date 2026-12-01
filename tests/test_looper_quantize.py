# ABOUTME: Tests the looper's quantize: notes play on the nearest 1/16 of the loop, keeping their length,
# ABOUTME: and turning it off brings back the timing as played. Run: uv run python -m pytest tests/test_looper_quantize.py -q
import pytest

from music.midi_looper import MidiLooper
from tests.test_looper_screen import session
from tests.test_voice_regression import make_engine

RATE = 48000
BAR = 96000                         # one bar at 120 BPM
STEP = BAR // 16                    # a sixteenth note: 6000 samples


def on(note):
    return {'type': 'note_on', 'note': note, 'velocity': 0.8}


def off(note):
    return {'type': 'note_off', 'note': note, 'velocity': 0.0}


def looper(events, bars=1):
    lp = MidiLooper(RATE)
    lp.loop_length_samples, lp.total_bars = BAR * bars, bars
    lp.state = lp.STATE_PLAYING
    for position, event in events:
        lp._store(position, event)
    return lp


def one_pass(lp):
    """(position in the loop, type, note) of everything a full pass plays."""
    lp.playback_pos = 0
    heard = []
    for start in range(0, lp.loop_length_samples, 480):
        for offset, e in lp.process_buffer(480, 120.0):
            heard.append((start + offset, e['type'], e['note']))
    return heard


def test_off_by_default_and_the_loop_plays_as_played():
    lp = looper([(6100, on(60)), (20000, off(60))])
    assert lp.quantize is False
    assert one_pass(lp) == [(6100, 'note_on', 60), (20000, 'note_off', 60)]


def test_a_note_starts_on_the_nearest_sixteenth_and_keeps_its_length():
    lp = looper([(6100, on(60)), (20000, off(60)), (16900, on(64)), (17500, off(64))])
    lp.cmd_toggle_quantize()
    assert one_pass(lp) == [(6000, 'note_on', 60), (18000, 'note_on', 64),
                            (18600, 'note_off', 64), (19900, 'note_off', 60)]


def test_turning_it_off_brings_back_the_timing_as_played():
    events = [(6100, on(60)), (20000, off(60))]
    lp = looper(events)
    lp.cmd_toggle_quantize()
    one_pass(lp)
    lp.cmd_toggle_quantize()
    assert one_pass(lp) == [(6100, 'note_on', 60), (20000, 'note_off', 60)]
    assert lp.events() == [(p, e) for p, e in events]


def test_a_note_just_before_the_loop_end_moves_to_its_start():
    lp = looper([(BAR - 500, on(62)), (2000, off(62))])     # held across the loop end
    lp.cmd_toggle_quantize()
    assert one_pass(lp) == [(0, 'note_on', 62), (2500, 'note_off', 62)]


def test_the_grid_comes_from_the_loop_not_the_tempo():
    lp = looper([(6100, on(60)), (7000, off(60))], bars=2)
    lp.cmd_toggle_quantize()
    lp.bpm = 77.0                                           # tempo changed after recording
    lp.playback_pos = 0
    first = []
    for start in range(0, 12000, 480):
        for offset, e in lp.process_buffer(480, 77.0):
            first.append((start + offset, e['type']))
    assert first[0] == (6000, 'note_on')


def test_notes_overdubbed_with_quantize_on_are_quantized_too():
    lp = looper([])
    lp.cmd_toggle_quantize()
    lp.cmd_record()                                         # overdub
    lp.playback_pos = 29_700
    lp.record_event(0, on(67))
    lp.playback_pos = 33_000
    lp.record_event(0, off(67))
    lp.cmd_stop()
    assert one_pass(lp) == [(30000, 'note_on', 67), (33300, 'note_off', 67)]


def test_each_note_still_plays_once_per_pass():
    events = []
    for i in range(40):
        p = 1000 + i * 2350
        events += [(p, on(48 + i % 24)), (p + 900, off(48 + i % 24))]
    lp = looper(events)
    lp.cmd_toggle_quantize()
    heard = one_pass(lp)
    assert sum(1 for _, t, _ in heard if t == 'note_on') == 40
    assert sum(1 for _, t, _ in heard if t == 'note_off') == 40
    assert all(p % STEP == 0 for p, t, _ in heard if t == 'note_on')


def test_clearing_keeps_the_quantize_setting():
    lp = looper([(6100, on(60))])
    lp.cmd_toggle_quantize()
    lp.cmd_clear()
    assert lp.quantize is True


# ── Engine and screen ────────────────────────────────────────────

def test_the_engine_toggles_quantize_and_reports_it():
    engine = make_engine()
    engine.midi_event_queue.put({'type': 'looper_toggle_quantize'})
    engine._process_midi_events()
    assert engine._looper.quantize is True


def test_ctrl_g_toggles_quantize_and_the_panel_shows_it():
    async def check(s):
        assert s.proxy.get_looper_state()['quantize'] is False
        await s.key("ctrl+g")
        assert s.looper.quantize is True
        assert s.proxy.get_looper_state()['quantize'] is True
        assert "^g · quant" in str(s.mode.query_one("#looper-bar").render())
        await s.key("ctrl+g")
        assert s.looper.quantize is False

    session(check)


def test_ctrl_g_does_nothing_while_the_panel_is_closed():
    async def check(s):
        await s.key("l")                                    # close the panel
        await s.key("ctrl+g")
        assert s.looper.quantize is False

    session(check)


def test_a_late_note_plays_on_the_beat_with_quantize_on():
    async def check(s):
        await s.key("ctrl+g")
        await s.key("ctrl+r")
        await s.note(60, 0.2, after=0.3)                    # the loop starts on this note
        await s.audio(0.53)                                  # about 30 ms after beat two
        await s.note(64, 0.2, after=0.5)
        await s.key("ctrl+p", then=0.0)
        played = [(p, e['note']) for p, e in s.looper.playing_events()]
        starts = [p for p, n in played if n == 64][:1]
        assert starts and starts[0] % STEP == 0

    session(check)


def test_the_arm_screen_has_no_quantize(monkeypatch):
    from modes.synth_mode import SynthMode
    monkeypatch.setattr(SynthMode, "_IS_ARM", True)

    async def check(s):
        await s.key("ctrl+g")
        assert s.looper.quantize is False
        assert "quant" not in str(s.mode.query_one("#looper-bar").render())

    session(check)
