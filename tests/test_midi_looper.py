# ABOUTME: Tests the MIDI looper: event order, closing notes still held when recording stops, clearing,
# ABOUTME: and that the sustain pedal survives the looper's stop. Run: uv run python -m pytest tests/test_midi_looper.py -q
from unittest.mock import MagicMock

import numpy as np
import pytest

from music.midi_looper import MidiLooper
from tests.test_tine_waveform import biggest_step
from tests.test_voice_regression import BUFFER_SIZE, make_engine, run_buffers

RATE = 48000
LOOP = 96000                       # one bar at 120 BPM


def seconds(engine, length):
    return run_buffers(engine, max(1, int(length * RATE / BUFFER_SIZE)))


def on(note, velocity=0.8):
    return {'type': 'note_on', 'note': note, 'velocity': velocity}


def off(note):
    return {'type': 'note_off', 'note': note, 'velocity': 0.0}


def playing(events):
    """A looper already playing a one-bar loop made of (position, event) pairs."""
    looper = MidiLooper(RATE)
    looper.loop_length_samples, looper.total_bars = LOOP, 1
    looper.state = looper.STATE_PLAYING
    for position, event in events:
        looper._store(position, event)
    return looper


def fired(looper, frames):
    return [(offset, e['type'], e['note']) for offset, e in looper.process_buffer(frames, 120.0)]


def recording_engine(**settings):
    engine = make_engine(waveform="sawtooth", release=0.05, arp_bpm=120.0, **settings)
    engine.midi_event_queue.put({'type': 'looper_set_bars', 'bars': 1})
    engine.midi_event_queue.put({'type': 'looper_record'})
    seconds(engine, 0.05)
    return engine


def sounding(engine):
    return sorted(v.midi_note for v in engine.voices if v.note_active)


# ── Order (B) ────────────────────────────────────────────────────

def test_events_in_one_buffer_fire_in_time_order_whatever_order_they_were_recorded():
    looper = playing([(1010, on(64)), (1000, off(64)), (300, on(60))])
    assert fired(looper, 1024) == [(300, 'note_on', 60), (1000, 'note_off', 64),
                                   (1010, 'note_on', 64)]


def test_at_the_same_moment_a_note_ends_before_it_starts_again():
    looper = playing([(500, on(64)), (500, off(64))])
    assert fired(looper, 1024) == [(500, 'note_off', 64), (500, 'note_on', 64)]


def test_events_across_the_loop_end_fire_in_time_order():
    looper = playing([(10, on(62)), (LOOP - 20, off(62)), (LOOP - 5, on(67))])
    looper.playback_pos = LOOP - 100
    assert fired(looper, 200) == [(80, 'note_off', 62), (95, 'note_on', 67),
                                  (110, 'note_on', 62)]
    assert looper.playback_pos == 100


