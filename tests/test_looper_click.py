# ABOUTME: Tests the soft click the looper plays while armed and while recording (desktop).
# ABOUTME: Run with: uv run python -m pytest tests/test_looper_click.py -q
import numpy as np
import pytest

from music.synth_engine import SynthEngine
from tests.test_voice_regression import BUFFER_SIZE, make_engine, run_buffers

RATE = 48000
BEAT = RATE // 2                     # one beat at 120 BPM


def engine(**settings):
    e = make_engine(**{"waveform": "sawtooth", "release": 0.05, "arp_bpm": 120.0, **settings})
    e._looper_clicks_heard = []
    start = e._start_looper_click

    def heard(offset, accent):
        e._looper_clicks_heard.append((e._buffers_done * BUFFER_SIZE + offset, accent))
        start(offset, accent)

    e._start_looper_click = heard
    e._buffers_done = 0
    return e


def buffers(e, seconds):
    out = []
    for _ in range(max(1, int(seconds * RATE / BUFFER_SIZE))):
        out.append(run_buffers(e, 1))
        e._buffers_done += 1
    return np.concatenate(out)


def arm(e):
    e.midi_event_queue.put({'type': 'looper_record'})


def test_arming_starts_a_click_on_every_beat_with_the_bar_marked():
    e = engine()
    arm(e)
    buffers(e, 2.6)
    times = [t for t, _ in e._looper_clicks_heard]
    assert np.diff(times).tolist() == [BEAT] * (len(times) - 1)
    assert len(times) == 6
    assert [a for _, a in e._looper_clicks_heard] == [True, False, False, False, True, False]


def test_the_click_is_heard_while_nothing_else_plays_and_is_soft():
    e = engine()
    arm(e)
    audio = buffers(e, 1.2)
    loud = np.abs(audio).max(axis=1)
    peaks = [loud[i:i + 600].max() for i in (0, BEAT, 2 * BEAT)]
    assert all(0.02 < p < 0.12 for p in peaks)
    assert peaks[0] > peaks[1] * 1.2              # the first beat of the bar is marked
    assert loud[BEAT // 2 - 200:BEAT // 2 + 200].max() < 0.002


def test_the_first_note_becomes_beat_one():
    e = engine()
    arm(e)
    buffers(e, 0.73)                               # between clicks
    e.note_on(60, 100)
    first = e._buffers_done * BUFFER_SIZE
    e._looper_clicks_heard.clear()
    buffers(e, 1.6)
    times = [t - first for t, _ in e._looper_clicks_heard]
    assert times == [0, BEAT, 2 * BEAT, 3 * BEAT]
    assert [a for _, a in e._looper_clicks_heard] == [True, False, False, False]


def test_the_click_follows_the_tempo():
    e = engine(arp_bpm=90.0)
    arm(e)
    buffers(e, 2.1)
    times = [t for t, _ in e._looper_clicks_heard]
    assert np.diff(times).tolist() == [32000] * (len(times) - 1)


@pytest.mark.parametrize("bpm", [97.0, 133.0])
def test_beats_that_fall_between_samples_are_neither_lost_nor_doubled(bpm):
    e = engine(arp_bpm=bpm)
    arm(e)
    buffers(e, 6.0)
    spacing = np.diff([t for t, _ in e._looper_clicks_heard])
    beat = 60.0 / bpm * RATE
    assert len(spacing) == int(6.0 * RATE / beat) - 1 or len(spacing) == int(6.0 * RATE / beat)
    assert np.abs(spacing - beat).max() <= 1


def test_no_click_once_the_loop_plays_or_when_stopped():
    e = engine()
    arm(e)
    e.note_on(60, 100)
    buffers(e, 0.4)
    e.note_off(60)
    buffers(e, 0.4)
    e.midi_event_queue.put({'type': 'looper_stop'})
    buffers(e, 0.05)
    e._looper_clicks_heard.clear()
    buffers(e, 2.5)                                # playing
    e.midi_event_queue.put({'type': 'looper_record'})
    buffers(e, 2.5)                                # overdubbing
    e.midi_event_queue.put({'type': 'looper_stop'})
    e.midi_event_queue.put({'type': 'looper_stop'})
    buffers(e, 2.5)                                # stopped
    assert e._looper_clicks_heard == []


def test_cancelling_the_arm_stops_the_click():
    e = engine()
    arm(e)
    buffers(e, 0.6)
    e.midi_event_queue.put({'type': 'looper_stop'})
    buffers(e, 0.05)
    e._looper_clicks_heard.clear()
    buffers(e, 1.5)
    assert e._looper_clicks_heard == []


def test_the_click_is_not_recorded_into_the_loop():
    e = engine()
    arm(e)
    buffers(e, 0.3)
    e.note_on(60, 100)
    buffers(e, 0.5)
    e.note_off(60)
    buffers(e, 1.0)
    assert [ev['type'] for _, ev in e._looper.events()] == ['note_on', 'note_off']


def test_the_arm_engine_has_no_looper_click(monkeypatch):
    monkeypatch.setattr(SynthEngine, "_IS_ARM", True)
    e = make_engine(waveform="sawtooth", arp_bpm=120.0)
    arm(e)
    audio = run_buffers(e, int(1.2 * RATE / BUFFER_SIZE))
    assert np.abs(audio).max() < 0.002
