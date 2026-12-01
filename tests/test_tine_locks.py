# ABOUTME: Tests that the "tine" waveform ignores and locks the synth controls an electric piano has no use for.
# ABOUTME: Run with: uv run python -m pytest tests/test_tine_locks.py -q
import numpy as np
import pytest

from modes.synth_mode import SynthMode
from music.tine_rules import TINE_FIXED, TINE_HPF_MAX
from tests.test_epiano_presets import render
from tests.test_tine_knobs import focus, on_screen, sent, text
from tests.test_tine_waveform import PLAIN
from tests.test_voice_regression import make_engine

# Settings an earlier patch could leave behind
LEFT_OVER = dict(
    attack=1.5, decay=0.4, sustain=0.0, feg_amount=0.9, resonance=0.95,
    hpf_resonance=0.8, filter_routing="bp_lp", key_tracking=1.0, lfo_target="vco",
    voice_type="mono",
)
LOCKED = {
    "amp_eg": ["Attack", "Decay", "Sustain"],
    "filter_eg": ["Atk", "Dcy", "Sus", "Rel", "Amount"],
    "filter": ["HPF Pk", "LPF Pk", "Route", "KTrack"],
    "lfo": ["Target"],
    "mixer": ["Voice Type"],
}
OPEN = {
    "amp_eg": ["Release", "Vel"],
    "filter_eg": [],
    "filter": ["HPF Cut", "LPF Cut"],
    "lfo": ["Rate", "Depth", "Shape"],
    "mixer": ["Amp", "Master Vol"],
}


# ── Engine ───────────────────────────────────────────────────────

def chord(**settings):
    """Two keys, one after the other, then let go."""
    engine = make_engine(**{**PLAIN, "tine_knock": 0.5, "lfo_depth": 0.6, "lfo_freq": 5.0,
                            **TINE_FIXED, **settings})
    engine._tine_rng = np.random.default_rng(3)
    engine._tine_variation = 0.0
    engine.note_on(52, 100)
    parts = [render(engine, 0.4)]
    engine.note_on(59, 80)
    parts.append(render(engine, 0.8))
    engine.note_off(52)
    engine.note_off(59)
    parts.append(render(engine, 0.4))
    return np.concatenate(parts), engine


def test_the_fixed_values_are_the_table_agreed_for_the_instrument():
    assert TINE_FIXED == dict(
        attack=0.008, decay=0.01, sustain=1.0, feg_amount=0.0, resonance=0.05,
        hpf_resonance=0.0, filter_routing="lp_hp", key_tracking=0.5, lfo_target="vca",
        voice_type="poly", rank2_enabled=False)
    assert TINE_HPF_MAX == 300.0


@pytest.mark.parametrize("name", LEFT_OVER)
def test_a_locked_setting_does_not_reach_the_tine(name):
    clean, _ = chord()
    changed, _ = chord(**{name: LEFT_OVER[name]})
    assert np.array_equal(clean, changed)


def test_all_left_over_settings_together_do_nothing():
    clean, _ = chord()
    changed, _ = chord(**LEFT_OVER, lfo_vco_mod=1.0, lfo_vcf_mod=1.0)
    assert np.array_equal(clean, changed)


def test_the_stored_settings_are_kept():
    _, engine = chord(**LEFT_OVER)
    for name, value in LEFT_OVER.items():
        held_in = name + "_target" if "resonance" in name or name == "key_tracking" else name
        assert getattr(engine, held_in) == value, name
    reported = engine.get_current_params()
    for name in ("attack", "decay", "sustain", "feg_amount", "voice_type", "lfo_target"):
        assert reported[name] == LEFT_OVER[name], name


def test_the_bass_cut_stops_at_its_limit():
    at_limit, _ = chord(hpf_cutoff=TINE_HPF_MAX)
    beyond, engine = chord(hpf_cutoff=2000.0)
    assert np.abs(beyond[24000:] - at_limit[24000:]).max() < 1e-3
    assert engine.hpf_cutoff_target == 2000.0
    open_bass, _ = chord(hpf_cutoff=20.0)
    assert np.abs(open_bass - at_limit).max() > 0.01


def test_the_open_settings_still_work():
    clean, _ = chord()
    for name, value in (("cutoff", 400.0), ("release", 0.6), ("vel_depth", 0.9),
                        ("lfo_depth", 0.0)):
        changed, _ = chord(**{name: value})
        assert np.abs(clean - changed).max() > 0.005, name


def two_keys(engine):
    engine.note_on(48, 100)
    render(engine, 0.1)
    engine.note_on(55, 100)
    render(engine, 0.1)
    return sorted(v.midi_note for v in engine.voices if v.note_active)