def test_each_event_fires_once_per_pass():
    looper = playing([(p, on(60 + i % 12)) for i, p in enumerate(range(0, LOOP, 997))])
    count = sum(len(looper.process_buffer(480, 120.0)) for _ in range(LOOP // 480))
    assert count == len(range(0, LOOP, 997))


def test_overdub_order_reaches_the_voices():
    engine = make_engine(waveform="sawtooth", release=0.05)
    looper = engine._looper
    looper.loop_length_samples, looper.total_bars = LOOP, 1
    looper.state = looper.STATE_PLAYING
    for position, event in ((500, on(64)), (1010, on(64)), (1000, off(64))):
        looper._store(position, event)
    seconds(engine, 0.1)
    assert 64 in sounding(engine)


class CountedList(list):
    """A list that counts how many of its items are looked at, one by one."""

    looked = 0

    def __getitem__(self, index):
        if isinstance(index, int):
            CountedList.looked += 1
        return super().__getitem__(index)

    def __iter__(self):
        for item in super().__iter__():
            CountedList.looked += 1
            yield item


def test_a_buffer_with_nothing_due_looks_at_only_a_few_events():
    # Counted rather than timed, so a busy machine cannot change the result
    def looked_at(count):
        # All the events sit in the loop's first 1000 samples; the buffer lies
        # well after them, so it has nothing to play
        looper = playing([(int(p), on(60)) for p in np.linspace(0, 999, count)])
        looper._events = CountedList(looper._events)
        looper.playback_pos = 10000
        CountedList.looked = 0
        looper.process_buffer(480, 120.0)
        return CountedList.looked
    assert looked_at(20000) <= looked_at(100) + 20
    assert looked_at(20000) < 60


# ── Notes still held when recording stops (A) ────────────────────

def test_a_key_held_when_recording_stops_is_released_in_the_loop():
    engine = recording_engine()
    engine.note_on(60, 100)
    seconds(engine, 0.5)
    engine.midi_event_queue.put({'type': 'looper_stop'})
    seconds(engine, 0.05)
    engine.note_off(60)
    seconds(engine, 0.2)
    types = [e['type'] for _, e in engine._looper.events()]
    assert types == ['note_on', 'note_off']
    for _ in range(3):
        seconds(engine, 2.0)
        assert sounding(engine) == [] or engine._looper.playback_pos < 0.5 * RATE


def test_a_key_held_past_the_bar_limit_is_released_at_the_loop_end():
    engine = recording_engine()
    engine.note_on(60, 100)
    seconds(engine, 2.3)                           # recording stops itself at 2 s
    engine.note_off(60)
    events = engine._looper.events()
    assert [e['type'] for _, e in events] == ['note_on', 'note_off']
    assert events[-1][0] == LOOP - 1
    seconds(engine, 2.0)
    assert sounding(engine) in ([60], [])
    seconds(engine, 0.05)
    engine.midi_event_queue.put({'type': 'looper_stop'})
    seconds(engine, 0.3)


def test_a_key_held_when_an_overdub_ends_is_released_in_the_loop():
    looper = playing([(0, on(48)), (40000, off(48))])
    looper.cmd_record()                           # overdub
    looper.process_buffer(24000, 120.0)
    looper.record_event(0, on(72))
    looper.process_buffer(24000, 120.0)
    looper.cmd_stop()                             # back to playing, key 72 still down
    looper.record_event(0, off(72))               # let go after the overdub: not recorded
    positions = {e['note']: [] for _, e in looper.events()}
    for position, e in looper.events():
        positions[e['note']].append((position, e['type']))
    assert positions[72] == [(24000, 'note_on'), (47999, 'note_off')]


def test_letting_go_of_a_key_pressed_before_the_overdub_is_not_recorded():
    looper = playing([(0, on(60)), (40000, off(60))])
    looper.cmd_record()
    looper.process_buffer(1000, 120.0)
    looper.record_event(0, off(55))               # held since before DUB
    looper.cmd_stop()
    assert [e['note'] for _, e in looper.events()] == [60, 60]


def test_a_note_pressed_and_let_go_twice_is_closed_once():
    looper = playing([])
    looper.cmd_record()
    for _ in range(2):
        looper.record_event(0, on(60))
        looper.process_buffer(1000, 120.0)
        looper.record_event(0, off(60))
        looper.process_buffer(1000, 120.0)
    looper.record_event(0, on(60))
    looper.cmd_stop()
    types = [e['type'] for _, e in looper.events()]
    assert types.count('note_on') == types.count('note_off') == 3


def test_clearing_forgets_keys_held_while_recording():
    looper = playing([])
    looper.cmd_record()
    looper.record_event(0, on(60))
    looper.cmd_clear()
    looper.cmd_record()
    looper.record_event(0, on(62))
    looper.process_buffer(2000, 120.0)
    looper.cmd_stop()
    assert sorted(e['note'] for _, e in looper.events()) == [62, 62]


# ── Clearing (C) ─────────────────────────────────────────────────

def test_clearing_the_loop_does_not_cut_held_keys_or_forget_them():
    engine = make_engine(waveform="sawtooth", release=0.05)
    engine.note_on(50, 100)
    before = seconds(engine, 0.3)
    engine.midi_event_queue.put({'type': 'looper_clear'})
    after = seconds(engine, 0.2)
    assert sounding(engine) == [50]
    assert engine.held_notes == {50}
    audio = np.concatenate([before, after])
    assert biggest_step(audio, 0.28, 0.35) <= biggest_step(audio, 0.1, 0.28) * 1.2


@pytest.mark.parametrize("arm", [False, True])
def test_clearing_from_the_screen_leaves_the_keys_held(arm, monkeypatch):
    # The engine ends the loop's own notes; the ARM screen still fades everything out
    from modes.synth_mode import SynthMode
    from tests.test_tine_knobs import on_screen
    monkeypatch.setattr(SynthMode, "_IS_ARM", arm)

    async def check(mode, pilot, engine):
        mode.action_toggle_looper()
        engine.reset_mock()
        mode.action_looper_clear()
        names = [c[0] for c in engine.method_calls]
        assert "looper_clear" in names and "all_notes_off" not in names
        assert ("soft_all_notes_off" in names) == arm

    on_screen(check, preset="ep_mk1_mellow.json")


# ── Sustain pedal (H) ────────────────────────────────────────────

def test_the_looper_stop_leaves_the_pedal_down():
    engine = make_engine(waveform="sawtooth", release=0.05)
    engine.sustain_pedal_change(True)
    engine.note_on(55, 100)                       # the loop was playing a note
    seconds(engine, 0.1)
    engine.soft_all_notes_off()
    seconds(engine, 0.1)
    assert engine.sustain_pedal is True
    engine.note_on(60, 100)
    seconds(engine, 0.2)
    engine.note_off(60)
    seconds(engine, 0.3)
    assert sounding(engine) == [60]


def test_a_midi_disconnect_lifts_the_pedal():
    from main import AcordesApp
    screen = MagicMock()
    AcordesApp._on_midi_disconnect(screen)
    screen.synth_engine.sustain_pedal_change.assert_called_once_with(False)
    screen.synth_engine.soft_all_notes_off.assert_called_once()


# ── Recording stopped by the bar limit ───────────────────────────

def test_the_first_pass_after_the_bar_limit_plays_the_first_note():
    # A bar of 1 s at 240 BPM, with buffers that do not divide it: the recording
    # ends part-way through a buffer, and the rest of that buffer is the loop's start
    looper = MidiLooper(RATE)
    looper.cmd_set_bars(1)
    looper.cmd_record()
    played, at = [], 0
    looper.record_event(0, on(60))
    for _ in range(80):
        if at == 2048:
            looper.record_event(0, off(60))
        for offset, e in looper.process_buffer(1024, 240.0):
            played.append((at + offset, e['type'], e['note']))
        at += 1024
    bar = 48000
    assert looper.state == looper.STATE_PLAYING
    assert played[:2] == [(bar, 'note_on', 60), (bar + 2048, 'note_off', 60)]


def test_the_engine_plays_the_first_note_right_after_the_bar_limit():
    # 110 BPM: a bar is 104727 samples, which 480-sample buffers do not divide
    engine = make_engine(waveform="sawtooth", release=0.05, arp_bpm=110.0)
    engine.midi_event_queue.put({'type': 'looper_set_bars', 'bars': 1})
    engine.midi_event_queue.put({'type': 'looper_record'})
    seconds(engine, 0.05)
    engine.note_on(60, 100)
    seconds(engine, 0.3)
    engine.note_off(60)
    while engine._looper.state != engine._looper.STATE_PLAYING:
        run_buffers(engine, 1)
    heard = set()
    for _ in range(10):
        run_buffers(engine, 1)
        heard.update(v.midi_note for v in engine.voices if v.note_active and v.source == "loop")
    assert 60 in heard
