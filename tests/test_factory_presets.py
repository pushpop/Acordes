# ABOUTME: Tests the preset browser's factory library: complete engine settings, shown categories, level,
# ABOUTME: clipping and release, plus the character of the sounds modelled on well-known ones.
import json
from pathlib import Path

import numpy as np
import pytest

from music.preset_manager import DEFAULT_PARAMS, PARAM_KEYS
from tests.test_voice_regression import BUFFER_SIZE, make_engine, run_buffers

RATE = 48000
LIBRARY = json.loads((Path(__file__).parent.parent / "presets" / "factory_presets.json")
                     .read_text(encoding="utf-8"))
ENTRIES = [(cid, p) for cid, cat in LIBRARY["categories"].items() for p in cat["presets"]]
NAMES = [p["name"] for _, p in ENTRIES]
OLD_BASSES = ["Deep Sub", "Wobble Bass", "Reese Bass", "Sine Bass", "Massive Bass", "Dark Bass",
              "Punchy Bass", "Smooth Bass", "Acid Bass", "Filtered Bass", "Vintage Bass",
              "Gritty Bass", "Hollow Bass", "Thumpy Bass", "Mellow Bass", "Synth Bass"]
NEW_SOUNDS = {
    "Stadium Brass": "brass", "Film Brass Pad": "pads", "String Machine": "pads",
    "Funk Mini Bass": "bass", "Acid Line": "bass", "Reese Growl": "bass",
    "Supersaw Lead": "leads", "Upside Down Arp": "seq", "Funky Clav": "keys",
    "Chiptune Lead": "leads", "Music Box": "plucked", "Theremin": "leads",
}


def entry(name):
    return next(p for _, p in ENTRIES if p["name"] == name)


def settings(p):
    return {k: p[k] for k in PARAM_KEYS}


def play(p, notes=(60,), hold=1.2, after=2.0, velocity=100, lift=64):
    engine = make_engine(**{**settings(p), "arp_enabled": False})
    for n in notes:
        engine.note_on(n, velocity)
    held = run_buffers(engine, int(hold * RATE / BUFFER_SIZE))
    for n in notes:
        engine.note_off(n, lift)
    return held, run_buffers(engine, int(after * RATE / BUFFER_SIZE))


# ── The library as a whole ───────────────────────────────────────

def test_the_old_basses_are_all_still_there():
    assert [p["name"] for p in LIBRARY["categories"]["bass"]["presets"]][:16] == OLD_BASSES


@pytest.mark.parametrize("name, category", NEW_SOUNDS.items())
def test_each_new_sound_is_in_its_category(name, category):
    assert name in [p["name"] for p in LIBRARY["categories"][category]["presets"]]


def test_names_are_unique():
    assert len(NAMES) == len(set(NAMES))


@pytest.mark.parametrize("name", NAMES)
def test_every_entry_holds_exactly_the_engine_settings(name):
    p = entry(name)
    assert set(p) == set(PARAM_KEYS) | {"id", "name", "description"}
    assert p["description"]
    assert p["waveform"] != "tine"                  # the browser is for every build


def test_every_category_is_one_the_browser_shows():
    from modes.preset_browser_modal import PresetBrowserScreen
    shown = PresetBrowserScreen.CATEGORY_ORDER
    assert set(LIBRARY["categories"]) <= set(shown)


@pytest.mark.parametrize("name", NAMES)
def test_a_note_and_a_chord_are_clear_and_do_not_clip(name):
    p = entry(name)
    note, _ = play(p)
    chord, _ = play(p, notes=(48, 55, 60, 64))
    rms = float(np.sqrt(np.mean(note[int(0.15 * RATE):] ** 2)))
    assert rms > 0.03, "too quiet"
    assert np.abs(chord).max() < 0.98


@pytest.mark.parametrize("name", NAMES)
def test_the_sound_ends_after_release(name):
    p = entry(name)
    # The release is the time the sound takes to fall 60 dB, for a key let go at
    # middle speed; echoes need longer
    limit = p["release"] + 0.3 + (2.5 if p["delay_mix"] > 0 else 0.0)
    _, tail = play(p, after=limit + 0.5)
    assert np.abs(tail[int(limit * RATE):]).max() < 0.004


@pytest.mark.parametrize("name", OLD_BASSES)
def test_old_basses_let_go_quickly(name):
    assert entry(name)["release"] <= 2.1          # 0.3 s as a time constant, 2.1 s to fall 60 dB


