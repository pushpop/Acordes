# ABOUTME: Tests that the engine proxy (the app's handle on the engine process) offers what the screens call.
# ABOUTME: Run with: uv run python -m pytest tests/test_engine_proxy.py -q
import queue
import re
from pathlib import Path

import pytest

from music.engine_proxy import SynthEngineProxy

ROOT = Path(__file__).parent.parent


def called_by_screens():
    """Every synth_engine.<method>( call in the modes and the main screen."""
    names = set()
    for path in [ROOT / "main.py", *(ROOT / "modes").rglob("*.py")]:
        names |= set(re.findall(r"synth_engine\.([a-z_]+)\(", path.read_text(encoding="utf-8")))
    return sorted(names)


def test_the_screens_call_something():
    assert {"note_on", "update_parameters", "sustain_pedal_change"} <= set(called_by_screens())


@pytest.mark.parametrize("name", called_by_screens())
def test_the_proxy_has_every_method_the_screens_call(name):
    assert callable(getattr(SynthEngineProxy, name, None)), name


def proxy_without_process():
    proxy = object.__new__(SynthEngineProxy)
    proxy._cmd_queue = queue.Queue()
    return proxy


@pytest.mark.parametrize("down", [True, False])
def test_the_pedal_is_sent_to_the_engine_process(down):
    proxy = proxy_without_process()
    proxy.sustain_pedal_change(down)
    assert proxy._cmd_queue.get_nowait() == {"type": "sustain_pedal", "down": down}
