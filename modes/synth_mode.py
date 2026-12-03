"""Synth mode - Polyphonic synthesizer interface with preset management."""
import contextlib
import functools
import collections
import json
import math
import platform
import random
import re
import multiprocessing
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Optional

from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.widget import Widget
from textual.widgets import Label, Static

from music.patch_roller import roll_patch
from music.synth_engine import SynthEngine
from music.tine_rules import TINE_FIXED, TINE_HPF_MAX
from music.piano_tuning import KEY_NAMES, TEMPERAMENTS, TUNINGS
from music.piano_seat import LISTENS
from music.preset_manager import PresetManager, Preset, DEFAULT_PARAMS, PARAM_KEYS
from music.factory_presets import get_factory_presets
from components.header_widget import HeaderWidget
from modes.preset_browser_modal import PresetBrowserScreen

if TYPE_CHECKING:
    from midi.input_handler import MIDIInputHandler
    from config_manager import ConfigManager


# ── Section navigation grid ───────────────────────────────────────────────────
# Sections arranged in visual order: row × col.
# Arrow keys move within this grid; wrapping is per-axis.
_SECTION_GRID = [
    ["oscillator", "filter", "filter_eg", "amp_eg", "video"],  # row 0 — core signal chain (VCO→VCF→VCA)
    ["lfo", "chorus", "fx",  "arpeggio", "mixer"   ],  # row 1 — modulation + effects
]
_FLAT_SECTIONS = [s for row in _SECTION_GRID for s in row]  # linear order


def _unless_fixed_on_tine(adjust):
    """Skip a control's adjustment while the tine waveform holds that control still."""
    @functools.wraps(adjust)
    def guarded(self, *args, **kwargs):
        if not self._tine_active():
            return adjust(self, *args, **kwargs)
    return guarded


# The ARM build is kept as it is; the "tine" waveform is offered on the desktop only
IS_ARM = platform.machine() in ("armv7l", "aarch64")


