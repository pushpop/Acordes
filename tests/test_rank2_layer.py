# ABOUTME: Tests that Synth mode carries a preset's second oscillator (rank 2) to the engine and back into saves.
# ABOUTME: Run with: uv run python -m pytest tests/test_rank2_layer.py -q
import numpy as np
import pytest

from modes.synth_mode import SynthMode
from music.tine_rules import TINE_FIXED
from tests.test_epiano_presets import stored
from tests.test_tine_knobs import on_screen

RANK2 = ("rank2_enabled", "rank2_waveform", "rank2_detune", "rank2_mix")


def engine_got(engine):
    """What the engine was last told, by direct updates and by preset changes."""
    told = {}
    for call in engine.method_calls:
        if call[0] == "update_parameters":
            told.update(call.kwargs)
        elif call[0] == "midi_event_queue.put" and call.args[0].get("type") == "preset_change":
            told.update(call.args[0]["params"])
    return told


async def load(mode, pilot, filename):
    index = mode.preset_manager.find_index_by_filename(filename)
    mode._preset_index = index
    mode._load_preset_at_index(index)
    await pilot.pause()


@pytest.mark.parametrize("filename", ["ep_mk1_mellow.json", "ep_mk1_tremolo.json",
                                      "ep_mk1_bark.json"])
def test_a_mk1_preset_sends_its_second_oscillator(filename):
    async def check(mode, pilot, engine):
        await load(mode, pilot, filename)
        told = engine_got(engine)
        for key in RANK2:
            assert told[key] == stored(filename)[key], key
        assert told["rank2_enabled"] is True

    on_screen(check, preset="ep_tine_mellow.json")


def test_the_layer_is_sent_when_the_screen_opens_on_a_mk1_preset():
    async def check(mode, pilot, engine):
        assert engine_got(engine)["rank2_enabled"] is True

    on_screen(check, preset="ep_mk1_bark.json")


@pytest.mark.parametrize("filename", ["deep_bass.json", "ep_tine_bell.json"])
def test_a_preset_without_a_layer_turns_it_off(filename):
    async def check(mode, pilot, engine):
        await load(mode, pilot, filename)
        assert engine_got(engine)["rank2_enabled"] is False
        assert mode.rank2_enabled is False

    on_screen(check, preset="ep_mk1_mellow.json")


def test_saving_keeps_the_layer():
    async def check(mode, pilot, engine):
        saved = mode._current_params()
        for key in RANK2:
            assert saved[key] == stored("ep_mk1_tremolo.json")[key], key

    on_screen(check, preset="ep_mk1_tremolo.json")


def test_settings_from_the_preset_browser_without_a_layer_turn_it_off():
    async def check(mode, pilot, engine):
        mode._apply_params({"waveform": "sawtooth"})
        assert mode.rank2_enabled is False
        assert engine_got(engine)["rank2_enabled"] is False

    on_screen(check, preset="ep_mk1_mellow.json")


def test_the_init_patch_and_randomize_turn_the_layer_off():
    async def check(mode, pilot, engine):
        mode.action_init_patch()
        assert mode.rank2_enabled is False
        await load(mode, pilot, "ep_mk1_mellow.json")
        # A roll sets the layer itself, so none is left over from the preset before
        mode.action_randomize()
        assert engine_got(engine)["rank2_enabled"] is mode.rank2_enabled

    on_screen(check, preset="ep_mk1_mellow.json")


def test_the_tine_never_plays_a_layer():
    assert TINE_FIXED["rank2_enabled"] is False
    from tests.test_tine_locks import chord
    clean, _ = chord()
    layered, engine = chord(rank2_enabled=True, rank2_mix=0.5, rank2_waveform="sawtooth")
    assert np.array_equal(clean, layered)
    assert engine.rank2_enabled is True          # kept for when another waveform is chosen


def test_the_arm_screen_sends_no_layer(monkeypatch):
    monkeypatch.setattr(SynthMode, "_IS_ARM", True)

    async def check(mode, pilot, engine):
        await load(mode, pilot, "ep_mk1_mellow.json")
        assert not set(RANK2) & set(engine_got(engine))

    on_screen(check, preset="ep_mk1_mellow.json")
