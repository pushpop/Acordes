# ABOUTME: Tests the curated Random All roller: every archetype gives a complete, in-range, audible patch,
# ABOUTME: rolls differ from each other, and no roll is silent or clips. Run: uv run python -m pytest tests/test_patch_roller.py -q
import random

import numpy as np
import pytest

from music.patch_roller import ARCHETYPES, QUIET, roll_patch
from tests.test_voice_regression import BUFFER_SIZE, make_engine, run_buffers

RATE = 48000
SEEDS = range(8)


def rolls(archetype, seeds=SEEDS):
    return [roll_patch(random.Random(seed), archetype)[1] for seed in seeds]


def test_a_roll_without_an_archetype_picks_one_by_name():
    names = {roll_patch(random.Random(seed))[0] for seed in range(80)}
    assert names == set(ARCHETYPES)


@pytest.mark.parametrize("archetype", ARCHETYPES)
def test_a_roll_sets_every_section_it_may_use(archetype):
    for settings in rolls(archetype):
        assert set(QUIET) <= set(settings)
        assert settings["amp_level"] == 0.95
        assert settings["waveform"] != "tine"


@pytest.mark.parametrize("archetype", ARCHETYPES)
def test_rolled_values_stay_inside_the_controls(archetype):
    for s in rolls(archetype, range(30)):
        assert 20.0 <= s["cutoff"] <= 20000.0 and 20.0 <= s["hpf_cutoff"] <= 800.0
        assert 0.0 <= s["resonance"] <= 1.0 and 0.5 <= s["filter_drive"] <= 8.0
        assert s["attack"] >= 0.008 and s["release"] >= 0.008 and s["decay"] >= 0.005
        assert 0.0 <= s["sustain"] <= 1.0 and 0.0 <= s["feg_sustain"] <= 1.0
        assert 0.0 <= s["feg_amount"] <= 1.0 and 0.008 <= s["feg_attack"]
        assert 0.0 <= s["rank2_mix"] <= 1.0 and 1 <= s["chorus_voices"] <= 4
        assert 0.0 <= s["chorus_mix"] <= 1.0 and 0.0 <= s["chorus_depth"] <= 1.0
        assert 0.05 <= s["delay_time"] <= 2.0 and 0.0 <= s["delay_feedback"] <= 0.9
        assert 0.0 <= s["delay_mix"] <= 1.0 and 0.0 <= s["lfo_depth"] <= 1.0
        assert s["lfo_shape"] in ("sine", "triangle", "square", "sample_hold")
        assert s["lfo_target"] in ("vco", "vcf", "vca", "all")


def test_rolls_use_the_second_oscillator_chorus_delay_and_lfo():
    every = [s for a in ARCHETYPES for s in rolls(a, range(20))]
    assert any(s["rank2_enabled"] for s in every)
    assert any(s["chorus_mix"] > 0 for s in every)
    assert any(s["delay_mix"] > 0 for s in every)
    assert any(s["lfo_depth"] > 0 for s in every)
    assert any(s["feg_amount"] > 0.15 for s in every)


def test_a_roll_leaves_nothing_from_the_sound_before():
    # Archetypes that use no echo, layer or modulation turn them off
    for archetype, key, off in (("Bass", "delay_mix", 0.0), ("Pluck", "lfo_depth", 0.0),
                                ("Brass", "delay_mix", 0.0), ("Bass", "lfo_depth", 0.0)):
        assert all(s[key] == off for s in rolls(archetype, range(20)))


def test_rolls_differ_from_each_other():
    every = rolls("Lead", range(30))
    assert len({s["cutoff"] for s in every}) > 25
    assert len({(s["waveform"], s["voice_type"]) for s in every}) >= 4


def test_archetypes_sound_different_in_their_envelopes():
    mean = lambda arch, key: np.mean([s[key] for s in rolls(arch, range(20))])
    assert mean("Pad", "attack") > mean("Pluck", "attack") * 20
    assert mean("Ambient", "release") > mean("Bass", "release") * 8
    assert mean("Pluck", "sustain") < 0.15 < mean("Pad", "sustain")
    assert mean("Bass", "cutoff") < mean("Lead", "cutoff")


def played(settings, notes, hold=3.0):
    engine = make_engine(**settings)
    run_buffers(engine, 30)
    for n in notes:
        engine.note_on(n, 100)
    return run_buffers(engine, int(hold * RATE / BUFFER_SIZE))


def loudest(audio, window=0.3):
    size = int(window * RATE)
    return max(float(np.sqrt(np.mean(audio[i:i + size] ** 2))) for i in range(0, len(audio) - size, size // 2))


@pytest.mark.parametrize("archetype", ARCHETYPES)
def test_every_archetype_is_audible_and_does_not_clip(archetype):
    for settings in rolls(archetype, range(6)):
        octave = settings["octave"]
        assert loudest(played(settings, (60 + 12 * (octave < 0),))) > 0.05, settings
        chord = played(settings, (48 + 12 * (octave < 0), 55, 60, 64))
        assert np.abs(chord).max() < 0.99


# ── On the Synth screen ──────────────────────────────────────────

from tests.test_rank2_layer import engine_got
from tests.test_tine_knobs import on_screen


def test_random_all_rolls_a_whole_patch_and_names_the_archetype(monkeypatch):
    async def check(mode, pilot, engine):
        mode._apply_params({"waveform": "sawtooth", "chorus_mix": 0.0, "delay_mix": 0.0})
        seen = set()
        for seed in range(40):
            monkeypatch.setattr("modes.synth_mode.random", random.Random(seed))
            mode.action_randomize()
            seen.add(mode._rolled_archetype)
            told = engine_got(engine)
            for name in ("chorus_mix", "delay_mix", "rank2_enabled", "lfo_depth", "feg_amount"):
                assert told[name] == getattr(mode, name)
            assert mode._rolled_archetype in ARCHETYPES
            assert mode._rolled_archetype in mode._fmt_preset_bar()
            assert mode._dirty and mode._current_preset is None
        assert seen == set(ARCHETYPES)

    on_screen(check, preset="default.json")


def test_random_all_on_the_tine_still_stays_on_the_tine():
    async def check(mode, pilot, engine):
        mode.action_randomize()
        assert mode.waveform == "tine"
        assert mode._rolled_archetype is None

    on_screen(check, preset="ep_tine_stage.json")


def test_the_arm_build_keeps_its_original_roll(monkeypatch):
    from modes.synth_mode import SynthMode
    monkeypatch.setattr(SynthMode, "_IS_ARM", True)

    async def check(mode, pilot, engine):
        mode._apply_params({"waveform": "sawtooth", "chorus_mix": 0.3, "delay_mix": 0.2})
        mode.action_randomize()
        assert mode._rolled_archetype is None
        assert (mode.chorus_mix, mode.delay_mix) == (0.3, 0.2)

    on_screen(check, preset="default.json")