class SynthMode(Widget):
    """Widget for polyphonic synthesizer interface with preset management."""

    can_focus = True

    _IS_ARM = IS_ARM

    BINDINGS = [
        # ── Preset navigation (only active when no section is focused) ──────
        Binding("left",  "nav_left",   "◄ / Preset prev", show=False),
        Binding("right", "nav_right",  "► / Preset next", show=False),
        Binding("up",    "nav_up",     "▲ / Vol+",        show=False),
        Binding("down",  "nav_down",   "▼ / Vol-",        show=False),
        Binding("escape","nav_escape", "Unfocus",          show=False),
        Binding("enter", "nav_enter", "Enter/exit focus", show=False),
        Binding("comma",  "preset_prev",           "Preset ◄",        show=False),
        Binding("full_stop", "preset_next",         "Preset ►",        show=False),
        Binding("ctrl+n", "save_preset_new",      "Save New Preset", show=False),
        Binding("ctrl+s", "save_preset_overwrite","Update Preset",  show=False),
        Binding("n", "open_preset_browser",  "Factory Presets",  show=False),
        # ── Focus-mode navigation (WASD) ──────────────────────────────────
        # W/S/A/D navigate the section grid only when in focus mode.
        # They are silently ignored when unfocused (no legacy fallback)
        # so they don't collide with note input or other shortcuts.
        Binding("w", "focus_nav_up",    "Focus nav ▲", show=False),
        Binding("s", "focus_nav_down",  "Focus nav ▼", show=False),
        Binding("a", "focus_nav_left",  "Focus nav ◄", show=False),
        Binding("d", "focus_nav_right", "Focus nav ►", show=False),
        # ── Focus-mode value keys ──────────────────────────────────────────
        # Q = decrease focused param, E = increase focused param.
        # In legacy mode Q adjusts octave down, E adjusts cutoff up (guarded).
        Binding("q", "param_down", "Param -", show=False),
        Binding("e", "param_up",   "Param +", show=False),
        # ── Focus-mode: randomize the currently highlighted parameter ──────
        # Shift+Minus sends the '_' character; Textual maps it to "underscore".
        Binding("underscore", "randomize_focused", "🎲 Rnd param", show=False),
        # ── Global ────────────────────────────────────────────────────────
        Binding("space", "panic",     "Panic (All Notes Off)", show=False),
        Binding("minus", "randomize", "🎲 Randomize",          show=False),
        Binding("i", "init_patch",   "Init Patch",            show=False),
        # Focus-mode: reset highlighted param to init value
        Binding("r", "reset_focused_param", "Reset param",    show=False),
        # ── Visualizer ────────────────────────────────────────────────────────
        Binding("v",   "toggle_visualizer",            "VU Meter (v)",      show=False),
        Binding("f",   "toggle_visualizer_fullscreen", "VU Fullscreen (f)", show=False),
        # ── MIDI Looper ────────────────────────────────────────────────────────
        # Note: 'r' is already taken by reset_focused_param so looper uses ctrl+r.
        # priority=True ensures these fire before any parent widget intercepts them.
        # ctrl+space is unreliable on Windows terminals (maps to null byte); use
        # ctrl+p (pause/stop) instead, which terminals reliably deliver.
        Binding("l",      "toggle_looper",     "Looper (l)",  show=False, priority=True),
        Binding("ctrl+r", "looper_record",     "Rec",         show=False, priority=True),
        Binding("ctrl+p", "looper_stop",       "Stop",        show=False, priority=True),
        Binding("ctrl+b", "looper_dub",        "Dub",         show=False, priority=True),
        Binding("ctrl+x", "looper_clear",      "Clear loop",  show=False, priority=True),
        Binding("ctrl+g", "looper_quantize",   "Quantize",    show=False, priority=True),
        # Tab cycles visual modes forward; Shift+Tab cycles backward.
        # priority=True overrides Textual's default Tab focus-traversal so the
        # key reaches this action inside SynthMode.
        Binding("tab",       "cycle_vis_mode",         "Cycle vis mode",  show=False, priority=True),
        Binding("shift+tab", "cycle_vis_mode_reverse", "Cycle vis mode ◄", show=False, priority=True),
    ]

    CSS = """
    SynthMode {
        width: 100%;
        height: 100%;
        layout: vertical;
        padding: 0;
        margin: 0;
        align: center top;
        background: #111111;
    }

    #synth-grid {
        layout: vertical;
        width: 100%;
        height: 1fr;
        padding: 0;
        margin: 0;
    }

    #synth-container {
        layout: horizontal;
        width: 100%;
        height: 20;
        padding: 0;
        margin: 0;
    }

    #synth-container-bottom {
        layout: horizontal;
        width: 100%;
        height: auto;
        padding: 0;
        margin-top: 3;
    }

    #preset-bar {
        width: 100%;
        height: 1;
        background: #0a120a;
        color: #d79b00;
        padding: 0 1;
        margin: 0;
    }

    #looper-bar {
        width: 100%;
        height: 3;
        background: #0d0d1a;
        color: #8888ff;
        padding: 0 1;
        margin: 0;
    }

    #controls-help {
        width: 100%;
        height: 1;
        background: #111111;
        border-top: solid #1a3a1a;
        padding: 0 1;
        margin: 0;
    }

    #oscillator-section {
        layout: vertical;
        width: 4fr;
        height: auto;
        background: #0d0d0d;
        padding: 0;
        margin: 0;
    }

    #filter-section {
        layout: vertical;
        width: 4fr;
        height: auto;
        background: #0d0d0d;
        padding: 0;
        margin: 0;
    }

    #amp-eg-section {
        layout: vertical;
        width: 4fr;
        height: auto;
        background: #0d0d0d;
        padding: 0;
        margin: 0;
    }

    #filter-eg-section {
        layout: vertical;
        width: 4fr;
        height: auto;
        background: #0d0d0d;
        padding: 0;
        margin: 0;
    }

    #mixer-section {
        layout: vertical;
        width: 1fr;
        height: auto;
        background: #0d0d0d;
        padding: 0;
        margin: 0;
    }

    #lfo-section {
        layout: vertical;
        width: 1fr;
        height: auto;
        background: #0d0d0d;
        padding: 0;
        margin: 0;
    }

    #chorus-section {
        layout: vertical;
        width: 1fr;
        height: auto;
        background: #0d0d0d;
        padding: 0;
        margin: 0;
    }

    #arpeggio-section {
        layout: vertical;
        width: 1fr;
        height: auto;
        background: #0d0d0d;
        padding: 0;
        margin: 0;
    }

    #fx-section {
        layout: vertical;
        width: 1fr;
        height: auto;
        background: #0d0d0d;
        padding: 0;
        margin: 0;
    }

    #video-section {
        layout: vertical;
        width: 7fr;
        height: auto;
        background: #0d0d0d;
        padding: 0;
        margin: 0;
    }

    .video-art {
        width: 100%;
        height: 1;
        text-align: center;
        padding: 0;
        margin: 0;
        color: #443300;
    }

    .video-art-bright {
        width: 100%;
        height: 1;
        text-align: center;
        padding: 0;
        margin: 0;
        color: #ffffff;
        text-style: bold;
    }

    .section-label {
        color: #d79b00;
        text-style: bold;
        padding: 0;
        margin: 0;
        width: 100%;
        height: 1;
        text-align: left;
    }

    .section-bottom {
        color: #d79b00;
        text-style: bold;
        padding: 0;
        margin: 0;
        width: 100%;
        height: auto;
        text-align: left;
    }

    .control-label {
        color: #443300;
        width: 100%;
        height: 1;
        text-align: left;
        padding: 0;
        margin: 0;
    }

    .control-value {
        color: #ffffff;
        text-style: bold;
        width: 100%;
        height: auto;
        text-align: left;
        padding: 0;
        margin: 0;
    }
    """

    # ── Section parameter definitions ─────────────────────────────────────────
    # Each entry: display label for the param row.
    # nav_up/down steps through these; dispatch in _adjust_focused_param uses the name.
    _SECTION_PARAMS = {
        "oscillator": ["Wave", "Noise", "Octave", "Drive", "P.Decay"],
        "filter":     ["HPF Cut", "HPF Pk", "LPF Cut", "LPF Pk", "Route", "KTrack"],
        "amp_eg":     ["Attack", "Decay", "Sustain", "Release", "Vel"],
        "filter_eg":  ["Atk", "Dcy", "Sus", "Rel", "Amount"],
        "lfo":        ["Rate", "Depth", "Shape", "Target"],
        "chorus":     ["Rate", "Depth", "Mix", "Voices"],
        "fx":         ["Delay Time", "Delay Fdbk", "Delay Mix", "Rev Size"],
        "arpeggio":   ["Mode", "BPM", "Gate", "Range", "ON/OFF"],
        "mixer":      ["Voice Type", "Amp", "Master Vol"],
        "video":      [],
    }

    # With the "tine" waveform the oscillator section swaps Noise (and the shape
    # picture) for the tine's own knobs: row name → parameter
    _TINE_KNOBS = {"Voicing": "tine_voicing", "Bark": "tine_bark", "Knock": "tine_knock",
                   "Thickness": "tine_thickness"}
    _TINE_OSCILLATOR_PARAMS = ["Wave", "Voicing", "Bark", "Knock", "Thickness",
                               "Octave", "Drive", "P.Decay"]
    # The piano string waveform has four knobs of its own in the same four rows
    _PIANO_KNOBS = {"Hardness": "piano_hardness", "Detune": "piano_detune", "Body": "piano_body",
                    "Stiffness": "piano_stiffness"}
    _PIANO_OSCILLATOR_PARAMS = ["Wave", "Hardness", "Detune", "Body", "Stiffness",
                                "Octave", "Drive", "P.Decay"]
    _ALL_KNOBS = {**_TINE_KNOBS, **_PIANO_KNOBS}
    # The piano string holds the whole filter envelope still, so its tuning and
    # listening place take that section's place: row name → (parameter, choices)
    _PIANO_TUNING_ROWS = {"Tuning": ("piano_tuning", list(TUNINGS)),
                          "Temper": ("piano_temperament", list(TEMPERAMENTS)),
                          "Key": ("piano_key", list(range(len(KEY_NAMES)))),
                          "Listen": ("piano_listen", list(LISTENS))}
    _TINE_KNOB_STEP = 0.05
    # Rows the tine waveform holds still (see music/tine_rules.py). Each is dimmed,
    # marked "fixed" and skipped by the cursor: row name → (text, value widget)
    _TINE_LOCKED = {
        "amp_eg": {"Attack": ("Attack", "attack_display"),
                   "Decay": ("Decay", "decay_display"),
                   "Sustain": ("Sustain", "sustain_display")},
        "filter_eg": {"Atk": ("Attack", "feg_attack_display"),
                      "Dcy": ("Decay", "feg_decay_display"),
                      "Sus": ("Sustain", "feg_sustain_display"),
                      "Rel": ("Release", "feg_release_display"),
                      "Amount": ("Amount", "feg_amount_display")},
        "filter": {"HPF Pk": ("HPF Pk", "hpf_resonance_display"),
                   "LPF Pk": ("LPF Pk", "resonance_display"),
                   "Route": ("Route", "filter_routing_display"),
                   "KTrack": ("KTrack", "key_tracking_display")},
        "lfo": {"Target": ("Target", "lfo_target_display")},
        "mixer": {"Voice Type": ("Voice Type", "voice_type_display")},
    }
    _TINE_DIMMED = 0.35
    # Release times that still behave like a damper, for the dice
    _TINE_DAMPER_RANGE = (0.05, 0.4)
    # Lines the top row of sections needs: the oscillator section with the tine knobs
    _TOP_ROW_LINES = 23

    # Release is the time to fall 60 dB on desktop, so it needs longer settings than the
    # ARM time constant does
    _RELEASE_RANGE = (0.008, 3.0) if IS_ARM else (0.035, 12.0)
    _DECAY_MAX = 5.0 if IS_ARM else 12.0

    # Parameter metadata for CC 75 in focus mode: param_label → metadata tuple
    # Continuous: (attribute_name, min_val, max_val, is_logarithmic)
    # Discrete range: ("DISCRETE_RANGE", min_int, max_int, attribute_name)
    # Discrete list: ("DISCRETE_LIST", [values_list], attribute_name, None)
    _PARAM_METADATA = {
        "Wave": ("DISCRETE_LIST", ["pure_sine", "sine", "square", "sawtooth", "triangle", "semicircle", "pointy", "piano_string"]
                 + ([] if IS_ARM else ["tine"]), "waveform", None),
        "Noise": ("noise_level", 0.0, 1.0, False),
        "P.Decay": ("partial_decay", 0.0, 1.0, False),
        "Voicing": ("tine_voicing", 0.0, 1.0, False),
        "Bark": ("tine_bark", 0.0, 1.0, False),
        "Knock": ("tine_knock", 0.0, 1.0, False),
        "Thickness": ("tine_thickness", 0.0, 1.0, False),
        "Hardness": ("piano_hardness", 0.0, 1.0, False),
        "Detune": ("piano_detune", 0.0, 1.0, False),
        "Body": ("piano_body", 0.0, 1.0, False),
        "Stiffness": ("piano_stiffness", 0.0, 1.0, False),
        "Tuning": ("DISCRETE_LIST", list(TUNINGS), "piano_tuning", None),
        "Temper": ("DISCRETE_LIST", list(TEMPERAMENTS), "piano_temperament", None),
        "Key": ("DISCRETE_LIST", list(range(len(KEY_NAMES))), "piano_key", None),
        "Listen": ("DISCRETE_LIST", list(LISTENS), "piano_listen", None),
        "Octave": ("DISCRETE_RANGE", -2, 2, "octave"),
        "Drive": ("filter_drive", 0.5, 8.0, False),
        "HPF Cut": ("hpf_cutoff", 20.0, 5000.0, True),
        "HPF Pk": ("hpf_resonance", 0.0, 1.0, False),
        "LPF Cut": ("cutoff", 20.0, 20000.0, True),
        "LPF Pk": ("resonance", 0.0, 1.0, False),
        "Route": ("DISCRETE_LIST", ["lp_hp", "bp_lp", "notch_lp", "lp_lp"], "filter_routing", None),
        "Attack": ("attack", 0.001, 3.0, False),
        "Decay": ("decay", 0.001, _DECAY_MAX if not IS_ARM else 3.0, False),
        "Sustain": ("sustain", 0.0, 1.0, False),
        "Release": ("release", _RELEASE_RANGE[0] if not IS_ARM else 0.001, _RELEASE_RANGE[1], False),
        "KTrack": ("key_tracking", 0.0, 1.0, False),
        "Vel": ("vel_depth", 0.0, 1.0, False),
        "Atk": ("feg_attack", 0.001, 3.0, False),
        "Dcy": ("feg_decay", 0.001, _DECAY_MAX if not IS_ARM else 3.0, False),
        "Sus": ("feg_sustain", 0.0, 1.0, False),
        "Rel": ("feg_release", 0.001, _RELEASE_RANGE[1], False),
        "Amount": ("feg_amount", -1.0, 1.0, False),
        "Rate": ("lfo_freq", 0.1, 20.0, True),  # In lfo section
        "Depth": ("lfo_depth", 0.0, 1.0, False),  # In lfo section
        "Shape": ("DISCRETE_LIST", ["sine", "triangle", "square", "sample_hold"], "lfo_shape", None),
        "Target": ("DISCRETE_LIST", ["all", "vco", "vcf", "vca"], "lfo_target", None),
        "Delay Time": ("delay_time", 0.01, 2.0, False),
        "Delay Fdbk": ("delay_feedback", 0.0, 0.9, False),
        "Delay Mix": ("delay_mix", 0.0, 1.0, False),
        "Rev Size": None,  # Unimplemented — skip
        "Mode": ("DISCRETE_LIST", ["up", "down", "up_down", "random"], "arp_mode", None),
        "BPM": ("arp_bpm", 50.0, 300.0, False),
        "Gate": ("arp_gate", 0.05, 1.0, False),
        "Range": ("DISCRETE_RANGE", 1, 4, "arp_range"),
        "ON/OFF": ("DISCRETE_LIST", [True, False], "arp_enabled", None),
        "Voice Type": ("DISCRETE_LIST", ["mono", "poly", "unison"], "voice_type", None),
        "Amp": ("amp_level", 0.0, 0.95, False),
        "Master Vol": ("master_volume", 0.0, 1.0, False),
        # Chorus parameters
        "Chorus Rate": ("chorus_rate", 0.1, 2.0, False),
        "Chorus Depth": ("chorus_depth", 0.0, 1.0, False),
        "Voices": ("DISCRETE_RANGE", 1, 4, "chorus_voices"),
        # Section-specific parameter mappings (for parameters that appear in multiple sections)
        ("lfo", "Rate"): ("lfo_freq", 0.1, 20.0, True),
        ("lfo", "Depth"): ("lfo_depth", 0.0, 1.0, False),
        ("chorus", "Rate"): ("chorus_rate", 0.1, 2.0, False),
        ("chorus", "Depth"): ("chorus_depth", 0.0, 1.0, False),
    }

    def __init__(
        self,
        midi_handler,
        synth_engine,
        config_manager,
        gamepad_handler=None,
    ):
        super().__init__()
        self.midi_handler = midi_handler
        self.synth_engine = synth_engine
        self.config_manager = config_manager
        self.gamepad_handler = gamepad_handler

        self.preset_manager = PresetManager()
        self._current_preset: Optional[Preset] = None
        self._preset_index: int = -1
        self._dirty: bool = False
        self._suggested_preset_name: Optional[str] = None  # Suggested name after randomization
        self._rolled_archetype: Optional[str] = None  # Archetype of the last roll, shown beside the dice
        self._randomized_just_now: bool = False  # Show "🎲 Randomized!" in preset bar temporarily
        self._last_notification_time: float = 0.0  # Debounce notifications: only show one per 150ms

        # Load MIDI CC mappings: dict from CC number to (parameter_name, min, max)
        self._cc_mappings = self._load_cc_mappings()

        params = self._load_initial_params()
        self.waveform   = params["waveform"]
        self.noise_level   = params.get("noise_level",   0.0)
        self.partial_decay = params.get("partial_decay", 0.5)
        self.tine_bark = params.get("tine_bark", 0.5)
        self.tine_knock = params.get("tine_knock", 0.5)
        self.tine_voicing = params.get("tine_voicing", 0.33)
        self.tine_thickness = params.get("tine_thickness", 0.5)
        self.piano_hardness = params.get("piano_hardness", 0.5)
        self.piano_detune = params.get("piano_detune", 0.5)
        self.piano_body = params.get("piano_body", 0.5)
        self.piano_stiffness = params.get("piano_stiffness", 0.5)
        self.piano_tuning = params.get("piano_tuning", "tuner")
        self.piano_temperament = params.get("piano_temperament", "equal")
        self.piano_key = params.get("piano_key", 0)
        self.piano_listen = params.get("piano_listen", "player")
        self._focus_name: Optional[str] = None   # the row the cursor was last put on
        self.sine_mix   = params.get("sine_mix", 0.0)
        self._take_rank2(params)
        self.octave     = params["octave"]
        self.amp_level  = params["amp_level"]
        self.cutoff       = params["cutoff"]
        self.hpf_cutoff   = params.get("hpf_cutoff", 20.0)
        self.resonance    = params["resonance"]
        self.hpf_resonance = params.get("hpf_resonance", 0.0)
        self.key_tracking = params.get("key_tracking", 0.5)
        self.filter_drive   = params.get("filter_drive",   1.0)
        self.filter_routing = params.get("filter_routing", "lp_hp")
        self.attack     = params["attack"]
        self.decay      = params["decay"]
        self.sustain    = params["sustain"]
        self.release    = params["release"]
        self.vel_depth  = params.get("vel_depth", 1.0)

        self.feg_attack  = params.get("feg_attack",  0.01)
        self.feg_decay   = params.get("feg_decay",   0.3)
        self.feg_sustain = params.get("feg_sustain", 0.0)
        self.feg_release = params.get("feg_release", 0.3)
        self.feg_amount  = params.get("feg_amount",  0.0)

        # ── LFO extended ─────────────────────────────────────────────────────
        self.lfo_freq   = params.get("lfo_freq",   1.0)
        self.lfo_depth  = params.get("lfo_depth",  0.0)
        self.lfo_shape  = params.get("lfo_shape",  "sine")
        self.lfo_target = params.get("lfo_target", "all")

        # ── FX Delay ─────────────────────────────────────────────────────────
        self.delay_time     = params.get("delay_time",     0.25)
        self.delay_feedback = params.get("delay_feedback", 0.3)
        self.delay_mix      = params.get("delay_mix",      0.0)

        # ── Chorus ───────────────────────────────────────────────────────────
        self.chorus_rate   = params.get("chorus_rate",   0.5)
        self.chorus_depth  = params.get("chorus_depth",  0.0)
        self.chorus_mix    = params.get("chorus_mix",    0.0)
        self.chorus_voices = params.get("chorus_voices", 2)

        # ── Arpeggiator ──────────────────────────────────────────────────────
        # BPM lives in config_manager (shared with MetronomeMode), not in presets
        self.arp_bpm     = float(self.config_manager.get_bpm())
        self.arp_enabled = params.get("arp_enabled", False)
        self.arp_mode    = params.get("arp_mode",    "up")
        self.arp_gate    = params.get("arp_gate",    0.5)
        self.arp_range   = params.get("arp_range",   1)

        # GLOBAL MASTER VOLUME (Persisted but not in presets)
        saved_state = self.config_manager.get_synth_state()
        self.master_volume = saved_state.get("master_volume", 1.0) if saved_state else 1.0
        self.voice_type = saved_state.get("voice_type", "poly") if saved_state else "poly"
        self.voice_type_display = None

        # ── Focus state ──────────────────────────────────────────────────────
        # _focus_section: which section is currently focused (None = global mode)
        # _focus_param:   index into _SECTION_PARAMS[section] for the active param
        self._focus_section: Optional[str] = None
        self._focus_param: int = 0
        # Track last accessed parameter for focus mode persistence
        self._last_focus_section: Optional[str] = None
        self._last_focus_param: int = 0

        # Focus-mode acceleration tracking — for smooth key-hold acceleration
        self._focus_adjust_start_time: Optional[float] = None  # When adjustment started
        self._focus_adjust_last_param_id: Optional[str] = None  # Last adjusted param (section+index)
        self._focus_accel_mult: float = 1.0  # Current acceleration multiplier for adjust methods

        # Noise parameter adaptive increment tracking
        self._noise_last_adjust_time = 0.0  # Timestamp of last adjustment
        self._noise_repeat_count = 0  # How many times adjusted in sequence
        self._NOISE_REPEAT_THRESHOLD = 0.15  # 150ms threshold for "held" detection

        # CC UI refresh debounce: audio updates immediately on every CC message,
        # but UI redraws and disk saves are batched to fire once after knob activity
        # stops. On ARM, SD card writes and full widget redraws on every CC message
        # cause severe lag (30-40 writes/redraws per poll tick at high knob speed).
        import platform as _plat_cc
        self._cc_refresh_interval = 0.06 if _plat_cc.machine() in ("armv7l", "aarch64") else 0.02
        self._cc_refresh_timer = None     # pending deferred-refresh timer handle
        self._cc_pending_section = None   # section that needs label redraw

        # WASD navigation accumulator: rapid keypresses build up a delta then
        # _apply_wasd_nav fires once per burst, calling _set_focus N times
        # synchronously so Textual batches all label updates into one render.
        self._wasd_hdelta: int = 0        # accumulated A/D column moves
        self._wasd_vdelta: int = 0        # accumulated W/S row moves
        self._wasd_timer = None           # pending navigation timer handle
        self._wasd_interval: float = 0.040 if _plat_cc.machine() in ("armv7l", "aarch64") else 0.016

        # Dirty tracking for _refresh_all_displays: stores the last string value
        # sent to each display widget. _update_display skips the .update() call
        # when the formatted value has not changed, avoiding unnecessary Textual
        # redraws and ANSI escape writes on every refresh cycle.
        self._display_cache: dict = {}

        # Widget references for live updates
        self.waveform_display       = None
        self.waveform_shape_display = None
        self.noise_display          = None
        self.partial_decay_display  = None
        self.octave_display         = None
        self.amp_display            = None
        self.master_volume_display  = None
        self.hpf_cutoff_display    = None
        self.hpf_resonance_display = None
        self.cutoff_display        = None
        self.resonance_display     = None
        self.key_tracking_display  = None
        self.filter_drive_display   = None
        self.filter_routing_display = None
        self.attack_display         = None
        self.decay_display          = None
        self.sustain_display        = None
        self.release_display        = None
        self.vel_depth_display      = None
        self.feg_attack_display  = None
        self.feg_decay_display   = None
        self.feg_sustain_display = None
        self.feg_release_display = None
        self.feg_amount_display  = None
        self.piano_tuning_displays = {}     # tuning row name → value widget
        # LFO displays
        self.lfo_rate_display    = None
        self.lfo_depth_display   = None
        self.lfo_shape_display   = None
        self.lfo_target_display  = None
        # Chorus displays
        self.chorus_rate_display   = None
        self.chorus_depth_display  = None
        self.chorus_mix_display    = None
        self.chorus_voices_display = None
        # FX Delay displays
        self.delay_time_display     = None
        self.delay_feedback_display = None
        self.delay_mix_display      = None
        # Arpeggio displays
        self.arp_mode_display    = None
        self.arp_bpm_display     = None
        self.arp_gate_display    = None
        self.arp_range_display   = None
        self.arp_enabled_display = None
        self.header                 = None
        self.current_note: Optional[int] = None

        # IDs of the section-header Labels, keyed by section name.
        # Populated in compose(); used to re-render the header on focus change.
        self._section_header_ids: dict = {}

        # ── VU Meter Visualizer ──────────────────────────────────────────────
        # Desktop-only pygame window showing real-time audio levels.
        # Launched via subprocess.Popen with DETACHED_PROCESS on Windows so it
        # is not grouped with the terminal and cannot be hidden by focus changes.
        # Level data is passed via OS shared memory (multiprocessing.SharedMemory).
        self._visualizer_process = None          # subprocess.Popen handle
        self._visualizer_shm = None              # SharedMemory block
        self._visualizer_feed_timer = None       # Textual timer handle
        self._vis_fullscreen = False             # mirrors fullscreen state in subprocess
        self._vis_note_queue     = collections.deque()   # thread-safe note buffer
        self._vis_note_write_ptr = 0                      # monotonic uint8 counter

        # ── MIDI Looper UI state ─────────────────────────────────────────────
        self._looper_visible    = False  # whether the overlay bar is shown
        self._looper_bars       = 2      # pre-set bar count (1/2/4/8)
        self._looper_poll_timer = None   # Textual timer for state polling
        self._looper_clear_ts   = 0.0   # wall-clock time of last clear (0=never)

    def _load_initial_params(self) -> dict:
        # Load parameters in order: preset → synth_state → defaults
        # Synth state takes priority (preserves parameter tweaks even after preset load)
        out = dict(DEFAULT_PARAMS)

        # First: load preset if one was previously selected
        last_file = self.config_manager.get_last_preset()
        if last_file:
            idx = self.preset_manager.find_index_by_filename(last_file)
            if idx >= 0:
                preset = self.preset_manager.get(idx)
                self._current_preset = preset
                self._preset_index = idx
                self._dirty = False
                out.update(self.preset_manager.extract_params(preset))

        # Second: overlay synth_state on top (preserves individual tweaks)
        state = self.config_manager.get_synth_state()
        if state:
            out.update({k: state[k] for k in PARAM_KEYS if k in state})
            # If we had a preset loaded, tweaks make it dirty
            if self._current_preset:
                self._dirty = True

        return out

    def _load_cc_mappings(self) -> dict:
        """Load MIDI CC to parameter mappings from midi/cc_mappings.json.

        Returns a dict mapping CC number → (parameter_name, min_val, max_val).
        If the file doesn't exist or fails to parse, returns empty dict.
        """
        cc_map = {}
        try:
            mappings_file = Path("midi/cc_mappings.json")
            if not mappings_file.exists():
                return cc_map

            with open(mappings_file, "r") as f:
                data = json.load(f)

            param_ranges = data.get("parameter_ranges", {})
            for mapping in data.get("mappings", []):
                cc = mapping.get("cc")
                param = mapping.get("parameter")
                if cc is not None and param:
                    range_info = param_ranges.get(param, {})
                    min_val = range_info.get("min", 0.0)
                    max_val = range_info.get("max", 1.0)
                    cc_map[cc] = (param, min_val, max_val)

            return cc_map
        except Exception as e:
            print(f"Warning: Failed to load cc_mappings.json: {e}")
            return cc_map

    def compose(self):
        self.header = HeaderWidget(
            title="S Y N T H   M O D E",
            #escondido para não criar conflito com o audio 
            #subtitle=self._get_status_text(),
            is_big=False,
        )
        yield self.header

        # ── PRESET BAR ───────────────────────────────────────────────
        yield Static(self._fmt_preset_bar(), id="preset-bar")

        with Vertical(id="synth-grid"):
            # ── ROW 1: OSCILLATOR · FILTER · ENVELOPE · LFO ─────────────
            with Horizontal(id="synth-container"):
                # ── OSCILLATOR ───────────────────────────────────────────
                with Vertical(id="oscillator-section"):
                    hdr = Label(self._section_top("OSCILLATOR", False), classes="section-label", id="hdr-oscillator")
                    self._section_header_ids["oscillator"] = "hdr-oscillator"
                    yield hdr
                    yield Label(self._row_label("Wave", ""), classes="control-label", id="lbl-oscillator-0")
                    self.waveform_display = Label(self._fmt_waveform(), classes="control-value", id="waveform-display")
                    yield self.waveform_display
                    yield Label(self._row_label("Shape", ""), classes="control-label", id="lbl-oscillator-shape")
                    self.waveform_shape_display = Label(self._fmt_waveform_shape(), classes="control-value", id="waveform-shape-display")
                    yield self.waveform_shape_display
                    yield Label(self._row_label("Noise", ""), classes="control-label", id="lbl-oscillator-1")
                    self.noise_display = Label(self._fmt_knob(self.noise_level, 0.0, 1.0, f"{int(self.noise_level * 100)}%"), classes="control-value", id="noise-display")
                    yield self.noise_display
                    if not self._IS_ARM:
                        for name in self._ALL_KNOBS:
                            yield Label(self._fmt_tine_label(name), classes="control-label",
                                        id=f"lbl-tine-{name.lower()}")
                            yield Label(self._fmt_tine_bar(name), classes="control-value",
                                        id=f"tine-{name.lower()}-bar")
                    yield Label(self._row_label("Octave", ""), classes="control-label", id="lbl-oscillator-2")
                    self.octave_display = Label(self._fmt_octave(), classes="control-value", id="octave-display")
                    yield self.octave_display
                    yield Label(self._row_label("Drive", ""), classes="control-label", id="lbl-oscillator-3")
                    self.filter_drive_display = Label(self._fmt_filter_drive(), classes="control-value", id="filter-drive-display")
                    yield self.filter_drive_display
                    yield Label(self._row_label("P.Decay", ""), classes="control-label", id="lbl-oscillator-4")
                    self.partial_decay_display = Label(self._fmt_knob(self.partial_decay, 0.0, 1.0, f"{int(self.partial_decay * 100)}%"), classes="control-value", id="partial-decay-display")
                    yield self.partial_decay_display
                    yield Label(self._section_bottom(), classes="section-bottom")

                # ── FILTER ───────────────────────────────────────────────
                with Vertical(id="filter-section"):
                    hdr = Label(self._section_top("FILTER", False), classes="section-label", id="hdr-filter")
                    self._section_header_ids["filter"] = "hdr-filter"
                    yield hdr
                    yield Label(self._row_label("HPF Cut", ""), classes="control-label", id="lbl-filter-0")
                    self.hpf_cutoff_display = Label(self._fmt_hpf_cutoff(), classes="control-value", id="hpf-cutoff-display")
                    yield self.hpf_cutoff_display
                    yield Label(self._row_label("HPF Pk", ""), classes="control-label", id="lbl-filter-1")
                    self.hpf_resonance_display = Label(self._fmt_hpf_resonance(), classes="control-value", id="hpf-resonance-display")
                    yield self.hpf_resonance_display
                    yield Label(self._row_label("LPF Cut", ""), classes="control-label", id="lbl-filter-2")
                    self.cutoff_display = Label(self._fmt_cutoff(), classes="control-value", id="cutoff-display")
                    yield self.cutoff_display
                    yield Label(self._row_label("LPF Pk", ""), classes="control-label", id="lbl-filter-3")
                    self.resonance_display = Label(self._fmt_resonance(), classes="control-value", id="resonance-display")
                    yield self.resonance_display
                    yield Label(self._row_label("Route", ""), classes="control-label", id="lbl-filter-4")
                    self.filter_routing_display = Label(self._fmt_filter_routing(), classes="control-value", id="filter-routing-display")
                    yield self.filter_routing_display
                    yield Label(self._row_label("KTrack", ""), classes="control-label", id="lbl-filter-5")
                    self.key_tracking_display = Label(self._fmt_key_tracking(), classes="control-value", id="key-tracking-display")
                    yield self.key_tracking_display
                    yield Label(self._section_bottom(), classes="section-bottom")

                # ── FILTER EG ────────────────────────────────────────────
                with Vertical(id="filter-eg-section"):
                    hdr = Label(self._section_top("FILTER EG", False), classes="section-label", id="hdr-filter-eg")
                    self._section_header_ids["filter_eg"] = "hdr-filter-eg"
                    yield hdr
                    yield Label(self._row_label("Attack", ""), classes="control-label", id="lbl-filter-eg-0")
                    self.feg_attack_display = Label(self._fmt_time(self.feg_attack), classes="control-value", id="feg-attack-display")
                    yield self.feg_attack_display
                    yield Label(self._row_label("Decay", ""), classes="control-label", id="lbl-filter-eg-1")
                    self.feg_decay_display = Label(self._fmt_time(self.feg_decay), classes="control-value", id="feg-decay-display")
                    yield self.feg_decay_display
                    yield Label(self._row_label("Sustain", ""), classes="control-label", id="lbl-filter-eg-2")
                    self.feg_sustain_display = Label(self._fmt_knob(self.feg_sustain, 0.0, 1.0, f"{int(self.feg_sustain * 100)}%"), classes="control-value", id="feg-sustain-display")
                    yield self.feg_sustain_display
                    yield Label(self._row_label("Release", ""), classes="control-label", id="lbl-filter-eg-3")
                    self.feg_release_display = Label(self._fmt_time(self.feg_release), classes="control-value", id="feg-release-display")
                    yield self.feg_release_display
                    yield Label(self._row_label("Amount", ""), classes="control-label", id="lbl-filter-eg-4")
                    self.feg_amount_display = Label(self._fmt_feg_amount(), classes="control-value", id="feg-amount-display")
                    yield self.feg_amount_display
                    if not self._IS_ARM:
                        for name in self._PIANO_TUNING_ROWS:
                            yield Label(self._row_label(name, ""), classes="control-label",
                                        id=f"lbl-piano-{name.lower()}")
                            self.piano_tuning_displays[name] = Label(
                                self._fmt_piano_tuning(name), classes="control-value",
                                id=f"value-piano-{name.lower()}")
                            yield self.piano_tuning_displays[name]
                    yield Label(self._section_bottom(), classes="section-bottom")

                # ── AMP EG ───────────────────────────────────────────────
                with Vertical(id="amp-eg-section"):
                    hdr = Label(self._section_top("AMP EG", False), classes="section-label", id="hdr-amp-eg")
                    self._section_header_ids["amp_eg"] = "hdr-amp-eg"
                    yield hdr
                    yield Label(self._row_label("Attack", ""), classes="control-label", id="lbl-amp-eg-0")
                    self.attack_display = Label(self._fmt_time(self.attack), classes="control-value", id="attack-display")
                    yield self.attack_display
                    yield Label(self._row_label("Decay", ""), classes="control-label", id="lbl-amp-eg-1")
                    self.decay_display = Label(self._fmt_time(self.decay), classes="control-value", id="decay-display")
                    yield self.decay_display
                    yield Label(self._row_label("Sustain", ""), classes="control-label", id="lbl-amp-eg-2")
                    self.sustain_display = Label(
                        self._fmt_knob(self.sustain, 0.0, 1.0, f"{int(self.sustain * 100)}%"),
                        classes="control-value", id="sustain-display")
                    yield self.sustain_display
                    yield Label(self._row_label("Release", ""), classes="control-label", id="lbl-amp-eg-3")
                    self.release_display = Label(self._fmt_time(self.release), classes="control-value", id="release-display")
                    yield self.release_display
                    yield Label(self._row_label("Vel", ""), classes="control-label", id="lbl-amp-eg-4")
                    self.vel_depth_display = Label(self._fmt_vel_depth(), classes="control-value", id="vel-depth-display")
                    yield self.vel_depth_display
                    yield Label(self._section_bottom(), classes="section-bottom")

                # ── VIDEO PLACEHOLDER ────────────────────────────────────
                with Vertical(id="video-section"):
                    yield Label(self._section_top("VIDEO", False), classes="section-label", id="hdr-video")
                    yield Label("", classes="video-art", id="video-art-1")
                    yield Label("", classes="video-art", id="video-art-2")
                    yield Label("", classes="video-art", id="video-art-3")
                    yield Label("", classes="video-art", id="video-art-4")
                    yield Label("", classes="video-art", id="video-art-5")
                    yield Label("", classes="video-art", id="video-art-6")
                    yield Label("", classes="video-art", id="video-art-7")
                    yield Label("", classes="video-art", id="video-art-8")
                    yield Label("", classes="video-art", id="video-art-9")
                    yield Label("", classes="video-art", id="video-art-10")
                    yield Label("", classes="video-art", id="video-art-11")
                    yield Label(self._section_bottom(), classes="section-bottom")

            # ── ROW 2: LFO · CHORUS · FX · ARPEGGIO · MIXER ────────────
            with Horizontal(id="synth-container-bottom"):

                # ── LFO ──────────────────────────────────────────────────
                with Vertical(id="lfo-section"):
                    hdr = Label(self._section_top("LFO", False), classes="section-label", id="hdr-lfo")
                    self._section_header_ids["lfo"] = "hdr-lfo"
                    yield hdr
                    yield Label(self._row_label("Rate", ""), classes="control-label", id="lbl-lfo-0")
                    self.lfo_rate_display = Label(self._fmt_lfo_rate(), classes="control-value", id="lfo-rate-display")
                    yield self.lfo_rate_display
                    yield Label(self._row_label("Depth", ""), classes="control-label", id="lbl-lfo-1")
                    self.lfo_depth_display = Label(self._fmt_knob(self.lfo_depth, 0.0, 1.0, f"{int(self.lfo_depth * 100)}%"), classes="control-value", id="lfo-depth-display")
                    yield self.lfo_depth_display
                    yield Label(self._row_sep(), classes="control-label")
                    yield Label(self._row_label("Shape", ""), classes="control-label", id="lbl-lfo-2")
                    self.lfo_shape_display = Label(self._fmt_lfo_shape(), classes="control-value", id="lfo-shape-display")
                    yield self.lfo_shape_display
                    yield Label(self._row_label("Target", ""), classes="control-label", id="lbl-lfo-3")
                    self.lfo_target_display = Label(self._fmt_lfo_target(), classes="control-value", id="lfo-target-display")
                    yield self.lfo_target_display
                    yield Label(self._section_bottom(), classes="section-bottom")

                # ── CHORUS ───────────────────────────────────────────────
                with Vertical(id="chorus-section"):
                    hdr = Label(self._section_top("CHORUS", False), classes="section-label", id="hdr-chorus")
                    self._section_header_ids["chorus"] = "hdr-chorus"
                    yield hdr
                    yield Label(self._row_label("Rate", ""), classes="control-label", id="lbl-chorus-0")
                    self.chorus_rate_display = Label(self._fmt_chorus_rate(), classes="control-value", id="chorus-rate-display")
                    yield self.chorus_rate_display
                    yield Label(self._row_label("Depth", ""), classes="control-label", id="lbl-chorus-1")
                    self.chorus_depth_display = Label(self._fmt_knob(self.chorus_depth, 0.0, 1.0, f"{int(self.chorus_depth * 100)}%"), classes="control-value", id="chorus-depth-display")
                    yield self.chorus_depth_display
                    yield Label(self._row_sep(), classes="control-label")
                    yield Label(self._row_label("Mix", ""), classes="control-label", id="lbl-chorus-2")
                    self.chorus_mix_display = Label(self._fmt_knob(self.chorus_mix, 0.0, 1.0, f"{int(self.chorus_mix * 100)}%"), classes="control-value", id="chorus-mix-display")
                    yield self.chorus_mix_display
                    yield Label(self._row_label("Voices", ""), classes="control-label", id="lbl-chorus-3")
                    self.chorus_voices_display = Label(self._fmt_chorus_voices(), classes="control-value", id="chorus-voices-display")
                    yield self.chorus_voices_display
                    yield Label(self._section_bottom(), classes="section-bottom")

                # ── FX ───────────────────────────────────────────────────
                with Vertical(id="fx-section"):
                    hdr = Label(self._section_top("FX", False), classes="section-label", id="hdr-fx")
                    self._section_header_ids["fx"] = "hdr-fx"
                    yield hdr
                    yield Label(self._row_label("Delay Time", ""), classes="control-label", id="lbl-fx-0")
                    self.delay_time_display = Label(self._fmt_delay_time(), classes="control-value", id="delay-time-display")
                    yield self.delay_time_display
                    yield Label(self._row_label("Delay Fdbk", ""), classes="control-label", id="lbl-fx-1")
                    self.delay_feedback_display = Label(self._fmt_knob(self.delay_feedback, 0.0, 0.9, f"{int(self.delay_feedback * 100)}%"), classes="control-value", id="delay-feedback-display")
                    yield self.delay_feedback_display
                    yield Label(self._row_sep(), classes="control-label")
                    yield Label(self._row_label("Delay Mix", ""), classes="control-label", id="lbl-fx-2")
                    self.delay_mix_display = Label(self._fmt_knob(self.delay_mix, 0.0, 1.0, f"{int(self.delay_mix * 100)}%"), classes="control-value", id="delay-mix-display")
                    yield self.delay_mix_display
                    yield Label(self._row_label("Rev Size", ""), classes="control-label", id="lbl-fx-3")
                    yield Label(self._fmt_disabled_param("future"), classes="control-value")
                    yield Label(self._section_bottom(), classes="section-bottom")

                # ── ARPEGGIO ─────────────────────────────────────────────
                with Vertical(id="arpeggio-section"):
                    hdr = Label(self._section_top("ARPEGGIO", False), classes="section-label", id="hdr-arpeggio")
                    self._section_header_ids["arpeggio"] = "hdr-arpeggio"
                    yield hdr
                    yield Label(self._row_label("Mode", ""), classes="control-label", id="lbl-arpeggio-0")
                    self.arp_mode_display = Label(self._fmt_arp_mode(), classes="control-value", id="arp-mode-display")
                    yield self.arp_mode_display
                    yield Label(self._row_label("BPM", ""), classes="control-label", id="lbl-arpeggio-1")
                    self.arp_bpm_display = Label(self._fmt_knob(self.arp_bpm, 50.0, 300.0, f"{int(self.arp_bpm)} BPM"), classes="control-value", id="arp-bpm-display")
                    yield self.arp_bpm_display
                    yield Label(self._row_sep(), classes="control-label")
                    yield Label(self._row_label("Gate", ""), classes="control-label", id="lbl-arpeggio-2")
                    self.arp_gate_display = Label(self._fmt_knob(self.arp_gate, 0.05, 1.0, f"{int(self.arp_gate * 100)}%"), classes="control-value", id="arp-gate-display")
                    yield self.arp_gate_display
                    yield Label(self._row_label("Range", ""), classes="control-label", id="lbl-arpeggio-3")
                    self.arp_range_display = Label(self._fmt_arp_range(), classes="control-value", id="arp-range-display")
                    yield self.arp_range_display
                    yield Label(self._row_label("ON/OFF", ""), classes="control-label", id="lbl-arpeggio-4")
                    self.arp_enabled_display = Label(self._fmt_bool_toggle(self.arp_enabled, "ARP ON", "ARP OFF"), classes="control-value", id="arp-enabled-display")
                    yield self.arp_enabled_display
                    yield Label(self._section_bottom(), classes="section-bottom")

                # ── MIXER ────────────────────────────────────────────────
                with Vertical(id="mixer-section"):
                    hdr = Label(self._section_top("MIXER", False), classes="section-label", id="hdr-mixer")
                    self._section_header_ids["mixer"] = "hdr-mixer"
                    yield hdr

                    # Voice Type (top)
                    yield Label(self._row_label("Voice Type", ""), classes="control-label", id="lbl-mixer-0")
                    self.voice_type_display = Label(
                        self._fmt_voice_type(),
                        classes="control-value", id="voice-type-display")
                    yield self.voice_type_display
                    yield Label(self._row_sep(), classes="control-label")

                    # Amp (middle)
                    yield Label(self._row_label("Amp", ""), classes="control-label", id="lbl-mixer-1")
                    self.amp_display = Label(
                        self._fmt_knob(self.amp_level, 0.0, 1.0, f"{int(self.amp_level * 100)}%"),
                        classes="control-value", id="amp-display")
                    yield self.amp_display
                    yield Label(self._row_sep(), classes="control-label")

                    # Master Vol (bottom)
                    yield Label(self._row_label("Master Vol", ""), classes="control-label", id="lbl-mixer-2")
                    self.master_volume_display = Label(
                        self._fmt_knob(self.master_volume, 0.0, 1.0, f"{int(self.master_volume * 100)}%"),
                        classes="control-value", id="master-volume-display")
                    yield self.master_volume_display
                    yield Label(self._section_bottom(), classes="section-bottom")

        # ── LOOPER BAR (hidden until user presses L) ─────────────────────────
        yield Static(self._fmt_looper_bar(), id="looper-bar", markup=True)

    # ── Lifecycle ────────────────────────────────────────────────

    def on_mount(self):
        self._poll_timer = None
        self.focus()
        # Hide the looper bar until the user presses L.
        # Done here programmatically because Textual's CSS display:none is not
        # guaranteed to apply before the first render on all versions.
        try:
            self.query_one("#looper-bar").display = False
        except Exception:
            pass
        self._sync_tine_rows()
        # The two rows of sections share the height equally. On a short screen the
        # top row keeps the lines it needs and the bottom row, which needs fewer,
        # starts lower. The ARM screen is left as it is.
        if not self._IS_ARM:
            self.query_one("#synth-container").styles.min_height = self._TOP_ROW_LINES
        self._register_midi_callbacks()
        # 10ms poll on all platforms. uvloop makes the asyncio wake cheap enough
        # that the original ARM GIL-contention concern no longer applies.
        import platform as _plat
        _poll_interval = 0.01
        self._poll_timer = self.set_interval(_poll_interval, self._poll_midi)
        self._push_params_to_engine()
        self._update_preset_ui()
        self._register_gamepad_callbacks()

    def on_unmount(self):
        """Save state when switching away — do NOT close the shared engine."""
        self._autosave_state()
        self._stop_visualizer()

    def on_key(self, event) -> None:
        """Handle bar-count selection for the looper and fullscreen visualizer lock."""
        # Bar count shortcuts: 1/2/4/8 set loop length when looper is visible.
        if self._looper_visible and event.key in ('1', '2', '4', '8'):
            bars = int(event.key)
            self._looper_bars = bars
            self.synth_engine.looper_set_bars(bars)
            self._update_looper_bar()
            event.stop()
            return
        # Block all keys except visualizer controls while visualizer is fullscreen.
        if self._vis_fullscreen:
            if event.key not in ('v', 'f', 'tab', 'shift+tab'):
                event.prevent_default()
                event.stop()

    def _register_midi_callbacks(self):
        """Register MIDI callbacks with the MIDI handler."""
        self.midi_handler.set_callbacks(
            note_on=self._on_note_on,
            note_off=self._on_note_off,
            pitch_bend=self._on_pitch_bend,
            control_change=self._on_control_change,
        )

    def on_mode_pause(self):
        """Called by MainScreen when hiding this mode (widget caching).

        Stops the MIDI poll timer and clears callbacks so no events are
        processed while the mode is not visible.  State is auto-saved.
        """
        self._autosave_state()
        self.midi_handler.set_callbacks(
            note_on=None, note_off=None, pitch_bend=None, control_change=None,
        )
        # The pedal's release will not reach a hidden mode, so lift it now
        self.synth_engine.sustain_pedal_change(False)
        if self._poll_timer is not None:
            self._poll_timer.stop()
            self._poll_timer = None
        if self._visualizer_feed_timer is not None:
            self._visualizer_feed_timer.stop()
            self._visualizer_feed_timer = None
        if self._looper_poll_timer is not None:
            self._looper_poll_timer.stop()
            self._looper_poll_timer = None
        gp = self.gamepad_handler
        if gp is not None:
            gp.clear_callbacks()

    def on_mode_resume(self):
        """Called by MainScreen when showing this cached mode again.

        Re-registers MIDI callbacks, restarts the poll timer, and refreshes
        the engine and UI state so everything is in sync after returning.
        Config uses push_screen (not _switch_mode), so on_mode_pause is never
        called before this. Guard both timers against duplicate creation.
        """
        self.focus()
        self._register_midi_callbacks()
        # Stop any existing poll timer before creating a new one.
        # Config opens via push_screen so on_mode_pause is skipped, leaving the
        # old timer running. Without this guard, returning from config creates a
        # second timer and doubles the MIDI polling rate.
        if self._poll_timer is not None:
            self._poll_timer.stop()
            self._poll_timer = None
        self._poll_timer = self.set_interval(0.01, self._poll_midi)
        # Guard visualizer feed timer the same way: if it is already running
        # (push_screen path), leave it as-is. Only start it if it was previously
        # stopped by a genuine on_mode_pause from a normal mode switch.
        if self._visualizer_process is not None and self._visualizer_feed_timer is None:
            self._visualizer_feed_timer = self.set_interval(1 / 30, self._feed_visualizer_levels)
        # Restart looper poll timer only if it was stopped by on_mode_pause.
        if self._looper_visible and self._looper_poll_timer is None:
            self._looper_poll_timer = self.set_interval(1 / 8, self._update_looper_bar)
        self._push_params_to_engine()
        self._update_preset_ui()
        self._register_gamepad_callbacks()

    # ── Gamepad callbacks ───────────────────────────────────────────

    def _register_gamepad_callbacks(self):
        """Register per-mode gamepad callbacks for synth control."""
        from gamepad.actions import GP
        gp = self.gamepad_handler
        if gp is None:
            return
        gp.clear_callbacks()
        # D-pad navigation: nav_left/right/up/down already handle both focus
        # and non-focus modes internally (preset switch vs param nav).
        gp.set_button_callback(GP.DPAD_UP,    self.action_nav_up)
        gp.set_button_callback(GP.DPAD_DOWN,  self.action_nav_down)
        gp.set_button_callback(GP.DPAD_LEFT,  self.action_nav_left)
        gp.set_button_callback(GP.DPAD_RIGHT, self.action_nav_right)
        # LB/RB: explicit preset prev/next (always, regardless of focus state)
        gp.set_button_callback(GP.LB,         self.action_preset_prev)
        gp.set_button_callback(GP.RB,         self.action_preset_next)
        # A = enter/exit focus mode; B = escape (unfocus)
        gp.set_button_callback(GP.CONFIRM,    self.action_nav_enter)
        gp.set_button_callback(GP.BACK,       self.action_nav_escape)
        # X = panic all notes off; Y = randomize focused param
        gp.set_button_callback(GP.ACTION_1,   self.action_panic)
        gp.set_button_callback(GP.ACTION_2,   self.action_randomize_focused)
        # LT/RT: decrease/increase the focused parameter (analog triggers)
        gp.set_axis_callback(GP.LT, self._gp_lt)
        gp.set_axis_callback(GP.RT, self._gp_rt)
        # RB+A combo: open preset browser
        gp.set_combo_callback((GP.RB, GP.CONFIRM), self.action_open_preset_browser)
        # LB+Y combo: randomize all parameters
        gp.set_combo_callback((GP.LB, GP.ACTION_2), self.action_randomize)

    def _gp_lt(self, value: float):
        """LT trigger: decrease focused parameter when pushed past dead zone."""
        if value > 0.3:
            self.action_param_down()

    def _gp_rt(self, value: float):
        """RT trigger: increase focused parameter when pushed past dead zone."""
        if value > 0.3:
            self.action_param_up()

    # ── Notifications (debounced to prevent stacking) ──────────────

    def _show_notification(self, message: str, severity: str = "information", timeout: float = 2.0):
        """Show a message in the header subtitle, then restore normal subtitle after timeout.
        Debounced to 150ms so rapid calls don't flicker. No toast popups — they consume
        rendering resources and interrupt the audio thread indirectly via Textual redraws."""
        now = time.time()
        if now - self._last_notification_time >= 0.15:
            self._last_notification_time = now
            if self.header:
                self.header.update_subtitle(message)
                self.set_timer(timeout, self._update_preset_ui)

    # ── MIDI plumbing ────────────────────────────────────────────

    def _poll_midi(self):
        if self.midi_handler.is_device_open():
            self.midi_handler.poll_messages()

    def _on_note_on(self, note: int, velocity: int):
        self.current_note = note
        self.synth_engine.note_on(note, velocity)
        if self._visualizer_shm is not None:
            self._vis_note_queue.append((note, velocity, 0))  # type 0 = note-on
        if self.header:
            note_names = ['C', 'C#', 'D', 'D#', 'E', 'F', 'F#', 'G', 'G#', 'A', 'A#', 'B']
            oct_ = (note // 12) - 1
            name = note_names[note % 12]
            self.header.update_subtitle(
                f"🎵 Playing: {name}{oct_} (MIDI {note}) • Vel: {velocity}"
            )

    def _on_note_off(self, note: int, velocity: int = 0):
        self.synth_engine.note_off(note, velocity)
        if self._visualizer_shm is not None:
            self._vis_note_queue.append((note, 0, 1))  # type 1 = note-off
        if self.current_note == note:
            self.current_note = None
            self._update_preset_ui()

    def _on_pitch_bend(self, value: int):
        self.synth_engine.pitch_bend_change(value)

    def _on_control_change(self, controller: int, value: int):
        """Handle MIDI CC messages via the cc_mappings configuration.

        Special case: CC 75 in focus mode controls the focused parameter instead of sine_mix.
        For other CC values: 0-127 is mapped to parameter ranges with log scaling for frequencies.
        """
        # CC 64 is the sustain pedal: down from 64 up, as MIDI defines it
        if controller == 64:
            self.synth_engine.sustain_pedal_change(value >= 64)
            return

        # Special case: CC 75 in focus mode controls the currently focused parameter
        if controller == 75 and self._focused():
            param_label = self._params_of(self._focus_section)[self._focus_param] if self._focus_section else None
            if param_label:
                # Look up metadata with section context first (for parameters like "Depth" that appear in multiple sections)
                # Fall back to parameter label alone if section-specific entry not found
                metadata = self._PARAM_METADATA.get((self._focus_section, param_label)) or self._PARAM_METADATA.get(param_label)
                if metadata is not None:  # Skip None metadata (unhandled discrete types)
                    cc_normalized = value / 127.0
                    param_name = None
                    param_value = None

                    # Handle discrete list: map CC 0-127 to list index
                    if metadata[0] == "DISCRETE_LIST":
                        values_list = metadata[1]
                        param_name = metadata[2]
                        index = min(len(values_list) - 1, int(cc_normalized * len(values_list)))
                        param_value = values_list[index]

                    # Handle discrete range: map CC 0-127 to min-max range
                    elif metadata[0] == "DISCRETE_RANGE":
                        min_val = metadata[1]
                        max_val = metadata[2]
                        param_name = metadata[3]
                        param_value = int(round(min_val + cc_normalized * (max_val - min_val)))
                        param_value = max(min_val, min(max_val, param_value))

                    # Handle continuous parameters
                    elif len(metadata) == 4 and isinstance(metadata[0], str):
                        param_name, min_val, max_val, is_log = metadata
                        # Logarithmic or linear scaling
                        if is_log:
                            log_min = math.log(min_val)
                            log_max = math.log(max_val)
                            param_value = math.exp(log_min + cc_normalized * (log_max - log_min))
                        else:
                            param_value = min_val + cc_normalized * (max_val - min_val)

                    # Immediate: update audio engine state (no UI redraw yet).
                    # The deferred refresh below will update all displays once
                    # knob activity settles, avoiding repeated full redraws.
                    if param_name is not None and param_value is not None:
                        if param_name == "hpf_cutoff" and self._tine_active():
                            param_value = min(param_value, TINE_HPF_MAX)
                        setattr(self, param_name, param_value)
                        self._push_params_to_engine()
                        self._cc_pending_section = self._focus_section
                        self._schedule_cc_ui_refresh()
            return  # Done with focus mode CC 75

        # Normal CC mapping from cc_mappings.json
        if controller not in self._cc_mappings:
            return

        param_name, min_val, max_val = self._cc_mappings[controller]
        cc_normalized = value / 127.0  # Normalize CC value to 0-1 range

        # Logarithmic scaling for frequency parameters (cutoff, hpf_cutoff, lfo_freq)
        if param_name in ("cutoff", "hpf_cutoff", "lfo_freq"):
            # Log scale: min_val and max_val are in Hz
            log_min = math.log(min_val)
            log_max = math.log(max_val)
            param_value = math.exp(log_min + cc_normalized * (log_max - log_min))
        else:
            # Linear scale for all other parameters
            param_value = min_val + cc_normalized * (max_val - min_val)

        if self._tine_active():
            if param_name in TINE_FIXED:
                return
            if param_name == "hpf_cutoff":
                param_value = min(param_value, TINE_HPF_MAX)

        # Immediate: update audio engine state only; UI refresh is deferred.
        setattr(self, param_name, param_value)
        self._push_params_to_engine()
        self._schedule_cc_ui_refresh()

        # CC 1 (modulation) also historically updates the synth_engine directly
        # Keep this for backward compatibility with existing modulation handling
        if controller == 1:
            self.synth_engine.modulation_change(value)

    def _schedule_cc_ui_refresh(self):
        """Cancel any pending deferred CC refresh and schedule a new one.

        This is the debounce mechanism: rapid CC messages (e.g. a fast knob
        sweep) all update the audio engine immediately, but the expensive UI
        redraw and disk save only fire once, after the knob stops moving.
        """
        if self._cc_refresh_timer is not None:
            self._cc_refresh_timer.stop()
        self._cc_refresh_timer = self.set_timer(
            self._cc_refresh_interval, self._deferred_cc_ui_refresh
        )

    def _deferred_cc_ui_refresh(self):
        """Perform the UI redraw and disk save that was deferred during CC input."""
        self._cc_refresh_timer = None
        self._refresh_all_displays()
        if self._cc_pending_section is not None:
            self._redraw_param_labels(self._cc_pending_section)
            self._cc_pending_section = None
        self._mark_dirty()
        self._autosave_state()

    # ── Focus / navigation ────────────────────────────────────────

    def _focused(self) -> bool:
        return self._focus_section is not None

    def _set_focus(self, section: Optional[str], param: int = 0):
        old_sec = self._focus_section
        if section is not None and not self._params_of(section):
            section, param = "oscillator", 0     # every row there is held still
        # Save focus position when exiting focus mode (section=None from previously focused)
        if old_sec is not None and section is None:
            self._last_focus_section = old_sec
            self._last_focus_param = self._focus_param
            # Cancel any pending WASD timer so stale moves do not fire after exit
            if self._wasd_timer is not None:
                self._wasd_timer.stop()
                self._wasd_timer = None
            self._wasd_hdelta = 0
            self._wasd_vdelta = 0
        self._focus_section = section
        # Clamp param index to valid range for the new section
        if section is not None:
            n = len(self._params_of(section))
            param = min(param, n - 1) if n > 0 else 0
        self._focus_param   = param
        rows = self._params_of(section)
        self._focus_name    = rows[param] if param < len(rows) else None
        # Redraw affected section headers
        for sec in set(filter(None, [old_sec, section])):
            self._redraw_section_header(sec)
        # Redraw param labels for old and new sections
        if old_sec:
            self._redraw_param_labels(old_sec)
        if section:
            self._redraw_param_labels(section)
        self._redraw_help_bar()

    def _redraw_section_header(self, section: str):
        wid_id = self._section_header_ids.get(section)
        if not wid_id:
            return
        try:
            lbl = self.query_one(f"#{wid_id}", Label)
            title = section.replace("_", " ").upper()
            if section == "filter_eg" and self._piano_active():
                title = "TUNING"
            lbl.update(self._section_top(title, self._focus_section == section))
        except Exception:
            pass

    def _redraw_param_labels(self, section: str):
        """Re-render every param-row label in section with focus highlight."""
        for idx, name in enumerate(self._params_of(section)):
            try:
                lbl = self.query_one(f"#{self._row_label_id(section, name)}", Label)
                active = (self._focus_section == section and self._focus_param == idx)
                if name in self._ALL_KNOBS:
                    lbl.update(self._fmt_tine_label(name, active=active))
                else:
                    lbl.update(self._row_label(self._row_text(section, name), "",
                                               active=active))
            except Exception:
                pass

    def _tine_active(self) -> bool:
        return self.waveform in ("tine", "piano_string") and not self._IS_ARM

    def _piano_active(self) -> bool:
        return self.waveform == "piano_string" and not self._IS_ARM

    def _knobs(self) -> dict:
        """The oscillator knobs of the waveform now chosen: row name → parameter."""
        return self._PIANO_KNOBS if self.waveform == "piano_string" else self._TINE_KNOBS

    def _params_of(self, section: Optional[str]) -> list:
        """The rows of a section that can be selected, top to bottom."""
        rows = self._SECTION_PARAMS.get(section, [])
        if not self._tine_active():
            return rows
        if section == "oscillator":
            return self._PIANO_OSCILLATOR_PARAMS if self.waveform == "piano_string" else self._TINE_OSCILLATOR_PARAMS
        if section == "filter_eg" and self._piano_active():
            return list(self._PIANO_TUNING_ROWS)
        locked = self._TINE_LOCKED.get(section, {})
        return [name for name in rows if name not in locked]

    def _row_text(self, section: str, name: str) -> str:
        """What a row is called on screen."""
        if section == "amp_eg" and name == "Release" and self._tine_active():
            return "Damper"
        return name

    def _row_label_id(self, section: str, name: str) -> str:
        if name in self._ALL_KNOBS:
            return f"lbl-tine-{name.lower()}"
        if name in self._PIANO_TUNING_ROWS:
            return f"lbl-piano-{name.lower()}"
        # Other rows are numbered by their place in the section's usual list
        return f"lbl-{section.replace('_', '-')}-{self._SECTION_PARAMS[section].index(name)}"

    def _sync_tine_rows(self) -> None:
        """Show the controls that belong to the current waveform."""
        if self._IS_ARM:
            return
        tine = self._tine_active()
        shown_knobs = self._knobs()
        usual = ["#lbl-oscillator-1", "#noise-display",
                 "#lbl-oscillator-shape", "#waveform-shape-display"]
        found = False
        for selector in usual:
            for widget in self.query(selector):
                found = True
                widget.display = not tine
        for name in self._ALL_KNOBS:
            for selector in (f"#lbl-tine-{name.lower()}", f"#tine-{name.lower()}-bar"):
                for widget in self.query(selector):
                    found = True
                    widget.display = tine and name in shown_knobs
        if not found:
            return
        piano = self._piano_active()
        for index, name in enumerate(self._SECTION_PARAMS["filter_eg"]):
            row = self._TINE_LOCKED["filter_eg"][name][1].replace("_", "-")
            for selector in (f"#lbl-filter-eg-{index}", f"#{row}"):
                for widget in self.query(selector):
                    widget.display = not piano
        for name in self._PIANO_TUNING_ROWS:
            for selector in (f"#lbl-piano-{name.lower()}", f"#value-piano-{name.lower()}"):
                for widget in self.query(selector):
                    widget.display = piano
        self._redraw_section_header("filter_eg")
        # The values and the dimming depend on the waveform
        self._display_cache.clear()
        with self._as_heard():
            self._refresh_values()
        self._paint_locked_rows()
        self._keep_focus_on_a_row()

    def _paint_locked_rows(self) -> None:
        """Dim and mark the rows the waveform holds still, and restore the others."""
        tine = self._tine_active()
        for section, rows in self._TINE_LOCKED.items():
            self._redraw_param_labels(section)
            for name, (title, display) in rows.items():
                for label in self.query(f"#{self._row_label_id(section, name)}"):
                    if tine:
                        label.update(self._row_label(title, "[dim]fixed[/dim]"))
                    elif not (self._focus_section == section
                              and self._params_of(section)[self._focus_param] == name):
                        label.update(self._row_label(title, ""))
                widget = getattr(self, display, None)
                if widget:
                    widget.styles.text_opacity = self._TINE_DIMMED if tine else 1.0

    def _keep_focus_on_a_row(self) -> None:
        """After the rows change, stay on the same one or move to one that exists."""
        section = self._focus_section
        if section is None:
            return
        rows = self._params_of(section)
        if not rows:
            self._set_focus("oscillator", 0)
            return
        index = (rows.index(self._focus_name) if self._focus_name in rows
                 else min(self._focus_param, len(rows) - 1))
        self._set_focus(section, index)

    @contextlib.contextmanager
    def _as_heard(self):
        """Show settings as the engine plays them, leaving the stored ones as they are."""
        if not self._tine_active():
            yield
            return
        heard = dict(TINE_FIXED, hpf_cutoff=min(self.hpf_cutoff, TINE_HPF_MAX))
        stored = {name: getattr(self, name) for name in heard}
        for name, value in heard.items():
            setattr(self, name, value)
        try:
            yield
        finally:
            for name, value in stored.items():
                setattr(self, name, value)

    def _redraw_help_bar(self):
        """No-op: help bar is now managed by MainScreen."""
        pass

    def _grid_pos(self, section: str) -> tuple[int, int]:
        for r, row in enumerate(_SECTION_GRID):
            if section in row:
                return r, row.index(section)
        return 0, 0

    def action_nav_left(self):
        if not self._focused():
            self.action_preset_prev()
            return
        r, c = self._grid_pos(self._focus_section)
        # Skip sections with no parameters
        nc = (c - 1) % len(_SECTION_GRID[r])
        steps = 0
        while steps < len(_SECTION_GRID[r]):
            sec = _SECTION_GRID[r][nc]
            if self._params_of(sec):
                break
            nc = (nc - 1) % len(_SECTION_GRID[r])
            steps += 1
        self._set_focus(_SECTION_GRID[r][nc], self._focus_param)

    def action_nav_right(self):
        if not self._focused():
            self.action_preset_next()
            return
        r, c = self._grid_pos(self._focus_section)
        # Skip sections with no parameters
        nc = (c + 1) % len(_SECTION_GRID[r])
        steps = 0
        while steps < len(_SECTION_GRID[r]):
            sec = _SECTION_GRID[r][nc]
            if self._params_of(sec):
                break
            nc = (nc + 1) % len(_SECTION_GRID[r])
            steps += 1
        self._set_focus(_SECTION_GRID[r][nc], self._focus_param)

    def action_nav_up(self):
        if not self._focused():
            self.action_adjust_volume("up")
            return
        params = self._params_of(self._focus_section)
        if not params:
            return
        if self._focus_param > 0:
            # Move up within section
            self._set_focus(self._focus_section, self._focus_param - 1)
        else:
            # At top of section — jump to row above (same column), last param
            r, c = self._grid_pos(self._focus_section)
            nr = (r - 1) % len(_SECTION_GRID)
            c = min(c, len(_SECTION_GRID[nr]) - 1)
            new_sec = _SECTION_GRID[nr][c]
            # Skip if this section has no parameters
            if not self._params_of(new_sec):
                # Try left in the same row
                for offset in range(1, len(_SECTION_GRID[nr])):
                    try_c = (c - offset) % len(_SECTION_GRID[nr])
                    try_sec = _SECTION_GRID[nr][try_c]
                    if self._params_of(try_sec):
                        new_sec = try_sec
                        c = try_c
                        break
            new_params = self._params_of(new_sec)
            self._set_focus(new_sec, max(0, len(new_params) - 1))

    def action_nav_down(self):
        if not self._focused():
            self.action_adjust_volume("down")
            return
        params = self._params_of(self._focus_section)
        if not params:
            return
        if self._focus_param < len(params) - 1:
            # Move down within section
            self._set_focus(self._focus_section, self._focus_param + 1)
        else:
            # At bottom of section — jump to row below (same column), first param
            r, c = self._grid_pos(self._focus_section)
            nr = (r + 1) % len(_SECTION_GRID)
            c = min(c, len(_SECTION_GRID[nr]) - 1)
            new_sec = _SECTION_GRID[nr][c]
            # Skip if this section has no parameters
            if not self._params_of(new_sec):
                # Try left in the same row
                for offset in range(1, len(_SECTION_GRID[nr])):
                    try_c = (c - offset) % len(_SECTION_GRID[nr])
                    try_sec = _SECTION_GRID[nr][try_c]
                    if self._params_of(try_sec):
                        new_sec = try_sec
                        c = try_c
                        break
            self._set_focus(new_sec, 0)

    def action_nav_escape(self):
        if self._focused():
            self._set_focus(None)
        else:
            self.screen.action_go_back()

    def action_nav_enter(self):
        """Enter focus, restoring last accessed parameter, or exit focus if already in it."""
        if self._focused():
            self._set_focus(None)
        else:
            # Restore last accessed parameter if available
            if self._last_focus_section is not None:
                self._set_focus(self._last_focus_section, self._last_focus_param)
            else:
                # First entry: start at first section, first parameter
                self._set_focus(_SECTION_GRID[0][0], 0)

    # ── WASD — focus-only navigation with input coalescing ────────────────
    # Rapid keypresses accumulate into _wasd_hdelta/_wasd_vdelta.
    # _apply_wasd_nav fires once per burst and calls the nav actions
    # synchronously so Textual batches all _redraw_param_labels calls
    # into a single render pass instead of one render per keypress.

    def action_focus_nav_up(self):
        """W — move highlight up within focused section (focus mode only)."""
        if self._focused():
            self._wasd_vdelta -= 1
            self._schedule_wasd_nav()

    def action_focus_nav_down(self):
        """S — move highlight down within focused section (focus mode only)."""
        if self._focused():
            self._wasd_vdelta += 1
            self._schedule_wasd_nav()

    def action_focus_nav_left(self):
        """A — move to section on the left (focus mode only)."""
        if self._focused():
            self._wasd_hdelta -= 1
            self._schedule_wasd_nav()

    def action_focus_nav_right(self):
        """D — move to section on the right (focus mode only)."""
        if self._focused():
            self._wasd_hdelta += 1
            self._schedule_wasd_nav()

    def _schedule_wasd_nav(self) -> None:
        """Cancel any pending WASD timer and reschedule it."""
        if self._wasd_timer is not None:
            self._wasd_timer.stop()
        self._wasd_timer = self.set_timer(self._wasd_interval, self._apply_wasd_nav)

    def _apply_wasd_nav(self) -> None:
        """Apply all accumulated WASD moves as a single synchronous burst.

        Because all calls to action_nav_* happen in the same event-loop tick
        (this timer callback), Textual coalesces the resulting widget dirty marks
        into one render frame instead of one render per keypress.
        """
        self._wasd_timer = None
        h = self._wasd_hdelta
        v = self._wasd_vdelta
        self._wasd_hdelta = 0
        self._wasd_vdelta = 0
        # Guard: if focus mode was exited in the 40ms window before this timer
        # fired, discard the accumulated input. Without this guard, action_nav_*
        # when unfocused would call action_preset_next/prev or action_adjust_volume,
        # causing unexpected preset loads or volume changes mid-play.
        if not self._focused():
            return
        for _ in range(abs(h)):
            if h > 0:
                self.action_nav_right()
            else:
                self.action_nav_left()
        for _ in range(abs(v)):
            if v > 0:
                self.action_nav_down()
            else:
                self.action_nav_up()

    # ── Q / E  →  param_down / param_up (focus mode) ─────────────
    # Legacy unfocused fallback: Q = octave down, E = cutoff up.
    # In focus mode both keys adjust the highlighted parameter instead.

    def action_adjust_focused(self, direction: str = "up"):
        """Alt+Left/Right — adjust the currently focused parameter."""
        if self._focused():
            self._adjust_focused_param(direction)

    def action_param_up(self):
        """E — increase focused param in focus mode; cutoff up in legacy mode."""
        if self._focused():
            self._adjust_focused_param("up")
        else:
            self._do_adjust_cutoff("up")

    def action_param_down(self):
        """Q — decrease focused param in focus mode; octave down in legacy mode."""
        if self._focused():
            self._adjust_focused_param("down")
        else:
            self._do_adjust_octave("down")

    def _calc_focus_adjustment_acceleration(self) -> float:
        """Calculate exponential acceleration multiplier for focus-mode parameter adjustments.

        Acceleration curve:
        - 0-1000ms: 1.0× (very long dead zone — protects all normal interactions)
        - 1000ms+: multiplier = 1.0 + ((hold_time - 1000ms) / 2500ms)^1.5
        - Capped at 2.0× max (minimal acceleration)

        Resets when switching to a different parameter.
        """
        import time

        # Identify current parameter
        param_id = f"{self._focus_section}:{self._focus_param}"

        # Check if we switched parameters
        if param_id != self._focus_adjust_last_param_id:
            self._focus_adjust_start_time = None  # Reset timer
            self._focus_adjust_last_param_id = param_id

        # Initialize timer on first adjustment
        if self._focus_adjust_start_time is None:
            self._focus_adjust_start_time = time.time()
            return 1.0

        # Calculate hold time in milliseconds
        hold_time_ms = (time.time() - self._focus_adjust_start_time) * 1000

        # Dead zone: no acceleration for first 1000ms (protects normal tapping and adjustments)
        if hold_time_ms < 1000:
            return 1.0

        # Acceleration phase: extremely gentle curve with very long time constant
        accel_elapsed = hold_time_ms - 1000  # Time since acceleration started
        multiplier = 1.0 + ((accel_elapsed / 2500.0) ** 1.5)  # Extremely slow ramp: 2500ms time constant

        return min(multiplier, 2.0)  # Cap at 2.0× maximum (minimal acceleration)

    def _adjust_focused_param(self, direction: str):
        """Dispatch to the correct adjustment action for the focused param.
        Calls _do_* helpers that bypass the focus guard on action methods."""
        sec   = self._focus_section
        pidx  = self._focus_param
        params = self._params_of(sec)
        if not params or pidx >= len(params):
            return
        name = params[pidx]

        # Calculate and store acceleration multiplier for this adjustment
        self._focus_accel_mult = self._calc_focus_adjustment_acceleration()

        # OSC
        if sec == "oscillator":
            if name == "Wave":
                self._do_toggle_waveform("forward" if direction == "up" else "backward")
            elif name == "Noise":
                self._do_adjust_noise_level(direction)
            elif name == "Octave":
                self._do_adjust_octave(direction)
            elif name == "Drive":
                self._do_adjust_filter_drive(direction)
            elif name == "P.Decay":
                self._do_adjust_partial_decay(direction)
            elif name in self._ALL_KNOBS:
                self._do_adjust_tine_knob(name, direction)
        # FILTER
        elif sec == "filter":
            if name == "HPF Cut":   self._do_adjust_hpf_cutoff(direction)
            elif name == "HPF Pk":  self._do_adjust_hpf_resonance(direction)
            elif name == "LPF Cut": self._do_adjust_cutoff(direction)
            elif name == "LPF Pk":  self._do_adjust_resonance(direction)
            elif name == "Route":   self._do_cycle_filter_routing(direction)
            elif name == "KTrack":  self._do_step_key_tracking(direction)
        # AMP EG
        elif sec == "amp_eg":
            if name == "Attack":      self._do_adjust_attack(direction)
            elif name == "Decay":     self._do_adjust_decay(direction)
            elif name == "Sustain":   self._do_adjust_sustain(direction)
            elif name == "Release":   self._do_adjust_release(direction)
            elif name == "Vel":       self._do_adjust_vel_depth(direction)
        # FILTER EG
        elif sec == "filter_eg":
            if name in self._PIANO_TUNING_ROWS: self._do_step_piano_tuning(name, direction)
            elif name == "Atk":  self._do_adjust_feg_attack(direction)
            elif name == "Dcy":  self._do_adjust_feg_decay(direction)
            elif name == "Sus":  self._do_adjust_feg_sustain(direction)
            elif name == "Rel":  self._do_adjust_feg_release(direction)
            elif name == "Amount": self._do_adjust_feg_amount(direction)
        # MIXER
        elif sec == "mixer":
            if name == "Voice Type":   self._do_adjust_voice_type(direction)
            elif name == "Amp":        self._do_adjust_volume(direction)
            elif name == "Master Vol": self._do_adjust_master_volume(direction)
        # LFO
        elif sec == "lfo":
            if name == "Rate":    self._do_adjust_lfo_rate(direction)
            elif name == "Depth": self._do_adjust_lfo_depth(direction)
            elif name == "Shape": self._do_cycle_lfo_shape(direction)
            elif name == "Target": self._do_cycle_lfo_target(direction)
        # CHORUS
        elif sec == "chorus":
            if name == "Rate":    self._do_adjust_chorus_rate(direction)
            elif name == "Depth": self._do_adjust_chorus_depth(direction)
            elif name == "Mix":   self._do_adjust_chorus_mix(direction)
            elif name == "Voices": self._do_adjust_chorus_voices(direction)
        # FX DELAY
        elif sec == "fx":
            if name == "Delay Time":  self._do_adjust_delay_time(direction)
            elif name == "Delay Fdbk": self._do_adjust_delay_feedback(direction)
            elif name == "Delay Mix":  self._do_adjust_delay_mix(direction)
            elif name == "Rev Size":   pass   # future placeholder — no-op
        # ARPEGGIO
        elif sec == "arpeggio":
            if name == "Mode":    self._do_cycle_arp_mode(direction)
            elif name == "BPM":   self._do_adjust_arp_bpm(direction)
            elif name == "Gate":  self._do_adjust_arp_gate(direction)
            elif name == "Range": self._do_adjust_arp_range(direction)
            elif name == "ON/OFF": self._do_toggle_arp_enabled()

    # ── Core param mutators (no focus guard — used by focus dispatch) ─────────

    def _do_toggle_waveform(self, way: str = "forward"):
        order = self._waveform_choices()
        delta = 1 if way == "forward" else -1
        self.waveform = order[(order.index(self.waveform) + delta) % len(order)]
        self.synth_engine.update_parameters(waveform=self.waveform)
        if self.waveform_display:
            self.waveform_display.update(self._fmt_waveform())
        if self.waveform_shape_display:
            self.waveform_shape_display.update(self._fmt_waveform_shape())
        self._sync_tine_rows()
        self._mark_dirty()
        self._autosave_state()

    def _do_step_piano_tuning(self, name: str, direction: str = "up"):
        """Step one of the piano's tuning rows through its choices, round and round."""
        key, choices = self._PIANO_TUNING_ROWS[name]
        value = getattr(self, key)
        index = choices.index(value) if value in choices else 0
        value = choices[(index + (1 if direction == "up" else -1)) % len(choices)]
        setattr(self, key, value)
        self.synth_engine.update_parameters(**{key: value})
        display = self.piano_tuning_displays.get(name)
        if display:
            display.update(self._fmt_piano_tuning(name))
        self._mark_dirty()
        self._autosave_state()

    def _do_adjust_tine_knob(self, name: str, direction: str = "up"):
        """Turn one of the tine knobs a step (0.0 - 1.0)."""
        step = self._TINE_KNOB_STEP if direction == "up" else -self._TINE_KNOB_STEP
        value = getattr(self, self._ALL_KNOBS[name]) + step
        self._set_tine_knob(name, round(min(1.0, max(0.0, value)), 2))
        self._mark_dirty()
        self._autosave_state()

    def _set_tine_knob(self, name: str, value: float) -> None:
        key = self._ALL_KNOBS[name]
        setattr(self, key, value)
        self.synth_engine.update_parameters(**{key: value})
        self._refresh_tine_knobs()

    def _refresh_tine_knobs(self) -> None:
        params = self._params_of("oscillator")
        for name in self._ALL_KNOBS:
            active = (self._focus_section == "oscillator" and self._focus_param < len(params)
                      and params[self._focus_param] == name)
            for widget in self.query(f"#lbl-tine-{name.lower()}"):
                widget.update(self._fmt_tine_label(name, active=active))
            for widget in self.query(f"#tine-{name.lower()}-bar"):
                widget.update(self._fmt_tine_bar(name))

    def _waveform_choices(self) -> list:
        """The waveforms the selector steps through; "tine" is desktop only."""
        choices = ["pure_sine", "sine", "square", "sawtooth", "triangle", "semicircle",
                   "pointy", "piano_string"]
        return choices if self._IS_ARM else choices + ["tine"]

    def _do_adjust_noise_level(self, direction: str = "up"):
        """Adjust noise mix level (0.0 - 1.0) with adaptive step size based on repeat frequency."""
        import time
        current_time = time.time()
        time_since_last = current_time - self._noise_last_adjust_time

        # Determine step size: small (0.01) for first press, large (0.05) if rapidly repeated
        if time_since_last < self._NOISE_REPEAT_THRESHOLD:
            self._noise_repeat_count += 1
            step = 0.05 if self._noise_repeat_count > 2 else 0.01  # After 3rd quick press, use larger step
        else:
            self._noise_repeat_count = 0
            step = 0.01  # Start with fine increments

        # Apply adjustment
        if direction == "up":
            self.noise_level = min(1.0, self.noise_level + step)
        else:
            self.noise_level = max(0.0, self.noise_level - step)

        self._noise_last_adjust_time = current_time
        self.synth_engine.update_parameters(noise_level=self.noise_level)
        if self.noise_display:
            self.noise_display.update(self._fmt_knob(self.noise_level, 0.0, 1.0, f"{int(self.noise_level * 100)}%"))
        self._mark_dirty()
        self._autosave_state()

    def _do_adjust_partial_decay(self, direction: str = "up"):
        step = 0.05
        if direction == "up":
            self.partial_decay = min(1.0, self.partial_decay + step)
        else:
            self.partial_decay = max(0.0, self.partial_decay - step)
        self.synth_engine.update_parameters(partial_decay=self.partial_decay)
        if self.partial_decay_display:
            self.partial_decay_display.update(self._fmt_knob(self.partial_decay, 0.0, 1.0, f"{int(self.partial_decay * 100)}%"))
        self._mark_dirty()
        self._autosave_state()

    def _do_adjust_octave(self, direction: str = "up"):
        self.octave = min(2, self.octave + 1) if direction == "up" else max(-2, self.octave - 1)
        self.synth_engine.update_parameters(octave=self.octave)
        if self.octave_display:
            self.octave_display.update(self._fmt_octave())
        self._mark_dirty()
        self._autosave_state()

    def _do_adjust_volume(self, direction: str = "up"):
        step = 0.01 * self._focus_accel_mult  # Apply focus-mode acceleration to step (0.01 = 1% for ultra-fine control)
        self.amp_level = min(1.0, self.amp_level + step) if direction == "up" else max(0.0, self.amp_level - step)
        self.synth_engine.update_parameters(amp_level=self.amp_level)
        if self.amp_display:
            self.amp_display.update(self._fmt_knob(self.amp_level, 0.0, 1.0, f"{int(self.amp_level * 100)}%"))
        self._mark_dirty()
        self._autosave_state()

    def _do_adjust_master_volume(self, direction: str = "up"):
        self.master_volume = min(1.0, self.master_volume + 0.05) if direction == "up" else max(0.0, self.master_volume - 0.05)
        self.synth_engine.update_parameters(master_volume=self.master_volume)
        if self.master_volume_display:
            self.master_volume_display.update(self._fmt_knob(self.master_volume, 0.0, 1.0, f"{int(self.master_volume * 100)}%"))
        self._autosave_state()

    @_unless_fixed_on_tine
    def _do_adjust_voice_type(self, direction: str = "right"):
        """Cycle through voice type modes: mono → poly → unison → mono"""
        modes = ["mono", "poly", "unison"]
        try:
            idx = modes.index(self.voice_type.lower())
        except (ValueError, AttributeError):
            idx = 1  # Default to poly

        if direction == "right" or direction == "up":
            idx = (idx + 1) % len(modes)
        else:  # left or down
            idx = (idx - 1) % len(modes)

        self.voice_type = modes[idx]
        self.synth_engine.update_parameters(voice_type=self.voice_type)
        if self.voice_type_display:
            self.voice_type_display.update(self._fmt_voice_type())
        self._mark_dirty()
        self._autosave_state()

    def _do_adjust_cutoff(self, direction: str = "up"):
        accel_ratio = 1.1 ** self._focus_accel_mult if self._focus_accel_mult > 1.0 else 1.1
        self.cutoff = min(20000.0, self.cutoff * accel_ratio) if direction == "up" else max(20.0, self.cutoff / accel_ratio)
        self.synth_engine.update_parameters(cutoff=self.cutoff)
        if self.cutoff_display:
            self.cutoff_display.update(self._fmt_cutoff())
        self._mark_dirty()
        self._autosave_state()

    @_unless_fixed_on_tine
    def _do_adjust_resonance(self, direction: str = "up"):
        step = 0.01 * self._focus_accel_mult  # 0.01 internal = 0.1 on 0-10 display scale
        self.resonance = min(1.0, self.resonance + step) if direction == "up" else max(0.0, self.resonance - step)
        self.synth_engine.update_parameters(resonance=self.resonance)
        if self.resonance_display:
            self.resonance_display.update(self._fmt_resonance())
        self._mark_dirty()
        self._autosave_state()

    def _do_adjust_hpf_cutoff(self, direction: str = "up"):
        accel_ratio = 1.15 ** self._focus_accel_mult if self._focus_accel_mult > 1.0 else 1.15
        top = TINE_HPF_MAX if self._tine_active() else 4000.0
        current = min(self.hpf_cutoff, top)
        self.hpf_cutoff = min(top, current * accel_ratio) if direction == "up" else max(20.0, current / accel_ratio)
        self.synth_engine.update_parameters(hpf_cutoff=self.hpf_cutoff)
        if self.hpf_cutoff_display:
            self.hpf_cutoff_display.update(self._fmt_hpf_cutoff())
        self._mark_dirty()
        self._autosave_state()

    @_unless_fixed_on_tine
    def _do_adjust_hpf_resonance(self, direction: str = "up"):
        step = 0.01 * self._focus_accel_mult  # 0.01 internal = 0.1 on 0-10 display scale
        self.hpf_resonance = min(1.0, self.hpf_resonance + step) if direction == "up" else max(0.0, self.hpf_resonance - step)
        self.synth_engine.update_parameters(hpf_resonance=self.hpf_resonance)
        if self.hpf_resonance_display:
            self.hpf_resonance_display.update(self._fmt_hpf_resonance())
        self._mark_dirty()
        self._autosave_state()

    # Key tracking cycles through 5 discrete steps (0%, 25%, 50%, 75%, 100%)
    _KEY_TRACKING_STEPS = [0.0, 0.25, 0.5, 0.75, 1.0]

    @_unless_fixed_on_tine
    def _do_step_key_tracking(self, direction: str = "up"):
        steps = self._KEY_TRACKING_STEPS
        # Find the nearest step index to the current value
        idx = min(range(len(steps)), key=lambda i: abs(steps[i] - self.key_tracking))
        if direction == "up":
            idx = min(len(steps) - 1, idx + 1)
        else:
            idx = max(0, idx - 1)
        self.key_tracking = steps[idx]
        self.synth_engine.update_parameters(key_tracking=self.key_tracking)
        if self.key_tracking_display:
            self.key_tracking_display.update(self._fmt_key_tracking())
        self._mark_dirty()
        self._autosave_state()

    _FILTER_ROUTING_OPTIONS = ["lp_hp", "bp_lp", "notch_lp", "lp_lp"]

    def _do_adjust_filter_drive(self, direction: str = "up"):
        step = 0.1 * self._focus_accel_mult
        if direction == "up":
            self.filter_drive = min(8.0, round(self.filter_drive + step, 2))
        else:
            self.filter_drive = max(0.5, round(self.filter_drive - step, 2))
        self.synth_engine.update_parameters(filter_drive=self.filter_drive)
        if self.filter_drive_display:
            self.filter_drive_display.update(self._fmt_filter_drive())
        self._mark_dirty()
        self._autosave_state()

    @_unless_fixed_on_tine
    def _do_cycle_filter_routing(self, direction: str = "up"):
        opts = self._FILTER_ROUTING_OPTIONS
        idx = opts.index(self.filter_routing) if self.filter_routing in opts else 0
        if direction == "up":
            idx = (idx + 1) % len(opts)
        else:
            idx = (idx - 1) % len(opts)
        self.filter_routing = opts[idx]
        self.synth_engine.update_parameters(filter_routing=self.filter_routing)
        if self.filter_routing_display:
            self.filter_routing_display.update(self._fmt_filter_routing())
        self._mark_dirty()
        self._autosave_state()

    def _do_adjust_vel_depth(self, direction: str = "up"):
        step = 0.05
        if direction == "up":
            self.vel_depth = min(1.0, round(self.vel_depth + step, 2))
        else:
            self.vel_depth = max(0.0, round(self.vel_depth - step, 2))
        self.synth_engine.update_parameters(vel_depth=self.vel_depth)
        if self.vel_depth_display:
            self.vel_depth_display.update(self._fmt_vel_depth())
        self._mark_dirty()
        self._autosave_state()

    @_unless_fixed_on_tine
    def _do_adjust_attack(self, direction: str = "up"):
        # Apply acceleration multiplier to the adjustment ratio (for focus-mode smooth acceleration)
        accel_ratio = 1.15 ** self._focus_accel_mult if self._focus_accel_mult > 1.0 else 1.15
        self.attack = min(5.0, self.attack * accel_ratio) if direction == "up" else max(0.008, self.attack / accel_ratio)
        self.synth_engine.update_parameters(attack=self.attack)
        if self.attack_display:
            self.attack_display.update(self._fmt_time(self.attack))
        self._mark_dirty()
        self._autosave_state()

    @_unless_fixed_on_tine
    def _do_adjust_decay(self, direction: str = "up"):
        accel_ratio = 1.15 ** self._focus_accel_mult if self._focus_accel_mult > 1.0 else 1.15
        self.decay = min(self._DECAY_MAX, self.decay * accel_ratio) if direction == "up" else max(0.005, self.decay / accel_ratio)
        self.synth_engine.update_parameters(decay=self.decay)
        if self.decay_display:
            self.decay_display.update(self._fmt_time(self.decay))
        self._mark_dirty()
        self._autosave_state()

    @_unless_fixed_on_tine
    def _do_adjust_sustain(self, direction: str = "up"):
        step = 0.01 * self._focus_accel_mult  # Apply focus-mode acceleration to step (0.01 = 1% for ultra-fine control)
        self.sustain = min(1.0, self.sustain + step) if direction == "up" else max(0.0, self.sustain - step)
        self.synth_engine.update_parameters(sustain=self.sustain)
        if self.sustain_display:
            self.sustain_display.update(self._fmt_knob(self.sustain, 0.0, 1.0, f"{int(self.sustain * 100)}%"))
        self._mark_dirty()
        self._autosave_state()

    def _do_adjust_release(self, direction: str = "up"):
        accel_ratio = 1.15 ** self._focus_accel_mult if self._focus_accel_mult > 1.0 else 1.15
        self.release = (min(5.0 if IS_ARM else self._RELEASE_RANGE[1], self.release * accel_ratio) if direction == "up"
                        else max(self._RELEASE_RANGE[0], self.release / accel_ratio))
        self.synth_engine.update_parameters(release=self.release)
        if self.release_display:
            self.release_display.update(self._fmt_time(self.release))
        self._mark_dirty()
        self._autosave_state()

    # ── LFO mutators ─────────────────────────────────────────────

    def _do_adjust_lfo_rate(self, direction: str = "up"):
        accel_ratio = 1.2 ** self._focus_accel_mult if self._focus_accel_mult > 1.0 else 1.2
        self.lfo_freq = min(20.0, self.lfo_freq * accel_ratio) if direction == "up" else max(0.05, self.lfo_freq / accel_ratio)
        self.synth_engine.update_parameters(lfo_freq=self.lfo_freq)
        if self.lfo_rate_display:
            self.lfo_rate_display.update(self._fmt_lfo_rate())
        self._mark_dirty(); self._autosave_state()

    def _do_adjust_lfo_depth(self, direction: str = "up"):
        step = 0.01 * self._focus_accel_mult  # Apply focus-mode acceleration to step (0.01 = 1% for ultra-fine control)
        self.lfo_depth = min(1.0, self.lfo_depth + step) if direction == "up" else max(0.0, self.lfo_depth - step)
        self.synth_engine.update_parameters(lfo_depth=self.lfo_depth)
        if self.lfo_depth_display:
            self.lfo_depth_display.update(self._fmt_knob(self.lfo_depth, 0.0, 1.0, f"{int(self.lfo_depth * 100)}%"))
        self._mark_dirty(); self._autosave_state()

    def _do_cycle_lfo_shape(self, direction: str = "up"):
        shapes = ["sine", "triangle", "square", "sample_hold"]
        delta = 1 if direction == "up" else -1
        idx = shapes.index(self.lfo_shape) if self.lfo_shape in shapes else 0
        self.lfo_shape = shapes[(idx + delta) % len(shapes)]
        self.synth_engine.update_parameters(lfo_shape=self.lfo_shape)
        if self.lfo_shape_display:
            self.lfo_shape_display.update(self._fmt_lfo_shape())
        self._mark_dirty(); self._autosave_state()

    @_unless_fixed_on_tine
    def _do_cycle_lfo_target(self, direction: str = "up"):
        targets = ["all", "vco", "vcf", "vca"]
        delta = 1 if direction == "up" else -1
        idx = targets.index(self.lfo_target) if self.lfo_target in targets else 0
        self.lfo_target = targets[(idx + delta) % len(targets)]
        self.synth_engine.update_parameters(lfo_target=self.lfo_target)
        if self.lfo_target_display:
            self.lfo_target_display.update(self._fmt_lfo_target())
        self._mark_dirty(); self._autosave_state()

    # ── Chorus mutators ───────────────────────────────────────────

    def _do_adjust_chorus_rate(self, direction: str = "up"):
        self.chorus_rate = min(10.0, self.chorus_rate * 1.2) if direction == "up" else max(0.1, self.chorus_rate / 1.2)
        self.synth_engine.update_parameters(chorus_rate=self.chorus_rate)
        if self.chorus_rate_display:
            self.chorus_rate_display.update(self._fmt_chorus_rate())
        self._mark_dirty(); self._autosave_state()

    def _do_adjust_chorus_depth(self, direction: str = "up"):
        step = 0.01 * self._focus_accel_mult  # Apply focus-mode acceleration to step (0.01 = 1% for ultra-fine control)
        self.chorus_depth = min(1.0, self.chorus_depth + step) if direction == "up" else max(0.0, self.chorus_depth - step)
        self.synth_engine.update_parameters(chorus_depth=self.chorus_depth)
        if self.chorus_depth_display:
            self.chorus_depth_display.update(self._fmt_knob(self.chorus_depth, 0.0, 1.0, f"{int(self.chorus_depth * 100)}%"))
        self._mark_dirty(); self._autosave_state()

    def _do_adjust_chorus_mix(self, direction: str = "up"):
        step = 0.01 * self._focus_accel_mult  # Apply focus-mode acceleration to step (0.01 = 1% for ultra-fine control)
        self.chorus_mix = min(1.0, self.chorus_mix + step) if direction == "up" else max(0.0, self.chorus_mix - step)
        self.synth_engine.update_parameters(chorus_mix=self.chorus_mix)
        if self.chorus_mix_display:
            self.chorus_mix_display.update(self._fmt_knob(self.chorus_mix, 0.0, 1.0, f"{int(self.chorus_mix * 100)}%"))
        self._mark_dirty(); self._autosave_state()

    def _do_adjust_chorus_voices(self, direction: str = "up"):
        self.chorus_voices = min(4, self.chorus_voices + 1) if direction == "up" else max(1, self.chorus_voices - 1)
        self.synth_engine.update_parameters(chorus_voices=self.chorus_voices)
        if self.chorus_voices_display:
            self.chorus_voices_display.update(self._fmt_chorus_voices())
        self._mark_dirty(); self._autosave_state()

    # ── FX Delay mutators ─────────────────────────────────────────

    def _do_adjust_delay_time(self, direction: str = "up"):
        self.delay_time = min(2.0, self.delay_time + 0.025) if direction == "up" else max(0.05, self.delay_time - 0.025)
        self.synth_engine.update_parameters(delay_time=self.delay_time)
        if self.delay_time_display:
            self.delay_time_display.update(self._fmt_delay_time())
        self._mark_dirty(); self._autosave_state()

    def _do_adjust_delay_feedback(self, direction: str = "up"):
        step = 0.01 * self._focus_accel_mult  # Apply focus-mode acceleration to step (0.01 = 1% for ultra-fine control)
        self.delay_feedback = min(0.9, self.delay_feedback + step) if direction == "up" else max(0.0, self.delay_feedback - step)
        self.synth_engine.update_parameters(delay_feedback=self.delay_feedback)
        if self.delay_feedback_display:
            self.delay_feedback_display.update(self._fmt_knob(self.delay_feedback, 0.0, 0.9, f"{int(self.delay_feedback * 100)}%"))
        self._mark_dirty(); self._autosave_state()

    def _do_adjust_delay_mix(self, direction: str = "up"):
        step = 0.01 * self._focus_accel_mult  # Apply focus-mode acceleration to step (0.01 = 1% for ultra-fine control)
        self.delay_mix = min(1.0, self.delay_mix + step) if direction == "up" else max(0.0, self.delay_mix - step)
        self.synth_engine.update_parameters(delay_mix=self.delay_mix)
        if self.delay_mix_display:
            self.delay_mix_display.update(self._fmt_knob(self.delay_mix, 0.0, 1.0, f"{int(self.delay_mix * 100)}%"))
        self._mark_dirty(); self._autosave_state()

    # ── Arpeggio mutators ─────────────────────────────────────────

    def _do_cycle_arp_mode(self, direction: str = "up"):
        modes = ["up", "down", "up_down", "random"]
        delta = 1 if direction == "up" else -1
        idx = modes.index(self.arp_mode) if self.arp_mode in modes else 0
        self.arp_mode = modes[(idx + delta) % len(modes)]
        self.synth_engine.update_parameters(arp_mode=self.arp_mode)
        if self.arp_mode_display:
            self.arp_mode_display.update(self._fmt_arp_mode())
        self._mark_dirty(); self._autosave_state()

    def _do_adjust_arp_bpm(self, direction: str = "up"):
        step = 5
        self.arp_bpm = min(300.0, self.arp_bpm + step) if direction == "up" else max(50.0, self.arp_bpm - step)
        self.config_manager.set_bpm(int(self.arp_bpm))
        self.synth_engine.update_parameters(arp_bpm=self.arp_bpm)
        if self.arp_bpm_display:
            self.arp_bpm_display.update(self._fmt_knob(self.arp_bpm, 50.0, 300.0, f"{int(self.arp_bpm)} BPM"))
        self._mark_dirty(); self._autosave_state()

    def _do_adjust_arp_gate(self, direction: str = "up"):
        step = 0.01 * self._focus_accel_mult  # Apply focus-mode acceleration to step (0.01 = 1% for ultra-fine control)
        self.arp_gate = min(1.0, self.arp_gate + step) if direction == "up" else max(0.05, self.arp_gate - step)
        self.synth_engine.update_parameters(arp_gate=self.arp_gate)
        if self.arp_gate_display:
            self.arp_gate_display.update(self._fmt_knob(self.arp_gate, 0.05, 1.0, f"{int(self.arp_gate * 100)}%"))
        self._mark_dirty(); self._autosave_state()

    def _do_adjust_arp_range(self, direction: str = "up"):
        self.arp_range = min(4, self.arp_range + 1) if direction == "up" else max(1, self.arp_range - 1)
        self.synth_engine.update_parameters(arp_range=self.arp_range)
        if self.arp_range_display:
            self.arp_range_display.update(self._fmt_arp_range())
        self._mark_dirty(); self._autosave_state()

    def _do_toggle_arp_enabled(self):
        self.arp_enabled = not self.arp_enabled
        self.synth_engine.update_parameters(arp_enabled=self.arp_enabled)
        if self.arp_enabled_display:
            self.arp_enabled_display.update(self._fmt_bool_toggle(self.arp_enabled, "ARP ON", "ARP OFF"))
        self._mark_dirty(); self._autosave_state()

    # ── Filter EG mutators ────────────────────────────────────────

    @_unless_fixed_on_tine
    def _do_adjust_feg_attack(self, direction: str):
        step = 0.01 if self.feg_attack < 0.1 else (0.05 if self.feg_attack < 1.0 else 0.1)
        step *= self._focus_accel_mult  # Apply focus-mode acceleration
        self.feg_attack = max(0.008, min(4.0, self.feg_attack + (step if direction == "up" else -step)))
        self.synth_engine.update_parameters(feg_attack=self.feg_attack)
        if self.feg_attack_display: self.feg_attack_display.update(self._fmt_time(self.feg_attack))
        self._mark_dirty(); self._autosave_state()

    @_unless_fixed_on_tine
    def _do_adjust_feg_decay(self, direction: str):
        step = 0.01 if self.feg_decay < 0.1 else (0.05 if self.feg_decay < 1.0 else 0.1)
        if not IS_ARM and self.feg_decay >= 3.0:
            step = 0.5
        step *= self._focus_accel_mult  # Apply focus-mode acceleration
        self.feg_decay = max(0.005, min(4.0 if IS_ARM else self._DECAY_MAX,
                                        self.feg_decay + (step if direction == "up" else -step)))
        self.synth_engine.update_parameters(feg_decay=self.feg_decay)
        if self.feg_decay_display: self.feg_decay_display.update(self._fmt_time(self.feg_decay))
        self._mark_dirty(); self._autosave_state()

    @_unless_fixed_on_tine
    def _do_adjust_feg_sustain(self, direction: str):
        # 1% steps with focus-mode acceleration, matching amp sustain behaviour.
        step = 0.01 * self._focus_accel_mult
        self.feg_sustain = max(0.0, min(1.0, self.feg_sustain + (step if direction == "up" else -step)))
        self.synth_engine.update_parameters(feg_sustain=self.feg_sustain)
        if self.feg_sustain_display: self.feg_sustain_display.update(self._fmt_knob(self.feg_sustain, 0.0, 1.0, f"{int(self.feg_sustain * 100)}%"))
        self._mark_dirty(); self._autosave_state()

    @_unless_fixed_on_tine
    def _do_adjust_feg_release(self, direction: str):
        step = 0.01 if self.feg_release < 0.1 else (0.05 if self.feg_release < 1.0 else 0.1)
        if not IS_ARM and self.feg_release >= 3.0:
            step = 0.5
        step *= self._focus_accel_mult  # Apply focus-mode acceleration
        self.feg_release = max(0.005, min(4.0 if IS_ARM else self._RELEASE_RANGE[1],
                                          self.feg_release + (step if direction == "up" else -step)))
        self.synth_engine.update_parameters(feg_release=self.feg_release)
        if self.feg_release_display: self.feg_release_display.update(self._fmt_time(self.feg_release))
        self._mark_dirty(); self._autosave_state()

    @_unless_fixed_on_tine
    def _do_adjust_feg_amount(self, direction: str):
        # Adaptive steps: 1% near zero for fine control, 5% for sweeping.
        # Threshold at ±20% so precise zero-crossing edits are easy.
        # Focus-mode acceleration applies on top so held keys sweep quickly.
        step = 0.01 if abs(self.feg_amount) < 0.20 else 0.05
        step *= self._focus_accel_mult
        self.feg_amount = max(-1.0, min(1.0, self.feg_amount + (step if direction == "up" else -step)))
        self.synth_engine.update_parameters(feg_amount=self.feg_amount)
        if self.feg_amount_display: self.feg_amount_display.update(self._fmt_feg_amount())
        self._mark_dirty(); self._autosave_state()

    # ── Preset actions ───────────────────────────────────────────

    def action_preset_next(self):
        if not self.preset_manager.count():
            return
        self._preset_index = (self._preset_index + 1) % self.preset_manager.count()
        self._load_preset_at_index(self._preset_index)

    def action_preset_prev(self):
        if not self.preset_manager.count():
            return
        self._preset_index = (self._preset_index - 1) % self.preset_manager.count()
        self._load_preset_at_index(self._preset_index)

    def action_save_preset_new(self):
        params = self._current_params()
        params.pop("master_volume", None)
        # Use suggested name if available (from randomization), otherwise generate new one
        preset = self.preset_manager.save_new(params, name=self._suggested_preset_name)
        self._current_preset = preset
        self._preset_index = self.preset_manager.find_index_by_filename(preset.filename)
        self._dirty = False
        self._suggested_preset_name = None  # Clear suggested name after saving
        self.config_manager.set_last_preset(preset.filename)
        self._update_preset_ui()
        self._show_notification(f'💾 Saved: "{preset.name}"', timeout=3)

    def action_save_preset_overwrite(self):
        if self._current_preset is None:
            self._show_notification(
                "⚠ No preset loaded — use Ctrl+N to save a new one",
                severity="warning", timeout=3
            )
            return
        params = self._current_params()
        params.pop("master_volume", None)
        preset = self.preset_manager.save_overwrite(self._current_preset, params)
        self._current_preset = preset
        self._dirty = False
        self.config_manager.set_last_preset(preset.filename)
        self._update_preset_ui()
        self._show_notification(f'✅ Updated: "{preset.name}"', timeout=3)

    def action_open_preset_browser(self):
        """Open the factory preset browser screen."""
        # Prevent stacking a second browser if one is already open.
        for screen in self.app.screen_stack:
            if isinstance(screen, PresetBrowserScreen):
                return
        presets_data = get_factory_presets()
        screen = PresetBrowserScreen(
            presets_data,
            synth_engine=self.synth_engine,
            on_preset_selected=self._on_factory_preset_selected,
            on_cancel=self._on_preset_browser_cancel,
        )
        self.app.push_screen(screen)

    def _on_factory_preset_selected(self, category_id: str, preset_name: str, preset_data: dict):
        """Callback when a factory preset is selected from the browser.

        Factory presets are applied directly WITHOUT saving to preset manager.
        The user must press S to save it as a favorite (user preset).
        """
        if preset_data is None:
            return

        # Ensure factory preset has all required parameters with sensible defaults
        preset_params = dict(preset_data)  # Copy the preset

        # Add missing parameters that _apply_params expects
        if "amp_level" not in preset_params:
            preset_params["amp_level"] = 0.8
        if "master_volume" not in preset_params:
            preset_params["master_volume"] = 0.8
        if "arp_gate" not in preset_params:
            preset_params["arp_gate"] = 0.5
        if "chorus_voices" not in preset_params:
            preset_params["chorus_voices"] = 4

        # Apply factory preset to synth engine directly (no save yet)
        self._apply_params(preset_params)

        # Mark as dirty and not from preset manager
        self._current_preset = None
        self._preset_index = -1
        self._dirty = True
        self._suggested_preset_name = f"User: {preset_name}"  # Suggest name for S key save

        self._update_preset_ui()

    def _on_preset_browser_cancel(self):
        """Callback when preset browser is cancelled."""
        pass

    def _load_preset_at_index(self, index: int):
        preset = self.preset_manager.get(index)
        if preset is None:
            return
        self._current_preset = preset
        params = self.preset_manager.extract_params(preset)
        # Apply params locally so the UI reflects the new preset immediately,
        # but skip pushing to the engine (engine_push=False) — the engine will
        # receive the params via the preset_change event below once the fade-out
        # completes and all old voices have been reset.
        self._apply_params(params, engine_push=False)
        # Send a preset_change event with the full engine param set: the engine
        # fades out, resets all voices so old envelopes cannot bleed into the new
        # sound, applies the params, then fades back in — clean, click-free.
        # Using _engine_params() (same key set as _push_params_to_engine) ensures
        # sine_mix, arp_bpm, and other engine-only fields are included.
        self.synth_engine.midi_event_queue.put({
            'type': 'preset_change',
            'params': self._engine_params(),
        })
        self._dirty = False
        self._suggested_preset_name = None  # Clear suggested name when loading a preset
        self.config_manager.set_last_preset(preset.filename)
        self._update_preset_ui()

    # ── Parameter helpers ────────────────────────────────────────

    # The second oscillator a preset may layer under the first. It has no
    # controls on screen, so a preset that does not mention it turns it off
    # instead of keeping a layer left by the one before.
    _RANK2_OFF = {"rank2_enabled": False, "rank2_waveform": "sawtooth",
                  "rank2_detune": 5.0, "rank2_mix": 0.5}

    def _take_rank2(self, params: dict) -> None:
        for name, default in self._RANK2_OFF.items():
            setattr(self, name, params.get(name, default))

    def _apply_params(self, params: dict, engine_push: bool = True):
        self._take_rank2(params)
        self.waveform   = params.get("waveform",  self.waveform)
        self.octave     = params.get("octave",    self.octave)
        self.noise_level   = params.get("noise_level",   self.noise_level)
        self.partial_decay = params.get("partial_decay", self.partial_decay)
        self.tine_bark     = params.get("tine_bark",     self.tine_bark)
        self.tine_knock    = params.get("tine_knock",    self.tine_knock)
        self.tine_voicing  = params.get("tine_voicing",  self.tine_voicing)
        self.tine_thickness = params.get("tine_thickness", self.tine_thickness)
        self.piano_hardness = params.get("piano_hardness", self.piano_hardness)
        self.piano_detune = params.get("piano_detune", self.piano_detune)
        self.piano_body = params.get("piano_body", self.piano_body)
        self.piano_stiffness = params.get("piano_stiffness", self.piano_stiffness)
        self.piano_tuning = params.get("piano_tuning", self.piano_tuning)
        self.piano_temperament = params.get("piano_temperament", self.piano_temperament)
        self.piano_key = params.get("piano_key", self.piano_key)
        self.piano_listen = params.get("piano_listen", self.piano_listen)
        self.amp_level  = params.get("amp_level", self.amp_level)
        self.cutoff        = params.get("cutoff",        self.cutoff)
        self.hpf_cutoff    = params.get("hpf_cutoff",    self.hpf_cutoff)
        self.resonance     = min(1.0, params.get("resonance",     self.resonance))
        self.hpf_resonance = min(1.0, params.get("hpf_resonance", self.hpf_resonance))
        self.key_tracking    = params.get("key_tracking",    self.key_tracking)
        self.filter_drive    = params.get("filter_drive",    self.filter_drive)
        self.filter_routing  = params.get("filter_routing",  self.filter_routing)
        # Snap key_tracking to nearest discrete step when loading from old presets
        steps = self._KEY_TRACKING_STEPS
        self.key_tracking = steps[min(range(len(steps)), key=lambda i: abs(steps[i] - self.key_tracking))]
        self.vel_depth   = max(0.0, min(1.0, params.get("vel_depth", self.vel_depth)))
        # Clamp EG times to safe minimums — legacy presets may have sub-threshold values
        self.attack      = max(0.008, params.get("attack",      self.attack))
        self.decay       = max(0.005, params.get("decay",       self.decay))
        self.sustain     = params.get("sustain",   self.sustain)
        self.release     = max(self._RELEASE_RANGE[0], params.get("release",     self.release))
        # Filter EG — same floor policy
        self.feg_attack  = max(0.008, params.get("feg_attack",  self.feg_attack))
        self.feg_decay   = max(0.005, params.get("feg_decay",   self.feg_decay))
        self.feg_sustain = params.get("feg_sustain", self.feg_sustain)
        self.feg_release = max(0.005, params.get("feg_release", self.feg_release))
        self.feg_amount  = params.get("feg_amount",  self.feg_amount)
        # LFO
        self.lfo_freq   = params.get("lfo_freq",   self.lfo_freq)
        self.lfo_depth  = params.get("lfo_depth",  self.lfo_depth)
        self.lfo_shape  = params.get("lfo_shape",  self.lfo_shape)
        self.lfo_target = params.get("lfo_target", self.lfo_target)
        # FX Delay
        self.delay_time     = params.get("delay_time",     self.delay_time)
        self.delay_feedback = params.get("delay_feedback", self.delay_feedback)
        self.delay_mix      = params.get("delay_mix",      self.delay_mix)
        # Chorus
        self.chorus_rate   = params.get("chorus_rate",   self.chorus_rate)
        self.chorus_depth  = params.get("chorus_depth",  self.chorus_depth)
        self.chorus_mix    = params.get("chorus_mix",    self.chorus_mix)
        self.chorus_voices = params.get("chorus_voices", self.chorus_voices)
        # Arpeggio (BPM from config_manager, not preset)
        self.arp_enabled = params.get("arp_enabled", self.arp_enabled)
        self.arp_mode    = params.get("arp_mode",    self.arp_mode)
        self.arp_gate    = params.get("arp_gate",    self.arp_gate)
        self.arp_range   = params.get("arp_range",   self.arp_range)
        # Voice Type
        self.voice_type  = params.get("voice_type",  self.voice_type)
        if engine_push:
            self._push_params_to_engine()
        self._display_cache.clear()  # All params changed — force full redraw
        self._refresh_all_displays()

    def _engine_params(self) -> dict:
        """Return all parameters needed by the synth engine as a flat dict.

        This is the canonical source for anything that goes to update_parameters()
        or needs to be sent via a preset_change event.  Keeping it in one place
        prevents _push_params_to_engine and preset_change from diverging.
        """
        return dict(
            waveform=self.waveform,
            octave=self.octave,
            noise_level=self.noise_level,
            partial_decay=self.partial_decay,
            tine_bark=self.tine_bark,
            tine_knock=self.tine_knock,
            tine_voicing=self.tine_voicing,
            tine_thickness=self.tine_thickness,
            piano_hardness=self.piano_hardness,
            piano_detune=self.piano_detune,
            piano_body=self.piano_body,
            piano_stiffness=self.piano_stiffness,
            piano_tuning=self.piano_tuning,
            piano_temperament=self.piano_temperament,
            piano_key=self.piano_key,
            piano_listen=self.piano_listen,
            sine_mix=self.sine_mix,
            # The ARM build keeps playing without the layer, as it always has
            **({} if self._IS_ARM else {name: getattr(self, name) for name in self._RANK2_OFF}),
            amp_level=self.amp_level,
            master_volume=self.master_volume,
            cutoff=self.cutoff,
            hpf_cutoff=self.hpf_cutoff,
            resonance=self.resonance,
            hpf_resonance=self.hpf_resonance,
            key_tracking=self.key_tracking,
            filter_drive=self.filter_drive,
            filter_routing=self.filter_routing,
            attack=self.attack,
            decay=self.decay,
            sustain=self.sustain,
            release=self.release,
            vel_depth=self.vel_depth,
            feg_attack=self.feg_attack,
            feg_decay=self.feg_decay,
            feg_sustain=self.feg_sustain,
            feg_release=self.feg_release,
            feg_amount=self.feg_amount,
            # LFO
            lfo_freq=self.lfo_freq,
            lfo_depth=self.lfo_depth,
            lfo_shape=self.lfo_shape,
            lfo_target=self.lfo_target,
            # FX Delay
            delay_time=self.delay_time,
            delay_feedback=self.delay_feedback,
            delay_mix=self.delay_mix,
            # Chorus
            chorus_rate=self.chorus_rate,
            chorus_depth=self.chorus_depth,
            chorus_mix=self.chorus_mix,
            chorus_voices=self.chorus_voices,
            # Arpeggio
            arp_bpm=self.arp_bpm,
            arp_enabled=self.arp_enabled,
            arp_mode=self.arp_mode,
            arp_gate=self.arp_gate,
            arp_range=self.arp_range,
            # Voice Type
            voice_type=self.voice_type,
        )

    def _push_params_to_engine(self):
        self.synth_engine.update_parameters(**self._engine_params())

    def _current_params(self) -> dict:
        return {
            "waveform":        self.waveform,
            **{name: getattr(self, name) for name in self._RANK2_OFF},
            "octave":          self.octave,
            "noise_level":     self.noise_level,
            "partial_decay":   self.partial_decay,
            "tine_bark":       self.tine_bark,
            "tine_knock":      self.tine_knock,
            "tine_voicing":    self.tine_voicing,
            "tine_thickness":  self.tine_thickness,
            "piano_hardness":  self.piano_hardness,
            "piano_detune":    self.piano_detune,
            "piano_body":      self.piano_body,
            "piano_stiffness": self.piano_stiffness,
            "piano_tuning":    self.piano_tuning,
            "piano_temperament": self.piano_temperament,
            "piano_key":       self.piano_key,
            "piano_listen":    self.piano_listen,
            "amp_level":       self.amp_level,
            "master_volume":   self.master_volume,
            "cutoff":          self.cutoff,
            "hpf_cutoff":      self.hpf_cutoff,
            "resonance":       self.resonance,
            "hpf_resonance":   self.hpf_resonance,
            "key_tracking":    self.key_tracking,
            "filter_drive":    self.filter_drive,
            "filter_routing":  self.filter_routing,
            "attack":          self.attack,
            "decay":           self.decay,
            "sustain":         self.sustain,
            "release":         self.release,
            "vel_depth":       self.vel_depth,
            "feg_attack":      self.feg_attack,
            "feg_decay":       self.feg_decay,
            "feg_sustain":     self.feg_sustain,
            "feg_release":     self.feg_release,
            "feg_amount":      self.feg_amount,
            # LFO
            "lfo_freq":        self.lfo_freq,
            "lfo_depth":       self.lfo_depth,
            "lfo_shape":       self.lfo_shape,
            "lfo_target":      self.lfo_target,
            # FX Delay
            "delay_time":      self.delay_time,
            "delay_feedback":  self.delay_feedback,
            "delay_mix":       self.delay_mix,
            # Chorus
            "chorus_rate":     self.chorus_rate,
            "chorus_depth":    self.chorus_depth,
            "chorus_mix":      self.chorus_mix,
            "chorus_voices":   self.chorus_voices,
            # Arpeggio (BPM excluded — lives in config_manager)
            "arp_enabled":     self.arp_enabled,
            "arp_mode":        self.arp_mode,
            "arp_gate":        self.arp_gate,
            "arp_range":       self.arp_range,
            # Voice Type
            "voice_type":      self.voice_type,
        }

    def _mark_dirty(self):
        if not self._dirty:
            self._dirty = True
            self._update_preset_ui()

    def _autosave_state(self):
        self.config_manager.set_synth_state(self._current_params())

    def _show_randomized_indicator(self, duration: float = 1.5):
        """Show 🎲 Randomized! indicator in preset bar, then hide it."""
        self._randomized_just_now = True
        self._update_preset_ui()
        self.set_timer(duration, self._hide_randomized_indicator)

    def _hide_randomized_indicator(self):
        """Hide the randomized indicator and refresh preset bar."""
        self._randomized_just_now = False
        self._update_preset_ui()

    # ── UI update helpers ────────────────────────────────────────

    def _get_status_text(self) -> str:
        if self.synth_engine.is_available():
            if self.midi_handler.is_device_open():
                return "🎵 Synth ready - Play some notes!"
            return "⚠ No MIDI device - select one in Config (C)"
        return "⚠ Audio not available (install pyaudio)"

    def _update_preset_ui(self):
        try:
            bar = self.query_one("#preset-bar", Static)
            bar.update(self._fmt_preset_bar())
        except Exception:
            pass

        if self.header:
            total = self.preset_manager.count()
            if self._current_preset and total:
                idx = self._preset_index + 1
                dirty_mark = " *" if self._dirty else ""
                self.header.update_subtitle(
                    f"[{idx}/{total}] {self._current_preset.name}{dirty_mark}"
                )
            elif self._dirty:
                self.header.update_subtitle(f"[unsaved *]  —  {self._get_status_text()}")
            else:
                self.header.update_subtitle(self._get_status_text())

    # ── Keyboard actions (legacy global shortcuts) ────────────────

    def action_toggle_waveform_forward(self):
        if self._focused():
            return
        self._do_toggle_waveform("forward")

    def action_toggle_waveform_backward(self):
        if self._focused():
            return
        self._do_toggle_waveform("backward")

    def action_adjust_volume(self, direction: str = "up"):
        if self._focused():
            return
        self._do_adjust_volume(direction)

    # ── Init patch ──────────────────────────────────────────────────
    # A clean slate: pure sine, all filters wide open, no FX, no modulation.
    # This is what you get when you press "i" — the same role as "Init" on hardware.
    _INIT_PATCH = {
        "waveform":       "pure_sine",
        "noise_level":    0.0,
        "tine_voicing":   0.33,
        "tine_bark":      0.5,
        "tine_knock":     0.5,
        "tine_thickness": 0.5,
        "piano_hardness": 0.5,
        "piano_detune":   0.5,
        "piano_body":     0.5,
        "piano_stiffness": 0.5,
        "piano_tuning":   "tuner",
        "piano_temperament": "equal",
        "piano_key":      0,
        "piano_listen":   "player",
        "rank2_enabled":  False,
        "octave":         0,
        "filter_drive":   1.0,
        "filter_routing": "lp_hp",
        "hpf_cutoff":     20.0,
        "hpf_resonance":  0.0,
        "cutoff":         20000.0,
        "resonance":      0.0,
        "key_tracking":   0.5,
        "attack":         0.01,
        "decay":          0.2,
        "sustain":        1.0,
        "release":        0.01,
        "vel_depth":      1.0,
        "feg_attack":     0.01,
        "feg_decay":      0.3,
        "feg_sustain":    0.0,
        "feg_release":    0.01,
        "feg_amount":     0.0,
        "lfo_freq":       1.0,
        "lfo_depth":      0.0,
        "lfo_shape":      "sine",
        "lfo_target":     "all",
        "delay_time":     0.25,
        "delay_feedback": 0.3,
        "delay_mix":      0.0,
        "chorus_rate":    0.5,
        "chorus_depth":   0.0,
        "chorus_mix":     0.0,
        "chorus_voices":  2,
        "arp_enabled":    False,
        "arp_mode":       "up",
        "arp_gate":       0.5,
        "arp_range":      1,
        "voice_type":     "poly",
        "amp_level":      0.95,
    }

    def action_init_patch(self):
        """Reset to a clean init patch (pure sine, all filters open, no FX)."""
        self.synth_engine.midi_event_queue.put({'type': 'mute_gate'})
        self._apply_params(self._INIT_PATCH)
        self._current_preset = None
        self._preset_index   = -1
        self._dirty          = True
        self._suggested_preset_name = None
        self._update_preset_ui()
        self._autosave_state()
        self._show_notification("Init patch loaded", timeout=2)

    def action_reset_focused_param(self):
        """Reset the currently highlighted parameter to its init value.

        Only active in focus mode. Each param resets to the value in _INIT_PATCH
        so the result is consistent and predictable regardless of current state.
        """
        if not self._focused():
            return
        sec  = self._focus_section
        name = self._params_of(sec)[self._focus_param]
        ini  = self._INIT_PATCH

        def _push_and_refresh(param: str, display_attr: str, fmt_fn):
            self.synth_engine.update_parameters(**{param: getattr(self, param)})
            widget = getattr(self, display_attr, None)
            if widget:
                widget.update(fmt_fn())
            self._mark_dirty()
            self._autosave_state()

        if sec == "oscillator":
            if name == "Wave":
                self.waveform = ini["waveform"]
                self.synth_engine.update_parameters(waveform=self.waveform)
                if self.waveform_display: self.waveform_display.update(self._fmt_waveform())
                if self.waveform_shape_display: self.waveform_shape_display.update(self._fmt_waveform_shape())
                self._sync_tine_rows()
            elif name in self._ALL_KNOBS:
                self._set_tine_knob(name, ini[self._ALL_KNOBS[name]])
            elif name == "Noise":
                self.noise_level = ini["noise_level"]
                _push_and_refresh("noise_level", "noise_display",
                                  lambda: self._fmt_knob(self.noise_level, 0.0, 1.0, f"{int(self.noise_level * 100)}%"))
            elif name == "Octave":
                self.octave = ini["octave"]
                _push_and_refresh("octave", "octave_display", self._fmt_octave)
            elif name == "Drive":
                self.filter_drive = ini["filter_drive"]
                _push_and_refresh("filter_drive", "filter_drive_display", self._fmt_filter_drive)

        elif sec == "filter":
            if name == "HPF Cut":
                self.hpf_cutoff = ini["hpf_cutoff"]
                _push_and_refresh("hpf_cutoff", "hpf_cutoff_display", self._fmt_hpf_cutoff)
            elif name == "HPF Pk":
                self.hpf_resonance = ini["hpf_resonance"]
                _push_and_refresh("hpf_resonance", "hpf_resonance_display", self._fmt_hpf_resonance)
            elif name == "LPF Cut":
                self.cutoff = ini["cutoff"]
                _push_and_refresh("cutoff", "cutoff_display", self._fmt_cutoff)
            elif name == "LPF Pk":
                self.resonance = ini["resonance"]
                _push_and_refresh("resonance", "resonance_display", self._fmt_resonance)
            elif name == "Route":
                self.filter_routing = ini["filter_routing"]
                _push_and_refresh("filter_routing", "filter_routing_display", self._fmt_filter_routing)
            elif name == "KTrack":
                self.key_tracking = ini["key_tracking"]
                steps = self._KEY_TRACKING_STEPS
                self.key_tracking = steps[min(range(len(steps)), key=lambda i: abs(steps[i] - self.key_tracking))]
                self.synth_engine.update_parameters(key_tracking=self.key_tracking)
                if self.key_tracking_display: self.key_tracking_display.update(self._fmt_key_tracking())
                self._mark_dirty(); self._autosave_state()

        elif sec == "amp_eg":
            if name == "Attack":
                self.attack = ini["attack"]
                _push_and_refresh("attack", "attack_display", lambda: self._fmt_time(self.attack))
            elif name == "Decay":
                self.decay = ini["decay"]
                _push_and_refresh("decay", "decay_display", lambda: self._fmt_time(self.decay))
            elif name == "Sustain":
                self.sustain = ini["sustain"]
                self.synth_engine.update_parameters(sustain=self.sustain)
                if self.sustain_display:
                    self.sustain_display.update(self._fmt_knob(self.sustain, 0.0, 1.0, f"{int(self.sustain * 100)}%"))
                self._mark_dirty(); self._autosave_state()
            elif name == "Release":
                self.release = ini["release"]
                _push_and_refresh("release", "release_display", lambda: self._fmt_time(self.release))
            elif name == "Vel":
                self.vel_depth = ini.get("vel_depth", 1.0)
                self.synth_engine.update_parameters(vel_depth=self.vel_depth)
                if self.vel_depth_display: self.vel_depth_display.update(self._fmt_vel_depth())
                self._mark_dirty(); self._autosave_state()

        elif sec == "filter_eg":
            if name in self._PIANO_TUNING_ROWS:
                key = self._PIANO_TUNING_ROWS[name][0]
                setattr(self, key, ini[key])
                self.synth_engine.update_parameters(**{key: ini[key]})
                display = self.piano_tuning_displays.get(name)
                if display: display.update(self._fmt_piano_tuning(name))
                self._mark_dirty(); self._autosave_state()
            elif name == "Atk":
                self.feg_attack = ini["feg_attack"]
                _push_and_refresh("feg_attack", "feg_attack_display", lambda: self._fmt_time(self.feg_attack))
            elif name == "Dcy":
                self.feg_decay = ini["feg_decay"]
                _push_and_refresh("feg_decay", "feg_decay_display", lambda: self._fmt_time(self.feg_decay))
            elif name == "Sus":
                self.feg_sustain = ini["feg_sustain"]
                self.synth_engine.update_parameters(feg_sustain=self.feg_sustain)
                if self.feg_sustain_display:
                    self.feg_sustain_display.update(self._fmt_knob(self.feg_sustain, 0.0, 1.0, f"{int(self.feg_sustain * 100)}%"))
                self._mark_dirty(); self._autosave_state()
            elif name == "Rel":
                self.feg_release = ini["feg_release"]
                _push_and_refresh("feg_release", "feg_release_display", lambda: self._fmt_time(self.feg_release))
            elif name == "Amount":
                self.feg_amount = ini["feg_amount"]
                _push_and_refresh("feg_amount", "feg_amount_display", self._fmt_feg_amount)

        elif sec == "lfo":
            if name == "Rate":
                self.lfo_freq = ini["lfo_freq"]
                _push_and_refresh("lfo_freq", "lfo_rate_display", self._fmt_lfo_rate)
            elif name == "Depth":
                self.lfo_depth = ini["lfo_depth"]
                self.synth_engine.update_parameters(lfo_depth=self.lfo_depth)
                if self.lfo_depth_display:
                    self.lfo_depth_display.update(self._fmt_knob(self.lfo_depth, 0.0, 1.0, f"{int(self.lfo_depth * 100)}%"))
                self._mark_dirty(); self._autosave_state()
            elif name == "Shape":
                self.lfo_shape = ini["lfo_shape"]
                _push_and_refresh("lfo_shape", "lfo_shape_display", self._fmt_lfo_shape)
            elif name == "Target":
                self.lfo_target = ini["lfo_target"]
                _push_and_refresh("lfo_target", "lfo_target_display", self._fmt_lfo_target)

        elif sec == "chorus":
            if name == "Rate":
                self.chorus_rate = ini["chorus_rate"]
                _push_and_refresh("chorus_rate", "chorus_rate_display", self._fmt_chorus_rate)
            elif name == "Depth":
                self.chorus_depth = ini["chorus_depth"]
                self.synth_engine.update_parameters(chorus_depth=self.chorus_depth)
                if self.chorus_depth_display:
                    self.chorus_depth_display.update(self._fmt_knob(self.chorus_depth, 0.0, 1.0, f"{int(self.chorus_depth * 100)}%"))
                self._mark_dirty(); self._autosave_state()
            elif name == "Mix":
                self.chorus_mix = ini["chorus_mix"]
                self.synth_engine.update_parameters(chorus_mix=self.chorus_mix)
                if self.chorus_mix_display:
                    self.chorus_mix_display.update(self._fmt_knob(self.chorus_mix, 0.0, 1.0, f"{int(self.chorus_mix * 100)}%"))
                self._mark_dirty(); self._autosave_state()
            elif name == "Voices":
                self.chorus_voices = ini["chorus_voices"]
                _push_and_refresh("chorus_voices", "chorus_voices_display", self._fmt_chorus_voices)

        elif sec == "fx":
            if name == "Delay Time":
                self.delay_time = ini["delay_time"]
                _push_and_refresh("delay_time", "delay_time_display", self._fmt_delay_time)
            elif name == "Delay Fdbk":
                self.delay_feedback = ini["delay_feedback"]
                self.synth_engine.update_parameters(delay_feedback=self.delay_feedback)
                if self.delay_feedback_display:
                    self.delay_feedback_display.update(self._fmt_knob(self.delay_feedback, 0.0, 0.9, f"{int(self.delay_feedback * 100)}%"))
                self._mark_dirty(); self._autosave_state()
            elif name == "Delay Mix":
                self.delay_mix = ini["delay_mix"]
                self.synth_engine.update_parameters(delay_mix=self.delay_mix)
                if self.delay_mix_display:
                    self.delay_mix_display.update(self._fmt_knob(self.delay_mix, 0.0, 1.0, f"{int(self.delay_mix * 100)}%"))
                self._mark_dirty(); self._autosave_state()

        elif sec == "arpeggio":
            if name == "Mode":
                self.arp_mode = ini["arp_mode"]
                _push_and_refresh("arp_mode", "arp_mode_display", self._fmt_arp_mode)
            elif name == "Gate":
                self.arp_gate = ini["arp_gate"]
                self.synth_engine.update_parameters(arp_gate=self.arp_gate)
                if self.arp_gate_display:
                    self.arp_gate_display.update(self._fmt_knob(self.arp_gate, 0.05, 1.0, f"{int(self.arp_gate * 100)}%"))
                self._mark_dirty(); self._autosave_state()
            elif name == "Range":
                self.arp_range = ini["arp_range"]
                _push_and_refresh("arp_range", "arp_range_display", self._fmt_arp_range)
            elif name == "ON/OFF":
                self.arp_enabled = ini["arp_enabled"]
                self.synth_engine.update_parameters(arp_enabled=self.arp_enabled)
                if self.arp_enabled_display:
                    self.arp_enabled_display.update(self._fmt_bool_toggle(self.arp_enabled, "ARP ON", "ARP OFF"))
                self._mark_dirty(); self._autosave_state()

        elif sec == "mixer":
            if name == "Voice Type":
                self.voice_type = ini["voice_type"]
                _push_and_refresh("voice_type", "voice_type_display", self._fmt_voice_type)
            elif name == "Amp":
                self.amp_level = ini["amp_level"]
                self.synth_engine.update_parameters(amp_level=self.amp_level)
                if self.amp_display:
                    self.amp_display.update(self._fmt_knob(self.amp_level, 0.0, 1.0, f"{int(self.amp_level * 100)}%"))
                self._mark_dirty(); self._autosave_state()

        self._show_notification(f"{name} → init", timeout=1)

    def action_panic(self):
        self.synth_engine.all_notes_off()
        self._show_notification("🛑 All notes off (Panic)", severity="warning", timeout=2)

    def action_toggle_visualizer(self):
        """Toggle visualizer window (desktop only; disabled on Linux ARM)."""
        import platform
        # Guard: disabled on ARM Linux (OStra / Raspberry Pi)
        if platform.system() == "Linux" and platform.machine() in ('armv7l', 'aarch64'):
            return

        # Close if already running
        if self._visualizer_process is not None and self._visualizer_process.poll() is None:
            self._stop_visualizer()
            self._show_notification("Visualizer closed", timeout=1)
            return

        # Start visualizer as a detached subprocess with shared memory IPC
        try:
            import sys
            import struct
            import subprocess
            from multiprocessing.shared_memory import SharedMemory

            # Shared memory layout for the visualizer subprocess:
            #   bytes  0-3:  level_l (f32)
            #   bytes  4-7:  level_r (f32)
            #   bytes  8-11: command (i32)  0=idle, 1=toggle fullscreen
            #   bytes 12-15: waveform write_pos (i32)
            #   bytes 16+:   2048 x f32 waveform circular buffer
            #   bytes 8208:  note ring write_ptr (uint8, 1 byte + 3 padding = 4 bytes)
            #   bytes 8212+: 8 note slots x 4 bytes (note uint8, vel uint8, 2 padding)
            # Total: 16 + 2048*4 + 4 + 8*4 = 8244 bytes.
            _VIS_WF_N = 2048
            _VIS_NOTE_SLOTS = 8
            self._visualizer_shm = SharedMemory(
                create=True, size=16 + _VIS_WF_N * 4 + 4 + _VIS_NOTE_SLOTS * 4)
            struct.pack_into('ffii', self._visualizer_shm.buf, 0, 0.0, 0.0, 0, 0)
            struct.pack_into('I', self._visualizer_shm.buf, 16 + _VIS_WF_N * 4, 0)

            # On Windows use pythonw.exe — the GUI variant that never allocates
            # a console, so no terminal tab appears alongside the pygame window.
            # Falls back to python.exe if pythonw.exe is not found (e.g. venvs).
            python_exe = sys.executable
            _project_root = Path(__file__).parent.parent
            if platform.system() == "Windows":
                import os as _os
                pythonw = _os.path.join(_os.path.dirname(sys.executable), 'pythonw.exe')
                if _os.path.exists(pythonw):
                    python_exe = pythonw

            # Capture the terminal window ID BEFORE spawning so the visualizer
            # subprocess can return focus to it immediately after creation.
            # Windows: GetConsoleWindow() returns the console HWND.
            # Linux:   xdotool getactivewindow returns the X11 window ID.
            # macOS:   no reliable method without pyobjc; pass 0 (no-op).
            terminal_wid = 0
            _sys_name = platform.system()
            if _sys_name == "Windows":
                try:
                    import ctypes as _ct
                    terminal_wid = _ct.windll.kernel32.GetConsoleWindow()
                except Exception:
                    terminal_wid = 0
            elif _sys_name == "Linux":
                # Wayland compositors enforce focus rules at the protocol level
                # so focus stealing does not occur — no action needed.
                # On X11 sessions, capture the active window ID for xdotool.
                import os as _os
                _on_wayland = bool(_os.environ.get('WAYLAND_DISPLAY'))
                if not _on_wayland:
                    try:
                        terminal_wid = int(subprocess.check_output(
                            ['xdotool', 'getactivewindow'],
                            stderr=subprocess.DEVNULL, timeout=1
                        ).strip())
                    except Exception:
                        terminal_wid = 0

            # Gather audio/system metadata for the info panel in bar VU mode.
            _sr  = getattr(self.synth_engine, 'sample_rate', 44100)
            _buf = getattr(self.synth_engine, 'buffer_size', 512)
            _bit = 'INT 16'
            _os  = platform.system()
            _midi = self.config_manager.get_selected_device() or ''

            cmd = [python_exe, '-m', 'visualizer.visualizer_window',
                   self._visualizer_shm.name, str(terminal_wid),
                   str(_sr), str(_buf), _bit, _os, _midi]

            kwargs = {}
            if _sys_name == "Windows":
                DETACHED_PROCESS = 0x00000008
                kwargs['creationflags'] = DETACHED_PROCESS
            else:
                # Detach from the parent process group so the subprocess
                # keeps running independently on Linux and macOS.
                kwargs['start_new_session'] = True

            self._visualizer_process = subprocess.Popen(
                cmd, cwd=str(_project_root), **kwargs
            )

            # Clear any stale peak levels that may have accumulated from other
            # modes (e.g. delay/reverb tails from piano mode). This ensures
            # smooth_l/r in the visualizer start from 0 rather than a phantom
            # value left over from before synth mode was entered.
            try:
                _lshm = getattr(self.synth_engine, '_level_shm', None)
                if _lshm is not None:
                    struct.pack_into('ff', _lshm.buf, 0, 0.0, 0.0)
            except Exception:
                pass

            # Textual timer writes levels and waveform to shared memory at 30 Hz.
            # The visualizer renders at 60 Hz independently; 30 Hz feed is enough
            # for smooth waveform display and halves GIL pressure on the audio thread.
            self._visualizer_feed_timer = self.set_interval(
                1 / 30, self._feed_visualizer_levels
            )
            self._show_notification("📊 Visualizer opened (v to close)", timeout=2)
        except Exception as e:
            self._show_notification(f"Visualizer error: {e}", severity="error", timeout=3)

    def _feed_visualizer_levels(self):
        """Timer callback: write current audio levels and waveform into shared memory."""
        import struct
        # Check if subprocess has exited (user closed window)
        if self._visualizer_process is None or self._visualizer_process.poll() is not None:
            self._stop_visualizer(skip_signal=True)
            return
        if self._visualizer_shm is None:
            return
        try:
            lvl_l = self.synth_engine.get_level_l()
            lvl_r = self.synth_engine.get_level_r()
            struct.pack_into('ff', self._visualizer_shm.buf, 0, lvl_l, lvl_r)
            # Copy waveform circular buffer (write_pos at offset 12, samples at offset 16)
            write_pos, waveform_bytes = self.synth_engine.get_waveform_frame()
            struct.pack_into('i', self._visualizer_shm.buf, 12, write_pos)
            self._visualizer_shm.buf[16:16 + len(waveform_bytes)] = waveform_bytes
            # Pull looper-generated note events from the engine proxy ring buffer
            # and inject them into _vis_note_queue so the visualizer sees them
            # just like manually-played MIDI notes.
            for (_ln, _lv, _lt) in self.synth_engine.get_looper_note_events():
                self._vis_note_queue.append((_ln, _lv, _lt))
            # Drain the combined note queue into the visualizer SHM ring buffer
            _note_base = 16 + 2048 * 4   # = 8208
            while self._vis_note_queue:
                _n, _v, _t = self._vis_note_queue.popleft()
                _slot = self._vis_note_write_ptr % 8
                struct.pack_into('BBBx', self._visualizer_shm.buf,
                                 _note_base + 4 + _slot * 4, _n, _v, _t)
                self._vis_note_write_ptr = (self._vis_note_write_ptr + 1) & 0xFF
                struct.pack_into('B', self._visualizer_shm.buf,
                                 _note_base, self._vis_note_write_ptr)
        except Exception:
            pass

    def _stop_visualizer(self, skip_signal: bool = False):
        """Cleanly stop the visualizer subprocess and release shared memory."""
        import struct
        import math
        if self._visualizer_feed_timer is not None:
            self._visualizer_feed_timer.stop()
            self._visualizer_feed_timer = None
        # Write NaN as shutdown sentinel so subprocess exits its render loop
        if not skip_signal and self._visualizer_shm is not None:
            try:
                struct.pack_into('ff', self._visualizer_shm.buf, 0,
                                 math.nan, math.nan)
            except Exception:
                pass
        if self._visualizer_process is not None:
            try:
                # Short wait: the subprocess should exit within one render frame
                # (~17 ms) after receiving NaN. A long wait here would block the
                # Textual UI thread during mode switching.
                self._visualizer_process.wait(timeout=0.1)
            except Exception:
                self._visualizer_process.terminate()
            self._visualizer_process = None
        if self._visualizer_shm is not None:
            try:
                self._visualizer_shm.close()
                self._visualizer_shm.unlink()
            except Exception:
                pass
            self._visualizer_shm = None
        self._vis_fullscreen = False

    def action_toggle_visualizer_fullscreen(self):
        """Toggle visualizer fullscreen via shared memory command (desktop only, visualizer must be active)."""
        import platform, struct
        # Disabled on ARM Linux (OStra / Raspberry Pi)
        if platform.system() == "Linux" and platform.machine() in ('armv7l', 'aarch64'):
            return
        if self._visualizer_process is None or self._visualizer_process.poll() is not None:
            return
        if self._visualizer_shm is None:
            return
        try:
            struct.pack_into('i', self._visualizer_shm.buf, 8, 1)
            self._vis_fullscreen = not self._vis_fullscreen
        except Exception:
            pass

    def action_cycle_vis_mode(self):
        """Cycle the visualizer display mode forward."""
        import struct
        if self._visualizer_process is None or self._visualizer_process.poll() is not None:
            return
        if self._visualizer_shm is None:
            return
        try:
            struct.pack_into('i', self._visualizer_shm.buf, 8, 2)
        except Exception:
            pass

    def action_cycle_vis_mode_reverse(self):
        """Cycle the visualizer display mode backward."""
        import struct
        if self._visualizer_process is None or self._visualizer_process.poll() is not None:
            return
        if self._visualizer_shm is None:
            return
        try:
            struct.pack_into('i', self._visualizer_shm.buf, 8, 3)
        except Exception:
            pass

    # ── MIDI Looper ──────────────────────────────────────────────────────────

    def _fmt_looper_bar(self, state: str = 'stopped', bar: int = 0,
                        total: int = 0, beat: int = 0, width: int = 120,
                        quantize: bool = False) -> str:
        """Render the 3-line looper panel using Rich markup for color.

        Line 1: State label + wide timeline + position readout.
        Line 2: Transport buttons, centered.
        Line 3: Key binding hints, centered, dimmed.

        Color scheme: red=recording/armed/dub, green=playing, dim=idle.
        Armed state blinks at ~2 Hz using wall-clock time — no extra timer needed.
        """
        is_rec   = state == 'recording'
        is_armed = state == 'armed'
        is_play  = state == 'playing'
        is_dub   = state == 'overdubbing'
        is_stop  = state == 'stopped'

        blink    = int(time.time() * 2) % 2   # alternates 0/1 at 2 Hz
        now      = time.time()

        # ── helpers ───────────────────────────────────────────────────────────
        def _bar_markers(n_bars: int, tl_w: int, chars: list) -> None:
            """Stamp bar-boundary dividers onto the character list in place."""
            for b in range(1, n_bars):
                pos = round(tl_w * b / n_bars)
                if 0 < pos < tl_w and chars[pos] not in ('█', '▶'):
                    chars[pos] = '│'

        # ── Clear flash: override line 1 for 1 second after ctrl+x ───────────
        # Checked first so it takes priority over all other states.
        _show_clear_flash = (now - self._looper_clear_ts) < 1.0

        # ── Line 1: state icon + timeline + position ──────────────────────────
        # Budget: 2 (left pad + icon gap) + icon_w + 2 (brackets) + tl + 2 (brackets) + pos_w
        icon_w   = 8    # "● REC  " or "▶ PLAY " etc.
        pos_w    = 20   # " bar 8/8 · beat 4 " worst case
        tl_w     = max(8, width - icon_w - 4 - pos_w - 4)

        if is_armed:
            # Blink the icon; timeline shows an empty bar-cap grid waiting for input.
            if blink:
                icon = "[bold red]● REC[/bold red]"
                tl_chars = ['─'] * tl_w
            else:
                icon = "[dim red]● REC[/dim red]"
                tl_chars = ['·'] * tl_w
            # Overlay cap bar markers so user can see bar structure.
            cap_bars = self._looper_bars
            _bar_markers(cap_bars, tl_w, tl_chars)
            colored_tl = f"[dim]{''.join(tl_chars)}[/dim]"
            pos_label  = f"[yellow] waiting for note[/yellow]"

        elif is_rec:
            icon      = "[bold red]● REC[/bold red]"
            cap_bars  = self._looper_bars
            beat_abs  = bar * 4 + beat
            beats_cap = cap_bars * 4
            filled    = max(0, min(round(tl_w * beat_abs / max(1, beats_cap)), tl_w))
            # Build chars: recorded=█, playhead=▶ at frontier, remaining=·
            # Place ▶ before bar-marker stamping so markers skip the playhead cell.
            tl_chars  = list('·' * tl_w)
            for i in range(filled):
                tl_chars[i] = '█'
            if filled < tl_w:
                tl_chars[filled] = '▶'
            _bar_markers(cap_bars, tl_w, tl_chars)
            # Colorize: red recorded block | bold-red playhead | dim remaining cap
            recorded_s  = ''.join(tl_chars[:filled])
            playhead_s  = tl_chars[filled] if filled < tl_w else ''
            remaining_s = ''.join(tl_chars[filled + 1:]) if filled < tl_w else ''
            colored_tl  = (f"[red]{recorded_s}[/red]"
                           f"[bold red]{playhead_s}[/bold red]"
                           f"[dim]{remaining_s}[/dim]")
            pos_label   = f"[red] bar {bar + 1}/{cap_bars} · beat {beat + 1}[/red]"

        elif is_dub:
            icon      = "[bold yellow]⊕ DUB[/bold yellow]"
            beat_abs  = bar * 4 + beat
            beats_tot = total * 4 if total > 0 else 1
            filled    = max(0, min(round(tl_w * beat_abs / beats_tot), tl_w))
            tl_chars  = list('░' * tl_w)
            for i in range(filled):
                tl_chars[i] = '█'
            if filled < tl_w:
                tl_chars[filled] = '▶'
            _bar_markers(total if total > 0 else 1, tl_w, tl_chars)
            recorded_s  = ''.join(tl_chars[:filled])
            playhead_s  = tl_chars[filled] if filled < tl_w else ''
            remaining_s = ''.join(tl_chars[filled + 1:]) if filled < tl_w else ''
            colored_tl  = (f"[yellow]{recorded_s}[/yellow]"
                           f"[bold yellow]{playhead_s}[/bold yellow]"
                           f"[dim green]{remaining_s}[/dim green]")
            pos_label   = f"[yellow] bar {bar + 1}/{total} · beat {beat + 1}[/yellow]"

        elif is_play and total > 0:
            icon      = "[bold green]▶ PLAY[/bold green]"
            beat_abs  = bar * 4 + beat
            beats_tot = total * 4
            head      = max(0, min(round(tl_w * beat_abs / max(1, beats_tot)), tl_w - 1))
            tl_chars  = list('░' * tl_w)
            tl_chars[head] = '▶'
            _bar_markers(total, tl_w, tl_chars)
            before_s   = ''.join(tl_chars[:head])
            cursor_s   = tl_chars[head]
            after_s    = ''.join(tl_chars[head + 1:])
            colored_tl = (f"[green]{before_s}[/green]"
                          f"[bold green]{cursor_s}[/bold green]"
                          f"[dim]{after_s}[/dim]")
            pos_label  = f"[green] bar {bar + 1}/{total} · beat {beat + 1}[/green]"

        elif is_stop and total > 0:
            icon      = "[dim]■ STOP[/dim]"
            tl_chars  = list('░' * tl_w)
            _bar_markers(total, tl_w, tl_chars)
            colored_tl = f"[dim]{''.join(tl_chars)}[/dim]"
            pos_label  = f"[dim] {total} bar loop · stopped[/dim]"

        else:
            icon       = "[dim]■ STOP[/dim]"
            colored_tl = f"[dim]{'─' * tl_w}[/dim]"
            pos_label  = f"[dim] no loop[/dim]"

        if _show_clear_flash:
            # Override the entire line 1 with a red blink for 1 second.
            empty_tl = f"[dim]{'─' * tl_w}[/dim]"
            if blink:
                line1 = f" [bold red]✕ LOOP CLEARED[/bold red]  [dim]▐[/dim]{empty_tl}[dim]▌[/dim]"
            else:
                line1 = f" [dim]✕ loop cleared[/dim]  [dim]▐{('─' * tl_w)}▌[/dim]"
        else:
            line1 = f" {icon}  [dim]▐[/dim]{colored_tl}[dim]▌[/dim]{pos_label}"

        # ── Lines 2 + 3: buttons aligned directly above their key hints ─────────
        # Each slot has a fixed plain width = max(label_w, hint_w) + 2 padding.
        # Both lines use identical column widths so labels sit exactly above hints.
        # IMPORTANT: never use ASCII [ ] inside Rich markup — Rich will try to
        # parse them as tags (e.g. "[● REC]" → MarkupError).  Use plain bold
        # color for the active state; the contrast vs dim is sufficient.
        def _col(label: str, hint: str, active: bool, color: str) -> tuple:
            """Return (btn_markup, hint_plain, col_width)."""
            col_w   = max(len(label), len(hint)) + 2
            lpad    = (col_w - len(label)) // 2
            rpad    = col_w - len(label) - lpad
            hpad_l  = (col_w - len(hint)) // 2
            hpad_r  = col_w - len(hint) - hpad_l
            if active:
                # Bold + underline distinguishes active from idle without brackets.
                btn = ' ' * lpad + f"[bold underline {color}]{label}[/bold underline {color}]" + ' ' * rpad
            else:
                btn = f"[dim]{' ' * lpad}{label}{' ' * rpad}[/dim]"
            hint_str = ' ' * hpad_l + hint + ' ' * hpad_r
            return btn, hint_str, col_w

        # play/stop shows current-state icon but always occupies the same width.
        play_label  = "PLAY/STOP"
        play_active = is_play or (is_stop and total > 0)
        play_color  = 'green' if is_play else 'white'

        cols = [
            _col("● REC",      "^r · rec",       is_rec or is_armed, 'red'),
            _col(play_label,   "^p · play/stop",  play_active,        play_color),
            _col("⊕ DUB",      "^b · dub",        is_dub,             'yellow'),
            _col("✕ CLR",      "^x · clear",      False,              'white'),
            _col(f"{self._looper_bars}B", "1/2/4/8", False,           'cyan'),
        ]
        if not self._IS_ARM:
            cols.append(_col("Q 1/16", "^g · quant", quantize, 'cyan'))

        total_col_w = sum(c[2] for c in cols)
        outer_pad   = max(0, (width - total_col_w) // 2)
        pad_s       = ' ' * outer_pad

        line2 = pad_s + ''.join(c[0] for c in cols)
        line3 = f"[dim]{pad_s}{''.join(c[1] for c in cols)}[/dim]"

        return f"{line1}\n{line2}\n{line3}"

    def _update_looper_bar(self):
        """Poll looper state from shared memory and refresh the bar widget."""
        try:
            bar_widget = self.query_one("#looper-bar")
        except Exception:
            return
        if not self._looper_visible:
            return
        try:
            ls = self.synth_engine.get_looper_state()
            bar_widget.update(self._fmt_looper_bar(
                ls['state'], ls['bar'], ls['total_bars'], ls['beat'],
                width=self.size.width, quantize=ls.get('quantize', False),
            ))
        except Exception:
            pass

    def action_toggle_looper(self):
        """Show or hide the looper control bar (L key)."""
        self._looper_visible = not self._looper_visible
        try:
            bar_widget = self.query_one("#looper-bar")
            bar_widget.display = self._looper_visible
            if self._looper_visible:
                self._update_looper_bar()
                if self._looper_poll_timer is None:
                    self._looper_poll_timer = self.set_interval(
                        1 / 8, self._update_looper_bar)
            else:
                if self._looper_poll_timer is not None:
                    self._looper_poll_timer.stop()
                    self._looper_poll_timer = None
        except Exception:
            pass

    def action_looper_record(self):
        """Arm for recording.  Only valid when stopped (no loop or cleared)."""
        if not self._looper_visible:
            return
        ls = self.synth_engine.get_looper_state()
        if ls['state'] == 'stopped':
            self.synth_engine.looper_record()

    def action_looper_stop(self):
        """Play/stop transport toggle.  Playback always starts from bar 1.

        stopped + loop exists  → rewind to bar 1, then play
        stopped + no loop      → no-op
        armed                  → cancel arm, back to stopped
        recording              → quantize to bar, rewind, start playback
        playing / overdubbing  → stop, rewind so next play starts from bar 1,
                                 release any stuck notes
        """
        if not self._looper_visible:
            return
        ls = self.synth_engine.get_looper_state()
        state = ls['state']
        if state == 'stopped' and ls['total_bars'] > 0:
            # Always start from the top.
            self.synth_engine.looper_go_to_start()
            self.synth_engine.looper_play()
        elif state in ('armed', 'recording', 'playing', 'overdubbing'):
            self.synth_engine.looper_stop()
            # Rewind immediately so the next ctrl+p play starts from bar 1.
            self.synth_engine.looper_go_to_start()
            # On the desktop the engine lets go of the loop's own notes. A soft
            # silence here also cut the loop's first notes as it began to play.
            if self._IS_ARM:
                self.synth_engine.soft_all_notes_off()

    def action_looper_dub(self):
        """Toggle overdub layer.

        playing      → arm overdub (layer over existing loop)
        overdubbing  → finish overdub, return to normal playback
        """
        if not self._looper_visible:
            return
        ls = self.synth_engine.get_looper_state()
        state = ls['state']
        if state == 'playing':
            self.synth_engine.looper_record()
        elif state == 'overdubbing':
            self.synth_engine.looper_stop()

    def action_looper_quantize(self):
        """Turn quantize on or off (ctrl+g): the loop plays on the nearest 1/16.

        What was played is kept, so turning it off brings back its timing.
        """
        if not self._looper_visible or self._IS_ARM:
            return
        self.synth_engine.looper_toggle_quantize()

    def action_looper_clear(self):
        """Erase the loop (ctrl+x).

        Releases stuck notes, drains stale looper note events from the ring
        buffer so they don't bleed into the next recording's visualizer feed,
        and triggers a 1-second visual flash so the user gets clear feedback.
        """
        if not self._looper_visible:
            return
        self.synth_engine.looper_clear()
        if self._IS_ARM:
            self.synth_engine.soft_all_notes_off()
        # Drain any pending looper note events so the second recording starts clean.
        try:
            self.synth_engine.get_looper_note_events()
        except Exception:
            pass
        self._looper_clear_ts = time.time()

    def action_randomize(self):
        """Roll a curated patch: an archetype (bass, lead, pad ...) with every section drawn for it."""
        if self._tine_active():
            self._rolled_archetype = None
            self._roll_tine()
            self._finish_randomize()
            return
        if self._IS_ARM:
            self._roll_classic()    # the ARM build keeps its original roll
        else:
            self._rolled_archetype, settings = roll_patch(random)
            self._apply_params(settings, engine_push=False)
        self._finish_randomize()

    def _roll_classic(self) -> None:
        """Random oscillator, filter and amp envelope; everything else stays as it was."""
        self._rolled_archetype = None
        self.waveform = random.choice(["pure_sine", "sine", "square", "sawtooth", "triangle", "semicircle", "pointy"])
        self.octave = random.choices([-2, -1, 0, 1, 2], weights=[1, 2, 4, 2, 1])[0]
        self.amp_level = 0.95  # Always set to 95% (not randomized)
        self.cutoff = round(10 ** random.uniform(math.log10(200), math.log10(18000)), 1)
        self.hpf_cutoff = round(10 ** random.uniform(math.log10(20), math.log10(800)), 1)
        self.resonance = round(random.choices(
            [random.uniform(0.0, 0.3), random.uniform(0.3, 0.65), random.uniform(0.65, 1.0)],
            weights=[50, 35, 15]
        )[0], 2)
        self.hpf_resonance = round(random.choices(
            [0.0, random.uniform(0.0, 0.4), random.uniform(0.4, 1.0)],
            weights=[60, 30, 10]
        )[0], 2)
        self.voice_type = random.choice(["mono", "poly", "unison"])
        self.attack = round(10 ** random.uniform(math.log10(0.008), math.log10(2.0)), 4)
        self.decay = round(10 ** random.uniform(math.log10(0.005), math.log10(2.0)), 4)
        self.sustain = round(random.choices(
            [random.uniform(0.0, 0.3), random.uniform(0.3, 0.7), random.uniform(0.7, 1.0)],
            weights=[25, 35, 40]
        )[0], 2)
        self.release = round(10 ** random.uniform(math.log10(0.008), math.log10(3.0)), 4)

        self._take_rank2({})    # a rolled patch has no hidden layer
        # Randomize Filter EG amount only; timing params stay at defaults for musicality
        self.feg_amount = round(random.uniform(0.5, 1.0), 2)
        self.synth_engine.update_parameters(feg_amount=self.feg_amount)

    def _roll_tine(self) -> None:
        """Random settings for the electric piano, among the controls it leaves open."""
        for name in self._knobs().values():
            setattr(self, name, round(random.uniform(0.0, 1.0), 2))
        self.partial_decay = round(random.uniform(0.2, 0.8), 2)
        self.amp_level = 0.95
        self.cutoff = round(10 ** random.uniform(math.log10(1500), math.log10(9000)), 1)
        self.hpf_cutoff = round(10 ** random.uniform(math.log10(20), math.log10(150)), 1)
        low, high = self._TINE_DAMPER_RANGE
        self.release = round(10 ** random.uniform(math.log10(low), math.log10(high)), 4)
        # Tremolo on some of the rolls only
        self.lfo_shape = random.choice(["sine", "triangle"])
        self.lfo_freq = round(random.uniform(2.0, 6.5), 2)
        self.lfo_depth = random.choice([0.0, 0.0, round(random.uniform(0.3, 1.0), 2)])

    def _finish_randomize(self) -> None:
        """Send rolled settings to the engine and show them as an unsaved patch."""
        # Enqueue mute gate BEFORE the param update so the engine fades out
        # before the new waveform/octave/envelope params take effect — this
        # prevents a click on any currently held notes.  Both events are drained
        # in the same _process_midi_events() call, so the fade-in that follows
        # plays back with the new params already active.
        self.synth_engine.midi_event_queue.put({'type': 'mute_gate'})
        self._push_params_to_engine()
        self._refresh_all_displays()

        # Generate suggested name for the randomized parameters
        # (user can save manually if they want)
        self._suggested_preset_name = self.preset_manager._unique_musical_name()

        # Mark as unsaved since parameters have changed
        self._current_preset = None
        self._preset_index = -1
        self._dirty = True

        self._update_preset_ui()
        self._autosave_state()

        # Show 🎲 Randomized! indicator in preset bar (avoids audio thread blocking)
        self._show_randomized_indicator()

    def action_randomize_focused(self):
        """Shift+Minus — randomize only the currently highlighted parameter.

        Each parameter type picks a value from a musically useful range
        using the same distributions as the full randomize action.
        Only active in focus mode — silently ignored when unfocused.
        """
        if not self._focused():
            return
        sec   = self._focus_section
        pidx  = self._focus_param
        params = self._params_of(sec)
        if not params or pidx >= len(params):
            return
        name = params[pidx]

        # ── Oscillator ────────────────────────────────────────────
        if sec == "oscillator":
            if name == "Wave":
                self.waveform = random.choice(["pure_sine", "sine", "square", "sawtooth", "triangle", "semicircle", "pointy"])
                self.synth_engine.update_parameters(waveform=self.waveform)
                if self.waveform_display: self.waveform_display.update(self._fmt_waveform())
                if self.waveform_shape_display: self.waveform_shape_display.update(self._fmt_waveform_shape())
                self._sync_tine_rows()
            elif name in self._ALL_KNOBS:
                self._set_tine_knob(name, round(random.uniform(0.0, 1.0), 2))
            elif name == "Octave":
                self.octave = random.choices([-2, -1, 0, 1, 2], weights=[1, 2, 4, 2, 1])[0]
                self.synth_engine.update_parameters(octave=self.octave)
                if self.octave_display: self.octave_display.update(self._fmt_octave())
            elif name == "Drive":
                pass  # Drive excluded from randomization — user sets this manually
        # ── Filter ────────────────────────────────────────────────
        elif sec == "filter":
            if name == "HPF Cut":
                top = TINE_HPF_MAX if self._tine_active() else 3000.0
                self.hpf_cutoff = round(10 ** random.uniform(math.log10(20), math.log10(top)), 1)
                self.synth_engine.update_parameters(hpf_cutoff=self.hpf_cutoff)
                if self.hpf_cutoff_display: self.hpf_cutoff_display.update(self._fmt_hpf_cutoff())
            elif name == "HPF Pk":
                self.hpf_resonance = round(random.uniform(0.0, 1.0), 2)
                self.synth_engine.update_parameters(hpf_resonance=self.hpf_resonance)
                if self.hpf_resonance_display: self.hpf_resonance_display.update(self._fmt_hpf_resonance())
            elif name == "LPF Cut":
                self.cutoff = round(10 ** random.uniform(math.log10(200), math.log10(18000)), 1)
                self.synth_engine.update_parameters(cutoff=self.cutoff)
                if self.cutoff_display: self.cutoff_display.update(self._fmt_cutoff())
            elif name == "LPF Pk":
                self.resonance = round(random.choices(
                    [random.uniform(0.0, 0.3), random.uniform(0.3, 0.65), random.uniform(0.65, 0.9)],
                    weights=[50, 35, 15])[0], 2)
                self.synth_engine.update_parameters(resonance=self.resonance)
                if self.resonance_display: self.resonance_display.update(self._fmt_resonance())
            elif name == "Route":
                pass  # Filter routing excluded from randomization — user sets this manually
            elif name == "KTrack":
                pass  # Key tracking excluded from randomization — user sets this manually
        # ── Amp EG ────────────────────────────────────────────────
        elif sec == "amp_eg":
            if name == "Attack":
                self.attack = round(10 ** random.uniform(math.log10(0.008), math.log10(2.0)), 4)
                self.synth_engine.update_parameters(attack=self.attack)
                if self.attack_display: self.attack_display.update(self._fmt_time(self.attack))
            elif name == "Decay":
                self.decay = round(10 ** random.uniform(math.log10(0.005), math.log10(2.0)), 4)
                self.synth_engine.update_parameters(decay=self.decay)
                if self.decay_display: self.decay_display.update(self._fmt_time(self.decay))
            elif name == "Sustain":
                self.sustain = round(random.choices(
                    [random.uniform(0.0, 0.3), random.uniform(0.3, 0.7), random.uniform(0.7, 1.0)],
                    weights=[25, 35, 40])[0], 2)
                self.synth_engine.update_parameters(sustain=self.sustain)
                if self.sustain_display: self.sustain_display.update(self._fmt_knob(self.sustain, 0.0, 1.0, f"{int(self.sustain * 100)}%"))
            elif name == "Release":
                low, high = (self._TINE_DAMPER_RANGE if self._tine_active()
                             else (0.008, 3.0) if IS_ARM else (0.035, 6.0))
                self.release = round(10 ** random.uniform(math.log10(low), math.log10(high)), 4)
                self.synth_engine.update_parameters(release=self.release)
                if self.release_display: self.release_display.update(self._fmt_time(self.release))
            elif name == "Vel":
                pass  # Velocity depth excluded from randomization — user sets this manually
        # ── Filter EG ─────────────────────────────────────────────
        elif sec == "filter_eg":
            label = name
            if label in self._PIANO_TUNING_ROWS:
                return  # Tuning excluded from randomization; user sets this manually
            if label == "Atk":
                self.feg_attack = round(random.uniform(0.008, 2.0), 3)
                self.synth_engine.update_parameters(feg_attack=self.feg_attack)
                if self.feg_attack_display: self.feg_attack_display.update(self._fmt_time(self.feg_attack))
            elif label == "Dcy":
                self.feg_decay = round(random.uniform(0.005, 2.0), 3)
                self.synth_engine.update_parameters(feg_decay=self.feg_decay)
                if self.feg_decay_display: self.feg_decay_display.update(self._fmt_time(self.feg_decay))
            elif label == "Sus":
                self.feg_sustain = round(random.uniform(0.0, 1.0), 2)
                self.synth_engine.update_parameters(feg_sustain=self.feg_sustain)
                if self.feg_sustain_display: self.feg_sustain_display.update(self._fmt_knob(self.feg_sustain, 0.0, 1.0, f"{int(self.feg_sustain * 100)}%"))
            elif label == "Rel":
                self.feg_release = round(random.uniform(0.01, 2.0 if IS_ARM else 4.0), 3)
                self.synth_engine.update_parameters(feg_release=self.feg_release)
                if self.feg_release_display: self.feg_release_display.update(self._fmt_time(self.feg_release))
            elif label == "Amount":
                # Desktop amounts are octaves of sweep (6 at full), ARM keeps its Hz scale
                low, high = (0.5, 1.0) if self._IS_ARM else (0.1, 0.4)
                self.feg_amount = round(random.uniform(low, high), 2)
                self.synth_engine.update_parameters(feg_amount=self.feg_amount)
                if self.feg_amount_display: self.feg_amount_display.update(self._fmt_feg_amount())
            self._mark_dirty(); self._autosave_state()
        # ── LFO ───────────────────────────────────────────────────
        elif sec == "lfo":
            if name == "Rate":
                self.lfo_freq = round(10 ** random.uniform(math.log10(0.05), math.log10(20.0)), 3)
                self.synth_engine.update_parameters(lfo_freq=self.lfo_freq)
                if self.lfo_rate_display: self.lfo_rate_display.update(self._fmt_lfo_rate())
            elif name == "Depth":
                self.lfo_depth = round(random.uniform(0.0, 1.0), 2)
                self.synth_engine.update_parameters(lfo_depth=self.lfo_depth)
                if self.lfo_depth_display: self.lfo_depth_display.update(self._fmt_knob(self.lfo_depth, 0.0, 1.0, f"{int(self.lfo_depth * 100)}%"))
            elif name == "Shape":
                self.lfo_shape = random.choice(["sine", "triangle", "square", "sample_hold"])
                self.synth_engine.update_parameters(lfo_shape=self.lfo_shape)
                if self.lfo_shape_display: self.lfo_shape_display.update(self._fmt_lfo_shape())
            elif name == "Target":
                self.lfo_target = random.choice(["all", "vco", "vcf", "vca"])
                self.synth_engine.update_parameters(lfo_target=self.lfo_target)
                if self.lfo_target_display: self.lfo_target_display.update(self._fmt_lfo_target())
        # ── Chorus ────────────────────────────────────────────────
        elif sec == "chorus":
            if name == "Rate":
                self.chorus_rate = round(10 ** random.uniform(math.log10(0.1), math.log10(10.0)), 2)
                self.synth_engine.update_parameters(chorus_rate=self.chorus_rate)
                if self.chorus_rate_display: self.chorus_rate_display.update(self._fmt_chorus_rate())
            elif name == "Depth":
                self.chorus_depth = round(random.uniform(0.0, 1.0), 2)
                self.synth_engine.update_parameters(chorus_depth=self.chorus_depth)
                if self.chorus_depth_display: self.chorus_depth_display.update(self._fmt_knob(self.chorus_depth, 0.0, 1.0, f"{int(self.chorus_depth * 100)}%"))
            elif name == "Mix":
                self.chorus_mix = round(random.uniform(0.0, 0.8), 2)
                self.synth_engine.update_parameters(chorus_mix=self.chorus_mix)
                if self.chorus_mix_display: self.chorus_mix_display.update(self._fmt_knob(self.chorus_mix, 0.0, 1.0, f"{int(self.chorus_mix * 100)}%"))
            elif name == "Voices":
                self.chorus_voices = random.randint(1, 4)
                self.synth_engine.update_parameters(chorus_voices=self.chorus_voices)
                if self.chorus_voices_display: self.chorus_voices_display.update(self._fmt_chorus_voices())
        # ── FX Delay ──────────────────────────────────────────────
        elif sec == "fx":
            if name == "Delay Time":
                self.delay_time = round(random.uniform(0.05, 2.0), 3)
                self.synth_engine.update_parameters(delay_time=self.delay_time)
                if self.delay_time_display: self.delay_time_display.update(self._fmt_delay_time())
            elif name == "Delay Fdbk":
                self.delay_feedback = round(random.uniform(0.0, 0.85), 2)
                self.synth_engine.update_parameters(delay_feedback=self.delay_feedback)
                if self.delay_feedback_display: self.delay_feedback_display.update(self._fmt_knob(self.delay_feedback, 0.0, 0.9, f"{int(self.delay_feedback * 100)}%"))
            elif name == "Delay Mix":
                self.delay_mix = round(random.uniform(0.0, 0.8), 2)
                self.synth_engine.update_parameters(delay_mix=self.delay_mix)
                if self.delay_mix_display: self.delay_mix_display.update(self._fmt_knob(self.delay_mix, 0.0, 1.0, f"{int(self.delay_mix * 100)}%"))
            # Rev Size is a placeholder — no-op
        # ── Arpeggio ──────────────────────────────────────────────
        elif sec == "arpeggio":
            if name == "Mode":
                self.arp_mode = random.choice(["up", "down", "up_down", "random"])
                self.synth_engine.update_parameters(arp_mode=self.arp_mode)
                if self.arp_mode_display: self.arp_mode_display.update(self._fmt_arp_mode())
            elif name == "BPM":
                self.arp_bpm = float(random.randrange(60, 181, 5))
                self.config_manager.set_bpm(int(self.arp_bpm))
                self.synth_engine.update_parameters(arp_bpm=self.arp_bpm)
                if self.arp_bpm_display: self.arp_bpm_display.update(self._fmt_knob(self.arp_bpm, 50.0, 300.0, f"{int(self.arp_bpm)} BPM"))
            elif name == "Gate":
                self.arp_gate = round(random.uniform(0.1, 0.95), 2)
                self.synth_engine.update_parameters(arp_gate=self.arp_gate)
                if self.arp_gate_display: self.arp_gate_display.update(self._fmt_knob(self.arp_gate, 0.05, 1.0, f"{int(self.arp_gate * 100)}%"))
            elif name == "Range":
                self.arp_range = random.randint(1, 4)
                self.synth_engine.update_parameters(arp_range=self.arp_range)
                if self.arp_range_display: self.arp_range_display.update(self._fmt_arp_range())
            elif name == "ON/OFF":
                self._do_toggle_arp_enabled()   # toggle is more useful than random bool
        # ── Mixer ─────────────────────────────────────────────────
        elif sec == "mixer":
            if name == "Voice Type":
                self.voice_type = random.choice(["mono", "poly", "unison"])
                self.synth_engine.update_parameters(voice_type=self.voice_type)
                if self.voice_type_display:
                    self.voice_type_display.update(self._fmt_voice_type())
            elif name == "Amp":
                # Amp is always 95% — not randomized
                pass
            elif name == "Master Vol":
                self.master_volume = round(random.uniform(0.5, 1.0), 2)
                self.synth_engine.update_parameters(master_volume=self.master_volume)
                if self.master_volume_display: self.master_volume_display.update(self._fmt_knob(self.master_volume, 0.0, 1.0, f"{int(self.master_volume * 100)}%"))

        self._mark_dirty()
        self._autosave_state()
        self._show_notification(f"🎲 {name} randomized!", timeout=1)

    # ── Display refresh ──────────────────────────────────────────

    def _update_display(self, key: str, widget, value: str) -> None:
        """Update a display widget only when the formatted value has changed.

        Skips the Textual .update() call (which marks the widget dirty and
        schedules a render) when the string is identical to the last render.
        On ARM this eliminates the majority of ANSI writes per refresh cycle
        since most parameters are stable between CC gestures.
        """
        if widget and self._display_cache.get(key) != value:
            self._display_cache[key] = value
            widget.update(value)

    def _refresh_all_displays(self):
        with self._as_heard():
            self._refresh_values()
        self._refresh_tine_knobs()
        self._sync_tine_rows()

    def _refresh_values(self):
        u = self._update_display
        u("waveform",       self.waveform_display,        self._fmt_waveform())
        u("waveform_shape", self.waveform_shape_display,   self._fmt_waveform_shape())
        u("noise",          self.noise_display,            self._fmt_knob(self.noise_level, 0.0, 1.0, f"{int(self.noise_level * 100)}%"))
        u("partial_decay",  self.partial_decay_display,    self._fmt_knob(self.partial_decay, 0.0, 1.0, f"{int(self.partial_decay * 100)}%"))
        u("octave",         self.octave_display,           self._fmt_octave())
        u("hpf_cutoff",     self.hpf_cutoff_display,       self._fmt_hpf_cutoff())
        u("hpf_resonance",  self.hpf_resonance_display,    self._fmt_hpf_resonance())
        u("cutoff",         self.cutoff_display,           self._fmt_cutoff())
        u("resonance",      self.resonance_display,        self._fmt_resonance())
        u("filter_drive",   self.filter_drive_display,     self._fmt_filter_drive())
        u("filter_routing", self.filter_routing_display,   self._fmt_filter_routing())
        u("key_tracking",   self.key_tracking_display,     self._fmt_key_tracking())
        u("attack",         self.attack_display,           self._fmt_time(self.attack))
        u("decay",          self.decay_display,            self._fmt_time(self.decay))
        u("sustain",        self.sustain_display,          self._fmt_knob(self.sustain, 0.0, 1.0, f"{int(self.sustain * 100)}%"))
        u("release",        self.release_display,          self._fmt_time(self.release))
        u("vel_depth",      self.vel_depth_display,        self._fmt_vel_depth())
        # Filter EG
        u("feg_attack",     self.feg_attack_display,       self._fmt_time(self.feg_attack))
        u("feg_decay",      self.feg_decay_display,        self._fmt_time(self.feg_decay))
        u("feg_sustain",    self.feg_sustain_display,      self._fmt_knob(self.feg_sustain, 0.0, 1.0, f"{int(self.feg_sustain * 100)}%"))
        u("feg_release",    self.feg_release_display,      self._fmt_time(self.feg_release))
        u("feg_amount",     self.feg_amount_display,       self._fmt_feg_amount())
        for name, display in self.piano_tuning_displays.items():
            u(f"piano-{name}", display, self._fmt_piano_tuning(name))
        # Mixer
        u("voice_type",     self.voice_type_display,       self._fmt_voice_type())
        u("amp",            self.amp_display,              self._fmt_knob(self.amp_level, 0.0, 1.0, f"{int(self.amp_level * 100)}%"))
        u("master_volume",  self.master_volume_display,    self._fmt_knob(self.master_volume, 0.0, 1.0, f"{int(self.master_volume * 100)}%"))
        # LFO
        u("lfo_rate",       self.lfo_rate_display,         self._fmt_lfo_rate())
        u("lfo_depth",      self.lfo_depth_display,        self._fmt_knob(self.lfo_depth, 0.0, 1.0, f"{int(self.lfo_depth * 100)}%"))
        u("lfo_shape",      self.lfo_shape_display,        self._fmt_lfo_shape())
        u("lfo_target",     self.lfo_target_display,       self._fmt_lfo_target())
        # Chorus
        u("chorus_rate",    self.chorus_rate_display,      self._fmt_chorus_rate())
        u("chorus_depth",   self.chorus_depth_display,     self._fmt_knob(self.chorus_depth, 0.0, 1.0, f"{int(self.chorus_depth * 100)}%"))
        u("chorus_mix",     self.chorus_mix_display,       self._fmt_knob(self.chorus_mix, 0.0, 1.0, f"{int(self.chorus_mix * 100)}%"))
        u("chorus_voices",  self.chorus_voices_display,    self._fmt_chorus_voices())
        # FX Delay
        u("delay_time",     self.delay_time_display,       self._fmt_delay_time())
        u("delay_feedback", self.delay_feedback_display,   self._fmt_knob(self.delay_feedback, 0.0, 0.9, f"{int(self.delay_feedback * 100)}%"))
        u("delay_mix",      self.delay_mix_display,        self._fmt_knob(self.delay_mix, 0.0, 1.0, f"{int(self.delay_mix * 100)}%"))
        # Arpeggio
        u("arp_mode",       self.arp_mode_display,         self._fmt_arp_mode())
        u("arp_bpm",        self.arp_bpm_display,          self._fmt_knob(self.arp_bpm, 50.0, 300.0, f"{int(self.arp_bpm)} BPM"))
        u("arp_gate",       self.arp_gate_display,         self._fmt_knob(self.arp_gate, 0.05, 1.0, f"{int(self.arp_gate * 100)}%"))
        u("arp_range",      self.arp_range_display,        self._fmt_arp_range())
        u("arp_enabled",    self.arp_enabled_display,      self._fmt_bool_toggle(self.arp_enabled, "ARP ON", "ARP OFF"))

    # ── Rendering helpers ────────────────────────────────────────

    # Inner width of a section column (characters between the border chars).
    _W = 26

    def _section_top(self, title: str, focused: bool = False) -> str:
        """Rounded-corner section header. Cyan + ◈ marker when focused."""
        inner = self._W
        marker = " ◈" if focused else ""
        title_padded = f" {title}{marker} "
        dashes = max(0, inner - len(title_padded))
        lp = dashes // 2
        rp = dashes - lp
        color = "#00ffff" if focused else "#a06000"
        return f"[bold {color}]╭{'─' * lp}{title_padded}{'─' * rp}╮[/]"

    def _section_bottom(self) -> str:
        """Rounded-corner section footer: ╰────────────╯"""
        return f"[bold #a06000]╰{'─' * self._W}╯[/]"

    def _row_label(self, name: str, key: str, active: bool = False) -> str:
        """Row label. When active=True the name glows bright cyan (focused param)."""
        inner = self._W
        key_str = f" {key}" if key else ""
        left  = f" {name}"
        right = f"{key_str} "
        gap   = max(0, inner - len(left) - len(right))
        line  = left + " " * gap + right
        if active:
            return f"[#00ffff]│[bold]{line}[/]│[/#00ffff]"
        return f"[#a06000]│[/#a06000][#332200]{line}[/#332200][#a06000]│[/#a06000]"

    def _row_sep(self) -> str:
        """Thin separator row inside a section."""
        return f"[#a06000]│[dim]{'─' * self._W}[/dim]│[/#a06000]"

    def _fmt_piano_tuning(self, name: str) -> str:
        """The choice now made on a tuning row, between the arrows that step it."""
        key, choices = self._PIANO_TUNING_ROWS[name]
        value = getattr(self, key)
        value = value if value in choices else choices[0]
        names = {"Tuning": TUNINGS, "Temper": TEMPERAMENTS, "Key": KEY_NAMES, "Listen": LISTENS}
        shown = names[name][value]
        plain = f"‹ {shown} ›"
        pad = max(0, self._W - len(plain))
        return (f"[#a06000]│[/]{' ' * (pad // 2)}[bold #d79b00]{plain}[/]"
                f"{' ' * (pad - pad // 2)}[#a06000]│[/]")

    # ── Tine knobs: two rows each, so all three fit where Noise and Shape were ──

    def _fmt_tine_label(self, name: str, active: bool = False) -> str:
        """The row label of a tine knob, with its value on the right."""
        value = f"{round(getattr(self, self._ALL_KNOBS[name]) * 100)}%"
        if name == "Voicing":
            value += " warm"
        return self._row_label(name, value, active=active)

    def _fmt_tine_bar(self, name: str) -> str:
        value = getattr(self, self._ALL_KNOBS[name])
        return self._fmt_knob(value, 0.0, 1.0, "").split("\n")[0]

    # ── Arc-sweep inline knob ─────────────────────────────────────

    def _fmt_knob(self, value: float, min_val: float, max_val: float, label: str) -> str:
        """Two-line arc-sweep control."""
        norm = (value - min_val) / (max_val - min_val) if max_val > min_val else 0.0
        norm = max(0.0, min(1.0, norm))

        track_w = self._W - 2
        filled_f = norm * track_w
        full_blocks = int(filled_f)
        frac = filled_f - full_blocks
        empty_blocks = track_w - full_blocks - (1 if frac > 0 else 0)

        partials = " ▏▎▍▌▋▊▉"
        partial_char = partials[int(frac * 8)] if frac > 0 and full_blocks < track_w else ""

        filled = "█" * full_blocks
        empty  = "░" * max(0, empty_blocks)

        bar_line = (
            f"[#a06000]│◖[/]"
            f"[#00dd00]{filled}[/]"
            f"[#336633]{partial_char}{empty}[/]"
            f"[#a06000]◗│[/]"
        )

        lbl = label[: self._W]
        pad = self._W - len(lbl)
        lp, rp = pad // 2, pad - pad // 2
        label_line = f"[#a06000]│[/]{' ' * lp}[bold #e8c060]{lbl}[/]{' ' * rp}[#a06000]│[/]"

        return f"{bar_line}\n{label_line}"

    # ── Time and frequency formatters ─────────────────────────────

    def _fmt_time(self, t: float) -> str:
        # Log-scale display: min=5ms (lowest of all EG time minimums), max=5s
        log_t = math.log10(max(0.005, t))
        log_min = math.log10(0.005)
        log_max = math.log10(5.0)
        norm = (log_t - log_min) / (log_max - log_min)
        label = f"{t * 1000:.0f}ms" if t < 1.0 else f"{t:.2f}s"
        return self._fmt_knob(norm, 0.0, 1.0, label)

    def _fmt_cutoff(self) -> str:
        log_c = math.log10(max(20.0, self.cutoff))
        log_min = math.log10(20.0)
        log_max = math.log10(20000.0)
        norm = (log_c - log_min) / (log_max - log_min)
        label = f"{self.cutoff / 1000:.2f}kHz" if self.cutoff >= 1000 else f"{self.cutoff:.0f}Hz"
        return self._fmt_knob(norm, 0.0, 1.0, label)

    def _fmt_resonance(self) -> str:
        return self._fmt_knob(self.resonance, 0.0, 1.0, f"{self.resonance * 10:.1f}")

    def _fmt_hpf_cutoff(self) -> str:
        log_c = math.log10(max(20.0, self.hpf_cutoff))
        log_min = math.log10(20.0)
        log_max = math.log10(4000.0)
        norm = (log_c - log_min) / (log_max - log_min)
        label = f"{self.hpf_cutoff / 1000:.2f}kHz" if self.hpf_cutoff >= 1000 else f"{self.hpf_cutoff:.0f}Hz"
        return self._fmt_knob(norm, 0.0, 1.0, label)

    def _fmt_hpf_resonance(self) -> str:
        return self._fmt_knob(self.hpf_resonance, 0.0, 1.0, f"{self.hpf_resonance * 10:.1f}")

    def _fmt_key_tracking(self) -> str:
        """Five-mode selector display for key tracking: 0%·25%·50%·75%·100%."""
        steps = self._KEY_TRACKING_STEPS
        labels = ["0%", "25%", "50%", "75%", "100%"]
        # Find current step
        idx = min(range(len(steps)), key=lambda i: abs(steps[i] - self.key_tracking))
        parts = []
        for i, lbl in enumerate(labels):
            if i == idx:
                parts.append(f"[bold #d79b00 reverse]{lbl}[/]")
            else:
                parts.append(f"[#443300]{lbl}[/]")
        line  = "·".join(parts)
        plain = "·".join(labels)
        pad   = max(0, self._W - len(plain))
        lp    = pad // 2
        rp    = pad - lp
        return f"[#a06000]│[/]{' ' * lp}{line}{' ' * rp}[#a06000]│[/]"

    def _fmt_filter_drive(self) -> str:
        """Filter drive knob display (0.5x–8.0x)."""
        return self._fmt_knob(self.filter_drive, 0.5, 8.0, f"{self.filter_drive:.1f}x")

    _FILTER_ROUTING_LABELS = {
        "lp_hp":    "HP+LP",
        "bp_lp":    "BP+LP",
        "notch_lp": "NT+LP",
        "lp_lp":    "LP+LP",
    }

    def _fmt_filter_routing(self) -> str:
        """Four-mode selector display for filter routing."""
        opts = self._FILTER_ROUTING_OPTIONS
        labels = [self._FILTER_ROUTING_LABELS[o] for o in opts]
        idx = opts.index(self.filter_routing) if self.filter_routing in opts else 0
        parts = []
        for i, lbl in enumerate(labels):
            if i == idx:
                parts.append(f"[bold #d79b00 reverse]{lbl}[/]")
            else:
                parts.append(f"[#443300]{lbl}[/]")
        line  = "·".join(parts)
        plain = "·".join(labels)
        pad   = max(0, self._W - len(plain))
        lp    = pad // 2
        rp    = pad - lp
        return f"[#a06000]│[/]{' ' * lp}{line}{' ' * rp}[#a06000]│[/]"

    def _fmt_vel_depth(self) -> str:
        """Knob display for velocity depth (0%=flat, 100%=full dynamics)."""
        return self._fmt_knob(self.vel_depth, 0.0, 1.0, f"{int(self.vel_depth * 100)}%")

    # ── Waveform selector and shape display ───────────────────────

    def _fmt_waveform(self) -> str:
        # Split into two rows so all tags fit within the section width.
        rows = [
            [("pure_sine", "PSIN"), ("sine", "SIN"), ("square", "SQR"), ("sawtooth", "SAW")],
            [("triangle", "TRI"), ("semicircle", "SC"), ("pointy", "PT"), ("piano_string", "PSTR")],
        ]
        if not self._IS_ARM:
            rows[1].append(("tine", "TINE"))
        lines = []
        for row in rows:
            parts = []
            for key, tag in row:
                if self.waveform == key:
                    parts.append(f"[bold #d79b00 reverse]{tag}[/]")
                else:
                    parts.append(f"[#443300]{tag}[/]")
            line  = " ".join(parts)
            plain = " ".join(tag for _, tag in row)
            pad   = max(0, self._W - len(plain))
            lp    = pad // 2
            rp    = pad - lp
            lines.append(f"[#a06000]│[/]{' ' * lp}{line}{' ' * rp}[#a06000]│[/]")
        return "\n".join(lines)

    def _fmt_waveform_shape(self) -> str:
        shapes = {
            "pure_sine":  ("∿∿∿∿∿∿∿∿∿∿∿∿∿∿∿∿∿∿∿∿", "#005500"),
            "sine":       ("∿∿∿∿∿∿∿∿∿∿∿∿∿∿∿∿∿∿∿∿", "#005500"),
            "square":     ("⌐▀▀▀▀▀▀▀▀▀¬_________", "#005500"),
            "sawtooth":   ("/|/|/|/|/|/|/|/|/|/|", "#005500"),
            "triangle":   ("/\\/\\/\\/\\/\\/\\/\\/\\/\\/\\", "#005500"),
            "semicircle": ("⌢⌢⌢⌢⌢⌢⌢⌢⌢⌢⌢⌢⌢⌢⌢⌢⌢⌢⌢⌢", "#005500"),
            "pointy":        ("∧_∧_∧_∧_∧_∧_∧_∧_∧_∧_", "#005500"),
            "piano_string":  ("♩ ♪ ♫ ♬ ♩ ♪ ♫ ♬ ♩ ♪ ", "#005500"),
            "tine":          ("∿╲∿╲∿╲∿╲∿╲∿╲∿╲∿╲∿╲∿╲", "#005500"),
        }
        shape_str, color = shapes.get(self.waveform, ("~~~~~~~~~~~~~~~~~~~~", "#005500"))
        inner = self._W
        shape_str = shape_str[:inner].center(inner)
        return f"[#a06000]│[/][{color}]{shape_str}[/][#a06000]│[/]"

    def _fmt_dummy_selector(self, options: list, active: int) -> str:
        parts = []
        for i, opt in enumerate(options):
            if i == active:
                parts.append(f"[bold #d79b00 reverse]{opt}[/]")
            else:
                parts.append(f"[#443300]{opt}[/]")
        line  = " ".join(parts)
        plain = " ".join(options)
        pad   = max(0, self._W - len(plain))
        lp    = pad // 2
        rp    = pad - lp
        return f"[#a06000]│[/]{' ' * lp}{line}{' ' * rp}[#a06000]│[/]"

    # ── LFO formatters ────────────────────────────────────────────

    def _fmt_lfo_rate(self) -> str:
        # Log-scale knob: 0.05 Hz → 20 Hz
        log_r = math.log10(max(0.05, self.lfo_freq))
        log_min = math.log10(0.05)
        log_max = math.log10(20.0)
        norm = (log_r - log_min) / (log_max - log_min)
        label = f"{self.lfo_freq:.2f} Hz"
        return self._fmt_knob(norm, 0.0, 1.0, label)

    def _fmt_lfo_shape(self) -> str:
        entries = [("sine", "SIN"), ("triangle", "TRI"), ("square", "SQR"), ("sample_hold", "S&H")]
        parts = []
        for key, tag in entries:
            if self.lfo_shape == key:
                parts.append(f"[bold #d79b00 reverse]{tag}[/]")
            else:
                parts.append(f"[#443300]{tag}[/]")
        line  = " ".join(parts)
        plain = " ".join(tag for _, tag in entries)
        pad   = max(0, self._W - len(plain))
        lp    = pad // 2
        rp    = pad - lp
        return f"[#a06000]│[/]{' ' * lp}{line}{' ' * rp}[#a06000]│[/]"

    def _fmt_lfo_target(self) -> str:
        entries = [("all", "ALL"), ("vco", "VCO"), ("vcf", "VCF"), ("vca", "VCA")]
        parts = []
        for key, tag in entries:
            if self.lfo_target == key:
                parts.append(f"[bold #d79b00 reverse]{tag}[/]")
            else:
                parts.append(f"[#443300]{tag}[/]")
        line  = " ".join(parts)
        plain = " ".join(tag for _, tag in entries)
        pad   = max(0, self._W - len(plain))
        lp    = pad // 2
        rp    = pad - lp
        return f"[#a06000]│[/]{' ' * lp}{line}{' ' * rp}[#a06000]│[/]"

    # ── Chorus formatters ──────────────────────────────────────────

    def _fmt_chorus_rate(self) -> str:
        log_r = math.log10(max(0.1, self.chorus_rate))
        log_min = math.log10(0.1)
        log_max = math.log10(10.0)
        norm = (log_r - log_min) / (log_max - log_min)
        return self._fmt_knob(norm, 0.0, 1.0, f"{self.chorus_rate:.2f} Hz")

    def _fmt_chorus_voices(self) -> str:
        options = ["1", "2", "3", "4"]
        parts = []
        for i, opt in enumerate(options):
            if i + 1 == self.chorus_voices:
                parts.append(f"[bold #d79b00 reverse]{opt}[/]")
            else:
                parts.append(f"[#443300]{opt}[/]")
        line  = " ".join(parts)
        plain = " ".join(options)
        pad   = max(0, self._W - len(plain))
        lp    = pad // 2
        rp    = pad - lp
        return f"[#a06000]│[/]{' ' * lp}{line}{' ' * rp}[#a06000]│[/]"

    # ── FX Delay formatters ────────────────────────────────────────

    def _fmt_delay_time(self) -> str:
        norm = (self.delay_time - 0.05) / (2.0 - 0.05)
        ms   = int(self.delay_time * 1000)
        return self._fmt_knob(norm, 0.0, 1.0, f"{ms} ms")

    def _fmt_feg_amount(self) -> str:
        """Format feg_amount as +XX% or -XX% with knob bar."""
        pct = int(self.feg_amount * 100)
        sign = "+" if pct >= 0 else ""
        return self._fmt_knob(self.feg_amount, -1.0, 1.0, f"{sign}{pct}%")

    def _fmt_disabled_param(self, reason: str = "future") -> str:
        """Grey placeholder for params not yet implemented."""
        lbl   = f"— {reason} —"
        pad   = max(0, self._W - len(lbl))
        lp    = pad // 2
        rp    = pad - lp
        return f"[#a06000]│[/]{' ' * lp}[dim #443300]{lbl}[/]{' ' * rp}[#a06000]│[/]"

    # ── Arpeggio formatters ────────────────────────────────────────

    def _fmt_arp_mode(self) -> str:
        entries = [("up", "UP"), ("down", "DN"), ("up_down", "U+D"), ("random", "RND")]
        parts = []
        for key, tag in entries:
            if self.arp_mode == key:
                parts.append(f"[bold #d79b00 reverse]{tag}[/]")
            else:
                parts.append(f"[#443300]{tag}[/]")
        line  = " ".join(parts)
        plain = " ".join(tag for _, tag in entries)
        pad   = max(0, self._W - len(plain))
        lp    = pad // 2
        rp    = pad - lp
        return f"[#a06000]│[/]{' ' * lp}{line}{' ' * rp}[#a06000]│[/]"

    def _fmt_arp_range(self) -> str:
        options = ["1", "2", "3", "4"]
        parts = []
        for i, opt in enumerate(options):
            if i + 1 == self.arp_range:
                parts.append(f"[bold #d79b00 reverse]{opt}[/]")
            else:
                parts.append(f"[#443300]{opt}[/]")
        line  = " ".join(parts)
        plain = " ".join(options)
        pad   = max(0, self._W - len(plain))
        lp    = pad // 2
        rp    = pad - lp
        return f"[#a06000]│[/]{' ' * lp}{line}{' ' * rp}[#a06000]│[/]"

    def _fmt_bool_toggle(self, value: bool, label_on: str, label_off: str) -> str:
        """Green ON / dimmed OFF toggle display."""
        on_part  = f"[bold #d79b00 reverse]{label_on}[/]"  if value else f"[#443300]{label_on}[/]"
        off_part = f"[#443300]{label_off}[/]"              if value else f"[bold #ff6600 reverse]{label_off}[/]"
        line  = f"{on_part}  {off_part}"
        plain = f"{label_on}  {label_off}"
        pad   = max(0, self._W - len(plain))
        lp    = pad // 2
        rp    = pad - lp
        return f"[#a06000]│[/]{' ' * lp}{line}{' ' * rp}[#a06000]│[/]"

    def _fmt_voice_type(self) -> str:
        """Format voice type as radio button display: ●MONO ○POLY ○UNISON"""
        modes = ["MONO", "POLY", "UNISON"]
        mode_values = ["mono", "poly", "unison"]
        try:
            idx = mode_values.index(self.voice_type.lower())
        except (ValueError, AttributeError):
            idx = 1  # Default to POLY if invalid

        # Display as: ●MONO ○POLY ○UNISON (with selected one highlighted)
        display_parts = []
        for i, mode in enumerate(modes):
            if i == idx:
                display_parts.append(f"[bold #d79b00]●{mode}[/]")
            else:
                display_parts.append(f"[#666666]○{mode}[/]")

        display = " ".join(display_parts)
        # Calculate plain text for padding (without markup)
        plain = " ".join([f"●{m}" if i == idx else f"○{m}" for i, m in enumerate(modes)])
        pad = max(0, self._W - len(plain))
        lp = pad // 2
        rp = pad - lp
        return f"[#a06000]│[/]{' ' * lp}{display}{' ' * rp}[#a06000]│[/]"

    # ── Octave display ────────────────────────────────────────────

    def _fmt_octave(self) -> str:
        feet      = {-2: "32'", -1: "16'", 0: "8'", 1: "4'", 2: "2'"}
        positions = [-2, -1, 0, 1, 2]
        norm      = (self.octave - (-2)) / (2 - (-2))

        track_w    = self._W - 2
        filled_f   = norm * track_w
        full_blocks = int(filled_f)
        frac        = filled_f - full_blocks
        empty_blocks = track_w - full_blocks - (1 if frac > 0 else 0)
        partials     = " ▏▎▍▌▋▊▉"
        partial_char = partials[int(frac * 8)] if frac > 0 and full_blocks < track_w else ""

        filled = "▪" * full_blocks
        empty  = "·" * max(0, empty_blocks)

        bar_line = (
            f"[#a06000]│◖[/]"
            f"[#00dd00]{filled}[/]"
            f"[#336633]{partial_char}{empty}[/]"
            f"[#a06000]◗│[/]"
        )

        dots = "  ".join(
            "[bold #d79b00]●[/]" if p == self.octave else "[#2a1f00]○[/]"
            for p in positions
        )
        dots_plain = "  ".join("●" if p == self.octave else "○" for p in positions)
        dot_pad    = max(0, self._W - len(dots_plain))
        dlp, drp   = dot_pad // 2, dot_pad - dot_pad // 2
        dots_line  = f"[#a06000]│[/]{' ' * dlp}{dots}{' ' * drp}[#a06000]│[/]"

        label      = f"{feet.get(self.octave, '8')} ({self.octave:+d})"
        lpad       = max(0, self._W - len(label))
        llp, lrp   = lpad // 2, lpad - lpad // 2
        label_line = f"[#a06000]│[/]{' ' * llp}[bold #e8c060]{label}[/]{' ' * lrp}[#a06000]│[/]"

        return f"{bar_line}\n{dots_line}\n{label_line}"

    # ── Preset bar ────────────────────────────────────────────────

    def _fmt_preset_bar(self) -> str:
        total = self.preset_manager.count()
        label = f"Randomized: {self._rolled_archetype}!" if self._rolled_archetype else "Randomized!"
        randomized_indicator = f" [bold #d79b00]🎲 {label}[/]" if self._randomized_just_now else ""

        if self._current_preset and total:
            idx   = self._preset_index + 1
            dirty = " [bold yellow]✱[/]" if self._dirty else ""

            # Show origin icon: 👤 for user presets, 🏭 for built-in preset list
            origin_icon = "👤" if self._current_preset.origin == "user" else "🏭"

            return (
                f"[dim #7a4a00]◄[/] {origin_icon} [bold #d79b00]{self._current_preset.name}[/]{dirty}"
                f"  [dim]({idx}/{total})[/]"
                f"  [dim #7a4a00]►[/]{randomized_indicator}"
            )
        elif self._dirty and self._suggested_preset_name:
            # Show suggested name after randomization
            return f"[bold yellow]✱ {self._suggested_preset_name}[/]{randomized_indicator}"
        elif self._dirty:
            return f"[bold yellow]✱ unsaved[/]{randomized_indicator}"
        else:
            return "[dim]— no preset —[/]"