def test_leaving_the_tine_brings_the_settings_back():
    _, engine = chord(**LEFT_OVER)
    render(engine, 1.0)
    engine.update_parameters(waveform="sawtooth")
    render(engine, 0.5)
    assert two_keys(engine) == [55]                   # mono again
    assert engine.attack_current == pytest.approx(1.5, abs=0.01)
    assert engine.resonance_current == pytest.approx(0.95, abs=0.01)


def test_choosing_the_tine_makes_the_keyboard_polyphonic():
    engine = make_engine(waveform="sawtooth", voice_type="mono")
    render(engine, 0.2)
    engine.update_parameters(waveform="tine")
    assert two_keys(engine) == [48, 55]


def test_the_arm_engine_holds_nothing_still():
    engine = make_engine(**{**PLAIN, **LEFT_OVER})
    assert engine._tine_overrides()
    engine._IS_ARM = True
    assert engine._tine_overrides() == {}


# ── Screen ───────────────────────────────────────────────────────

def test_only_the_open_rows_can_be_selected():
    async def check(mode, pilot, engine):
        for section, rows in OPEN.items():
            assert mode._params_of(section) == rows

    on_screen(check)


def test_other_waveforms_can_select_every_row():
    async def check(mode, pilot, engine):
        for section, rows in mode._SECTION_PARAMS.items():
            assert mode._params_of(section) == rows

    on_screen(check, preset="ep_mk1_mellow.json")


def test_locked_rows_are_dimmed_and_show_the_fixed_value():
    async def check(mode, pilot, engine):
        mode.attack, mode.sustain, mode.voice_type = 1.5, 0.0, "unison"
        mode._refresh_all_displays()
        await pilot.pause()
        for row in ("lbl-amp-eg-0", "lbl-filter-eg-4", "lbl-filter-4", "lbl-lfo-3",
                    "lbl-mixer-0"):
            assert "fixed" in text(mode, f"#{row}"), row
        assert "1.5" not in text(mode, "#attack-display")
        assert "100%" in text(mode, "#sustain-display")
        assert "●POLY" in text(mode, "#voice-type-display")
        for widget in ("#attack-display", "#feg-amount-display", "#resonance-display",
                       "#lfo-target-display", "#voice-type-display"):
            assert mode.query_one(widget).styles.text_opacity < 0.6, widget
        for widget in ("#release-display", "#cutoff-display", "#lfo-rate-display"):
            assert mode.query_one(widget).styles.text_opacity == 1.0, widget
        assert "Damper" in text(mode, "#lbl-amp-eg-3")
        assert (mode.attack, mode.sustain, mode.voice_type) == (1.5, 0.0, "unison")

    on_screen(check)


def test_leaving_the_tine_restores_the_rows():
    async def check(mode, pilot, engine):
        mode.attack, mode.voice_type = 1.5, "mono"
        mode._refresh_all_displays()
        await focus(mode, pilot, "Wave")
        await pilot.press("e")                        # tine is last, so this wraps round
        await pilot.pause()
        assert mode.waveform == "pure_sine"
        for row in ("lbl-amp-eg-0", "lbl-filter-eg-4", "lbl-mixer-0"):
            assert "fixed" not in text(mode, f"#{row}")
        assert "Release" in text(mode, "#lbl-amp-eg-3")
        assert "●MONO" in text(mode, "#voice-type-display")
        assert "1.5" in text(mode, "#attack-display")
        assert mode.query_one("#attack-display").styles.text_opacity == 1.0
        assert mode._params_of("amp_eg") == mode._SECTION_PARAMS["amp_eg"]

    on_screen(check)


def test_moving_around_skips_the_locked_rows_and_the_filter_envelope():
    async def check(mode, pilot, engine):
        mode._set_focus("filter", 0)
        mode.action_nav_right()
        assert mode._focus_section == "amp_eg"
        mode.action_nav_left()
        assert mode._focus_section == "filter"
        seen = []
        for _ in range(2):
            seen.append(mode._params_of("filter")[mode._focus_param])
            mode.action_nav_down()
        assert seen == ["HPF Cut", "LPF Cut"]
        assert mode._focus_section == "chorus"
        mode._set_focus("chorus", 0)
        mode.action_nav_up()                          # nothing open above in that column
        assert mode._params_of(mode._focus_section)
        mode._set_focus("filter_eg", 2)
        assert mode._focus_section != "filter_eg"

    on_screen(check)