def test_old_bass_lfos_now_reach_the_engine():
    assert entry("Wobble Bass")["lfo_target"] == "vcf" and entry("Wobble Bass")["lfo_depth"] > 0.3
    assert entry("Smooth Bass")["lfo_target"] == "vco"


# ── Character of the new sounds ──────────────────────────────────

def test_the_acid_line_is_a_resonant_mono_with_a_filter_snap():
    p = entry("Acid Line")
    # feg_amount 0.25 already opens the filter by a good octave and a half (6 octaves at full amount)
    assert p["voice_type"] == "mono" and p["resonance"] >= 0.75 and p["feg_amount"] >= 0.25
    assert p["waveform"] == "sawtooth"


def test_the_reese_is_two_detuned_saws():
    p = entry("Reese Growl")
    assert p["waveform"] == p["rank2_waveform"] == "sawtooth" and p["rank2_enabled"]
    assert 10 <= abs(p["rank2_detune"]) <= 30


def test_the_string_machine_is_wide():
    note, _ = play(entry("String Machine"), notes=(48, 55, 60, 64), hold=2.0)
    part = note[RATE:]
    assert np.corrcoef(part[:, 0], part[:, 1])[0, 1] < 0.9


def test_the_brass_blooms_bright_then_settles():
    # The engine smooths the filter envelope over about 80 ms, so the bloom
    # peaks a few tenths of a second in rather than at the very start
    note, _ = play(entry("Stadium Brass"), hold=1.2)

    def brightness(a, b):
        part = note[int(a * RATE):int(b * RATE)].mean(axis=1)
        spec = np.abs(np.fft.rfft(part * np.hanning(len(part))))
        freq = np.fft.rfftfreq(len(part), 1 / RATE)
        return (spec * freq).sum() / spec.sum()
    assert brightness(0.2, 0.5) > brightness(0.9, 1.15) * 1.1


def test_the_music_box_dies_away_by_itself():
    note, _ = play(entry("Music Box"), hold=2.5)
    early = np.sqrt(np.mean(note[int(0.02 * RATE):int(0.2 * RATE)] ** 2))
    late = np.sqrt(np.mean(note[int(2.2 * RATE):int(2.5 * RATE)] ** 2))
    assert late < early * 0.15


def test_the_arp_preset_turns_the_arpeggiator_on():
    p = entry("Upside Down Arp")
    assert p["arp_enabled"] is True and p["arp_mode"] == "up"


def test_only_sequencer_presets_start_the_arpeggiator():
    for cid, p in ENTRIES:
        assert p["arp_enabled"] is False or cid == "seq", p["name"]


def test_the_theremin_and_chiptune_are_single_voice_leads():
    assert entry("Theremin")["voice_type"] == entry("Chiptune Lead")["voice_type"] == "mono"
    assert entry("Theremin")["lfo_target"] == "vco" and entry("Theremin")["lfo_depth"] > 0


# ── What the app really offers ───────────────────────────────────

def offered(monkeypatch=None, arm=False):
    from music import factory_presets
    if monkeypatch is not None:
        monkeypatch.setattr(factory_presets, "IS_ARM", arm)
    return factory_presets.get_factory_presets()


def test_the_browser_offers_every_library_entry_on_desktop(monkeypatch):
    library = offered(monkeypatch)
    for category, entries in ((c, cat["presets"]) for c, cat in LIBRARY["categories"].items()):
        shown = {p["name"]: p for p in library[category]["presets"]}
        for p in entries:
            assert shown[p["name"]]["release"] == p["release"], p["name"]
    assert {"keys", "brass"} <= set(library)
    assert [p["name"] for p in library["bass"]["presets"]].count("Deep Sub") == 1


def test_the_old_library_stays_where_the_json_has_no_replacement(monkeypatch):
    library = offered(monkeypatch)
    assert len(library["fx"]["presets"]) == 16 and len(library["synth"]["presets"]) == 16
    assert len(library["leads"]["presets"]) >= 16 and library["user"]["presets"] == []


def test_the_arm_browser_keeps_the_original_library(monkeypatch):
    library = offered(monkeypatch, arm=True)
    assert "keys" not in library and "brass" not in library
    assert all(len(library[c]["presets"]) == 16 for c in library if c != "user")


def test_the_browser_screen_lists_the_new_sounds(monkeypatch):
    from modes.preset_browser_modal import PresetBrowserScreen
    screen = PresetBrowserScreen(offered(monkeypatch))
    names = {name for _, name, _ in screen.all_presets}
    assert set(NEW_SOUNDS) <= names
