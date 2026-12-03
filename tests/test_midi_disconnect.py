# ABOUTME: Tests closing a MIDI keyboard that was unplugged (Windows): it is neither closed nor ever destroyed,
# ABOUTME: either of which crashes the driver on quit. Run: uv run python -m pytest tests/test_midi_disconnect.py -q
import gc
import subprocess
import sys
import textwrap
import weakref
from pathlib import Path

import pytest

from midi import input_handler
from midi.input_handler import MIDIInputHandler

ROOT = Path(__file__).resolve().parent.parent


class FakePort:
    """Behaves like a mido port: one that fails to close is closed again when destroyed."""

    def __init__(self, name="MPK mini Plus 2 1", fails=False):
        self.name, self.fails, self.closes = name, fails, 0

    def close(self):
        self.closes += 1
        if self.fails:
            raise OSError("MidiInWinMM::openPort: error closing Windows MM MIDI input port")

    def iter_pending(self):
        return iter(())


def connected(monkeypatch, port, listed, platform="win32"):
    monkeypatch.setattr(input_handler.sys, "platform", platform)
    if isinstance(listed, Exception):
        def names():
            raise listed
    else:
        names = lambda: listed
    monkeypatch.setattr(input_handler.mido, "get_input_names", names)
    handler = MIDIInputHandler()
    handler.port = port
    return handler


def survives(handler_and_port):
    handler, port = handler_and_port
    seen = weakref.ref(port)
    handler.close_device()
    assert handler.port is None
    return seen


def test_a_keyboard_still_there_is_closed(monkeypatch):
    port = FakePort()
    connected(monkeypatch, port, ["MPK mini Plus 2 0"]).close_device()      # its number may have moved
    assert port.closes == 1


def test_an_unplugged_keyboard_is_not_closed_and_never_destroyed(monkeypatch):
    def run():
        port = FakePort()
        handler = connected(monkeypatch, port, ["Loopback 0"])
        seen = survives((handler, port))
        assert port.closes == 0
        return seen

    seen = run()
    gc.collect()
    assert seen() is not None


def test_a_port_that_fails_to_close_is_never_destroyed(monkeypatch, capsys):
    def run():
        port = FakePort(fails=True)
        seen = survives((connected(monkeypatch, port, ["MPK mini Plus 2 1"]), port))
        assert port.closes == 1
        return seen

    seen = run()
    gc.collect()
    assert seen() is not None
    assert "MIDI" in capsys.readouterr().out


def test_if_the_inputs_cannot_be_listed_it_still_closes(monkeypatch):
    port = FakePort()
    connected(monkeypatch, port, OSError("no driver")).close_device()
    assert port.closes == 1


def test_other_systems_close_as_they_always_have(monkeypatch):
    port = FakePort()
    connected(monkeypatch, port, [], platform="linux").close_device()
    assert port.closes == 1


@pytest.mark.parametrize("fails", [False, True])
def test_quitting_the_program_never_destroys_a_lost_keyboard(fails):
    script = textwrap.dedent(f"""
        from midi import input_handler
        from midi.input_handler import MIDIInputHandler

        class Port:
            name = "Gone 1"
            def close(self):
                if {fails}:
                    raise OSError("cannot close")
            def __del__(self):
                import os
                os.write(1, b"DESTROYED")

        input_handler.sys.platform = "win32"
        input_handler.mido.get_input_names = lambda: {['Gone 1'] if fails else []}
        handler = MIDIInputHandler()
        handler.port = Port()
        handler.close_device()
        print("quit")
    """)
    done = subprocess.run([sys.executable, "-c", script], cwd=ROOT, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    assert "quit" in done.stdout and "DESTROYED" not in done.stdout
