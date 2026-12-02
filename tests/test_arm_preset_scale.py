# ABOUTME: Tests that the ARM build reads the shipped presets back on its own (unchanged) scales for the
# ABOUTME: cutoff, filter EG Amount and Release. Run: uv run python -m pytest tests/test_arm_preset_scale.py -q
import json
from pathlib import Path

import pytest

from music import preset_manager
from music.arm_preset_scale import to_arm_scale
from music.preset_manager import PresetManager

PRESETS_DIR = Path(__file__).parent.parent / "presets"


def on_arm(monkeypatch, filename):
    monkeypatch.setattr(preset_manager, "IS_ARM", True)
    manager = PresetManager(PRESETS_DIR)
    return manager.get(manager.find_index_by_filename(filename)).params


def test_a_shipped_preset_returns_to_the_values_it_had_before_the_desktop_changes(monkeypatch):
    # Default as it was: cutoff 3500, Amount 0.35, Release 0.3, filter EG release 0.15
    params = on_arm(monkeypatch, "default.json")
    assert params["cutoff"] == pytest.approx(3500.0, rel=0.01)
    assert params["feg_amount"] == pytest.approx(0.35, abs=0.01)
    assert params["release"] == pytest.approx(0.3, rel=0.01)
    assert params["feg_release"] == pytest.approx(0.15, rel=0.02)
    assert params["decay"] == pytest.approx(0.7, rel=0.02)
    assert params["feg_decay"] == pytest.approx(0.35, rel=0.02)


def test_a_preset_with_resonance_keeps_its_cutoff(monkeypatch):
    stored = json.loads((PRESETS_DIR / "warm_pad.json").read_text(encoding="utf-8"))
    params = on_arm(monkeypatch, "warm_pad.json")
    assert stored["resonance"] >= 0.1 and params["cutoff"] == stored["cutoff"]
    assert params["release"] == pytest.approx(1.4, rel=0.01)       # as it was before


def test_a_users_own_preset_is_left_as_it_is(monkeypatch):
    manager = PresetManager(PRESETS_DIR)
    user = next(p for p in manager.presets if p.origin == "user" and p.params.get("release"))
    monkeypatch.setattr(preset_manager, "IS_ARM", True)
    arm = PresetManager(PRESETS_DIR)
    same = arm.get(arm.find_index_by_filename(user.filename)).params
    assert same["release"] == user.params["release"] and same["cutoff"] == user.params["cutoff"]


def test_the_desktop_reads_presets_as_stored():
    manager = PresetManager(PRESETS_DIR)
    stored = json.loads((PRESETS_DIR / "default.json").read_text(encoding="utf-8"))
    assert manager.get(manager.find_index_by_filename("default.json")).params["release"] == stored["release"]


def test_the_conversion_handles_settings_a_preset_does_not_mention():
    assert to_arm_scale({"name": "bare"}) == {"name": "bare"}
    out = to_arm_scale({"waveform": "tine", "release": 0.2, "cutoff": 3000.0, "resonance": 0.5})
    assert out["release"] == 0.2                  # the tine's Release is its damper, not a fade time


def test_going_to_the_desktop_scale_and_back_returns_the_setting():
    from music.arm_preset_scale import to_desktop_scale
    old = {"cutoff": 3500.0, "resonance": 0.05, "feg_amount": 0.35, "release": 0.3, "feg_release": 0.15,
           "decay": 0.7, "feg_decay": 0.35, "waveform": "sawtooth"}
    new = to_desktop_scale(old)
    assert new["release"] == pytest.approx(0.3 * 6.908, rel=0.01)
    assert new["cutoff"] < 3500.0 and new["feg_amount"] < 0.35
    back = to_arm_scale(new)
    for key in ("cutoff", "feg_amount", "release", "feg_release", "decay", "feg_decay"):
        assert back[key] == pytest.approx(old[key], rel=0.02), key


def test_the_original_library_sounds_as_it_did_on_desktop(monkeypatch):
    from music import factory_presets
    monkeypatch.setattr(factory_presets, "IS_ARM", True)
    original = {p["name"]: p for c in factory_presets.get_factory_presets().values() for p in c["presets"]}
    monkeypatch.setattr(factory_presets, "IS_ARM", False)
    shown = {p["name"]: p for c in factory_presets.get_factory_presets().values() for p in c["presets"]}
    name = next(n for n, p in original.items() if p["release"] > 0.5 and p["waveform"] != "tine"
                and "id" not in shown[n])                       # an entry the JSON does not replace
    assert shown[name]["release"] == pytest.approx(min(12.0, original[name]["release"] * 6.908), rel=0.01)