def test_the_keys_cannot_change_a_locked_setting():
    async def check(mode, pilot, engine):
        names = ("_do_adjust_attack", "_do_adjust_decay", "_do_adjust_sustain",
                 "_do_adjust_resonance", "_do_adjust_hpf_resonance",
                 "_do_step_key_tracking", "_do_cycle_filter_routing",
                 "_do_cycle_lfo_target", "_do_adjust_voice_type",
                 "_do_adjust_feg_attack", "_do_adjust_feg_decay",
                 "_do_adjust_feg_sustain", "_do_adjust_feg_release",
                 "_do_adjust_feg_amount")
        before = mode._current_params()
        for name in names:
            getattr(mode, name)("up")
        assert mode._current_params() == before
        assert not mode._dirty

    on_screen(check)


def test_the_bass_cut_knob_stops_at_the_limit():
    async def check(mode, pilot, engine):
        mode.hpf_cutoff = 1200.0
        mode._refresh_all_displays()
        mode._set_focus("filter", 0)
        await pilot.press("q")
        assert mode.hpf_cutoff < TINE_HPF_MAX
        for _ in range(20):
            await pilot.press("e")
        assert mode.hpf_cutoff == TINE_HPF_MAX
        for _ in range(6):
            await pilot.press("underscore")
            assert 20.0 <= mode.hpf_cutoff <= TINE_HPF_MAX
        mode._on_control_change(75, 127)
        assert mode.hpf_cutoff == TINE_HPF_MAX

    on_screen(check)


def test_midi_controllers_leave_locked_settings_alone():
    async def check(mode, pilot, engine):
        mode._cc_mappings = {20: ("attack", 0.001, 3.0), 21: ("cutoff", 20.0, 20000.0),
                             22: ("hpf_cutoff", 20.0, 5000.0)}
        before = mode.attack
        for controller in (20, 21, 22):
            mode._on_control_change(controller, 127)
        assert mode.attack == before
        assert mode.cutoff == pytest.approx(20000.0)
        assert mode.hpf_cutoff == TINE_HPF_MAX

    on_screen(check)


def test_loading_a_tine_preset_moves_the_cursor_off_a_locked_row():
    async def check(mode, pilot, engine):
        mode._set_focus("filter_eg", 3)
        assert mode._focus_section == "filter_eg"
        index = mode.preset_manager.find_index_by_filename("ep_tine_bark.json")
        mode._load_preset_at_index(index)
        await pilot.pause()
        assert mode._params_of(mode._focus_section)
        assert mode._focus_param < len(mode._params_of(mode._focus_section))

    on_screen(check, preset="ep_mk1_mellow.json")


def test_the_cursor_stays_on_the_same_row_when_the_wave_changes():
    async def check(mode, pilot, engine):
        mode._set_focus("amp_eg", 4)                  # Vel
        index = mode.preset_manager.find_index_by_filename("ep_tine_bark.json")
        mode._load_preset_at_index(index)
        await pilot.pause()
        assert mode._params_of("amp_eg")[mode._focus_param] == "Vel"

    on_screen(check, preset="ep_mk1_mellow.json")


def test_randomize_on_tine_stays_on_tine_and_within_the_open_settings():
    async def check(mode, pilot, engine):
        locked = {name: getattr(mode, name) for name in
                  ("attack", "decay", "sustain", "feg_amount", "resonance",
                   "hpf_resonance", "filter_routing", "key_tracking", "lfo_target",
                   "voice_type", "chorus_mix", "delay_mix", "octave")}
        sounds = set()
        for _ in range(12):
            mode.action_randomize()
            assert mode.waveform == "tine"
            assert {name: getattr(mode, name) for name in locked} == locked
            assert 20.0 <= mode.hpf_cutoff <= TINE_HPF_MAX
            assert 1000.0 <= mode.cutoff <= 10000.0
            assert 0.05 <= mode.release <= 0.4
            assert mode.lfo_shape in ("sine", "triangle")
            sounds.add((mode.tine_voicing, mode.tine_bark, mode.tine_thickness))
        assert len(sounds) > 6
        assert sent(engine, "tine_voicing")[-1] == mode.tine_voicing
        assert mode._dirty

    on_screen(check)


def test_randomizing_the_damper_keeps_it_a_damper():
    async def check(mode, pilot, engine):
        mode._set_focus("amp_eg", 0)
        for _ in range(8):
            await pilot.press("underscore")
            assert 0.05 <= mode.release <= 0.4

    on_screen(check)


def test_the_arm_screen_locks_nothing(monkeypatch):
    monkeypatch.setattr(SynthMode, "_IS_ARM", True)

    async def check(mode, pilot, engine):
        mode.waveform = "tine"
        for section in LOCKED:
            assert mode._params_of(section) == mode._SECTION_PARAMS[section]

    on_screen(check, preset="ep_mk1_mellow.json")
