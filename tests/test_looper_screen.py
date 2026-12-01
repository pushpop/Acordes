# ABOUTME: Tests the looper as played from the Synth screen: a real engine behind the same message
# ABOUTME: path and shared memory as the app. Run: uv run python -m pytest tests/test_looper_screen.py -q
import asyncio
from multiprocessing.shared_memory import SharedMemory
from unittest.mock import MagicMock

import pytest
from textual.app import App

from modes.synth_mode import SynthMode
from music.engine_proxy import SynthEngineProxy, deliver
from tests.test_voice_regression import BUFFER_SIZE, make_engine, run_buffers

RATE = 48000


class Wire:
    """The queue to the audio process, delivering each command as that process does."""

    def __init__(self, engine):
        self.engine = engine

    def put(self, msg):
        deliver(self.engine, msg)


class LocalProxy(SynthEngineProxy):
    """The app's proxy with the engine in this process, driven buffer by buffer."""

    def __init__(self):
        self.engine = make_engine(waveform="sawtooth", release=0.05, arp_bpm=120.0)
        self._level_shm = SharedMemory(create=True, size=self.SHM_SIZE)
        self.engine._level_shm = self._level_shm
        self._cmd_queue = Wire(self.engine)
        self.midi_event_queue = self._cmd_queue
        self._looper_note_rptr = 0
        self._shadow_params = {}
        self.held_notes = set()

    def update_parameters(self, **kwargs):
        self.engine.update_parameters(**kwargs)

    def get_current_params(self):
        return self.engine.get_current_params()

    def close(self):
        self._level_shm.close()
        self._level_shm.unlink()


class Session:
    """A Synth screen with the looper panel open, and helpers to play it."""

    def __init__(self, mode, pilot, proxy):
        self.mode, self.pilot, self.proxy = mode, pilot, proxy
        self.engine = proxy.engine
        self.looper = proxy.engine._looper

    async def audio(self, seconds):
        run_buffers(self.engine, max(1, int(seconds * RATE / BUFFER_SIZE)))
        self.mode._looper_clear_ts = 0.0           # skip the one-second "cleared" flash
        self.mode._update_looper_bar()
        await self.pilot.pause()

    async def key(self, name, then=0.05):
        await self.pilot.press(name)
        await self.audio(then)

    async def note(self, note, hold, after=0.0):
        self.mode._on_note_on(note, 100)
        await self.audio(hold)
        self.mode._on_note_off(note)
        if after:
            await self.audio(after)

    def panel(self):
        return str(self.mode.query_one("#looper-bar").render()).split("\n")[0]

    def sounding(self):
        return sorted(v.midi_note for v in self.engine.voices if v.note_active)

    async def record(self, *notes, hold_last=False):
        """Arm, play the notes one after another and stop: the loop then plays."""
        await self.key("ctrl+r")
        for i, n in enumerate(notes):
            if hold_last and i == len(notes) - 1:
                self.mode._on_note_on(n, 100)
                await self.audio(0.3)
            else:
                await self.note(n, 0.3, after=0.1)
        await self.pilot.press("ctrl+p")


def session(check):
    proxy = LocalProxy()
    config = MagicMock()
    config.get_last_preset.return_value = "warm_pad.json"
    config.get_synth_state.return_value = None
    config.get_bpm.return_value = 120

    class Host(App):
        ENABLE_COMMAND_PALETTE = False             # as the app, so ctrl+p reaches the looper

        def compose(self):
            yield SynthMode(MagicMock(), proxy, config)

    async def main():
        async with Host().run_test(size=(160, 50)) as pilot:
            s = Session(pilot.app.query_one(SynthMode), pilot, proxy)
            await s.audio(0.2)
            await s.key("l")
            await check(s)

    try:
        asyncio.run(main())
    finally:
        proxy.close()


# ── The panel follows the engine, sound or no sound ──────────────

def test_arming_shows_at_once_with_nothing_playing():
    async def check(s):
        await s.key("ctrl+r")
        assert s.looper.state == "armed"
        assert "waiting for note" in s.panel()

    session(check)


def test_the_playhead_moves_through_a_silent_stretch_of_the_loop():
    async def check(s):
        s.mode._on_note_on(60, 100)
        await s.key("ctrl+r")
        await s.audio(0.2)
        s.mode._on_note_off(60)
        await s.audio(1.0)                         # silent for most of the bar
        await s.key("ctrl+p")
        beats = set()
        for _ in range(8):
            await s.audio(0.25)
            beats.add(s.panel())
        assert len(beats) >= 4

    session(check)


def test_clearing_shows_no_loop_and_rec_arms_again():
    async def check(s):
        await s.record(60, 64)
        await s.audio(0.5)
        await s.key("ctrl+p")                      # stop
        await s.key("ctrl+x")                      # clear
        assert s.looper.state == "stopped" and s.looper.events() == []
        assert "no loop" in s.panel()
        await s.key("ctrl+r")
        assert s.looper.state == "armed"
        assert "waiting for note" in s.panel()

    session(check)


def test_dub_turns_on_and_off():
    async def check(s):
        await s.record(60)
        await s.audio(0.3)
        await s.key("ctrl+b")
        assert s.looper.state == "overdubbing"
        assert "DUB" in s.panel()
        await s.key("ctrl+b")
        assert s.looper.state == "playing"
        assert "PLAY" in s.panel()

    session(check)


# ── Starting and stopping the loop ───────────────────────────────

@pytest.mark.parametrize("hold_last", [False, True])
def test_the_loop_starts_with_its_first_note_when_recording_stops(hold_last):
    async def check(s):
        await s.record(60, 67, hold_last=hold_last)
        heard = set()
        for _ in range(6):
            run_buffers(s.engine, 2)
            heard.update(s.sounding())
        assert 60 in heard

    session(check)


def test_a_key_held_when_recording_stops_keeps_sounding_until_let_go():
    async def check(s):
        await s.record(60, 67, hold_last=True)
        await s.audio(0.1)
        assert 67 in s.sounding()
        s.mode._on_note_off(67)
        await s.audio(0.3)

    session(check)


def test_stopping_the_loop_silences_its_notes_but_not_the_keys_held():
    async def check(s):
        await s.record(60)                         # the loop: a long note from the start
        await s.audio(0.05)
        assert 60 in s.sounding()
        s.mode._on_note_on(72, 100)                # played by hand over the loop
        await s.audio(0.1)
        await s.key("ctrl+p", then=0.3)
        assert s.looper.state == "stopped"
        assert s.sounding() == [72]
        s.mode._on_note_off(72)
        await s.audio(0.3)

    session(check)


def test_clearing_while_playing_silences_the_loop_but_not_the_keys_held():
    async def check(s):
        await s.record(60)
        await s.audio(0.05)
        s.mode._on_note_on(72, 100)
        await s.audio(0.1)
        await s.key("ctrl+x", then=0.3)
        assert s.sounding() == [72]
        s.mode._on_note_off(72)
        await s.audio(0.3)

    session(check)


def test_playing_again_after_a_stop_starts_from_the_top():
    async def check(s):
        await s.record(60, 64)
        await s.audio(1.0)
        await s.key("ctrl+p")
        await s.key("ctrl+p", then=0.0)
        heard = set()
        for _ in range(6):
            run_buffers(s.engine, 2)
            heard.update(s.sounding())
        assert 60 in heard

    session(check)
