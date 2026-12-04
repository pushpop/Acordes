"""Synthesizer engine for generating audio waveforms."""
import os
import sys
import math
import struct
import ctypes
import platform
import numpy as np
from music.drum_clock import DrumClock
from music.drum_kit import DrumKit
from music.sample_player import SamplePlayer, shape_sample
from music.piano_resonance import CrossedStrings
from music.soundboard import Soundboard
from music.piano_body import PianoBody
from music.feedback_lines import lean_of
from music.piano_ears import EarState, hear
from music.piano_map import on_bass_bridge, placement
from music.piano_damper import damper_envelope, damper_reach, damper_touch, lift_scale
from music.piano_seat import LISTENS, PlayerSeat, keybed_thump
from music.piano_tuning import TEMPERAMENTS, TUNINGS, tuning_table
from music.piano_strings import MAX_PARTIALS, StringStrike, hammer_knock, render_strings, strike_model
from scipy.signal import lfilter

# Spreading a piano note over the stereo field: two all-pass stages (delays in samples, gain) give a copy
# with the same loudness and a scrambled phase, added to one side and taken from the other
_SIDE_DELAYS = (29, 41)
_SIDE_GAIN = 0.6
_PIANO_SIDE = 0.35
_DAMPER_TOUCH = 0.25            # peak of the damper's brush against the string's loudness
_OPEN_LONGEST = 12.0            # seconds a let-go string without a full damper may be followed at most
_STRING_SPENT = 0.01            # and the share of its starting level under which it is finished
_PIANO_TAIL_FLOOR = 0.012        # a damped string this far down (-38 dB) is left to the body and room
_SIDE_B = [np.array([-_SIDE_GAIN] + [0.0] * (d - 1) + [1.0]) for d in _SIDE_DELAYS]
_SIDE_A = [np.array([1.0] + [0.0] * (d - 1) + [-_SIDE_GAIN]) for d in _SIDE_DELAYS]
from music.tine_beam import tine_geometry
from music.tine_rules import TINE_FIXED, TINE_HPF_MAX
import threading
import queue
import random as _rnd
from typing import Optional, List, NamedTuple

# Check for sounddevice availability
try:
    import sounddevice as sd
    AUDIO_AVAILABLE = True
except ImportError:
    AUDIO_AVAILABLE = False
    sd = None

# Tap count for the anti-aliasing FIR lowpass filter used by the 2× oversampling
# downsampler.  Must be odd (symmetric linear-phase FIR).  Changing this constant
# automatically resizes both the per-voice history buffers and the filter kernel.
# 63 taps gives ~-22 dB alias rejection at 24 kHz (the output Nyquist for 48 kHz
# output) while keeping passband flat to 18 kHz (-1.6 dB at 18 kHz).
# Compared to 31 taps, this doubles history memory per voice (62 floats × 3 = 186
# float32 per voice) which is negligible, and roughly doubles FIR CPU cost.
# ARM builds skip oversampling entirely so this constant has no effect there.
_FIR_N_TAPS: int = 63

# ── Piano string additive synthesis constants ────────────────────────────────
# Partial amplitudes from Weinreich acoustic measurements of Steinway strings.
# 8 partials give realistic piano timbre without excessive CPU cost.
# Indices 0–7 correspond to harmonics 1–8.
_PIANO_PARTIAL_AMPS: np.ndarray = np.array(
    [1.000, 0.600, 0.380, 0.250, 0.160, 0.110, 0.075, 0.050], dtype=np.float32
)
# Normalisation: scale so RMS with all partials at E=1 matches a sawtooth (~0.57).
# sqrt(sum of amp_n^2) = sqrt(1.6128) ≈ 1.27 → factor 0.45 gives RMS ≈ 0.57.
_PIANO_NORM: float = 0.45
_PIANO_N_PARTIALS: int = 8

# Inharmonicity coefficient B by MIDI note — from acoustic piano measurements.
# f_n = n × f₁ × √(1 + B × n²).  Interpolated linearly between anchors.
_PIANO_B_MIDI: np.ndarray = np.array(
    [21,  36,    48,    60,    72,    84,    96,    108], dtype=np.float32)
_PIANO_B_VALS: np.ndarray = np.array(
    [2e-4, 3e-4, 8e-4, 1e-3, 3e-3, 8e-3, 1.5e-2, 2.5e-2], dtype=np.float32)

# Partial indices as a float32 array [1, 2, 3, … 8] — used inside the vectorised
# generator to avoid allocating a new arange on every callback.
_PIANO_NS: np.ndarray = np.arange(1, _PIANO_N_PARTIALS + 1, dtype=np.float32)


# ── Electric piano ("tine") synthesis constants ──────────────────────────────
# The struck tine's metallic overtone, as a multiple of the note's frequency.
# The clank is the tine's third mode, gone almost as soon as it is heard
_TINE_CLANK_LEVEL: float = 0.05        # on the longest tines at full force
_TINE_CLANK_SECONDS: float = 0.018     # time constant of its fall
_TINE_CLANK_RISE: float = 0.002        # time constant of its arrival
_TINE_STRIKE_SECONDS: float = 0.045   # time constant of the strike's fall
_TINE_STRIKE_RISE: float = 0.012      # time constant of the strike's arrival
# The added harmonics start at this share of their strength and ease in
_TINE_BLOOM_START: float = 0.35
_TINE_BLOOM_SECONDS: float = 0.018
# How long a note rings: time constant in seconds by MIDI note
_TINE_RING_MIDI: np.ndarray = np.array([28, 48, 72, 96], dtype=np.float32)
_TINE_RING_SECONDS: np.ndarray = np.array([10.0, 6.0, 2.8, 1.2], dtype=np.float32)
# High tines swing less far in front of the pickup
_TINE_BRIGHT_MIDI: np.ndarray = np.array([36, 60, 84, 108], dtype=np.float32)
_TINE_BRIGHT_SCALE: np.ndarray = np.array([1.0, 1.0, 0.8, 0.55], dtype=np.float32)
# The pickup: how far off its centre the tine rests, in pickup widths, for a
# voicing of 0.0 (barky) and 1.0 (warm). The rest position sets how strong the
# even harmonics are.
_TINE_PICKUP_BARKY: float = 0.25
_TINE_PICKUP_WARM: float = 0.85
_TINE_HARMONICS: int = 8              # most harmonics the pickup tone is built from
# One swing of the tine, sampled finely enough to find those harmonics
_TINE_SWING: np.ndarray = np.sin(np.arange(64) * (2.0 * np.pi / 64))


# How far one strike may differ from the next, either way, at full variation
_TINE_FORCE_SPREAD: float = 0.07      # share of the hammer's force
_TINE_LEVEL_SPREAD: float = 0.05      # share of the volume
_TINE_CENTS_SPREAD: float = 1.5       # tuning, small enough that chords stay in tune
_TINE_OFFSET_SPREAD: float = 0.02     # pickup widths
_TINE_RING_SPREAD: float = 0.07       # share of the ring time
_TINE_TINK_SPREAD: float = 0.2        # share of the metallic strike
# A held note slowly swells and sinks, as a second close vibration would make it
_TINE_MOVEMENT_HZ: tuple = (0.5, 1.0)
_TINE_MOVEMENT_DEPTH: tuple = (0.03, 0.06)


class TineStrike(NamedTuple):
    """What makes one strike of a tine its own."""
    force: float            # multiplies how far the tine swings
    level: float            # multiplies the volume
    tune: float             # multiplies the frequency
    offset: float           # added to the pickup's rest position
    ring: float             # multiplies the ring time
    tink: float             # multiplies the metallic strike
    movement_rate: float    # Hz
    movement_depth: float   # share by which swing and volume move


def _tine_pickup_harmonics(swings: tuple, count: int, offset) -> np.ndarray:
    """The tone of a magnetic pickup for a tine swinging this far, as harmonics.

    The pickup senses a bell-shaped field and puts out its rate of change. Row i
    holds the complex amplitudes of harmonics 1 to count for swings[i], with the
    tine resting at offset (one value, or a column with one per row), turned so
    that the fundamental starts as a sine and scaled to a total strength of one.
    """
    position = offset + np.asarray(swings)[:, None] * _TINE_SWING
    field = np.fft.rfft(np.exp(-0.5 * position ** 2))[:, 1:count + 1]
    numbers = np.arange(1, count + 1)
    harmonics = field * numbers * 1j ** ((numbers + 1) % 4)
    strength = np.sqrt(np.sum(np.abs(harmonics) ** 2, axis=1, keepdims=True))
    return (harmonics / (strength + 1e-12)).astype(np.complex64)
# The knock of the hammer and wooden key
_TINE_KNOCK_SECONDS: float = 0.06
# (frequency in Hz, time constant in seconds, strength) of the wood's two resonances
_TINE_KNOCK_WOOD: tuple = ((205.0, 0.018, 1.0), (620.0, 0.009, 0.6))
# The tine itself is weaker and shorter up high, so the knock stands out more there
_TINE_KNOCK_MIDI: np.ndarray = np.array([36, 60, 84, 108], dtype=np.float32)
_TINE_KNOCK_SCALE: np.ndarray = np.array([0.45, 0.65, 1.0, 1.1], dtype=np.float32)


# Felt dampers stop a tine when its key is let go: the time constant of the fall
# along the keyboard, with the Release control at its usual setting
_TINE_DAMPER_MIDI: np.ndarray = np.array([28, 48, 72, 96], dtype=np.float32)
_TINE_DAMPER_SECONDS: np.ndarray = np.array([0.085, 0.060, 0.035, 0.018], dtype=np.float32)
_TINE_DAMPER_RELEASE: float = 0.12
_TINE_DAMPER_BRIGHTNESS: float = 0.4   # the brightness falls in this share of that time
# The felt landing on the tine: a soft low thud
_TINE_THUD_SECONDS: float = 0.06
_TINE_THUD_HZ: float = 115.0
_TINE_THUD_LEVEL: float = 0.05         # at full Knock on a low note
_TINE_THUD_MIDI: np.ndarray = np.array([36, 60, 84, 96], dtype=np.float32)
_TINE_THUD_SCALE: np.ndarray = np.array([1.0, 0.75, 0.4, 0.3], dtype=np.float32)


class Voice:
    """Individual synthesizer voice with its own oscillator and envelope."""

    def __init__(self, sample_rate: int, voice_index: int = 0, buffer_size: int = 256):
        self.sample_rate = sample_rate
        self.voice_index = voice_index
        self.midi_note: Optional[int] = None
        self.base_frequency: Optional[float] = None
        self.frequency: Optional[float] = None
        self.phase = 0.0
        self.phase2 = 0.0
        self.envelope_time = 0.0
        self.note_active = False
        self.is_releasing = False
        self.release_start_level = 0.0
        self.steal_start_level = 0.0
        self.age = 0.0
        self.velocity = 1.0  # Current smoothed velocity (used in envelope calculations)
        self.velocity_current = 1.0
        self.velocity_target = 1.0
        self.release_velocity = 0.5
        self.dc_blocker_x = 0.0
        self.dc_blocker_y = 0.0
        self.last_envelope_level = 0.0
        # Counts samples rendered since the last trigger() call.
        # Used to apply a short fade-in ramp that suppresses the DC-blocker
        # startup transient on fresh note onsets.
        self.onset_samples = 0

        # Phase offset for polyphonic spread
        self.phase_offset = (voice_index * np.pi / 4.0) % (2 * np.pi)
        # Stereo spread table — voices allocated in ascending order (0, 1, 2 …).
        # Voice 0 is always the first triggered for any single note, so it must sit
        # dead-centre (pan=0.5) to produce equal L/R output.  Subsequent voices spread
        # outward in symmetric pairs so the full-polyphony image stays balanced.
        # pan=0.5 → ang=π/4 → cos=sin=0.707 → equal power L and R (correct centre).
        # Layout: 0=C, 1=C, 2=slight-L, 3=slight-R, 4=mid-L, 5=mid-R, 6=wide-L, 7=wide-R
        # 64 entries: centre pair, then symmetric L/R pairs spreading outward;
        # voices 16-63 interleave between the first 16 so the image stays even.
        # Voices beyond 64 fall back to centre (0.5).
        _pan_table = [
            0.50, 0.50,  # 0-1: centre
            0.44, 0.56,  # 2-3: slight spread
            0.38, 0.62,  # 4-5
            0.32, 0.68,  # 6-7
            0.27, 0.73,  # 8-9
            0.22, 0.78,  # 10-11
            0.18, 0.82,  # 12-13
            0.15, 0.85,  # 14-15
            0.47, 0.53,  # 16-17: inner fill (avoids hole in centre)
            0.41, 0.59,  # 18-19
            0.35, 0.65,  # 20-21
            0.29, 0.71,  # 22-23
            0.24, 0.76,  # 24-25
            0.20, 0.80,  # 26-27
            0.16, 0.84,  # 28-29
            0.13, 0.87,  # 30-31: widest spread
            0.49, 0.51,  # 32-33: interleaved fill (second pass)
            0.46, 0.54,  # 34-35
            0.43, 0.57,  # 36-37
            0.40, 0.60,  # 38-39
            0.37, 0.63,  # 40-41
            0.34, 0.66,  # 42-43
            0.31, 0.69,  # 44-45
            0.28, 0.72,  # 46-47
            0.26, 0.74,  # 48-49
            0.23, 0.77,  # 50-51
            0.21, 0.79,  # 52-53
            0.19, 0.81,  # 54-55
            0.17, 0.83,  # 56-57
            0.14, 0.86,  # 58-59
            0.12, 0.88,  # 60-61
            0.11, 0.89,  # 62-63
        ]
        self.pan = _pan_table[voice_index] if voice_index < len(_pan_table) else 0.5
        # Dedicated phase accumulator for the sine-reinforcement sub-oscillator
        self.sine_phase = 0.0
        # Phase accumulators for the 8 inharmonic partials used by "piano_string".
        # Each element tracks the running phase (radians) of partial n so buffers
        # connect smoothly end-to-end without restarts.
        self.partial_phases: np.ndarray = np.zeros(_PIANO_N_PARTIALS, dtype=np.float32)
        # "tine" waveform: seconds since the strike, and the (level, brightness,
        # strike) reached at the end of the last buffer, or None before the first
        self.tine_time = 0.0
        self.tine_state: Optional[tuple] = None
        # What sets this strike apart from other strikes (a TineStrike)
        self.tine_strike: Optional[tuple] = None
        # Who started the note: "keys" (played by hand) or "loop" (the looper)
        self.source: str = "keys"
        # True while the key is up and only the sustain pedal keeps the note going
        self.sustained: bool = False
        # True once the damper's thud has sounded for the current strike
        self.tine_damped: bool = False
        # The tine that was struck (a TineGeometry), kept for as long as it sounds
        self.tine_shape: Optional[tuple] = None
        # Where the pickup voicing stood at the end of the last buffer
        self.tine_offset: Optional[float] = None
        # The hammer knock being played out, and how much of it has sounded
        self.tine_knock: Optional[np.ndarray] = None
        self.tine_knock_pos = 0
        # The "piano_string" wave keeps its struck-string model in tine_shape, its age in
        # tine_time and its hammer knock in tine_knock; these are where its partials stand
        self.string_phases: np.ndarray = np.zeros(MAX_PARTIALS)
        # The soundboard still ringing from this voice's strikes: [mode strengths, samples since the blow]
        self.board_rings: list = []
        # How loud the damper brushes the string, set as the key comes up
        self.damper_level = 0.0
        # State of the two all-pass stages that spread a piano note across the stereo field
        self.side_state = [np.zeros(n) for n in _SIDE_DELAYS]
        # Where a piano note reaches the ears from, set at the strike, and what the later ear has coming
        self.ear_place = None
        self.ears = EarState()

        # Ladder filter states — 4 integrator stages per rank
        self.filter_state_ladder1: list = [0.0, 0.0, 0.0, 0.0]  # rank 1
        self.filter_state_ladder2: list = [0.0, 0.0, 0.0, 0.0]  # rank 2
        # SVF filter states — lp and bp integrators per rank
        self.filter_state_svf1_lp: float = 0.0
        self.filter_state_svf1_bp: float = 0.0
        self.filter_state_svf2_lp: float = 0.0
        self.filter_state_svf2_bp: float = 0.0

        # Frequency-adaptive onset window (ms) set at trigger time by _trigger_note.
        # Controls both the ONSET_RAMP fade-in (applied before the DC blocker) and
        # the ANTI_I envelope softening window.  Default 3ms covers all mid/high
        # notes; _trigger_note scales this up to 30ms for very low fundamentals so
        # the DC blocker's settling transient is hidden under the onset ramp.
        self.onset_ms: float = 3.0

        # FIR history buffers for polyphase oversampling: hold the last (_FIR_N_TAPS-1)
        # oversampled samples from the previous buffer so convolution uses actual past
        # samples instead of zero-padding at buffer boundaries.  Zero-padding creates
        # systematic edge artefacts that become large at note transitions.
        # Separate buffers per oscillator rank so each rank's history is independent.
        # Size is driven by _FIR_N_TAPS so changing tap count stays in sync here.
        _fir_hist = _FIR_N_TAPS - 1
        self._oversample_history:      np.ndarray = np.zeros(_fir_hist, dtype=np.float32)  # rank 1
        self._oversample_history_r2:   np.ndarray = np.zeros(_fir_hist, dtype=np.float32)  # rank 2
        self._oversample_history_sine: np.ndarray = np.zeros(_fir_hist, dtype=np.float32)  # sine sub

        # Last mono-mixed output sample from the most recent rendered buffer (after all
        # processing: FIR, envelope, onset ramp, DC blocker, pan/gain).  Updated every
        # buffer.  Used by the soft-trigger crossfade to ensure the FIRST sample of a new
        # buffer is identical to the LAST sample of the previous one, hiding FIR
        # boundary transients that arise when frequency changes at a note transition.
        self.last_output_sample: float = 0.0
        # Number of crossfade samples remaining from a soft-trigger transition.
        # The render loop blends from last_output_sample toward the new output over
        # this many samples (typically 4 = 1 audio sample per oversampled step).
        self.crossfade_samples: int = 0

        # Filter EG per-voice state — one-shot ADSR that modulates filter cutoff.
        # Resets on every note trigger; independent of the amp envelope lifecycle.
        self.feg_time:          float = 0.0    # elapsed time since last trigger
        self.feg_is_releasing:  bool  = False  # True after note-off
        self.feg_release_start: float = 0.0   # feg_time value at note-off (for t_rel)
        self.feg_release_level: float = 0.0   # actual FEG level captured at note-off

        # Pre-gate progress for MONO and UNISON voice modes.
        # Tracks linear 0→1 progress over 30ms after each note trigger; the actual
        # gate multiplier applied to the oscillator output is computed as an S-curve
        # (1 - cos(π·progress)) / 2 so both the start and end of the fade-in have
        # zero slope — no instantaneous amplitude steps at either endpoint.
        # Applied between oscillator and filter so the filter sees a smoothly growing
        # signal.  Default 1.0 = fully open; zero impact on all other paths.
        self.pre_gate_progress: float = 1.0
        # When > 0, caps the exponential release time constant to this value (seconds)
        # for the duration of this release.  Set on the outgoing voice during a MONO
        # voice steal so its fade-out finishes in ≤15ms regardless of the release knob.
        # Prevents two simultaneous pure-sine voices from beating together long enough
        # to become audible.  Cleared to 0.0 in reset() so normal note-offs are unaffected.
        self.release_time_cap: float = 0.0

        # Portamento glide state.
        # _glide_from_freq > 0 means a pitch glide is in progress.
        # v.frequency is updated each buffer by exponential interpolation from
        # _glide_from_freq toward base_frequency over _glide_elapsed samples.
        # Because v.frequency drives both the oscillator AND the key-tracking
        # filter cutoff, the VCF cutoff glides in sync with the pitch — no
        # sudden coefficient jump at high resonance.
        self._glide_from_freq: float = 0.0   # source frequency (0 = no glide)
        self._glide_elapsed:   int   = 0     # samples elapsed since glide start

        # Ghost voice flag: True when this voice has been promoted to the ghost pool
        # after being stolen while still audible.  Ghost voices drain their release tail
        # to silence at a capped rate but are never assigned new notes and are excluded
        # from gain normalisation.  Reset to False in reset().
        self.is_ghost: bool = False

        # Per-voice filter cutoff smoothing: tracks the effective fl_lpf / fl_hpf used
        # in the previous buffer.  Interpolating toward the new value each buffer prevents
        # sudden coefficient jumps (from FEG restart, key-tracking note changes, or large
        # EG amounts) from creating state/coefficient mismatches that high-resonance filters
        # amplify into audible spikes.  -1.0 = uninitialised (set on first use).
        self.smooth_fl_lpf: float = -1.0
        self.smooth_fl_hpf: float = -1.0
        self.smooth_resonance: float = -1.0  # per-voice resonance smoothing, -1.0 = uninitialised
        # Per-voice HPF resonance smoother: tracks hpf_resonance_current with the
        # same K as smooth_resonance so knob changes do not cause a sudden Q jump.
        # Initialized to -1.0 (uninitialised) so _apply_filter snaps to target on
        # first use, same pattern as smooth_fl_lpf / smooth_fl_hpf.
        self.smooth_hpf_resonance: float = -1.0
        # Per-voice FEG cutoff offset smoother.  Tracks the feg_cutoff_offset from the
        # previous buffer so we can apply an exponential lag instead of a discrete jump.
        # Initialized to 0.0 on every trigger so the FEG always starts from silence.
        self.feg_offset_smooth: float = 0.0
        # Desktop: the low-pass cutoff at the end of the last buffer while it moves
        self.filter_motion_fl: float = -1.0

        # ARM Lite fast filter: scipy sosfilt and lfilter state per voice per rank.
        # None = uninitialised (allocated on first use or after voice.reset()).
        # Separate LPF and HPF zi arrays per rank so rank1 and rank2 have independent state.
        self._arm_lpf_zi_r1: Optional[np.ndarray] = None
        self._arm_lpf_zi_r2: Optional[np.ndarray] = None
        self._arm_hpf_zi_r1: Optional[np.ndarray] = None
        self._arm_hpf_zi_r2: Optional[np.ndarray] = None
        self._arm_dcblock_zi: Optional[np.ndarray] = None
        # Last two input/output samples of every biquad section (x1, x2, y1, y2), used
        # to rebuild the filter state when the coefficients change between buffers.
        # Only meaningful while the matching zi array exists; see _sosfilt_tv().
        self._arm_lpf_hist_r1: Optional[np.ndarray] = None
        self._arm_lpf_hist_r2: Optional[np.ndarray] = None
        self._arm_hpf_hist_r1: Optional[np.ndarray] = None
        self._arm_hpf_hist_r2: Optional[np.ndarray] = None
        # Noise colour filter: 1-pole LPF applied to the pink noise source before
        # mixing so the noise tracks the voice pitch (warm at low notes, brighter at
        # high notes).  None = uninitialised; reset on every new trigger so each note
        # starts with a quiet filter state instead of carrying energy from a previous note.
        self._noise_lp_zi: Optional[np.ndarray] = None

        # ── Pre-allocated hot-path working buffers ────────────────────────────
        # Each voice carries its own set of reusable numpy arrays so the audio
        # callback never calls np.zeros / np.ones / np.arange mid-flight.
        # Sized at 4× buffer_size to cover all oversampling settings (1×/2×/4×)
        # without reallocation.  Memory cost: ~36 KB per voice.
        _vbs = buffer_size * 4   # max oversampled length  (e.g. 480×4 = 1920)
        # Oscillator waveform output — one buffer per oscillator rank / sub-osc.
        self._v_osc_buf:     np.ndarray = np.zeros(_vbs, dtype=np.float32)
        self._v_osc_buf_r2:  np.ndarray = np.zeros(_vbs, dtype=np.float32)
        self._v_osc_buf_sin: np.ndarray = np.zeros(_vbs, dtype=np.float32)
        # Phase accumulation and normalised-phase intermediate for waveform math.
        self._v_phase_arr:   np.ndarray = np.zeros(_vbs, dtype=np.float32)
        self._v_tnorm_buf:   np.ndarray = np.zeros(_vbs, dtype=np.float32)
        # Envelope, per-sample time array, and onset ramp (base value = 1.0 = flat).
        self._v_env_buf:     np.ndarray = np.zeros(buffer_size, dtype=np.float32)
        self._v_times_buf:   np.ndarray = np.zeros(buffer_size, dtype=np.float32)
        self._v_onset_ramp:  np.ndarray = np.ones(buffer_size,  dtype=np.float32)
        # Filter output (shared across ladder and SVF — never used simultaneously).
        self._v_flt_buf:     np.ndarray = np.zeros(buffer_size, dtype=np.float32)
        # DC blocker output buffer (desktop non-scipy path).
        self._v_dc_buf:      np.ndarray = np.zeros(buffer_size, dtype=np.float32)
        # ── Analog capacitor simulation state ───────────────────────────────────
        # cap_env: slow RMS follower for varicap filter darkening (Feature 1).
        self.cap_env: float = 0.0
        # sustain_cap: capacitor charge for sustain leakage (Feature 2); reset on trigger.
        self.sustain_cap: float = 1.0
        # cap_ws_state: leaky integrator state for waveform rounding (Feature 3).
        self.cap_ws_state: float = 0.0
        # cap waveshaper working buffer — same size convention as other _v_* buffers.
        self._v_cap_ws_buf:  np.ndarray = np.zeros(_vbs, dtype=np.float32)
        # Peak-to-peak detector on oscillator output (Feature B).
        self.osc_peak_pos: float = 0.0   # positive envelope
        self.osc_peak_neg: float = 0.0   # negative envelope (starts 0, moves negative)
        # Output peak detector for gentle dynamic ceiling (Feature C).
        self.out_peak: float = 0.0
        # Limiter gain applied to the previous buffer; the new gain is interpolated from
        # it so the waveform never steps at a buffer boundary.
        self.out_gain_prev: float = 1.0
        # Set when the voice budget (or a very quiet tail) asks this releasing voice to fade
        # out and free its slot; tail_fade_prev is the gain applied to the previous buffer.
        self.tail_fading: bool = False
        self.tail_fade_prev: float = 1.0
        # One-shot (attack, decay, sustain, release) carried by a drum hit. None means the
        # voice follows the synth envelope.
        self.drum_env: Optional[tuple] = None
        # Engine settings a drum voice is rendered with, and its own level. None means the
        # voice sounds like the synth.
        self.drum_sound: Optional[dict] = None
        self.drum_gain: float = 1.0

    def is_available(self) -> bool:
        return not self.note_active and not self.is_releasing

    def is_playing(self, midi_note: int) -> bool:
        return self.midi_note == midi_note and (self.note_active or self.is_releasing)

    def trigger(self, midi_note: int, frequency: float, velocity: float = 1.0):
        """Trigger a new note. Keeps oscillators free-running to prevent phase-jump clicks."""
        was_silent = not self.note_active and not self.is_releasing
        self.tail_fading = False
        self.tail_fade_prev = 1.0
        self.drum_env = None
        self.drum_sound = None
        self.drum_gain = 1.0
        self.steal_start_level = self.last_envelope_level if not was_silent else 0.0

        self.midi_note = midi_note
        self.base_frequency = frequency
        self.frequency = frequency
        self.sustained = False
        self.tine_time = 0.0
        if was_silent:
            self.tine_state = None
            self.tine_strike = None
            self.tine_shape = None
            self.tine_damped = False
            self.tine_offset = None
            self.tine_knock = None
        # Use velocity_target for smoothing; velocity_current will ramp toward it.
        # On a fresh (silent) trigger, snap velocity_current immediately so there
        # is no wrong-direction ramp from the stale starting value (1.0 by default).
        self.velocity_target = velocity
        if was_silent:
            self.velocity_current = velocity
        self.note_active = True
        self.is_releasing = False
        self.envelope_time = 0.0
        self.age = 0.0
        self.onset_samples = 0   # restart the per-voice fade-in ramp
        self.onset_ms = 3.0      # reset to default; _trigger_note sets the real value
        # FEG restarts from zero on every new trigger
        self.feg_time = 0.0
        self.feg_is_releasing = False
        self.feg_release_start = 0.0
        self.feg_offset_smooth = 0.0   # reset so FEG attack starts from silence

        # RESET filter/DC memory if starting from silence OR if this is a voice steal
        # (same voice being retaken by a different note). Preserving stale filter/DC
        # state from the stolen note would cause a DC sag at the start of the new note.
        if True:  # always reset — free-running phase is preserved, states are not
            self.filter_state_ladder1 = [0.0, 0.0, 0.0, 0.0]
            self.filter_state_ladder2 = [0.0, 0.0, 0.0, 0.0]
            self.filter_state_svf1_lp = self.filter_state_svf1_bp = 0.0
            self.filter_state_svf2_lp = self.filter_state_svf2_bp = 0.0
            self.dc_blocker_x = self.dc_blocker_y = 0.0
            # Reset scipy sosfilt LPF and HPF zi states so a new note does not
            # inherit delay-line energy from a previous note at a different pitch.
            # The LPF zi is pitch-dependent (stores energy at the old fundamental),
            # so carrying it forward into a new note causes wrong-frequency ringing
            # amplified by resonance.  The HPF zi is also cleared here so that
            # poly-mode new-voice allocation starts clean; MONO steal re-applies the
            # outgoing HPF state explicitly in _trigger_note (see steal path).
            self._arm_lpf_zi_r1 = None
            self._arm_lpf_zi_r2 = None
            self._arm_hpf_zi_r1 = None
            self._arm_hpf_zi_r2 = None
            self._arm_dcblock_zi = None
            self._noise_lp_zi = None
            # Reset capacitor simulation states on every new trigger.
            self.cap_env      = 0.0
            self.sustain_cap  = 1.0
            self.cap_ws_state = 0.0
            self.osc_peak_pos = 0.0
            self.osc_peak_neg = 0.0
            self.out_peak     = 0.0
            # Note: self.phase and self.sine_phase are NOT reset here (Free-Running)
            # Clear FIR history when starting from silence OR when the incoming
            # frequency differs from the previous note.  The FIR downsampling
            # filter stores the last 62 samples of the previous oscillator
            # waveform.  If the new note is at a different frequency, those
            # history samples are spectrally incompatible with the new output
            # and the filter produces a boundary-delta click at the splice
            # point.  Preserving history is only safe for true legato at the
            # same pitch (portamento, re-trigger of the same MIDI note).
            _old_freq = self.base_frequency if hasattr(self, 'base_frequency') else 0.0
            _freq_changed = (_old_freq <= 0.0 or
                             abs(frequency - _old_freq) / max(frequency, 1.0) > 0.001)
            if was_silent or _freq_changed:
                self._oversample_history[:] = 0.0
                self._oversample_history_r2[:] = 0.0
                self._oversample_history_sine[:] = 0.0
                self.partial_phases[:] = 0.0

    def release(self, attack: float, decay: float, sustain: float, intensity: float, release_velocity: float = 0.5):
        if self.note_active:
            self.is_releasing = True
            self.note_active = False
            self.release_velocity = release_velocity
            VEL_C, VEL_F = 1.3, 0.15
            v_scaled = VEL_F + (1.0 - VEL_F) * (self.velocity ** VEL_C)
            v_int = intensity * v_scaled
            self.release_start_level = self.last_envelope_level if self.last_envelope_level > 0.0001 else (v_int * sustain)
            self.envelope_time = 0.0

    def reset(self):
        self.midi_note = None
        self.base_frequency = None
        self.frequency = None
        self.note_active = False
        self.is_releasing = False
        self.envelope_time = 0.0
        self.age = 0.0
        self.filter_state_ladder1 = [0.0, 0.0, 0.0, 0.0]
        self.filter_state_ladder2 = [0.0, 0.0, 0.0, 0.0]
        self.filter_state_svf1_lp = self.filter_state_svf1_bp = 0.0
        self.filter_state_svf2_lp = self.filter_state_svf2_bp = 0.0
        self.dc_blocker_x = self.dc_blocker_y = 0.0
        self.last_envelope_level = 0.0
        self.sine_phase = 0.0
        self.partial_phases[:] = 0.0
        self.tine_time = 0.0
        self.tine_state = None
        self.tine_strike = None
        self.tine_shape = None
        self.tine_damped = False
        self.tine_offset = None
        self.tine_knock = None
        self.tine_knock_pos = 0
        self.string_phases[:] = 0.0
        self.board_rings = []
        self.damper_level = 0.0
        for state in self.side_state:
            state[:] = 0.0
        self.ear_place = None
        self.ears.reset()
        self.sustained = False
        self.source = "keys"
        self.onset_samples = 0
        self.feg_time = 0.0
        self.feg_is_releasing = False
        self.feg_release_start = 0.0
        self._oversample_history[:] = 0.0
        self._oversample_history_r2[:] = 0.0
        self._oversample_history_sine[:] = 0.0
        # Reset ARM Lite scipy filter states so the next note starts clean.
        self._arm_lpf_zi_r1 = None
        self._arm_lpf_zi_r2 = None
        self._arm_hpf_zi_r1 = None
        self._arm_hpf_zi_r2 = None
        self._arm_dcblock_zi = None
        self._noise_lp_zi = None
        self.release_time_cap = 0.0
        self.is_ghost = False
        self.cap_env      = 0.0
        self.sustain_cap  = 1.0
        self.cap_ws_state = 0.0
        self.osc_peak_pos = 0.0
        self.osc_peak_neg = 0.0
        self.out_peak     = 0.0
        self.out_gain_prev = 1.0
        self.tail_fading = False
        self.tail_fade_prev = 1.0
        self.drum_env = None
        if self.drum_sound is not None:
            # The next note must not glide its filter from this drum's cutoff
            self.smooth_fl_lpf = -1.0
        self.drum_sound = None
        self.drum_gain = 1.0
        self._glide_from_freq = 0.0
        self._glide_elapsed   = 0


def list_output_devices() -> list:
    """Return all output-capable audio devices as [(index, name), ...].

    Uses sounddevice (PortAudio) for enumeration. Safe to call from the UI
    process before the audio engine is started. Returns an empty list if
    sounddevice is unavailable.

    On Windows, PortAudio lists the same physical device once per host API
    (MME, DirectSound, WASAPI, WDM-KS). Duplicates are collapsed by name,
    preferring WASAPI for best latency.
    """
    if not AUDIO_AVAILABLE or sd is None:
        return []
    try:
        hostapis = sd.query_hostapis()
        devices  = sd.query_devices()

        candidates = {}  # name -> (index, hostapi_name)
        for i, d in enumerate(devices):
            if d['max_output_channels'] > 0:
                name         = d['name']
                hostapi_name = hostapis[d['hostapi']]['name']
                if name not in candidates:
                    candidates[name] = (i, hostapi_name)
                elif 'WASAPI' in hostapi_name:
                    # Prefer WASAPI over MME / DirectSound on Windows
                    candidates[name] = (i, hostapi_name)

        return [(idx, name) for name, (idx, _) in candidates.items()]
    except Exception:
        return []


def list_audio_backends() -> list:
    """Return all host APIs that have at least one output device, as [(name, hostapi_index), ...].

    Used by the config screen to populate the audio backend selector.
    Returns an empty list if sounddevice is unavailable.
    """
    if not AUDIO_AVAILABLE or sd is None:
        return []
    try:
        hostapis = sd.query_hostapis()
        devices  = sd.query_devices()

        # Count output-capable devices per host API
        output_counts = {}
        for d in devices:
            if d['max_output_channels'] > 0:
                hid = d['hostapi']
                output_counts[hid] = output_counts.get(hid, 0) + 1

        result = []
        for hid, api in enumerate(hostapis):
            if output_counts.get(hid, 0) > 0:
                result.append((api['name'], hid))
        return result
    except Exception:
        return []


def list_output_devices_for_backend(hostapi_name: str) -> list:
    """Return output devices for a specific host API as [(index, name), ...].

    Unlike list_output_devices(), this does NOT collapse duplicates — it shows
    every device that belongs to the requested backend so the user can pick
    the exact ASIO/WASAPI/DirectSound device they want.
    Returns an empty list if sounddevice is unavailable or backend not found.
    """
    if not AUDIO_AVAILABLE or sd is None:
        return []
    try:
        hostapis = sd.query_hostapis()
        devices  = sd.query_devices()

        # Find the hostapi index matching the name
        target_hid = next(
            (hid for hid, api in enumerate(hostapis) if api['name'] == hostapi_name),
            None
        )
        if target_hid is None:
            return []

        return [
            (i, d['name'])
            for i, d in enumerate(devices)
            if d['hostapi'] == target_hid and d['max_output_channels'] > 0
        ]
    except Exception:
        return []


def get_hostapi_index_for_backend(backend_name: str) -> Optional[int]:
    """Convert a backend name (e.g., 'ASIO', 'WASAPI') to its host_api index.

    Returns the numeric host_api index used by sounddevice, or None if not found.
    """
    if not AUDIO_AVAILABLE or sd is None or not backend_name:
        return None
    try:
        backends = list_audio_backends()
        for name, hid in backends:
            if name == backend_name:
                return hid
        return None
    except Exception:
        return None


def recommended_audio_backend() -> str:
    """Return the recommended audio backend name for the current OS and installed drivers.

    Priority order per platform:
      Windows : ASIO (lowest latency, direct hardware) → WASAPI → DirectSound → System Default
      macOS   : Core Audio (only real option) → System Default
      Linux   : JACK (pro real-time) → PipeWire → PulseAudio → ALSA → System Default

    Only returns a backend that is actually present in the PortAudio device list.
    Falls back to "System Default" if nothing preferred is found.
    """
    import platform
    available_names = [name for name, _ in list_audio_backends()]

    def first_match(preferences):
        for pref in preferences:
            for name in available_names:
                if pref.lower() in name.lower():
                    return name
        return "System Default"

    system = platform.system()
    if system == "Windows":
        return first_match(["ASIO", "WASAPI", "DirectSound"])
    elif system == "Darwin":
        return first_match(["Core Audio"])
    else:  # Linux and others
        return first_match(["JACK", "PipeWire", "PulseAudio", "ALSA"])


class SynthEngine:
    """8-voice polyphonic synthesizer engine with stabilized gain and master volume."""

    # ARM devices (armv7l/aarch64) use reduced settings to fit within the CPU budget
    # of a Raspberry Pi or similar single-board computer.
    _IS_ARM = platform.machine() in ("armv7l", "aarch64")
    # Per-voice offsets (fraction of one detune step) that break equal unison spacing.
    _UNISON_JITTER = (0.0, 0.31, -0.22, 0.27, -0.33, 0.19, -0.28, 0.0)
    # Voice budget (desktop POLY). When the audio callback uses too much of its time, the
    # number of live voices is capped and the quietest release tails are faded out first.
    _VOICE_BUDGET_MIN = 12       # never reduce the budget below this many live voices
    _LOAD_HIGH = 0.65            # callback time / buffer time above which the budget shrinks
    _LOAD_LOW = 0.45             # below which the budget grows back
    _TAIL_FADE_S = 0.03          # time constant of a tail fade-out
    # Desktop chorus: each tap sweeps upward from this delay, by up to this much at
    # full depth; left and right sweep in opposite directions for width
    _CHORUS_CENTRE_S = 0.007
    _CHORUS_SWEEP_S = 0.005
    # Phase of the right channel's sweep against the left. Half a turn alone would
    # map the four taps (0, 90, 180, 270 degrees) onto each other and leave four
    # voices in mono; another eighth keeps the two sides apart for one to four voices.
    _CHORUS_RIGHT_PHASE = 1.25 * np.pi
    # Desktop filter motion: the envelope and the filter LFO move the low-pass every
    # this many samples, through a short glide that keeps the steps inaudible
    _FILTER_STEP = 64
    _FILTER_GLIDE_S = 0.0015
    # Steps whose cutoffs stay within this ratio share one filter build, so a slow
    # LFO costs one or two builds a buffer and a fast envelope up to one per step
    _FILTER_STEP_RATIO = 1.02
    _LOOPER_CLICK_LEVEL = 0.045   # peak of the looper's click on most beats
    _LOOPER_CLICK_ACCENT = 0.07   # and on the first beat of each bar
    _TAIL_FLOOR = 0.003          # release tails below this level (-50 dB) are faded out

    def __init__(self, output_device_index=None, buffer_size=256, audio_backend=None,
                 enable_oversampling=True, level_shm_name=None):
        # Sample rate default: 48000 Hz. Override with ACORDES_SAMPLE_RATE env var
        # for quick testing without touching code, e.g.:
        #   ACORDES_SAMPLE_RATE=44100 uv run python main.py
        # Valid values: 44100, 48000, 88200, 96000. Anything else falls back to 48000.
        _VALID_RATES = {44100, 48000, 88200, 96000}
        _env_rate = int(os.environ.get("ACORDES_SAMPLE_RATE", "0"))
        self.sample_rate = _env_rate if _env_rate in _VALID_RATES else 48000
        # ARM: floor at 2048 (~46ms at 44100Hz). The Pi 4's single usable Python
        # core (GIL) must handle both Textual UI and the audio callback. 1024
        # (~43ms) leaves too little headroom and causes periodic underruns that
        # sound like a tremolo/LFO wobble on every note. 4096 gives the kernel
        # scheduler enough slack to let the callback always finish in time.
        # The user-configured value is respected if it is larger (e.g. 8192).
        # Desktop uses the config value directly (default 256 = 5.3ms at 48kHz).
        self.buffer_size = max(2048, buffer_size) if self._IS_ARM else buffer_size
        # Pre-allocation size for all working buffers.  ASIO, WASAPI, and ALSA
        # drivers may negotiate a different buffer size than requested.  By
        # allocating at a generous upper bound, the audio callback can handle
        # any driver-chosen frame_count without reallocation.  The actual
        # self.buffer_size is updated after the stream opens (see _init_audio).
        self._alloc_size = max(self.buffer_size, 8192)
        # ARM: 6 voices on armv7l (1GB Pi 4), 6 on aarch64 (64-bit Pi).
        # scipy C-level filters replaced the Python per-sample loops that were
        # the bottleneck (160ms callbacks). With the fast path the Pi 4 has
        # enough headroom to run 6 voices comfortably at 2048-sample buffers.
        import platform as _plat
        self.num_voices = 16 if _plat.machine() == "armv7l" else (6 if self._IS_ARM else 64)
        # Always use float32 for the sounddevice stream. PortAudio's ALSA backend
        # negotiates format with the driver internally and handles float32->S16_LE
        # conversion via ALSA's plug layer. Forcing int16 at the PortAudio level
        # on bcm2835 causes unreliable period negotiation and xruns on ARM.
        self._output_dtype = 'float32'
        # Startup diagnostic string populated after stream init (ARM only).
        # Read by engine_proxy._audio_process_main and forwarded to LoadingScreen.
        self._startup_info = ""
        # Import scipy signal functions once at init time so the audio callback
        # never pays the import cost. Falls back gracefully if scipy is not installed.
        #
        # _scipy_sosfilt: Replaces the 4-pole Moog ladder + SVF with a
        #   2nd-order biquad approximation via scipy sosfilt (C code, ~100x faster).
        #   Controlled by filter_quality: "analog" uses the per-sample Python Moog
        #   ladder (preserves tanh saturation character), "fast" uses scipy sosfilt
        #   (enables higher voice counts). On ARM, always "fast" for real-time safety.
        #
        # _scipy_lfilter: All platforms. Used only for the DC blocker — an exact
        #   implementation (not an approximation), gives ~100x speedup with zero
        #   quality trade-off. Especially valuable when oversampling is enabled.
        self._scipy_sosfilt = None
        self._scipy_lfilter = None
        try:
            from scipy.signal import sosfilt as _sosfilt, lfilter as _lfilter
            self._scipy_sosfilt = _sosfilt
            self._scipy_lfilter = _lfilter
        except ImportError:
            pass
        # Low-level biquad core used by _sosfilt_tv. It skips the Python argument handling
        # of scipy.signal.sosfilt (most of its cost for 256-sample buffers). It is a private
        # scipy routine, so it is optional: when missing, _sosfilt_tv uses sosfilt.
        self._sosfilt_core = None
        if not self._IS_ARM:
            try:
                from scipy.signal._sosfilt import _sosfilt as _sosfilt_core
                self._sosfilt_core = _sosfilt_core
            except Exception:
                pass
        # Filter quality mode: "analog" = per-sample Moog ladder with tanh saturation,
        # "fast" = scipy sosfilt biquad (C code). ARM always forces "fast".
        # Default to "fast" on all platforms for maximum voice headroom.
        # Users can switch to "analog" for tanh saturation character at lower voice counts.
        self.filter_quality = "fast"
        self.stream = None
        # -1 = No Audio mode (engine runs silently, no audio stream opened)
        # -2 = System Default (None passed to sounddevice — OS chooses the output)
        # None = system default (same as -2, legacy behavior)
        # >=0 = specific sounddevice device index
        self._output_device_index = output_device_index
        self._audio_backend = audio_backend  # Host API name (e.g., "ASIO", "WASAPI")
        self.running = False

        self.waveform = "sine"
        self._drum_clock = DrumClock()
        # Sampled drums (desktop). Every sound is made here, before audio starts, because
        # the audio thread must not wait for one. Without a kit the drums are synthesized.
        self.drum_kit = None if self._IS_ARM else DrumKit.load()
        if self.drum_kit is not None:
            self.drum_kit.prepare()
        self._sample_player = SamplePlayer(self.sample_rate)
        self._shaped_samples: dict = {}
        self.octave = 0
        self.noise_level = 0.0
        self.octave_enabled = True
        self.rank2_enabled = False
        self.rank2_waveform = "sawtooth"
        self.rank2_detune = 5.0
        self.rank2_mix = 0.5
        self.sine_mix = 0.0

        self.master_phase = 0.0
        self.master_phase_inc = 2 * np.pi * 440.0 / self.sample_rate

        self.attack = 0.01
        self.decay = 0.2
        self.sustain = 0.7
        self.release = 0.1
        self.intensity = 1.0  # Always 100% — removed from UI

        # Smoothed AMP EG params: target is set on param update; current tracks with
        # a ~30 ms lag (K=0.88) so mid-note knob turns do not cause an instant jump
        # in the envelope amplitude (audible as a click or zipper noise).
        self.attack_target:  float = self.attack
        self.attack_current: float = self.attack
        self.decay_target:   float = self.decay
        self.decay_current:  float = self.decay
        self.sustain_target: float = self.sustain
        self.sustain_current: float = self.sustain
        self.release_target: float = self.release
        self.release_current: float = self.release
        self._eg_smooth_k: float = 0.88  # ~30 ms at 256/48kHz

        # Filter EG — per-voice one-shot ADSR that modulates LPF cutoff.
        # feg_amount=0.0 means fully bypassed; all existing presets default to this.
        # Maximum sweep: feg_amount × _FEG_MAX_SWEEP_HZ added to (or subtracted from) cutoff.
        self.feg_attack  = 0.01
        self.feg_decay   = 0.3
        self.feg_sustain = 0.0
        self.feg_release = 0.3
        self.feg_amount  = 0.0
        # Smoothed feg_amount: target is set immediately on param update;
        # current tracks it with a ~40 ms lag so mid-note knob turns do not
        # cause an instant jump in feg_cutoff_offset (audible as a click).
        self.feg_amount_target   = 0.0
        self.feg_amount_current  = 0.0
        self.feg_amount_smoothing = 0.88  # ~40 ms at 1024/48kHz
        self._FEG_MAX_SWEEP_HZ = 8000.0  # ARM: maximum cutoff shift at amount=±1.0
        self._FEG_MAX_OCTAVES = 6.0      # desktop: maximum cutoff sweep at amount=±1.0
        # Desktop: a Release setting is the time to fall 60 dB (ARM: the time constant of
        # the fade, which is this many times shorter than the sound takes to die)
        self._RELEASE_TIME_CONSTANTS = 1.0 if self._IS_ARM else math.log(1000.0)
        # Desktop: Decay falls exponentially toward the sustain level and has settled within
        # 60 dB of the gap at the Decay time (ARM, and drum hits: a straight line)
        self._DECAY_CURVED = not self._IS_ARM

        # ── Piano string synthesis parameters ────────────────────────────────
        # partial_decay controls how fast higher harmonics decay relative to the
        # fundamental (α exponent in amp_n = base_n × E^(1 + (n-1)×α)).
        # Range 0.0 (all partials decay together) → 2.0 (upper partials vanish fast).
        # Default 0.5 gives a natural piano-like brightness loss on release.
        self.partial_decay         = 0.5
        self.partial_decay_target  = 0.5
        self.partial_decay_current = 0.5
        self.partial_decay_smoothing = 0.85  # ~33 ms lag — matches filter drive feel
        # "tine" waveform: how much hard playing adds growl (0.0-1.0)
        self.tine_bark = 0.5
        # "tine" waveform: how loud the hammer and wooden key knock is (0.0-1.0)
        self.tine_knock = 0.5
        # "tine" waveform: where the tine rests at the pickup, barky (0.0) to warm (1.0)
        self.tine_voicing = 0.33
        # How thick the tines are, thin and lively (0.0) to thick and round (1.0)
        self.tine_thickness = 0.5
        # "piano_string" waveform voicing, 0.5 is the usual sound: felt hardness, unison detune,
        # soundboard colour, string stiffness
        self.piano_hardness = 0.5
        self.piano_detune = 0.5
        self.piano_body = 0.5
        self.piano_stiffness = 0.5
        # How its 88 keys are tuned: a tuner's stretch or the Railsback curve, a temperament and its key
        self.piano_tuning = "tuner"
        self.piano_temperament = "equal"
        self.piano_key = 0
        # Where it is heard from: close to the strings, at the player's seat or out in the room
        self.piano_listen = "player"
        self._tine_rng = np.random.default_rng()   # every knock is a little different
        # The piano's undamped strings, ringing in answer while the pedal is down (desktop only)
        self._sympathetic = None if self._IS_ARM else CrossedStrings(self.sample_rate)
        # And its soundboard, whose resonances each hammer blow rings (desktop only)
        self._soundboard = None if self._IS_ARM else Soundboard(self.sample_rate)
        # And the body that rings on in the low and middle range after the dampers (desktop only)
        self._piano_body = None if self._IS_ARM else PianoBody(self.sample_rate)
        # All of it heard from where the player sits (desktop only)
        self._piano_seat = None if self._IS_ARM else PlayerSeat(self.sample_rate)
        # How much strikes differ and held notes move: 1.0 normally, 0.0 for none
        self._tine_variation = 1.0

        self.cutoff = 2000.0
        self.hpf_cutoff = 20.0
        self.resonance = 0.3
        self.hpf_resonance = 0.0      # 0.0–0.99 resonance (peak) for the HPF stage
        self.filter_mode = "ladder"   # kept for preset backward-compat; LPF always uses ladder now
        # SVF→Ladder routing: selects which SVF output feeds into the Moog ladder stage.
        # "lp_hp" = SVF HP → Ladder (MS-20 default), "bp_lp" = SVF BP → Ladder,
        # "notch_lp" = SVF Notch → Ladder, "lp_lp" = SVF LP → Ladder (dual LP).
        self.filter_routing = "lp_hp"

        self.lfo_freq = 1.0
        self.lfo_vco_mod = 0.0
        self.lfo_vcf_mod = 0.0
        self.lfo_vca_mod = 0.0
        self.lfo_phase = 0.0
        # LFO extended — shape + target routing + master depth
        self.lfo_shape  = "sine"   # "sine" | "triangle" | "square" | "sample_hold"
        self.lfo_target = "all"    # "vco"  | "vcf"       | "vca"    | "all"
        self.lfo_depth  = 0.0      # 0.0–1.0 master depth
        self._lfo_sh_value = 0.0   # S&H: current held random value

        # ── FX Delay (stereo ring buffer, max 2 s) ───────────────────────
        self.delay_time     = 0.25   # seconds
        self.delay_feedback = 0.3    # 0.0–0.9
        self.delay_mix      = 0.0    # 0.0–1.0 wet/dry (0 = bypass)
        _dly_len = int(self.sample_rate * 2.0) + 1
        self._delay_buf_l   = np.zeros(_dly_len, dtype=np.float32)
        self._delay_buf_r   = np.zeros(_dly_len, dtype=np.float32)
        self._delay_write   = 0
        self._delay_samples = int(self.delay_time * self.sample_rate)

        # ── Chorus (BBD-style, single shared ring, 4 tap phases) ────────
        self.chorus_rate   = 0.5    # Hz, 0.1–10.0
        self.chorus_depth  = 0.0    # 0.0–1.0 → 0–25ms sweep (0 = bypass)
        self.chorus_mix    = 0.0    # 0.0–1.0 wet/dry (0 = bypass)
        self.chorus_voices = 2      # 1–4 modulated taps
        _cho_len = int(self.sample_rate * 0.030) + 2   # 30ms + guard
        # Desktop: the ring is written for a whole buffer before the taps are read, so it
        # must hold the longest tap delay PLUS one buffer or deep sweeps read overwritten data.
        if not self._IS_ARM:
            _cho_len += self._alloc_size
        self._chorus_buf_l  = np.zeros(_cho_len, dtype=np.float32)
        self._chorus_buf_r  = np.zeros(_cho_len, dtype=np.float32)
        # Four LFO phases spread 90° apart for natural voice spread
        self._chorus_phases = [i * (np.pi / 2.0) for i in range(4)]
        self._chorus_write  = 0
        # Per-buffer smoothers for depth and mix: ramp toward target each
        # buffer to eliminate clicks on parameter changes and on first engage.
        self._chorus_depth_smooth = 0.0
        self._chorus_mix_smooth   = 0.0
        # Per-buffer LFO value tracking for within-buffer linspace ramps.
        # Stores the LFO scalars used in the previous buffer so we can interpolate
        # smoothly across buffer boundaries (same principle as chorus depth/mix ramps).
        self._vca_lfo_prev: float = 1.0
        self._vcf_lfo_prev: float = 1.0

        # ── Pre-allocated audio callback buffers ─────────────────────────
        # All temporary arrays needed by _audio_callback are allocated here
        # at startup and reused in-place each callback. Zero malloc/free in
        # the hot path prevents GC-pause deadline misses that cause clicks.
        _bs = self._alloc_size
        self._cb_mixed_l  = np.zeros(_bs, dtype=np.float32)
        self._cb_bass_bus = np.zeros(_bs, dtype=np.float32)     # what reaches the piano's bass bridge
        self._drum_bus_l  = np.zeros(max(_bs, 8192), dtype=np.float32)
        self._drum_bus_r  = np.zeros(max(_bs, 8192), dtype=np.float32)
        self._cb_mixed_r  = np.zeros(_bs, dtype=np.float32)
        self._cb_cho_l    = np.zeros(_bs, dtype=np.float32)
        self._cb_cho_r    = np.zeros(_bs, dtype=np.float32)
        self._cb_wet_l    = np.zeros(_bs, dtype=np.float32)
        self._cb_wet_r    = np.zeros(_bs, dtype=np.float32)
        self._cb_gain_ramp = np.zeros(_bs, dtype=np.float32)
        # TPDF dither: triangular probability density function noise applied
        # after final clip so any downstream float32→int16 conversion
        # (WASAPI shared mode, ALSA plug layer, 16-bit DAC) is dithered,
        # trading quantisation distortion for inaudible low-level noise.
        #
        # Architecture inspired by Chris Johnson's airwindows TPDFDither
        # (https://github.com/airwindows/airwindows, MIT licence).
        # Key insight adopted: separate per-channel RNG states guarantee that
        # L and R dither sequences never share a window of the generator,
        # eliminating any inter-channel correlation at the bit level.
        # The TPDF formula r1-r2 (two independent uniforms differenced) is
        # mathematically identical to the airwindows r1+r2-1 construction;
        # both produce a triangular distribution on (-1 LSB, +1 LSB).
        #
        # Our vectorised implementation generates one double-length buffer
        # per channel (2×frame_count) in a single RNG call, then splits it
        # into the two halves used for r1 and r2 — halving generator
        # invocations versus the naive 4-call approach while preserving
        # full independence between L and R channels.  Pre-allocated buffers
        # avoid heap allocation in the audio callback hot path.
        self._dither_buf_l  = np.zeros(2 * _bs, dtype=np.float32)  # L: [r1 | r2]
        self._dither_buf_r  = np.zeros(2 * _bs, dtype=np.float32)  # R: [r1 | r2]
        self._DITHER_AMP: float = 1.0 / 32768.0   # 1 LSB at 16-bit depth
        # Independent seeds for L and R; prefix 0xACC0 = ACCO(rdes)
        self._dither_rng_l  = np.random.default_rng(0xACC05000)
        self._dither_rng_r  = np.random.default_rng(0xACC05001)
        # Thermal noise floor: pre-allocated buffer and dedicated RNG.
        # Fills once per callback (not once per voice per callback) and is
        # reused by all voices — eliminates heap allocation in the hot path.
        # The same buffer is safe to share across voices because thermal noise
        # is uncorrelated with pitch or phase; each voice reads the same
        # random sequence offset by voice index in the oscillator output.
        # Uses a dedicated RNG (not numpy's global state) for thread safety and
        # to avoid first-call initialization overhead on the very first buffer.
        self._thermal_noise_buf = np.zeros(_bs, dtype=np.float32)
        self._thermal_rng = np.random.default_rng(0xACC05002)
        self._THERMAL_AMP = np.float32(1e-5)
        # Float index array reused for vectorized ring-buffer index math
        self._cb_indices  = np.arange(_bs, dtype=np.float32)
        # Oversample-length index array: covers up to 4× oversampling so
        # _generate_waveform can compute phase arrays in-place without np.arange.
        self._cb_indices_4x = np.arange(_bs * 4, dtype=np.float32)

        # Tier 2: pre-allocated ring-buffer write-index arrays.
        # Chorus and delay previously called .astype(np.int32) every buffer,
        # creating 480-element int32 arrays that were immediately discarded.
        # These int32 views accept float→int assignment directly (numpy truncates).
        self._cb_idx_f       = np.zeros(_bs, dtype=np.float32)  # float temp for index math
        self._cb_cho_wr_idx  = np.zeros(_bs, dtype=np.int32)    # chorus write positions
        self._cb_dly_wr_idx  = np.zeros(_bs, dtype=np.int32)    # delay write positions

        # Tier 3: shared ramp buffers replacing np.linspace allocations.
        # _cb_ramp_buf   — primary scalar ramp (filter-switch, mute, onset, XF).
        # _cb_ramp_cos   — intermediate for the pre-gate S-curve cosine computation.
        self._cb_ramp_buf    = np.zeros(_bs, dtype=np.float32)
        self._cb_ramp_cos    = np.zeros(_bs, dtype=np.float32)

        # ── Arpeggiator (audio-callback driven clock) ────────────────────
        self.arp_enabled  = False
        self.arp_mode     = "up"    # "up" | "down" | "up_down" | "random"
        self.arp_bpm      = 120.0
        self.arp_gate     = 0.5     # 0.05–1.0 note-on fraction of step
        self.arp_range    = 1       # 1–4 octave span
        # Sequencer state — audio-thread only, no lock needed
        self._arp_held_notes:     list          = []
        self._arp_sequence:       list          = []
        self._arp_index:          int           = 0
        self._arp_step_samples:   int           = int(60.0 / 120.0 * self.sample_rate)
        self._arp_sample_counter: int           = 0
        self._arp_note_playing:   Optional[int] = None
        self._arp_gate_samples:   int           = int(60.0 / 120.0 * self.sample_rate * 0.5)
        self._arp_direction:      int           = 1   # +1 or -1 for up_down

        # ── MIDI Looper (audio-callback driven, same clock as arpeggiator) ───
        from music.midi_looper import MidiLooper
        self._looper = MidiLooper(self.sample_rate)
        # Notes the loop has started and not yet ended: note -> how many times
        self._looper_sounding: dict = {}

        self.amp_level = 0.95
        self.amp_level_target = 0.95
        self.amp_level_current = 0.95
        self.amp_smoothing = 0.95
        self.master_gain_current = 1.0
        self.master_gain_target = 1.0
        self.master_volume = 1.0
        self.master_volume_target = 1.0
        self.amp_compensation = True

        # ── VU Meter audio level caching (for visualizer) ─────────────────────
        # Real-time max amplitude per channel from last buffer. Computed in
        # _audio_callback and cached for UI thread polling (thread-safe float read).
        self.level_l = 0.0
        self.level_r = 0.0
        # Optional shared memory block supplied by SynthEngineProxy so the main
        # process can read VU meter levels across the subprocess boundary.
        self._level_shm = None
        if level_shm_name:
            try:
                from multiprocessing.shared_memory import SharedMemory
                self._level_shm = SharedMemory(name=level_shm_name)
            except Exception:
                pass
        # Monotonic write pointer for the looper note ring buffer (uint8, wraps at 256).
        # Layout in _level_shm starting at byte 8208:
        #   8208: write_ptr (uint8)   -- incremented each event written
        #   8209-8211: padding
        #   8212-8275: 16 slots x 4 bytes (note:B, velocity:B, type:B, pad:x)
        #              type 0 = note_on, type 1 = note_off
        self._looper_note_wptr: int = 0

        # --- Smoothed filter / intensity parameters (target/current pattern) ---
        # DSP reads *_current; UI sets the raw attribute which routes to *_target via
        # the param_update handler. Matching the existing amp_level_target/current pattern.
        self.cutoff_current    = 2000.0   # tracks cutoff_target with 0.85 smoothing
        self.cutoff_target     = 2000.0
        self.cutoff_smoothing  = 0.85
        self.hpf_cutoff_current   = 20.0
        self.hpf_cutoff_target    = 20.0
        self.hpf_cutoff_smoothing = 0.85
        self.resonance_current   = 0.3
        self.resonance_target    = 0.3
        # Engine-level resonance snaps instantly: per-voice smooth_resonance (coeff 0.65,
        # ~64ms) already handles UNISON artifact prevention on the ladder filter.
        # A slow coefficient here made the parameter feel dead — changes took 300-400ms
        # to audibly register because two smoothing stages were stacked in series.
        self.resonance_smoothing = 0.0  # instant; artifact guard lives in per-voice smooth
        self.hpf_resonance_current   = 0.0
        self.hpf_resonance_target    = 0.0
        # HPF resonance has no per-voice smooth (used directly in SVF call).
        # Fast 3-buffer ramp (~32ms at 48kHz/512) softens SVF integrator shock on
        # rapid changes without making the parameter feel sluggish.
        self.hpf_resonance_smoothing = 0.50
        self.noise_level_current = 0.0
        self.noise_level_target  = 0.0
        self.noise_level_smoothing = 0.90
        self.key_tracking         = 0.5   # hasattr sentinel — required for param_update dispatch
        self.key_tracking_current = 0.5
        self.key_tracking_target  = 0.5
        self.key_tracking_smoothing = 0.90

        self.vel_depth         = 1.0   # velocity sensitivity depth (0=flat, 1=full dynamics)
        self.vel_depth_current = 1.0
        self.vel_depth_target  = 1.0
        self.vel_depth_smoothing = 0.90
        self.filter_drive_current = 1.0   # pre-filter gain multiplier (0.5–8.0)
        self.filter_drive_target  = 1.0
        if not self._IS_ARM:
            # The parameter handler only accepts settings the engine has an attribute
            # for; without this one every drive value was dropped. ARM keeps that.
            self.filter_drive = 1.0
        self.filter_drive_smoothing = 0.85
        self.voice_type = "poly"  # "mono", "poly", "unison"
        # Sustain pedal (MIDI CC 64): while down, keys let go in POLY keep sounding
        self.sustain_pedal = False
        self.mono_voice_index = 0  # For mono mode, which voice to use (always self._mono_primary)
        self._mono_primary = 0    # Alternates between 0 and 1: active MONO voice slot
        self.unison_detune = 8.0   # Cents spread for unison mode (each voice detuned within ±unison_detune)
        # Portamento glide time in seconds.  0.0 = off (hard frequency change).
        # When > 0, MONO and UNISON legato triggers glide the oscillator frequency
        # (and therefore the key-tracking filter cutoff) from the previous note's
        # pitch to the new one over this duration.  Exponential interpolation in
        # frequency space gives equal-tempered semitone steps the same duration
        # regardless of interval size (1 semitone glides as smoothly as 1 octave).
        # Subtle default (20ms) hides the abrupt frequency step without sounding
        # like a pronounced slide effect.  Shorter than 40ms so the glide finishes
        # before the next note arrives at fast tempos (300+ BPM sixteenth notes ~50ms).
        self.portamento_time: float = 0.020   # seconds; 0 = hard, 0.020 = subtle legato
        self._held_notes_ordered: list = []  # Ordered note stack for MONO/UNISON last-note priority (list of (note, velocity))
        self._held_notes_vel: dict = {}      # note -> velocity (0-1) for last-note priority resume
        self.velocity_current = 1.0
        self.velocity_target = 1.0
        self.velocity_smoothing = 0.92  # Smooth velocity changes to prevent attack peaks

        # Anti-click ramp after filter_mode switch (~10.7 ms at 48 kHz)
        self._filter_ramp_remaining = 0
        self._FILTER_RAMP_LEN       = 512

        # Output mute gate for randomize — fades out the mix before param changes
        # are applied (waveform/octave/envelope click suppression) then fades back in.
        # 384 samples ≈ 8ms at 48kHz: long enough to hide any waveform/frequency
        # discontinuity, short enough to be musically inaudible as a stutter.
        self._mute_ramp_remaining = 0   # samples of fade-out still pending
        self._mute_ramp_fadein    = 0   # samples of fade-in still pending
        self._MUTE_RAMP_LEN       = 384   # ~8ms: used for randomize / soft_all_notes_off
        self._PRESET_RAMP_LEN     = int(self.sample_rate * 0.08)  # ~80ms: smoother preset crossfade
        # Current ramp total (denominator for fraction computation).
        # Set to _MUTE_RAMP_LEN or _PRESET_RAMP_LEN depending on which event armed the ramp.
        self._mute_ramp_total     = self._MUTE_RAMP_LEN
        # True when the running ramp was triggered by a preset_change event.
        # Selects a cosine-tapered shape instead of the default linear ramp.
        self._ramp_is_preset: bool = False
        # When True, the mute ramp will reset all voices at its bottom instead
        # of arming a fade-in. Used by soft_all_notes_off() for click-free mode switches.
        self._pending_all_notes_off = False
        # Holds a params dict from a preset_change event. When the mute fade-out
        # completes, active voices are soft-released, these params are applied, and a
        # fade-in is armed. None means no preset change is pending.
        self._pending_preset_params = None

        # Engine-level inter-buffer crossfade: eliminates clicks when MONO/UNISON
        # note transitions change frequency mid-buffer.  The FIR downsampler sees a
        # frequency step which creates a 1-2 sample boundary transient.  We store the
        # last post-tanh output sample every buffer and, when a soft trigger has
        # occurred, cross-fade from those stored values toward the new output over
        # _TRANSITION_XF_SAMPLES samples at the start of the transition buffer.
        # Post-tanh storage guarantees exact amplitude continuity regardless of
        # drive / gain_ramp changes between buffers.
        self._last_output_L: float = 0.0
        self._last_output_R: float = 0.0
        self._transition_xf_remaining: int = 0   # samples left in active crossfade
        self._had_active_voices: bool = False    # voices were sounding on the previous buffer
        self._TRANSITION_XF_SAMPLES:  int = 480  # 480 smp ≈ 10ms at 48kHz: spans ~2 buffers at 256 buffer size

        # Subsonic high-pass filter on the stereo output bus (20 Hz, 1-pole IIR).
        # Removes residual DC and very-low-frequency energy that the per-voice DC
        # blockers don't fully cancel when many voices sum together.  Left unchecked,
        # subsonic content wastes headroom and causes tanh to fold it into harmonic
        # distortion across the audible band.
        # Coefficient: alpha = 1 - exp(-2*pi*fc/fs).  At fc=20 Hz, fs=48000:
        #   alpha ≈ 0.002618  →  pole at 1-alpha ≈ 0.9974 (just inside unit circle).
        # Two floats of state (one per channel); no heap allocation in the hot path.
        _sub_hp_fc = 20.0
        self._sub_hp_alpha: float = 1.0 - math.exp(
            -2.0 * math.pi * _sub_hp_fc / self.sample_rate
        )
        self._sub_hp_x_l: float = 0.0   # previous input sample, left channel
        self._sub_hp_y_l: float = 0.0   # previous output sample, left channel
        self._sub_hp_x_r: float = 0.0   # previous input sample, right channel
        self._sub_hp_y_r: float = 0.0   # previous output sample, right channel

        # FX tail drain counter — keeps the audio callback alive (not early-returning
        # silence) while Delay / Chorus ring buffers still have audible wet content.
        # Set to the maximum possible tail length (delay_max_seconds * feedback_decay)
        # whenever a note is triggered; decremented by frame_count each buffer when
        # active_count == 0.  0 means "no tail to drain — safe to output silence."
        # Max tail = 2s delay × ~10 echoes at 0.9 feedback ≈ 20s, but we cap at 10s
        # (480000 samples) to avoid infinite draining if feedback is maxed.
        self._fx_tail_samples = 0        # samples remaining to drain after all voices silent
        self._FX_TAIL_MAX     = int(self.sample_rate * 10.0)   # 10s ceiling

        # Pre-generated metronome click buffers (float32, stereo interleaved).
        # Generated once at init; played back by mixing into the output when
        # a 'metronome_tick' event is received. Avoids any secondary audio stream
        # opening (which conflicts with ASIO exclusive-mode drivers).
        self._metro_normal_buf, self._metro_accent_buf = self._generate_metro_clicks()
        # The looper's own click while it is armed or recording: the metronome's
        # tick, much softer, so it guides without covering what is played
        self._looper_click_bufs = tuple(
            (buf * (level / (np.abs(buf).max() + 1e-9))).astype(np.float32)
            for buf, level in ((self._metro_normal_buf, self._LOOPER_CLICK_LEVEL),
                               (self._metro_accent_buf, self._LOOPER_CLICK_ACCENT)))
        self._looper_clicks: list = []        # sounding clicks: [buffer, read position]
        self._looper_armed_samples = 0        # time since arming, for the click
        self._looper_click_state = None       # looper state at the previous buffer
        self._metro_click_buf: Optional[np.ndarray] = None  # currently playing click
        self._metro_click_pos: int = 0                      # read position in click buf

        # Startup silence counter — outputs zero samples briefly after stream starts.
        # Eliminates click artifacts from filter/DC blocker transients during warm-up.
        # Desktop: 50 ms is sufficient; filter state starts zeroed and per-note zi resets
        # prevent any residual ringing. ARM: keep 1 s for scipy/numpy first-use overhead.
        if self._IS_ARM:
            self._startup_silence_samples = int(self.sample_rate * 1.0)  # 1 s on ARM
        else:
            self._startup_silence_samples = int(self.sample_rate * 0.05) # 50 ms on desktop

        # ── Output transformer simulation ──────────────────────────────────────
        # Models the subtle tonal shaping of an analog output transformer:
        # a gentle one-pole LP at 18 kHz softens extreme highs (roundness), and
        # a small even-harmonic injection adds warmth proportional to signal level.
        # State is per-engine (post-mix, stereo). Shares the scipy lfilter fast
        # path with the per-voice DC blocker for zero extra Python overhead.
        # Desktop rolls the top end off lower (12 kHz) than the original 18 kHz to take the
        # edge off bright, saturated material.
        _xfmr_hz = 18000.0 if self._IS_ARM else 12000.0
        _xfmr_c = math.exp(-2.0 * math.pi * _xfmr_hz / self.sample_rate)
        self._XFMR_LP_B    = np.array([(1.0 - _xfmr_c)], dtype=np.float64)
        self._XFMR_LP_A    = np.array([1.0, -_xfmr_c],   dtype=np.float64)
        self._XFMR_LP_ZI_L = np.zeros(1, dtype=np.float64)  # filter memory L
        self._XFMR_LP_ZI_R = np.zeros(1, dtype=np.float64)  # filter memory R
        self._XFMR_EVEN    = 0.04   # 2nd harmonic coefficient (subtle asymmetry)
        self._xfmr_sq_buf  = np.zeros(self._alloc_size, dtype=np.float32)  # pre-alloc

        # ── Tube compressor ─────────────────────────────────────────────────────
        # Warm RMS compression at the output stage. Per-buffer RMS detection
        # avoids per-sample overhead. Soft-knee 3:1 at -10 dBFS with program-
        # dependent attack/release ballistics. 2nd harmonic injection scales
        # with gain reduction, adding warmth only when the compressor is working.
        self._comp_env       = 0.0    # RMS envelope follower state
        self._comp_gain      = 1.0    # current smoothed gain (1.0 = unity)
        # Gain actually applied at the end of the previous buffer (compressor incl. makeup,
        # and brickwall limiter); the new gain is interpolated from it across the buffer.
        self._comp_fg_prev   = 1.15
        self._limiter_gain_prev = 1.0
        self._COMP_THRESH    = 0.316  # -10 dBFS threshold
        self._COMP_RATIO_EXP = 0.6667 # 1 - 1/ratio (3:1 → 0.667)
        self._COMP_ENV_ATK   = 0.60   # fast attack (~1 buffer response)
        self._COMP_ENV_REL   = 0.08   # slower release (~8 buffers / ~85 ms)
        self._COMP_GAIN_ATK  = 0.40   # gain ramp down quickly
        self._COMP_GAIN_REL  = 0.04   # gain recovers slowly (tube pumping character)
        # Desktop uses less makeup and less added harmonic than the original (1.15 / 0.12)
        # so the master stays cooler and less edgy; ARM keeps the original values.
        self._COMP_MAKEUP    = 1.15 if self._IS_ARM else 1.0    # makeup gain
        self._COMP_HARMONIC  = 0.12 if self._IS_ARM else 0.08   # 2nd harmonic depth during compression

        # ── Brickwall true-peak limiter ─────────────────────────────────────────
        # Final safety net after compressor: catches per-buffer peak transients
        # (note-onset spikes, voice-steal jumps) that slip past the RMS-based
        # compressor. Attack is instantaneous (one buffer); release is slow so the
        # gain reduction sounds like gentle ducking rather than a click.
        self._limiter_gain  = 1.0    # current gain scalar (1.0 = pass-through)
        self._LIMITER_THRESH = 0.93  # peak ceiling before gain reduction kicks in
        self._LIMITER_REL   = 0.0015 # per-buffer gain recovery (~50 buffers / ~1.1s)

        # ── Analog capacitor simulation constants ──────────────────────────────
        # Varicap: maximum fractional cutoff reduction at full signal level (10%).
        self._CAP_VARICAP_DEPTH = 0.10
        # Sustain leakage: one-sample charge loss, giving a ~6.5 s time constant.
        # Desktop keeps only a faint drift (down to 95% over about 6.5 s) so a held note
        # stays even; the original 65% floor sank a held note by about 3 dB. ARM unchanged.
        self._CAP_SUSTAIN_FLOOR = 0.65 if self._IS_ARM else 0.95
        self._CAP_SUSTAIN_LEAK  = (1.0 if self._IS_ARM else 0.05) / (6.5 * self.sample_rate)
        # Capacitor waveshaper: dry/wet blend (7% wet — transparent).
        self._CAP_WS_BLEND      = 0.07
        # Capacitor waveshaper: RC time constant normalised to oscillator period.
        self._CAP_WS_RC         = 1.0
        # RC gate curve: tau as fraction of ramp duration (1-exp(-1/0.33)=0.953).
        self._CAP_GATE_TAU      = 0.33
        # Peak detector: per-sample exponential decay, ~300 ms half-life.
        # exp(-ln2 / (0.300 * sr)): at 48 kHz approx 0.999952; applied as decay**frame_count per buffer.
        self._CAP_PEAK_DECAY    = math.exp(-math.log(2.0) / (0.300 * self.sample_rate))
        # Peak-to-peak oscillator detector (Feature B).
        self._CAP_PP_THRESH     = 1.8     # swing above which soft reduction engages
        self._CAP_PP_BLEND      = 0.15    # 15% wet — very subtle
        self._CAP_PP_DECAY      = self._CAP_PEAK_DECAY   # same 300ms half-life
        # Output peak soft limiter (Feature C).
        self._CAP_OUT_THRESH    = 0.85    # level above which ceiling engages
        self._CAP_OUT_DEPTH     = 0.08    # max 8% gain reduction at full scale
        self._CAP_OUT_MIN_GAIN  = 0.92    # floor — never reduce more than 8%
        self._CAP_OUT_DECAY     = self._CAP_PEAK_DECAY   # same 300ms half-life

        self.pitch_bend = 0.0
        self.pitch_bend_target = 0.0
        self.pitch_bend_smoothing = 0.85
        self.mod_wheel = 0.0

        # ── Oversampling configuration ─────────────────────────────────────────
        # 2× internal oscillator oversampling for alias-free sawtooth/square/triangle.
        # Always disabled on ARM (CPU budget). On desktop controlled by the
        # enable_oversampling constructor parameter (from config_manager).
        self.ENABLE_OVERSAMPLING = enable_oversampling and not self._IS_ARM
        self.OVERSAMPLE_FACTOR = 2 if self.ENABLE_OVERSAMPLING else 1
        self.OVERSAMPLE_SAMPLE_RATE = self.sample_rate * self.OVERSAMPLE_FACTOR
        self._downsample_filter_taps = None     # Pre-computed FIR filter (initialized below)

        # ── ARM effect bypass flags ────────────────────────────────────────────
        # Chorus and delay are expensive BBD-style ring-buffer DSP blocks. On ARM
        # they are force-bypassed regardless of the UI knob value to keep the Pi 4
        # callback well under its CPU budget. Desktop builds leave them enabled.
        self.ENABLE_CHORUS = not self._IS_ARM
        self.ENABLE_DELAY  = not self._IS_ARM

        # ── ARM diagnostic counters ────────────────────────────────────────────
        # Accumulate xrun and slow-callback events instead of printing from the
        # audio thread. print() grabs the GIL and can itself trigger more xruns.
        # get_arm_diagnostics() exposes these for the UI to read safely.
        if self._IS_ARM:
            import time as _arm_time_mod
            self._perf_counter     = _arm_time_mod.perf_counter
            self._arm_xrun_count   = 0   # driver xrun events
            self._arm_slow_cb_count = 0  # callbacks that used >50% of deadline
            self._arm_cb_count     = 0   # total callbacks processed

        self.voices: List[Voice] = [Voice(self.sample_rate, i, _bs) for i in range(self.num_voices)]
        # UNISON stacks this many detuned voices. Every unison voice costs a full voice
        # render, so stacking the whole desktop pool (64) overran the audio deadline.
        # ARM keeps using its whole (small) pool.
        self._unison_count = self.num_voices if self._IS_ARM else min(8, self.num_voices)
        self._voice_budget = self.num_voices
        self._cpu_load = 0.0                  # smoothed callback time / buffer time
        import time as _load_time_mod
        self._load_clock = _load_time_mod.perf_counter
        self._cpu_load_override = None        # tests set this to simulate a load

        # Ghost voice pool: pre-allocated extra voices that hold release tails from
        # stolen POLY voices.  When a real voice is stolen while still audible, its
        # full state is copied here so the tail plays out undisturbed while the real
        # voice slot takes the new note.  Ghost voices are excluded from gain
        # normalisation and are never assigned new notes.
        # ARM (Pi): 1 ghost slot (CPU budget is tight).
        # Desktop: 4 ghost slots — needed for chord re-strum scenarios where
        # several voices are still at sustain level when a new chord fires.
        # With only 2 slots, a 5-note chord re-strum forces 3 brutal steals
        # (no ghost available), each producing an audible click from the abrupt
        # filter state reset.  4 slots covers most real-world chord sizes.
        _ghost_count = 1 if self._IS_ARM else max(4, self.num_voices // 2)
        self._ghost_voices: List[Voice] = [
            Voice(self.sample_rate, self.num_voices + i, _bs)
            for i in range(_ghost_count)
        ]
        # Maximum release time (seconds) allowed for a ghost voice.
        # Reduced from 80ms to 60ms: frees slots faster so they are available
        # for subsequent steals within the same strum sequence.
        self._GHOST_RELEASE_CAP: float = 0.06   # 60ms

        self.held_notes: set = set()
        self.midi_event_queue = queue.Queue()

        # Initialize polyphase downsampling filter for oversampling
        self._create_polyphase_filter()

        if self._output_device_index == -1:
            # No Audio mode: engine processes MIDI but produces no sound.
            # No audio stream is opened; _audio_callback is never called.
            self.running = True

        elif AUDIO_AVAILABLE and sd is not None:
            try:
                # Resolve the device index to use:
                # - specific index (>=0): use as-is (already encodes the host API)
                # - None or -2 (system default): if a backend is specified, find its
                #   default output device so ASIO/WASAPI/etc. is honoured correctly.
                #   Without this, sounddevice picks the OS default (WASAPI on Windows)
                #   even when the user explicitly chose a different backend.
                device_index = None
                if self._output_device_index is not None and self._output_device_index >= 0:
                    device_index = self._output_device_index
                elif self._audio_backend:
                    hid = get_hostapi_index_for_backend(self._audio_backend)
                    if hid is not None:
                        try:
                            api_info = sd.query_hostapis(hid)
                            default_dev = api_info.get('default_output_device', -1)
                            if default_dev >= 0:
                                device_index = default_dev
                        except Exception:
                            pass  # Fall through to OS default if lookup fails
                elif self._IS_ARM:
                    # On ARM with no explicit device configured, scan for the
                    # bcm2835 headphone device by name instead of using the ALSA
                    # "default". The ALSA default can be PulseAudio or HDMI,
                    # both of which add resampling and latency.  Going directly
                    # to the hardware device avoids that entire routing layer.
                    device_index = self._find_arm_headphone_device()
                    if device_index is not None:
                        print(f"[audio] ARM: selected device index {device_index} "
                              f"({sd.query_devices(device_index)['name']})", flush=True)
                    else:
                        print("[audio] ARM: bcm2835 headphone device not found, using ALSA default", flush=True)

                # For ASIO, WASAPI, and ALSA backends the audio driver owns
                # the buffer size.  Requesting a different size forces PortAudio
                # to insert an adapter layer that doubles the buffer and causes
                # click/pop artifacts.  Passing blocksize=0 tells PortAudio to
                # accept whatever the driver is configured for; we then read the
                # actual size back and update self.buffer_size to match.
                _DRIVER_OWNED_BACKENDS = {'ASIO', 'Windows WASAPI', 'ALSA'}
                _backend_name = self._audio_backend or ''
                _let_driver_choose = any(b in _backend_name for b in _DRIVER_OWNED_BACKENDS)

                if self._IS_ARM:
                    # ARM: explicit numeric latency matching buffer size so
                    # PortAudio doesn't add a second buffering layer.
                    _blocksize = self.buffer_size
                    _latency = self.buffer_size / self.sample_rate
                elif _let_driver_choose:
                    # Let the driver choose its preferred buffer size.
                    _blocksize = 0
                    _latency = 'low'
                else:
                    _blocksize = self.buffer_size
                    _latency = 'low'

                self.stream = sd.OutputStream(
                    samplerate=self.sample_rate,
                    blocksize=_blocksize,
                    device=device_index,
                    channels=2,
                    dtype=self._output_dtype,
                    callback=self._audio_callback,
                    latency=_latency,
                )
                self.stream.start()
                self.running = True
                self._elevate_audio_priority()

                actual_blocksize = self.stream.blocksize
                # Adopt the driver's buffer size so all internal processing
                # (gain ramps, event rate-limits, FX tail counters) matches
                # the real frame_count delivered to _audio_callback.
                if actual_blocksize and actual_blocksize != self.buffer_size:
                    _old = self.buffer_size
                    self.buffer_size = actual_blocksize
                    if not self._IS_ARM:
                        print(f"[audio] Buffer size: driver negotiated {actual_blocksize} "
                              f"(requested {_old})", flush=True)

                if self._IS_ARM:
                    # Collect startup diagnostics into _startup_info so the
                    # LoadingScreen can display them cleanly instead of having
                    # raw print() calls bleed through the Textual UI.
                    dev_name = "default"
                    if device_index is not None:
                        try:
                            dev_name = sd.query_devices(device_index)['name']
                            # Truncate long device names so they fit the UI box.
                            if len(dev_name) > 28:
                                dev_name = dev_name[:25] + "..."
                        except Exception:
                            pass
                    buf_ms  = actual_blocksize / self.sample_rate * 1000
                    lat_ms  = self.stream.latency * 1000
                    self._startup_info = (
                        f"Device  : {dev_name}\n"
                        f"Rate    : {self.sample_rate} Hz\n"
                        f"Buffer  : {actual_blocksize} smp  ({buf_ms:.1f} ms)\n"
                        f"Voices  : {self.num_voices}\n"
                        f"Latency : {lat_ms:.1f} ms"
                    )
                else:
                    _be_label = f" ({_backend_name})" if _backend_name else ""
                    buf_ms = self.buffer_size / self.sample_rate * 1000
                    self._startup_info = (
                        f"Buffer  : {self.buffer_size} smp  ({buf_ms:.1f} ms){_be_label}"
                    )
            except Exception as e:
                print(f"Audio initialization failed: {e}")
                self.running = False

    @staticmethod
    def _cutoff_calibration(resonance: float) -> float:
        """Factor that makes the Cutoff setting the -3 dB point of the low-pass.

        Two cascaded Butterworth sections are 6 dB down at their design frequency, so
        without resonance the real -3 dB point sits at 0.8 of the setting. Resonance
        raises a peak at the setting, which is the right place for it, so the
        calibration fades out between resonance 0 and 0.1.
        """
        return 1.0 + 0.247 * max(0.0, 1.0 - resonance / 0.1)

    def _design_biquad_lpf_sos(self, cutoff: float, resonance: float) -> np.ndarray:
        """Design a 4-pole (24dB/oct) lowpass filter as two cascaded biquad sections.

        Returns a (2, 6) SOS array for use with scipy.signal.sosfilt.
        Two sections in cascade = 4-pole rolloff matching the desktop Moog ladder slope.

        Q is spread asymmetrically between stages to approximate the Moog ladder's
        resonance character: stage 1 carries most of the resonance peak (forward
        emphasis), stage 2 is kept near Butterworth (stable, adds rolloff only).
        At resonance=0.0 both stages are Butterworth (Q=0.707) — flat passband.
        At resonance=1.0 stage 1 reaches Q=12 (near self-oscillation), stage 2 stays
        at Q=1.2 (prevents runaway instability that a symmetric Q cascade would have).
        """
        sr = self.sample_rate
        if not self._IS_ARM:
            cutoff *= self._cutoff_calibration(resonance)
        f0 = float(np.clip(cutoff, 20.0, sr * 0.45))
        # Stage 1: carries the resonance peak (Q scales aggressively with resonance).
        Q1 = max(0.5, 0.707 + resonance * 11.293)   # 0.707 → 12.0
        # Stage 2: near-Butterworth, just adds rolloff slope.
        Q2 = max(0.5, 0.707 + resonance * 0.493)    # 0.707 → 1.2

        def _biquad_lpf_coeffs(f, Q):
            w0 = 2.0 * math.pi * f / sr
            cos_w0 = math.cos(w0)
            sin_w0 = math.sin(w0)
            alpha = sin_w0 / (2.0 * Q)
            b0 = (1.0 - cos_w0) * 0.5
            b1 = 1.0 - cos_w0
            b2 = (1.0 - cos_w0) * 0.5
            a0 = 1.0 + alpha
            a1 = -2.0 * cos_w0
            a2 = 1.0 - alpha
            return [b0/a0, b1/a0, b2/a0, 1.0, a1/a0, a2/a0]

        s1 = _biquad_lpf_coeffs(f0, Q1)
        s2 = _biquad_lpf_coeffs(f0, Q2)
        return np.array([s1, s2])

    def _design_biquad_hpf_sos(self, cutoff: float, resonance: float) -> np.ndarray:
        """Design a resonant 2nd-order highpass biquad (RBJ Audio EQ Cookbook).

        Returns a (1, 6) SOS array for use with scipy.signal.sosfilt.
        Replaces the Chamberlin SVF HPF Python loop on ARM for real-time use.
        resonance 0.0 -> Q=0.707 (Butterworth), 1.0 -> Q=10.0 (near self-oscillation).
        """
        sr = self.sample_rate
        f0 = float(np.clip(cutoff, 20.0, sr * 0.45))
        # Desktop: the resonance knob spans Q 0.707..3.0 (peak at most about +9.5 dB).
        # With Q up to 10 the peak gain (about +20 dB) drove the inter-stage tanh into
        # hard clipping for any note near the cutoff, adding harmonic grit.
        # ARM keeps the original 0.707..10.0 range.
        q_max = 10.0 if self._IS_ARM else 3.0
        Q = max(0.5, 0.707 + resonance * (q_max - 0.707))
        w0 = 2.0 * math.pi * f0 / sr
        cos_w0 = math.cos(w0)
        sin_w0 = math.sin(w0)
        alpha = sin_w0 / (2.0 * Q)
        b0 = (1.0 + cos_w0) * 0.5
        b1 = -(1.0 + cos_w0)
        b2 = (1.0 + cos_w0) * 0.5
        a0 = 1.0 + alpha
        a1 = -2.0 * cos_w0
        a2 = 1.0 - alpha
        return np.array([[b0/a0, b1/a0, b2/a0, 1.0, a1/a0, a2/a0]])

    def _design_biquad_bpf_sos(self, cutoff: float, resonance: float) -> np.ndarray:
        """Design a resonant 2nd-order bandpass biquad (RBJ Audio EQ Cookbook, 0dB peak).

        Returns a (1, 6) SOS array for use with scipy.signal.sosfilt.
        resonance 0.0 -> Q=0.707 (Butterworth), 1.0 -> Q=10.0 (narrow band).
        """
        sr = self.sample_rate
        f0 = float(np.clip(cutoff, 20.0, sr * 0.45))
        Q = max(0.5, 0.707 + resonance * 9.293)
        w0 = 2.0 * math.pi * f0 / sr
        sin_w0 = math.sin(w0)
        cos_w0 = math.cos(w0)
        alpha = sin_w0 / (2.0 * Q)
        b0 =  sin_w0 * 0.5
        b1 =  0.0
        b2 = -sin_w0 * 0.5
        a0 =  1.0 + alpha
        a1 = -2.0 * cos_w0
        a2 =  1.0 - alpha
        return np.array([[b0/a0, b1/a0, b2/a0, 1.0, a1/a0, a2/a0]])

    def _design_biquad_notch_sos(self, cutoff: float, resonance: float) -> np.ndarray:
        """Design a 2nd-order notch (band-reject) biquad (RBJ Audio EQ Cookbook).

        Returns a (1, 6) SOS array for use with scipy.signal.sosfilt.
        resonance 0.0 -> Q=0.707 (wide notch), 1.0 -> Q=10.0 (narrow notch).
        """
        sr = self.sample_rate
        f0 = float(np.clip(cutoff, 20.0, sr * 0.45))
        Q = max(0.5, 0.707 + resonance * 9.293)
        w0 = 2.0 * math.pi * f0 / sr
        sin_w0 = math.sin(w0)
        cos_w0 = math.cos(w0)
        alpha = sin_w0 / (2.0 * Q)
        b0 =  1.0
        b1 = -2.0 * cos_w0
        b2 =  1.0
        a0 =  1.0 + alpha
        a1 = -2.0 * cos_w0
        a2 =  1.0 - alpha
        return np.array([[b0/a0, b1/a0, b2/a0, 1.0, a1/a0, a2/a0]])

    def _find_arm_headphone_device(self) -> Optional[int]:
        """Scan the sounddevice device list for the bcm2835 headphone output.

        Returns the device index of the first output device whose name contains
        'Headphones' or 'bcm2835' (case-insensitive), or None if not found.
        Used on ARM so we bypass the ALSA default which may route through
        PulseAudio, adding resampling and latency artefacts.
        """
        try:
            devices = sd.query_devices()
            for i, dev in enumerate(devices):
                if dev['max_output_channels'] < 1:
                    continue
                name = dev.get('name', '').lower()
                if 'headphones' in name or ('bcm2835' in name and 'hdmi' not in name):
                    return i
        except Exception:
            pass
        return None

    def _elevate_audio_priority(self):
        """Raise process/thread scheduling priority so the PortAudio callback
        thread is not preempted by the Textual UI thread during widget rebuilds.

        Each OS has its own API — all three are handled:

        Windows  — SetPriorityClass(ABOVE_NORMAL_PRIORITY_CLASS) on the process.
                   No admin rights required.  ABOVE_NORMAL sits one step above
                   normal apps without needing the admin-gated REALTIME class.

        Linux    — Try SCHED_FIFO real-time scheduling for the current thread
                   via ctypes → pthread_setschedparam (requires CAP_SYS_NICE or
                   running as root). Falls back to os.nice(-10) if rt scheduling
                   is refused. Also sets PR_SET_TIMERSLACK to 100µs so the
                   kernel wakes this process more precisely on sleep expiry.

        macOS    — Try thread_policy_set(THREAD_TIME_CONSTRAINT_POLICY) via
                   ctypes → libSystem. This is the correct API for real-time
                   audio on Darwin; it is what Core Audio uses internally.
                   Falls back to os.nice(-10) if the Mach call fails.

        All failures are silent — the audio still works, it just has less
        OS-scheduling protection against UI-thread interference.
        """
        try:
            if sys.platform == "win32":
                # ----------------------------------------------------------------
                # Windows: elevate the whole process priority class.
                # ABOVE_NORMAL_PRIORITY_CLASS = 0x00008000
                # ----------------------------------------------------------------
                ABOVE_NORMAL_PRIORITY_CLASS = 0x00008000
                handle = ctypes.windll.kernel32.GetCurrentProcess()
                ctypes.windll.kernel32.SetPriorityClass(handle, ABOVE_NORMAL_PRIORITY_CLASS)

            elif sys.platform == "linux":
                # ----------------------------------------------------------------
                # Linux: set SCHED_FIFO real-time scheduling on the current
                # thread.  pthread_setschedparam is the POSIX API for this.
                # SCHED_FIFO = 1, priority 10 (modest — well below max of 99
                # so the kernel watchdog can still preempt if needed).
                # ----------------------------------------------------------------
                SCHED_FIFO = 1
                RT_PRIORITY = 10
                try:
                    libpthread = ctypes.CDLL("libpthread.so.0", use_errno=True)
                    class SchedParam(ctypes.Structure):
                        _fields_ = [("sched_priority", ctypes.c_int)]
                    param = SchedParam(RT_PRIORITY)
                    # 0 = current thread
                    ret = libpthread.pthread_setschedparam(0, SCHED_FIFO, ctypes.byref(param))
                    if ret != 0:
                        raise OSError(ret, "pthread_setschedparam failed")
                except Exception:
                    # Fall back to process nice level — no CAP_SYS_NICE available
                    try:
                        os.nice(-10)
                    except Exception:
                        pass
                # PR_SET_TIMERSLACK = 29: sets timer slack to 100µs for this
                # process so clock_nanosleep wakes up tighter (default is 50µs
                # for the calling thread but 50ms for child threads on Linux).
                try:
                    PR_SET_TIMERSLACK = 29
                    libc = ctypes.CDLL("libc.so.6", use_errno=True)
                    libc.prctl(PR_SET_TIMERSLACK, ctypes.c_ulong(100000), 0, 0, 0)
                except Exception:
                    pass

            elif sys.platform == "darwin":
                # ----------------------------------------------------------------
                # macOS: use the Mach thread_policy_set with
                # THREAD_TIME_CONSTRAINT_POLICY — the same API Core Audio uses
                # for its own real-time threads.
                # Values below are conservative (5ms period, 2ms computation,
                # 3ms constraint) — safe for a 256-sample / 48kHz buffer which
                # has a ~5.3ms deadline.
                # ----------------------------------------------------------------
                THREAD_TIME_CONSTRAINT_POLICY = 2
                THREAD_TIME_CONSTRAINT_POLICY_COUNT = 4
                try:
                    libSystem = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)

                    class MachTimeConstraint(ctypes.Structure):
                        _fields_ = [
                            ("period",      ctypes.c_uint32),
                            ("computation", ctypes.c_uint32),
                            ("constraint",  ctypes.c_uint32),
                            ("preemptible", ctypes.c_int),
                        ]

                    # mach_timebase_info to convert ns → Mach absolute time units
                    class MachTimebaseInfo(ctypes.Structure):
                        _fields_ = [("numer", ctypes.c_uint32), ("denom", ctypes.c_uint32)]

                    tb = MachTimebaseInfo()
                    libSystem.mach_timebase_info(ctypes.byref(tb))
                    # Convert nanoseconds to Mach time units
                    def ns_to_mach(ns):
                        return int(ns * tb.denom / tb.numer)

                    policy = MachTimeConstraint(
                        period      = ns_to_mach(5_000_000),   # 5 ms period
                        computation = ns_to_mach(2_000_000),   # 2 ms compute budget
                        constraint  = ns_to_mach(3_000_000),   # 3 ms deadline
                        preemptible = 1,
                    )
                    thread_self = libSystem.mach_thread_self()
                    libSystem.thread_policy_set(
                        thread_self,
                        THREAD_TIME_CONSTRAINT_POLICY,
                        ctypes.byref(policy),
                        THREAD_TIME_CONSTRAINT_POLICY_COUNT,
                    )
                except Exception:
                    # Fall back to process nice level
                    try:
                        os.nice(-10)
                    except Exception:
                        pass

        except Exception:
            pass  # Non-fatal — never crash because of priority elevation failure

    # ── Arpeggiator helpers (audio-thread only) ──────────────────────

    def _arp_rebuild_sequence(self):
        """Rebuild the expanded note list from held notes and octave range.
        Sorted ascending, then octave-transposed copies are appended.
        Called whenever held notes or arp_range changes.
        """
        if not self._arp_held_notes:
            self._arp_sequence = []
            return
        base = sorted(set(self._arp_held_notes))
        seq  = []
        for shift in range(int(self.arp_range)):
            for note in base:
                t = note + shift * 12
                if t <= 127:
                    seq.append(t)
        self._arp_sequence = seq
        if seq:
            self._arp_index = self._arp_index % len(seq)

    def _arp_next_index(self) -> int:
        """Advance sequencer direction state and return the next note index."""
        n = len(self._arp_sequence)
        if n == 0:
            return 0
        if self.arp_mode == "up":
            idx = self._arp_index % n
            self._arp_index = (self._arp_index + 1) % n
        elif self.arp_mode == "down":
            idx = (n - 1 - self._arp_index % n)
            self._arp_index = (self._arp_index + 1) % n
        elif self.arp_mode == "up_down":
            idx = self._arp_index % n
            nxt = self._arp_index + self._arp_direction
            if nxt >= n:
                self._arp_direction = -1
                nxt = max(0, n - 2)
            elif nxt < 0:
                self._arp_direction = 1
                nxt = min(1, n - 1)
            self._arp_index = nxt
        else:  # "random"
            idx = _rnd.randrange(n)
            self._arp_index = idx
        return idx

    def _arp_recalc_timing(self):
        """Recompute step and gate sample counts from arp_bpm and arp_gate."""
        self._arp_step_samples = max(1, int(60.0 / max(1.0, self.arp_bpm) * self.sample_rate))
        self._arp_gate_samples = max(1, int(self._arp_step_samples * float(self.arp_gate)))

    def _midi_to_frequency(self, midi_note: int) -> float:
        return 440.0 * (2.0 ** ((midi_note - 69) / 12.0))

    def _update_voice_frequencies(self):
        if abs(self.pitch_bend - self.pitch_bend_target) > 0.0001:
            self.pitch_bend = self.pitch_bend * self.pitch_bend_smoothing + self.pitch_bend_target * (1.0 - self.pitch_bend_smoothing)
        else: self.pitch_bend = self.pitch_bend_target
        for v in self.voices:
            if v.base_frequency is not None and (v.note_active or v.is_releasing):
                v.frequency = v.base_frequency * (2.0 ** (self.pitch_bend / 12.0))

    def _generate_metro_clicks(self):
        """Generate simple metronome clicks using white noise with decay.

        Returns (normal_buf, accent_buf) as float32 numpy arrays.
        Both clicks use white noise for a natural "tick" sound.
        """
        duration_s = 0.007  # 25 ms per click
        n = int(self.sample_rate * duration_s)

        # White noise with exponential decay
        noise = np.random.randn(n).astype(np.float32)
        t = np.linspace(0, duration_s, n, endpoint=False, dtype=np.float32)
        decay = np.exp(-t / 0.009).astype(np.float32)

        # Normal click: quieter (for off-beats)
        normal_buf = (noise * decay * 0.3).astype(np.float32)

        # Accent click: louder (for beat emphasis)
        accent_buf = (noise * decay * 0.5).astype(np.float32)

        return normal_buf, accent_buf

    def _create_polyphase_filter(self):
        """ABOUTME: Create Kaiser-windowed sinc FIR lowpass filter for 2× oversampling downsampler.
        ABOUTME: Tap count from _FIR_N_TAPS. Cutoff 22 kHz, Kaiser beta=8: ~-22 dB at 24 kHz alias zone."""
        N = _FIR_N_TAPS  # Tap count (odd for symmetry); driven by module constant
        n = np.arange(N) - N // 2  # Center at 0

        # Cutoff frequency for the anti-alias filter.
        # 22 kHz sits just above the audible range while keeping the alias zone
        # (24 kHz and above at 48 kHz output) well into the stopband.
        # Previous value of 20 kHz caused -6 dB rolloff at 20 kHz — too aggressive.
        _CUTOFF_HZ = 22000.0

        # Correct normalization: sinc argument = 2 * fc / fs_oversampled.
        # fc / Nyquist = 2*fc/fs, so we use normalized_cutoff directly (not 2×).
        # Earlier code incorrectly used 2 * normalized_cutoff which placed the
        # effective cutoff at 2×fc = 44 kHz, giving no attenuation in the alias zone.
        oversampled_rate = self.sample_rate * self.OVERSAMPLE_FACTOR
        oversampled_nyquist = oversampled_rate / 2.0
        normalized_cutoff = _CUTOFF_HZ / oversampled_nyquist   # = fc / Nyquist

        # Sinc kernel: np.sinc(x) = sin(πx)/(πx). With argument = fc/Nyquist * n,
        # the -6 dB point lands at exactly fc.
        h = np.sinc(normalized_cutoff * n)
        h[N // 2] = normalized_cutoff  # Limit at n=0

        # Kaiser window, beta=8: sidelobe attenuation ~-80 dB, wider transition band
        # than Hamming but far superior stopband rejection for anti-aliasing purposes.
        window = np.kaiser(N, beta=8.0)
        h_windowed = h * window

        # Normalize so passband gain is ~1.0 at DC
        self._downsample_filter_taps = (h_windowed / np.sum(h_windowed)).astype(np.float32)

    def _downsample_polyphase_signal(self, oversampled: np.ndarray, downsample_factor: int = 2,
                                     history: np.ndarray = None) -> np.ndarray:
        """ABOUTME: Polyphase downsampling: convolve with lowpass filter, decimate by factor.
        ABOUTME: Input: oversampled array at 96 kHz, Output: decimated array at 48 kHz."""
        if not self.ENABLE_OVERSAMPLING or self._downsample_filter_taps is None:
            return oversampled[:len(oversampled) // downsample_factor]

        expected_len = len(oversampled) // downsample_factor
        n_taps = len(self._downsample_filter_taps)
        history_len = n_taps - 1   # 62 samples for a 63-tap filter

        if history is not None:
            # Prepend the caller-supplied FIR history so each buffer boundary uses
            # actual past samples instead of zero-padding.  mode='valid' produces
            # exactly len(oversampled) output samples with no edge artefacts.
            extended = np.concatenate([history, oversampled])
            filtered  = np.convolve(extended, self._downsample_filter_taps, mode='valid')
            # Update history in-place with the last history_len samples of THIS buffer
            history[:] = oversampled[-history_len:]
        else:
            # Fallback (no history supplied): original zero-padding behaviour
            filtered = np.convolve(oversampled, self._downsample_filter_taps, mode='same')

        # Decimate: take every Nth sample (phase 0 — indices 0, 4, 8, …)
        decimated = filtered[::downsample_factor]
        return decimated[:expected_len].astype(np.float32)

    def _generate_pink_noise(self, num_samples: int) -> np.ndarray:
        """ABOUTME: Generate pink noise using Voss-McCartney algorithm (fast vectorized).
        ABOUTME: Approximates 1/f spectrum with minimal CPU overhead."""
        # Initialize state buffers if needed
        if not hasattr(self, '_pink_state'):
            self._pink_state = np.zeros(7, dtype=np.float32)

        # Generate white noise
        white = np.random.randn(num_samples).astype(np.float32)

        # Three leaky integrators with different decay rates approximate 1/f (pink)
        # spectrum (Voss-McCartney method).  Each channel is a 1st-order IIR:
        #   y[n] = a * y[n-1] + b * x[n]
        # which maps directly to scipy.lfilter(b=[b], a=[1, -a], x, zi=zi).
        # This eliminates the Python per-sample loop entirely.
        #
        # Initial-state vector: zi[0] = a * y_prev so that y[0] is continuous
        # with the previous buffer's last output sample.
        if self._scipy_lfilter is not None:
            _lf = self._scipy_lfilter
            _params = [
                (0.99765, 0.0990460,  self._pink_state[0]),
                (0.96494, 0.2965164,  self._pink_state[1]),
                (0.57115, 1.0526500,  self._pink_state[2]),
            ]
            channels = []
            new_states = list(self._pink_state)
            for ch, (a_c, b_c, s_prev) in enumerate(_params):
                y, _ = _lf([b_c], [1.0, -a_c],
                            white.astype(np.float64),
                            zi=np.array([a_c * s_prev]))
                channels.append(y)
                new_states[ch] = float(y[-1])
            self._pink_state = np.array(new_states, dtype=np.float32)
            pink = ((channels[0] + channels[1] + channels[2]) * 0.333333).astype(np.float32)
        else:
            # Fallback scalar loop when scipy is unavailable
            pink = np.zeros(num_samples, dtype=np.float32)
            state = self._pink_state.copy()
            for i in range(num_samples):
                state[0] = 0.99765 * state[0] + white[i] * 0.0990460
                state[1] = 0.96494 * state[1] + white[i] * 0.2965164
                state[2] = 0.57115 * state[2] + white[i] * 1.0526500
                pink[i] = (state[0] + state[1] + state[2]) * 0.333333
            self._pink_state = state

        return pink.astype(np.float32)

    def _fill_linspace(self, buf: np.ndarray, start: float, stop: float, n: int) -> np.ndarray:
        """Write a linear ramp from start to stop into buf[:n] with zero allocation.

        Equivalent to np.linspace(start, stop, n, dtype=np.float32) but uses the
        pre-allocated self._cb_indices array and in-place multiply/add so no heap
        allocation occurs.  Returns a view of buf[:n].
        """
        view = buf[:n]
        if n == 1:
            view[0] = start
            return view
        scale = np.float32((stop - start) / (n - 1))
        np.multiply(self._cb_indices[:n], scale, out=view)
        view += np.float32(start)
        return view

    def _generate_waveform(self, waveform: str, frequency: float, num_samples: int, start_phase: float, oversample_factor: int = 1, _out: Optional[np.ndarray] = None, _phases: Optional[np.ndarray] = None) -> tuple[np.ndarray, float]:
        # Handle noise waveforms first (they don't use frequency/phase)
        if waveform == "noise_white":
            samples = np.random.randn(num_samples).astype(np.float32) * 0.5
            return samples, start_phase
        elif waveform == "noise_pink":
            samples = self._generate_pink_noise(num_samples) * 0.5
            return samples, start_phase

        # Regular pitched waveforms use phase accumulation.
        # Support 2× oversampling: generate at 96 kHz if oversample_factor=2.
        effective_sample_rate = self.sample_rate * oversample_factor
        effective_num_samples = num_samples * oversample_factor

        phase_inc = np.float32(2.0 * np.pi * frequency / effective_sample_rate)

        # Phase accumulation — use pre-allocated buffer when supplied to avoid
        # np.arange + broadcast allocation (~4 KB per call at 2× oversampling).
        if _phases is not None and len(_phases) >= effective_num_samples:
            phases = _phases[:effective_num_samples]
            # Compute phases[i] = start_phase + i * phase_inc in-place using the
            # pre-built oversample-length index array (self._cb_indices_4x).
            np.multiply(self._cb_indices_4x[:effective_num_samples], phase_inc, out=phases)
            phases += np.float32(start_phase)
        else:
            phases = start_phase + np.arange(effective_num_samples) * phase_inc

        # Normalised phase t_norm = (phase / 2π) % 1  — used by triangle/saw/square.
        # Uses pre-allocated _v_tnorm_buf when _phases buffer is the voice's own array.
        t_norm = (phases / np.float32(2.0 * np.pi)) % np.float32(1.0)

        # Output buffer: use caller-supplied pre-allocated array when provided.
        if _out is not None and len(_out) >= effective_num_samples:
            samples = _out[:effective_num_samples]
            if waveform == "pure_sine":
                np.sin(phases, out=samples)
            elif waveform == "sine":
                np.sin(phases, out=samples)
                samples *= np.float32(0.99)
                # Compute 2nd harmonic into t_norm (reuse as temp since it's been read)
                np.multiply(phases, np.float32(2.0), out=t_norm)
                np.sin(t_norm, out=t_norm)
                samples += t_norm * np.float32(0.01)
                # Restore t_norm for PolyBLEP (not needed for sine — PolyBLEP skips sine)
            elif waveform == "triangle":
                np.subtract(t_norm, np.float32(0.5), out=samples)
                np.abs(samples, out=samples)
                samples *= np.float32(4.0)
                samples -= np.float32(1.0)
            elif waveform == "square":
                # np.where instead of np.sign: sign(0)=0 creates a zero-sample
                # glitch at exact zero crossings; where(>=0) gives a clean +1/-1.
                np.sin(phases, out=samples)
                samples[:] = np.where(samples >= 0, np.float32(1.0), np.float32(-1.0))
            elif waveform == "semicircle":
                # Semicircle ("W3") waveform: sqrt(1 - ft²) where ft is phase in [-1, 1].
                # Produces a smooth dome shape — warmer and fatter than sine.
                # Formula adapted from irmen/synthesizer (LGPL v3): Irmen de Jong,
                # https://github.com/irmen/synthesizer/blob/master/synthplayer/oscillators.py
                ft = (phases % np.float32(2.0 * np.pi)) / np.float32(np.pi) - np.float32(1.0)
                np.clip(ft, -1.0, 1.0, out=ft)
                np.multiply(ft, ft, out=samples)
                np.subtract(np.float32(1.0), samples, out=samples)
                np.sqrt(np.abs(samples), out=samples)
            elif waveform == "pointy":
                # Pointy ("W2" / inverted cosine) waveform: (1 - |cos(t)|)² with polarity
                # flip at each half-cycle. Creates sharp peaks with a plucked character.
                # Formula adapted from irmen/synthesizer (LGPL v3): Irmen de Jong,
                # https://github.com/irmen/synthesizer/blob/master/synthplayer/oscillators.py
                cos_t = np.cos(phases)
                vv = np.float32(1.0) - np.abs(cos_t)
                vv = vv * vv
                # Polarity: negative in the second half of each cycle (phases % 2π > π)
                half = (phases % np.float32(2.0 * np.pi)) > np.float32(np.pi)
                samples[:] = np.where(half, -vv, vv)
            else:
                # Sawtooth (default)
                np.multiply(t_norm, np.float32(2.0), out=samples)
                samples -= np.float32(1.0)
        else:
            if waveform == "pure_sine":
                samples = np.sin(phases)
            elif waveform == "sine":
                # Vintage-warm sine: fundamental + 1% 2nd harmonic for subtle colour.
                samples = np.sin(phases) * 0.99 + np.sin(2.0 * phases) * 0.01
            elif waveform == "triangle":
                samples = 4.0 * np.abs(t_norm - 0.5) - 1.0
            elif waveform == "square":
                samples = np.where(np.sin(phases) >= 0, 1.0, -1.0)
            elif waveform == "semicircle":
                # Semicircle ("W3") waveform — see _out path above for full comment.
                ft = (phases % (2.0 * np.pi)) / np.pi - 1.0
                ft = np.clip(ft, -1.0, 1.0)
                samples = np.sqrt(np.abs(1.0 - ft * ft))
            elif waveform == "pointy":
                # Pointy ("W2") waveform — see _out path above for full comment.
                vv = (1.0 - np.abs(np.cos(phases))) ** 2
                half = (phases % (2.0 * np.pi)) > np.pi
                samples = np.where(half, -vv, vv)
            else:
                # Sawtooth (default)
                samples = 2.0 * t_norm - 1.0

        # Apply PolyBLEP anti-aliasing to band-limited waveforms.
        # Skipped on ARM: single-core Pi 4 cannot afford it without xruns.
        if not self._IS_ARM and waveform in ["sawtooth", "square", "triangle"]:
            samples = self._apply_polyblep(waveform, samples, phases, frequency, effective_num_samples, effective_sample_rate)

        final_phase = float((start_phase + effective_num_samples * phase_inc) % (2.0 * np.pi))
        return samples.astype(np.float32), final_phase

    def _apply_polyblep(self, waveform: str, samples: np.ndarray, phase: np.ndarray, frequency: float, num_samples: int, sample_rate: float = None) -> np.ndarray:
        """Apply PolyBLEP (Polynomial BLEP) anti-aliasing correction to sawtooth, square, and triangle."""
        if sample_rate is None:
            sample_rate = self.sample_rate
        # Cast to float32 to match the precision used in _generate_waveform phase
        # accumulation (line 1452). A float64 phase_inc here would misalign the
        # PolyBLEP correction window with the actual discontinuity positions.
        phase_inc = np.float32(2 * np.pi * frequency / sample_rate)
        dphi = float(phase_inc / (2 * np.pi))  # Normalized phase increment

        # Normalized phase 0..1
        t_norm = (phase % (2 * np.pi)) / (2 * np.pi)

        if waveform == "sawtooth":
            # Apply PolyBLEP at the sawtooth discontinuity (every period at phase 0)
            # Rising edge correction near phase 0
            mask_rise = t_norm < dphi
            polyblep_rise = -0.5 * (t_norm[mask_rise] / dphi) ** 2 + t_norm[mask_rise] / dphi - 0.5
            samples[mask_rise] += polyblep_rise

            # Falling edge correction near phase 1 (2π)
            mask_fall = t_norm > (1.0 - dphi)
            polyblep_fall = 0.5 * ((1.0 - t_norm[mask_fall]) / dphi) ** 2 - (1.0 - t_norm[mask_fall]) / dphi + 0.5
            samples[mask_fall] += polyblep_fall
        elif waveform == "square":
            # Square wave has discontinuities at 0 and 0.5 (rising and falling edges)
            # Rising edge at 0
            mask_rise = t_norm < dphi
            polyblep_rise = -0.5 * (t_norm[mask_rise] / dphi) ** 2 + t_norm[mask_rise] / dphi - 0.5
            samples[mask_rise] += polyblep_rise

            # Falling edge at 0.5
            t_norm_half = (t_norm - 0.5) % 1.0
            mask_fall = t_norm_half < dphi
            polyblep_fall = 0.5 * ((t_norm_half[mask_fall]) / dphi) ** 2 - (t_norm_half[mask_fall]) / dphi - 0.5
            samples[mask_fall] -= polyblep_fall
        elif waveform == "triangle":
            # Triangle has discontinuities in its derivative at 0 and 0.5
            # Rising slope edge at 0
            mask_rise = t_norm < dphi
            polyblep_rise = -0.5 * (t_norm[mask_rise] / dphi) ** 2 + t_norm[mask_rise] / dphi - 0.5
            samples[mask_rise] += 2.0 * polyblep_rise  # Scale for steeper slopes

            # Falling slope edge at 0.5
            t_norm_half = (t_norm - 0.5) % 1.0
            mask_fall = t_norm_half < dphi
            polyblep_fall = 0.5 * ((t_norm_half[mask_fall]) / dphi) ** 2 - (t_norm_half[mask_fall]) / dphi - 0.5
            samples[mask_fall] -= 2.0 * polyblep_fall

        return samples

    def _velocity_level(self, velocity: float, depth: float) -> float:
        """How high a note's amp envelope reaches for its key velocity.

        The desktop piano's loudness is set once, by its hammer (see piano_hammer), so its
        envelope is the same for every key.
        """
        if self.waveform == "piano_string" and not self._IS_ARM:
            return 1.0
        VEL_C, VEL_F = 1.3, 0.15
        v_scaled = VEL_F + (1.0 - VEL_F) * (velocity ** VEL_C)
        return 1.0 - depth * (1.0 - v_scaled)

    def _apply_envelope(self, voice: Voice, samples: np.ndarray, num_samples: int,
                        _env_buf: Optional[np.ndarray] = None,
                        _times_buf: Optional[np.ndarray] = None) -> np.ndarray:
        dt = np.float32(1.0 / self.sample_rate)
        v_int = self._velocity_level(voice.velocity, self.vel_depth_current)

        # Time array: voice.envelope_time + [0, dt, 2dt, …, (n-1)*dt].
        # Use pre-allocated buffer when supplied; otherwise allocate (fallback).
        if _times_buf is not None and len(_times_buf) >= num_samples:
            times = _times_buf[:num_samples]
            # Inline linspace to avoid _fill_linspace function-call overhead (called 8x per buffer).
            t_start = np.float32(voice.envelope_time)
            if num_samples > 1:
                np.multiply(self._cb_indices[:num_samples], dt, out=times)
                times += t_start
            else:
                times[0] = t_start
        else:
            times = voice.envelope_time + np.arange(num_samples) * dt

        # Envelope output — use pre-allocated buffer when supplied.
        if _env_buf is not None and len(_env_buf) >= num_samples:
            envelope = _env_buf[:num_samples]
            envelope.fill(0.0)
        else:
            envelope = np.zeros(num_samples, dtype=np.float32)
        if voice.drum_env is None:
            attack, decay = self.attack_current, self.decay_current
            sustain, release = self.sustain_current, self.release_current
        else:
            attack, decay, sustain, release = voice.drum_env
            # A drum hit gets no note-off: once its decay is over it either frees the
            # voice (no sustain) or releases itself.
            if voice.note_active and voice.envelope_time >= attack + decay:
                if sustain > 0.001:
                    voice.release(attack, decay, sustain, 1.0)
                else:
                    voice.reset()
        if voice.is_releasing:
            # rel_mod scales release time by note-off velocity (soft release -> longer tail).
            # time_const is the RC time constant of the exponential decay — the /4 divisor
            # that was here previously made releases sound 4x shorter than the UI indicated.
            rel_mod = 1.0 / (0.5 + voice.release_velocity)
            time_const = max(0.005, release * rel_mod)
            if voice.drum_env is None:
                time_const = max(0.005, time_const / self._RELEASE_TIME_CONSTANTS)
            if self.waveform == "tine" and voice.drum_env is None and not self._IS_ARM:
                time_const = self._tine_damper_seconds(voice, release)
            # On a MONO voice steal the outgoing voice gets a short cap so two pure-sine
            # voices don't beat together long enough to produce an audible AM artifact.
            if voice.release_time_cap > 0.0:
                time_const = min(time_const, voice.release_time_cap)
            felt = (self.waveform == "piano_string" and voice.drum_env is None and not self._IS_ARM
                    and voice.release_time_cap <= 0.0)
            longest = time_const * (20 if felt else 10)
            if felt:
                note = voice.midi_note if voice.midi_note is not None else 60
                time_const = max(0.005, release * lift_scale(voice.release_velocity) / self._RELEASE_TIME_CONSTANTS)
                longest = max(time_const * 20, _OPEN_LONGEST * (1.0 - damper_reach(note)))
                # A piano's damper: it lands softly, and the long bass strings take it longer
                envelope = voice.release_start_level * damper_envelope(note, time_const, times)
            else:
                envelope = voice.release_start_level * np.exp(-times / time_const)
            ANTI_R = 0.002
            if times[0] < ANTI_R:
                mask = times < ANTI_R
                p = times[mask] / ANTI_R
                envelope[mask] = voice.release_start_level * (1.0 - p) + envelope[mask] * p
            voice.envelope_time = times[-1] + dt
            # Use time_const (not self.release) for the safety timeout so that
            # soft note-off velocities (rel_mod > 1) don't cause an audible hard
            # cut before the exponential reaches inaudible levels.
            # 10 time constants → exp(-10) ≈ 0.00005, well below the 0.001 threshold.
            if envelope[-1] < 0.001 or times[-1] > longest: voice.reset()
            elif not self._IS_ARM and envelope[-1] < (_PIANO_TAIL_FLOOR if felt else self._TAIL_FLOOR):
                voice.tail_fading = True   # fade out and free the voice instead of ringing on
        elif voice.note_active:
            atk_mask = times < attack
            if attack > 0: envelope[atk_mask] = (times[atk_mask] / attack) * v_int
            else: envelope[atk_mask] = v_int
            if voice.steal_start_level > 0.001:
                # 8ms linear crossfade from the stolen note's last level to the new
                # attack — long enough to be inaudible, short enough not to smear the
                # new note's transient.
                CROSS = 0.008
                if times[0] < CROSS:
                    mask = times < CROSS
                    p = times[mask] / CROSS          # linear 0->1 over 8ms
                    envelope[mask] = voice.steal_start_level * (1.0 - p) + envelope[mask] * p
                    if times[-1] >= CROSS: voice.steal_start_level = 0.0
            dec_end = attack + decay
            dec_mask = (times >= attack) & (times < dec_end)
            if decay > 0:
                p = (times[dec_mask] - attack) / decay
                if self._DECAY_CURVED and voice.drum_env is None:
                    envelope[dec_mask] = v_int * (
                        sustain + (1.0 - sustain) * np.exp(-p * self._RELEASE_TIME_CONSTANTS))
                else:
                    envelope[dec_mask] = v_int * (1.0 - p * (1.0 - sustain))
            else: envelope[dec_mask] = v_int * sustain
            envelope[times >= dec_end] = v_int * sustain
            if times[0] < 0.0:
                envelope[times < 0.0] = 0.0   # drum hit starting inside this buffer
            # Feature 2: Sustain capacitor leakage — dielectric loss on the hold
            # capacitor. Very long sustained notes drift slightly downward over
            # ~6.5 seconds, flooring at 65% of the sustain level. Models the slow
            # charge bleed that occurs in real analog envelope generator hold stages.
            if not voice.is_releasing:
                if not self._IS_ARM and times[0] < dec_end:
                    # Still in attack/decay: the leak only starts at the sustain stage. A
                    # leaked value carried over from the previous note (legato re-press)
                    # would step the envelope down at the decay-to-sustain knee.
                    voice.sustain_cap = 1.0
                sustain_mask = times >= dec_end
                if sustain_mask.any():
                    voice.sustain_cap = max(self._CAP_SUSTAIN_FLOOR, voice.sustain_cap - self._CAP_SUSTAIN_LEAK * num_samples)
                    envelope[sustain_mask] *= voice.sustain_cap
            # DC blocker settling transient suppression is now handled by ONSET_RAMP
            # (frequency-adaptive linear fade-in applied to post-envelope signal).
            # Removed ANTI_I exponential envelope suppression to prevent interference
            # with the attack envelope and eliminate undesired dips at onset boundary.
            voice.envelope_time = times[-1] + dt
        voice.last_envelope_level = envelope[-1]
        return samples * envelope

    def _filter_process(self, samples: np.ndarray, cutoff: float, filter_type: str,
                        prev_state: float, res: float = 0.0,
                        prev_state_b: float = 0.0) -> tuple[np.ndarray, float, float]:
        """1-pole IIR filter with optional resonance cascade.

        Returns (filtered, state, state_b) where state_b is the second-pole
        state kept separately so both poles persist correctly across buffers.
        state_b is only meaningful when filter_type == 'lpf' and res > 0.1.

        Vectorized using scipy.lfilter when available: each pole is a 1st-order
        IIR y[n] = alpha*x_in[n] + (1-alpha)*y[n-1] with resonance feedback on
        the input.  The feedback is linearised per-buffer (using prev_state from
        the last buffer boundary) which is equivalent to the one-sample-delayed
        feedback the original loop used, extended to one-buffer delay — inaudible
        at normal buffer sizes (256-512 samples).
        """
        alpha   = float(np.clip(2 * np.pi * cutoff / self.sample_rate, 0.0, 1.0))
        a1      = 1.0 - alpha
        res_fb  = res * 0.95

        if self._scipy_lfilter is not None:
            # Exact vectorization: absorb the resonance feedback into the IIR
            # coefficient so no per-buffer approximation is needed.
            #
            # Per-sample recurrence:
            #   y[n] = alpha*(x[n] - res_fb*y[n-1]) + a1*y[n-1]
            #        = alpha*x[n] + (a1 - alpha*res_fb)*y[n-1]
            #        = alpha*x[n] + alpha_r*y[n-1]
            # where alpha_r = 1 - alpha*(1 + res_fb).
            # This is an exact 1st-order IIR; lfilter computes it sample-accurately
            # with no approximation and no feedback delay.
            # Initial state: zi[0] = alpha_r * y[-1] = alpha_r * prev_state.
            _lf     = self._scipy_lfilter
            x64     = samples.astype(np.float64)
            alpha_r = 1.0 - alpha * (1.0 + res_fb)   # pole 1 effective coefficient
            y1, _   = _lf([alpha], [1.0, -alpha_r], x64,
                          zi=np.array([alpha_r * float(prev_state)]))
            state   = float(y1[-1])
            filtered = (y1 if filter_type == "lpf" else x64 - y1).astype(np.float32)

            # Pole 2: same exact transformation, independent state
            state_b = float(prev_state_b)
            if filter_type == "lpf" and res > 0.1:
                alpha_r2 = 1.0 - alpha * (1.0 + res_fb * 0.5)
                y2, _    = _lf([alpha], [1.0, -alpha_r2],
                               filtered.astype(np.float64),
                               zi=np.array([alpha_r2 * state_b]))
                state_b  = float(y2[-1])
                filtered = y2.astype(np.float32)

            return filtered, state, state_b

        # Fallback scalar loop when scipy is unavailable
        filtered = np.zeros_like(samples, dtype=np.float32)
        state = float(prev_state)
        for i in range(len(samples)):
            inp   = samples[i] - res_fb * state
            state = alpha * inp + a1 * state
            filtered[i] = state if filter_type == "lpf" else samples[i] - state

        state_b = float(prev_state_b)
        if filter_type == "lpf" and res > 0.1:
            for i in range(len(filtered)):
                inp2    = filtered[i] - res_fb * 0.5 * state_b
                state_b = alpha * inp2 + a1 * state_b
                filtered[i] = state_b

        return filtered, state, state_b

    # ── Piano string additive synthesis ──────────────────────────────────────

    def _get_inharmonicity(self, midi_note: int) -> float:
        """Return inharmonicity coefficient B for a MIDI note.

        Interpolated from acoustic measurements of a Steinway grand piano.
        Higher B means wider partial stretch (short, stiff treble strings).
        """
        return float(np.interp(float(midi_note), _PIANO_B_MIDI, _PIANO_B_VALS))

    def _generate_piano_string(
        self,
        voice,
        frame_count: int,
        partial_decay_alpha: float,
    ) -> np.ndarray:
        """Generate one buffer of inharmonic additive synthesis.

        Produces the sum of 8 partials whose frequencies follow the real-piano
        inharmonicity formula: f_n = n × f₁ × √(1 + B × n²).

        Differential decay weights amplitude of partial n by
        envelope_level^(1 + (n-1) × α) so upper harmonics fade faster on
        release — matches how real piano strings lose brightness over time.

        Phases are accumulated back into voice.partial_phases so every buffer
        starts exactly where the previous one ended.
        """
        f1 = voice.frequency if voice.frequency else 440.0
        if self.octave_enabled and self.octave != 0:
            f1 *= 2.0 ** self.octave

        B = self._get_inharmonicity(
            voice.midi_note if voice.midi_note is not None else 60)

        # Inharmonic partial frequencies: f_n = n × f₁ × √(1 + B·n²)
        freqs = _PIANO_NS * f1 * np.sqrt(
            np.float32(1.0) + np.float32(B) * _PIANO_NS * _PIANO_NS)

        # Phase increment per sample for each partial
        phase_incs = (2.0 * np.pi * freqs / self.sample_rate).astype(np.float32)

        # Build phase arrays: (8, frame_count)
        t = np.arange(frame_count, dtype=np.float32)
        phases = (voice.partial_phases[:, np.newaxis]
                  + phase_incs[:, np.newaxis] * t[np.newaxis, :])

        # Differential decay: amp_n = base_n × E^(1 + (n-1)×α)
        # Uses last_envelope_level (one buffer lag) — acceptable since envelopes
        # change slowly relative to the buffer period.
        E = float(np.clip(voice.last_envelope_level, 0.0, 1.0))
        exponents = (np.float32(1.0) + (_PIANO_NS - np.float32(1.0))
                     * np.float32(partial_decay_alpha))
        if E > 0.001:
            decay_weights = E ** exponents
        else:
            decay_weights = np.zeros(_PIANO_N_PARTIALS, dtype=np.float32)
        amps = _PIANO_PARTIAL_AMPS * decay_weights

        # Sum partials and normalise to target loudness
        partials = np.sin(phases) * amps[:, np.newaxis]  # (8, frame_count)
        signal = partials.sum(axis=0) * np.float32(_PIANO_NORM)

        # Advance partial phases (mod 2π avoids float precision loss on long notes)
        voice.partial_phases = np.mod(
            voice.partial_phases + phase_incs * frame_count,
            np.float32(2.0 * np.pi),
        )

        return signal.astype(np.float32)

    def _piano_side(self, voice, samples: np.ndarray) -> np.ndarray:
        """The note run through two all-pass stages: the same sound, but its phase scrambled, so it is
        no longer the same as the original (it has no tone of its own, only space)."""
        out = samples
        for stage, state in enumerate(voice.side_state):
            out, voice.side_state[stage] = lfilter(_SIDE_B[stage], _SIDE_A[stage], out, zi=state)
        return out.astype(np.float32)

    def _generate_struck_strings(self, voice, frequency: float, frame_count: int) -> np.ndarray:
        """One buffer of the piano: unison strings struck by a felt hammer (see piano_strings).

        The note rings and fades by itself, higher partials first; the amp envelope
        shapes it on top. Letting go brings the damper down on the higher partials.
        """
        note = voice.midi_note if voice.midi_note is not None else 60
        velocity = float(np.clip(voice.velocity_target, 0.0, 1.0))
        if (voice.tine_time == 0.0 or not isinstance(voice.tine_shape, StringStrike)):
            model = strike_model(int(note), velocity, frequency, self.partial_decay_current,
                                 self.sample_rate, self._tine_rng, self._tine_variation,
                                 self.piano_hardness, self.piano_detune, self.piano_body,
                                 self.piano_stiffness,
                                 float(tuning_table(self.piano_tuning, self.piano_temperament, self.piano_key,
                                                    self.piano_stiffness)[int(np.clip(note, 0, 127))]),
                                 self.vel_depth_current)
            voice.tine_shape = model
            voice.ear_place = placement(int(note), self.piano_listen) if self._piano_seat is not None else None
            voice.string_phases[:] = 0.0
            voice.string_phases[:len(model.start_phase)] = model.start_phase
            knock = hammer_knock(int(note), velocity, self.sample_rate, self._tine_rng, self._tine_variation,
                                 self.piano_body, self.vel_depth_current)
            if self._piano_seat is not None and self._piano_seat.thump > 0.0:
                knock = knock.copy()
                thump = self._piano_seat.thump * keybed_thump(velocity, self.sample_rate, self.vel_depth_current)
                knock[:len(thump)] += thump[:len(knock)]
            if voice.tine_knock is not None:
                rest = voice.tine_knock[voice.tine_knock_pos:]
                knock = knock.copy()
                knock[:len(rest)] += rest[:len(knock)]
            voice.tine_knock, voice.tine_knock_pos = knock, 0
            voice.damper_level = 0.0
            if self._soundboard is not None:
                # A blow on a string still ringing the board adds to what is there
                ringing = self._soundboard.strike(int(note), velocity, self.piano_body, self.vel_depth_current)
                voice.board_rings.append([ringing, 0])
        model = voice.tine_shape
        since = voice.envelope_time if voice.is_releasing else None
        signal, voice.string_phases = render_strings(
            model, frequency, voice.tine_time, frame_count, self.sample_rate, voice.string_phases, since)
        voice.tine_time += frame_count / self.sample_rate
        if voice.tine_knock is not None:
            part = voice.tine_knock[voice.tine_knock_pos:voice.tine_knock_pos + frame_count]
            signal[:len(part)] += part
            voice.tine_knock_pos += frame_count
            if voice.tine_knock_pos >= len(voice.tine_knock):
                voice.tine_knock = None
        if voice.board_rings and self._soundboard is not None:
            for ring in voice.board_rings:
                signal += self._soundboard.render(ring[0], ring[1], frame_count)
                ring[1] += frame_count
            voice.board_rings = [r for r in voice.board_rings if r[1] < self._soundboard.length]
        if since is not None:
            # The felt landing on a ringing string: a faint brush, as loud as the string is
            if since == 0.0:
                voice.damper_level = _DAMPER_TOUCH * damper_reach(note) * float(np.sqrt(np.mean(signal ** 2)))
            elif damper_reach(note) < 1.0 and voice.tine_knock is None and not voice.board_rings:
                # Left to ring, a string ends when it has nothing left to say, and gives up its voice
                if np.sqrt(np.mean(signal ** 2)) < _STRING_SPENT * np.sqrt(0.5 * np.sum(model.amps ** 2)):
                    voice.tail_fading = True
            signal += voice.damper_level * damper_touch(int(round(since * self.sample_rate)), frame_count)
        return signal

    # ── Electric piano (tine) synthesis ─────────────────────────────────────
    def _generate_tine(self, voice, frequency: float, frame_count: int,
                       brightness_fade: float) -> np.ndarray:
        """Generate one buffer of a struck tine heard through a pickup.

        The harder the strike, the further the tine swings in front of the pickup
        and the more harmonics it produces; as the swing shrinks the tone cleans
        up. A short inharmonic overtone gives the metallic strike, a briefer one
        the clank of long tines, and a knock the hammer and wooden key. The
        note and the thickness set the tine's length, and with it where those
        overtones sit, how strong they are, how far it swings and how long it
        rings. Low notes ring longer than high ones.
        Once the key is let go the damper dulls the tone ahead of the volume and
        lands with a soft thud.
        Every strike differs a little, and a held note moves slowly and gently.
        brightness_fade (0-1) sets how quickly the swing settles.
        Only harmonics below Nyquist are built, so high notes add no false tones.
        """
        note = voice.midi_note if voice.midi_note is not None else 60
        velocity = float(np.clip(voice.velocity_target, 0.0, 1.0))
        scale = float(np.interp(note, _TINE_BRIGHT_MIDI, _TINE_BRIGHT_SCALE))
        strongest = scale * (0.04 + (0.4 + 0.9 * self.tine_bark) * velocity ** 2)
        fade = float(np.interp(brightness_fade, [0.0, 1.0], [1.8, 0.15]))
        ring = float(np.interp(note, _TINE_RING_MIDI, _TINE_RING_SECONDS))
        strike = 0.003 + 0.028 * velocity ** 2

        if voice.tine_time == 0.0 or voice.tine_strike is None:
            voice.tine_strike = self._vary_tine_strike()
            voice.tine_shape = tine_geometry(int(note), round(self.tine_thickness, 2))
        own = voice.tine_strike
        tine = voice.tine_shape
        strongest *= own.force * tine.swing
        ring *= own.ring * tine.ring
        strike *= own.tink * tine.overtone_strength
        frequency *= own.tune
        clank = _TINE_CLANK_LEVEL * velocity ** 2 * tine.clank_strength * own.tink
        # Overtones above Nyquist would come back as false tones
        if tine.overtone_ratio * frequency > 0.45 * self.sample_rate:
            strike = 0.0
        if tine.clank_ratio * frequency > 0.45 * self.sample_rate:
            clank = 0.0

        def state_at(t: float) -> tuple:
            movement = 1.0 + own.movement_depth * math.sin(
                2.0 * math.pi * own.movement_rate * t)
            bloom = 1.0 - (1.0 - _TINE_BLOOM_START) * math.exp(-t / _TINE_BLOOM_SECONDS)
            arrival = 1.0 - math.exp(-t / _TINE_STRIKE_RISE)
            return (own.level * movement * math.exp(-t / ring),
                    movement * strongest * bloom * (0.3 + 0.7 * math.exp(-t / fade)),
                    strike * arrival * math.exp(-t / _TINE_STRIKE_SECONDS),
                    clank * (1.0 - math.exp(-t / _TINE_CLANK_RISE))
                    * math.exp(-t / _TINE_CLANK_SECONDS))

        if voice.tine_time == 0.0:
            self._strike_tine_knock(voice, note, velocity)
            voice.tine_damped = False
        start = voice.tine_state or state_at(voice.tine_time)
        voice.tine_time += frame_count / self.sample_rate
        end = state_at(voice.tine_time)
        if voice.is_releasing and not self._IS_ARM:
            if not voice.tine_damped:
                voice.tine_damped = True
                self._damp_tine(voice, note, end[0])
            since = voice.envelope_time + frame_count / self.sample_rate
            dulled = math.exp(-since / (_TINE_DAMPER_BRIGHTNESS * self._tine_damper_seconds(
                voice, self.release_current)))
            end = (end[0],) + tuple(value * dulled for value in end[1:])
        voice.tine_state = end
        # Ramp across the buffer, so a new strike on a ringing note cannot step
        steps = np.arange(frame_count, dtype=np.float32)
        ramp = steps / np.float32(frame_count)
        level, tink, clack = (np.float32(start[i]) + np.float32(end[i] - start[i]) * ramp
                              for i in (0, 2, 3))
        count = max(1, min(_TINE_HARMONICS, int(0.45 * self.sample_rate / frequency)))
        offset = (_TINE_PICKUP_BARKY
                  + (_TINE_PICKUP_WARM - _TINE_PICKUP_BARKY) * self.tine_voicing
                  + own.offset)
        # Ramped from where it stood, so turning the voicing under a note cannot step
        before = offset if voice.tine_offset is None else voice.tine_offset
        voice.tine_offset = offset
        first, last = _tine_pickup_harmonics(
            (start[1], end[1]), count, np.array([[before], [offset]]))

        increments = np.array(
            [frequency, frequency * tine.overtone_ratio, frequency * tine.clank_ratio],
            dtype=np.float32) * np.float32(2.0 * np.pi / self.sample_rate)
        body_phase = voice.partial_phases[0] + increments[0] * steps
        strike_phase = voice.partial_phases[1] + increments[1] * steps
        # Harmonics too faint to hear are left out, which saves work on soft notes
        audible = np.nonzero(np.maximum(np.abs(first), np.abs(last)) > 0.003)[0]
        count = int(audible[-1]) + 1 if len(audible) else 1
        # Horner's rule gives the sum of c[n] * turn**n with one multiply per harmonic,
        # for the tone at the start and at the end of the buffer together
        turn = np.empty(frame_count, dtype=np.complex64)
        turn.real, turn.imag = np.cos(body_phase), np.sin(body_phase)
        tones = np.zeros((2, frame_count), dtype=np.complex64)
        for n in range(count - 1, -1, -1):
            tones[0] += first[n]
            tones[1] += last[n]
            tones *= turn
        picked_up = tones[0].real + ramp * (tones[1].real - tones[0].real)
        overtones = tink * np.sin(strike_phase)
        if max(start[3], end[3]) > 1e-4:
            overtones += clack * np.sin(voice.partial_phases[2] + increments[2] * steps)
        signal = level * (0.9 * picked_up + overtones)

        voice.partial_phases[:3] = np.mod(
            voice.partial_phases[:3] + increments * frame_count, np.float32(2.0 * np.pi))
        signal = (signal * np.float32(0.85)).astype(np.float32)
        if voice.tine_knock is not None:
            part = voice.tine_knock[voice.tine_knock_pos:voice.tine_knock_pos + frame_count]
            signal[:len(part)] += part
            voice.tine_knock_pos += frame_count
            if voice.tine_knock_pos >= len(voice.tine_knock):
                voice.tine_knock = None
        return signal

    def _tine_damper_seconds(self, voice, release: float) -> float:
        """How quickly this voice's damper stops it, as an exponential time constant.

        High tines stop sooner than low ones. The Release control makes the
        dampers firmer or looser, and a key lifted quickly stops the note sooner.
        """
        note = voice.midi_note if voice.midi_note is not None else 60
        seconds = float(np.interp(note, _TINE_DAMPER_MIDI, _TINE_DAMPER_SECONDS))
        seconds *= release / _TINE_DAMPER_RELEASE
        # A release velocity of zero means the keyboard does not report one
        if voice.release_velocity > 0.0:
            seconds /= 0.5 + voice.release_velocity
        return max(0.005, seconds)

    def _damp_tine(self, voice, note: int, ringing: float) -> None:
        """Add the thud of the damper landing, softer on a note that has faded."""
        if self.tine_knock <= 0.0:
            return
        rate = self.sample_rate
        t = np.arange(int(_TINE_THUD_SECONDS * rate), dtype=np.float32) / rate
        hz = _TINE_THUD_HZ * self._tine_rng.uniform(0.85, 1.15)
        sound = (np.sin(2.0 * np.pi * hz * t) * np.exp(-t / 0.012)).astype(np.float32)
        if self._scipy_lfilter is not None:
            noise = self._tine_rng.standard_normal(len(t))
            pole = math.exp(-2.0 * math.pi * 450.0 / rate)
            for _ in range(2):
                noise = self._scipy_lfilter([1.0 - pole], [1.0, -pole], noise)
            noise *= 0.6 / (np.abs(noise).max() + 1e-9)
            sound += noise.astype(np.float32) * np.exp(-t / 0.008)
        sound *= 1.0 - np.exp(-t / 0.003)          # starts from silence
        sound *= np.linspace(1.0, 0.0, len(t), dtype=np.float32) ** 0.25   # and ends there
        loudest = (self.tine_knock * _TINE_THUD_LEVEL * math.sqrt(min(1.0, max(0.0, ringing)))
                   * float(np.interp(note, _TINE_THUD_MIDI, _TINE_THUD_SCALE))
                   * self._tine_rng.uniform(0.75, 1.25))
        sound *= loudest / (np.abs(sound).max() + 1e-9)
        if voice.tine_knock is not None:
            rest = voice.tine_knock[voice.tine_knock_pos:]
            if len(rest) > len(sound):
                sound = np.concatenate(
                    [sound, np.zeros(len(rest) - len(sound), dtype=np.float32)])
            sound[:len(rest)] += rest
        voice.tine_knock = sound.astype(np.float32)
        voice.tine_knock_pos = 0

    def _vary_tine_strike(self) -> TineStrike:
        """Draw what sets the next strike apart."""
        amount = self._tine_variation
        uniform = self._tine_rng.uniform
        force, level, cents, offset, ring, tink = uniform(-1.0, 1.0, 6) * amount
        return TineStrike(
            force=1.0 + _TINE_FORCE_SPREAD * force,
            level=1.0 + _TINE_LEVEL_SPREAD * level,
            tune=2.0 ** (_TINE_CENTS_SPREAD * cents / 1200.0),
            offset=_TINE_OFFSET_SPREAD * offset,
            ring=1.0 + _TINE_RING_SPREAD * ring,
            tink=1.0 + _TINE_TINK_SPREAD * tink,
            movement_rate=uniform(*_TINE_MOVEMENT_HZ),
            movement_depth=uniform(*_TINE_MOVEMENT_DEPTH) * amount,
        )

    def _strike_tine_knock(self, voice, note: int, velocity: float) -> None:
        """Prepare the knock of one strike: two wooden resonances and a dull noise.

        Harder playing makes it louder and lets more of the higher noise through.
        What is left of an earlier knock on the same voice carries on beneath it.
        """
        if self.tine_knock <= 0.0:
            return
        rate = self.sample_rate
        t = np.arange(int(_TINE_KNOCK_SECONDS * rate), dtype=np.float32) / rate
        sound = np.zeros(len(t), dtype=np.float32)
        for hz, seconds, strength in _TINE_KNOCK_WOOD:
            hz *= self._tine_rng.uniform(0.94, 1.06)
            sound += strength * np.sin(2.0 * np.pi * hz * t) * np.exp(-t / seconds)
        if self._scipy_lfilter is not None:
            noise = self._tine_rng.standard_normal(len(t))
            for cutoff, keep_low in ((500.0, False), (900.0 + 3600.0 * velocity ** 2, True),
                                     (900.0 + 3600.0 * velocity ** 2, True)):
                pole = math.exp(-2.0 * math.pi * cutoff / rate)
                low = self._scipy_lfilter([1.0 - pole], [1.0, -pole], noise)
                noise = low if keep_low else noise - low
            noise *= (0.4 + 0.9 * velocity) / (np.abs(noise).max() + 1e-9)
            sound += noise.astype(np.float32) * np.exp(-t / 0.010)
        sound *= 1.0 - np.exp(-t / 0.002)          # starts from silence
        sound *= np.linspace(1.0, 0.0, len(t), dtype=np.float32) ** 0.25   # and ends there
        loudest = (self.tine_knock * (0.08 + 0.8 * velocity ** 2)
                   * float(np.interp(note, _TINE_KNOCK_MIDI, _TINE_KNOCK_SCALE))
                   * self._tine_rng.uniform(0.9, 1.1))
        sound *= loudest / (np.abs(sound).max() + 1e-9)
        if voice.tine_knock is not None:
            rest = voice.tine_knock[voice.tine_knock_pos:]
            sound[:len(rest)] += rest
        voice.tine_knock = sound.astype(np.float32)
        voice.tine_knock_pos = 0

    def _filter_ladder_process(self, samples: np.ndarray, cutoff: float,
                               prev_states: list, res: float = 0.0,
                               _out: Optional[np.ndarray] = None) -> tuple:
        """4-pole Moog ladder filter using Zero-Delay Feedback (ZDF) topology.

        Implements the Topology-Preserving Transform (TPT) bilinear integrator
        approach from Zavalishin's 'Virtual Analog Filter Design'.  Each stage
        uses a bilinear integrator so the feedback path has zero delay — the
        resonance loop is solved algebraically per sample rather than using the
        previous sample's output.

        Advantages over the old one-sample-delayed (Euler) ladder:
        - Self-oscillation occurs at the correct frequency (no phase error)
        - Unconditionally stable at any cutoff up to Nyquist (no alpha cap)
        - Resonance peak behaves correctly at high cutoff frequencies
        - Closer to analog prototype across the full cutoff range

        State meaning: z0..z3 are bilinear integrator states (not Euler states).
        They start at 0 and are preserved across buffers for phase continuity —
        same structure as before, compatible with legato steal state preservation.

        Resonance mapping: res 0→1 maps to ZDF k 0→3.5.  Near self-oscillation
        (k ≈ 4) occurs only at res = 1.0.  Existing presets with res < 0.9 will
        sound more resonant and punchy than the old implementation — this is the
        intended improvement.

        API: identical to the previous implementation (same signature, same return
        type) so all callers require no changes.
        """
        sr = self.sample_rate
        fc = float(np.clip(cutoff, 20.0, sr * 0.45))

        # Bilinear pre-warp: exact frequency matching at fc (no Euler over-rotation).
        # g = tan(π × fc / fs).  Compared to 2×sin(π×fc/fs) used in the old code,
        # this is exact for the bilinear transform and avoids the cutoff shift that
        # the old approximation introduced above fc/fs ≈ 0.15.
        g  = math.tan(math.pi * fc / sr)
        G  = g / (1.0 + g)          # per-stage gain (bilinear)
        A  = 1.0 - G                 # per-stage damping = 1/(1+g)

        # Pre-compute powers of G for the feedback correction formula.
        G2 = G  * G
        G3 = G2 * G
        G4 = G3 * G

        # Resonance: res 0→1 maps to ZDF k 0→3.5.
        # Moog self-oscillation threshold is k = 4; k = 3.5 at res=1.0 gives
        # extreme resonance that approaches but does not enter pure self-oscillation.
        # The 1/(1+k×G⁴) denominator in the ZDF formula handles stability algebraically —
        # no clamping of g or k is required for correctness.
        k = float(np.clip(res * 3.5, 0.0, 3.99))

        N = len(samples)
        if _out is not None and len(_out) >= N:
            out = _out[:N]
        else:
            out = np.zeros(N, dtype=np.float32)

        z0, z1, z2, z3 = prev_states[0], prev_states[1], prev_states[2], prev_states[3]

        # ZDF denominator — precomputed once per buffer (constant for fixed fc).
        # If k == 0 this is 1.0 (no feedback, fast path possible but not worth branching).
        denom = 1.0 / (1.0 + k * G4)

        for i in range(N):
            x = float(samples[i])

            # State contribution: how much each integrator state feeds into y3.
            # Derived from expanding the 4-stage cascade symbolically:
            #   y3 = G⁴u + (1-G)(G³z0 + G²z1 + Gz2 + z3)
            sigma = G3 * z0 + G2 * z1 + G * z2 + z3

            # ZDF input: solve for u = x - k×y3 algebraically.
            # u_linear = (x - k × A × sigma) / (1 + k × G⁴)
            # tanh applied after ZDF solve — models preamp saturation at the ladder input.
            u = math.tanh((x - k * A * sigma) * denom)

            # Forward pass: 4 TPT bilinear 1-pole lowpass stages.
            # Each stage: lp = G × x_in + A × z  (output)
            #             z_new = 2 × lp - z_old  (bilinear state update)
            y0 = G * u  + A * z0;  z0 = 2.0 * y0 - z0
            y1 = G * y0 + A * z1;  z1 = 2.0 * y1 - z1
            y2 = G * y1 + A * z2;  z2 = 2.0 * y2 - z2
            y3 = G * y2 + A * z3;  z3 = 2.0 * y3 - z3

            out[i] = y3

        # Resonance-adaptive makeup gain: same taper as before — compensates
        # 4-pole passband rolloff at low resonance without over-amplifying the
        # resonant peak at high resonance.  k/4.0 normalises to 0→1 range.
        out *= 1.0 + 0.3 * max(0.0, 1.0 - k / 4.0)
        return out, [z0, z1, z2, z3]

    def _filter_svf_process(self, samples: np.ndarray, cutoff: float,
                            lp_state: float, bp_state: float,
                            res: float = 0.0,
                            _out: Optional[np.ndarray] = None) -> tuple:
        """Chamberlin State Variable Filter — 2-pole LP output.

        Uses the correct Chamberlin update order (lp updated from previous bp, not
        the newly-computed bp) which is unconditionally stable for f <= 2*sqrt(q/2).
        Cutoff is hard-limited to sr/6 (~8kHz at 48kHz) to stay in the stable region.
        q=2 (no resonance) → q→0 (near self-oscillation); clamped to prevent blow-up.
        """
        sr = self.sample_rate
        fc = float(np.clip(cutoff, 20.0, sr * 0.45))
        f_raw = float(np.clip(2.0 * np.sin(np.pi * fc / sr), 0.0, 0.95))
        # More aggressive Q curve: higher resonance = higher Q (more pronounced peak)
        q = float(np.clip(0.5 + res * 10.0, 0.5, 10.5))
        # Chamberlin stability condition: f < sqrt(2/q).  Clamp f to 95% of the limit
        # to keep the filter stable at all resonance values without hard cutoff ceiling.
        f_max = math.sqrt(2.0 / q) * 0.95
        f = float(np.clip(f_raw, 0.0, f_max))
        # Q-adaptive state clamp (same reasoning as _filter_svf_hp_process).
        _state_clamp = max(4.0, q + 2.0)

        N = len(samples)
        out = (_out[:N] if _out is not None and len(_out) >= N
               else np.zeros(N, dtype=np.float32))
        lp = lp_state
        bp = bp_state

        for i in range(N):
            # Correct Chamberlin order: lp uses previous bp, bp uses current hp
            lp = lp + f * bp              # integrate bp → lp (previous bp)
            hp = float(samples[i]) - lp - q * bp
            bp = bp + f * hp              # integrate hp → bp
            # Q-adaptive clamp: prevents numerical blow-up while allowing the
            # resonant mode to oscillate freely without hard-clipping artifacts.
            if lp > _state_clamp: lp = _state_clamp
            elif lp < -_state_clamp: lp = -_state_clamp
            if bp > _state_clamp: bp = _state_clamp
            elif bp < -_state_clamp: bp = -_state_clamp
            out[i] = lp

        return out, lp, bp

    def _filter_svf_hp_process(self, samples: np.ndarray, cutoff: float,
                               lp_state: float, bp_state: float,
                               res: float = 0.0, routing: str = "lp_hp",
                               _out: Optional[np.ndarray] = None) -> tuple:
        """Chamberlin SVF — multi-output.  Returns selected routing output plus integrator states.

        HPF cutoff capped at sr/12 (~4kHz) for Chamberlin stability, which covers
        the full useful HPF range (20Hz–4kHz).  Resonance q range is kept narrower
        than the LPF (0.5–4.0) to keep the HP peak well-behaved without runaway.

        routing selects which SVF output feeds the downstream Moog ladder stage:
          "lp_hp"   → HP output (MS-20 default — HPF into Ladder LPF)
          "bp_lp"   → BP output (band-limited signal into Ladder LPF)
          "notch_lp"→ Notch output (band-reject into Ladder LPF)
          "lp_lp"   → LP output (dual LP — very smooth/dark character)
        """
        sr = self.sample_rate
        fc = float(np.clip(cutoff, 20.0, sr * 0.45))
        f_raw = float(np.clip(2.0 * np.sin(np.pi * fc / sr), 0.0, 0.95))
        # Full Q range for HPF: 0.5 (flat) → 10.0 (harsh resonant peak).
        # Previously capped at 4.0 which made the HP peak feel weak compared to the LP.
        # Matching the LP filter's Q range (0.5-10.5) gives the MS-20 HP+LP routing
        # its characteristic harshness when both peaks are pushed high simultaneously.
        q = float(np.clip(0.5 + res * 9.5, 0.5, 10.0))
        # Chamberlin stability condition: f < sqrt(2/q).  95% margin keeps filter stable
        # at high resonance + high cutoff combinations without a hard frequency ceiling.
        f_max = math.sqrt(2.0 / q) * 0.95
        f = float(np.clip(f_raw, 0.0, f_max))
        # Q-adaptive state clamp: at resonance the bp amplitude naturally reaches up to
        # Q × input_amplitude.  A fixed ±4.0 clamp fires at Q > ~8 for normal input
        # levels, hard-clipping the resonant oscillation and generating harsh odd harmonics.
        # Scaling the clamp with Q lets the resonant mode oscillate freely to its natural
        # peak while still guarding against genuine numerical blow-up from instability.
        _state_clamp = max(4.0, q + 2.0)

        N = len(samples)
        out = (_out[:N] if _out is not None and len(_out) >= N
               else np.zeros(N, dtype=np.float32))
        lp = lp_state
        bp = bp_state

        # Routing is resolved once here so the inner loop contains no string
        # comparisons — each branch is a tight loop over samples only.
        if routing == "lp_hp":
            for i in range(N):
                lp = lp + f * bp
                hp = float(samples[i]) - lp - q * bp
                bp = bp + f * hp
                # Q-adaptive clamp: prevents numerical blow-up while allowing the
                # resonant mode to reach its natural amplitude without hard-clipping.
                if lp > _state_clamp: lp = _state_clamp
                elif lp < -_state_clamp: lp = -_state_clamp
                if bp > _state_clamp: bp = _state_clamp
                elif bp < -_state_clamp: bp = -_state_clamp
                out[i] = hp
        elif routing == "bp_lp":
            for i in range(N):
                lp = lp + f * bp
                hp = float(samples[i]) - lp - q * bp
                bp = bp + f * hp
                if lp > _state_clamp: lp = _state_clamp
                elif lp < -_state_clamp: lp = -_state_clamp
                if bp > _state_clamp: bp = _state_clamp
                elif bp < -_state_clamp: bp = -_state_clamp
                out[i] = bp
        elif routing == "notch_lp":
            for i in range(N):
                lp = lp + f * bp
                hp = float(samples[i]) - lp - q * bp
                bp = bp + f * hp
                if lp > _state_clamp: lp = _state_clamp
                elif lp < -_state_clamp: lp = -_state_clamp
                if bp > _state_clamp: bp = _state_clamp
                elif bp < -_state_clamp: bp = -_state_clamp
                out[i] = float(samples[i]) - lp  # notch = input - lp (Chamberlin formula)
        else:  # "lp_lp"
            for i in range(N):
                lp = lp + f * bp
                hp = float(samples[i]) - lp - q * bp
                bp = bp + f * hp
                if lp > _state_clamp: lp = _state_clamp
                elif lp < -_state_clamp: lp = -_state_clamp
                if bp > _state_clamp: bp = _state_clamp
                elif bp < -_state_clamp: bp = -_state_clamp
                out[i] = lp

        return out, lp, bp

    def _lpf_in_steps(self, voice: Voice, samples: np.ndarray, steps: np.ndarray,
                      rank: int) -> np.ndarray:
        """Run the low-pass with a new cutoff every _FILTER_STEP samples.

        The filter state carries across the steps (see _sosfilt_tv), so moving the
        cutoff between them does not step the output. Neighbouring steps with nearly
        the same cutoff are run as one.
        """
        out = np.empty(len(samples), dtype=np.float32)
        zi_name = "_arm_lpf_zi_r1" if rank == 1 else "_arm_lpf_zi_r2"
        hist_name = "_arm_lpf_hist_r1" if rank == 1 else "_arm_lpf_hist_r2"
        zi, hist = getattr(voice, zi_name), getattr(voice, hist_name)
        size = self._FILTER_STEP
        starts = list(range(0, len(samples), size))
        if len(starts) > 1 and len(samples) - starts[-1] < 2:
            starts.pop()          # a scrap too short to carry the state joins the step before
        cutoffs = [float(steps[min(i, len(steps) - 1)]) for i in range(len(starts))]
        # Join neighbouring steps whose cutoffs stay close; each group is one build
        groups, first = [], 0
        for i in range(1, len(starts) + 1):
            if (i == len(starts) or not
                    (1.0 / self._FILTER_STEP_RATIO <= cutoffs[i] / cutoffs[first]
                     <= self._FILTER_STEP_RATIO)):
                groups.append((first, i))
                first = i
        for a, b in groups:
            start = starts[a]
            end = starts[b] if b < len(starts) else len(samples)
            cutoff = cutoffs[(a + b - 1) // 2]
            sos = self._design_biquad_lpf_sos(cutoff, voice.smooth_resonance)
            y, zi, hist = self._sosfilt_tv(sos, samples[start:end], zi, hist)
            out[start:end] = y
        setattr(voice, zi_name, zi)
        setattr(voice, hist_name, hist)
        return out

    def _sosfilt_tv(self, sos: np.ndarray, x: np.ndarray, zi, hist):
        """Run biquad sections with coefficients that may change between buffers.

        scipy's sosfilt keeps its state in transposed direct form II, where the state
        holds partial sums computed with the OLD coefficients. Continuing it with new
        coefficients produces a step at the buffer start whenever the cutoff moves
        (filter-EG sweeps, key tracking, resonance smoothing). Here the state is rebuilt
        from the last two input and output samples of each section (direct form I
        history), which do not depend on the coefficients, so the output stays continuous.

        Returns (output, zi, hist). hist is None on ARM, which keeps plain sosfilt.
        """
        n = sos.shape[0]
        if zi is None or zi.shape[0] != n:
            zi = np.zeros((n, 2))
            hist = None
        if self._IS_ARM or len(x) < 2:
            y, zf = self._scipy_sosfilt(sos, x, zi=zi)
            return y, zf, None
        if hist is not None and hist.shape[0] == n:
            zi = np.empty((n, 2))
            for k in range(n):
                b0, b1, b2, _, a1, a2 = sos[k]
                x1, x2, y1, y2 = hist[k]
                zi[k, 0] = b1 * x1 - a1 * y1 + b2 * x2 - a2 * y2
                zi[k, 1] = b2 * x1 - a2 * y1
        new_hist = np.empty((n, 4))
        core = self._sosfilt_core
        if core is not None:
            # In-place cython core: one section at a time on a (1, N) float64 signal.
            sig = np.array(x, dtype=np.float64).reshape(1, -1)
            sos64 = np.ascontiguousarray(sos, dtype=np.float64)
            zi = np.ascontiguousarray(zi, dtype=np.float64)
            for k in range(n):
                xl1, xl2 = sig[0, -1], sig[0, -2]
                zk = zi[k:k + 1].reshape(1, 1, 2)
                core(sos64[k:k + 1], sig, zk)
                new_hist[k] = (xl1, xl2, sig[0, -1], sig[0, -2])
            return sig[0], zi, new_hist
        sig = x.astype(np.float64)
        for k in range(n):
            y, zf = self._scipy_sosfilt(sos[k:k + 1], sig, zi=zi[k:k + 1])
            zi[k] = zf[0]
            new_hist[k] = (sig[-1], sig[-2], y[-1], y[-2])
            sig = y
        return sig, zi, new_hist

    def _apply_filter(self, voice: Voice, samples: np.ndarray, rank: int = 1, cutoff_mod: float = 1.0,
                      motion: Optional[tuple] = None) -> np.ndarray:
        """MS-20 style dual filter: resonant SVF HPF → Ladder LPF in series.

        HPF stage uses the Chamberlin SVF HP output — hpf_cutoff_current + hpf_resonance_current.
        LPF stage always uses the 4-pole Moog ladder — cutoff_current + resonance_current.
        Both stages are modulated by key tracking and velocity.
        Per-voice SVF integrator states (svf*_lp/bp) are repurposed for the HPF stage;
        the SVF slots are no longer used for the LPF since the ladder always handles that.

        motion (desktop) is (envelope offsets in Hz, LFO multipliers), one value per
        _FILTER_STEP samples, either of them None. The low-pass then follows them step
        by step; the knob and key tracking keep their slower per-buffer glide.
        """
        # Key tracking: shift cutoff proportionally with the actual sounding pitch.
        # Reference is C4 at the current octave setting — track_mult = 1.0 there.
        # base_frequency holds the raw MIDI frequency; apply the same octave shift
        # that the oscillator applies so the filter tracks the note you hear, not
        # the unshifted MIDI pitch (which caused ktrack to have no audible effect
        # when octave != 0, and weak effect when octave == 0 because the reference
        # was fixed at 261.63 regardless of the octave knob position).
        _oct_mult  = (2.0 ** self.octave) if (self.octave_enabled and self.octave != 0) else 1.0
        f_sounding = (voice.base_frequency or 261.63) * _oct_mult
        # C4 reference also shifts with the octave so track_mult stays 1.0 on C4.
        _ref_freq  = 261.63 * _oct_mult
        track_mult = 1.0 + self.key_tracking_current * (f_sounding / _ref_freq - 1.0)

        fl_lpf = float(np.clip(self.cutoff_current * cutoff_mod * track_mult, 20.0, 20000.0))
        fl_hpf = float(np.clip(self.hpf_cutoff_current * track_mult, 20.0, fl_lpf * 0.9))

        # Per-voice coefficient smoothing: interpolate from previous buffer's value to the
        # new target.  Sudden jumps (FEG restart, key-tracking note change, high EG amount)
        # would otherwise create a state/coefficient mismatch that high-resonance filters
        # amplify into audible spikes.
        # This smoothing is intentionally preserved on MONO/UNISON legato note changes:
        # snapping the coefficient while the filter has stored resonant energy causes
        # the same spike it is designed to prevent.  The few-buffer lag is imperceptible
        # in musical legato playing and is preferable to a resonant click.
        #
        # Resonance-adaptive speed: at zero resonance, K=0.65 (~63ms to 94% of a step),
        # fast enough to track LFO/EG sweeps.  At full resonance, K=0.88 (~250ms),
        # matching the ring-down time of a high-Q filter so the coefficient never
        # outruns the delay-line state.  Mismatch between coefficient and state is what
        # a resonant filter amplifies into the audible "fuzzy" onset artifact.
        _SMOOTH_K = 0.65 + self.resonance_current * 0.23
        if voice.smooth_fl_lpf < 0.0:   # first use: initialise smoothers
            voice.smooth_fl_lpf  = fl_lpf
            voice.smooth_fl_hpf  = fl_hpf
            # Start smooth_resonance at 0 rather than snapping to the current
            # value.  A fresh voice starts with filter states at 0; if k is
            # already at its full value in the first buffer, the resonant peak
            # immediately begins amplifying the noise floor before the onset
            # ramp has any chance to mask it.  Ramping from 0 via the normal
            # per-buffer smoother (K=0.65–0.88) brings resonance to ~80% of
            # target within ~40ms — well within the note's attack phase — while
            # the onset ramp (3–27ms) keeps the output silent during the first
            # few buffers where resonance is lowest.
            voice.smooth_resonance     = 0.0
            voice.smooth_hpf_resonance = self.hpf_resonance_current  # snap to target on first use
        else:
            voice.smooth_fl_lpf = voice.smooth_fl_lpf * _SMOOTH_K + fl_lpf * (1.0 - _SMOOTH_K)
            voice.smooth_fl_hpf = voice.smooth_fl_hpf * _SMOOTH_K + fl_hpf * (1.0 - _SMOOTH_K)
            voice.smooth_resonance = voice.smooth_resonance * _SMOOTH_K + self.resonance_current * (1.0 - _SMOOTH_K)
            # HPF resonance smoothing: prevents audible Q jump when the knob is turned
            # mid-note.  Uses the same K as the other per-voice smoothers.
            voice.smooth_hpf_resonance = (voice.smooth_hpf_resonance * _SMOOTH_K
                                          + self.hpf_resonance_current * (1.0 - _SMOOTH_K))
        fl_lpf = voice.smooth_fl_lpf
        fl_hpf = voice.smooth_fl_hpf

        # Feature A: Varicap — true peak detector replaces symmetric RMS follower.
        # A diode in the analog circuit is forward-biased only when the signal
        # exceeds the stored peak, charging the capacitor instantly (attack = 0).
        # When the signal falls, the diode reverse-biases and the capacitor
        # discharges slowly through a bleed resistor (~300 ms half-life).
        # The asymmetric attack/decay is what gives real varicap circuits their
        # "punch" — the filter darkens on the transient and drifts back slowly.
        varicap = 1.0
        if fl_lpf > 0.0:
            if self._IS_ARM:
                peak_level = float(np.max(np.abs(samples)))
            elif voice.note_active and voice.envelope_time < len(samples) / self.sample_rate:
                # Desktop: the oscillator always runs at full level before the amp
                # envelope, so measuring it only ever gave a fixed cut. Instead a
                # strike charges the varicap by how hard it was played, at the attack
                peak_level = float(np.clip(voice.velocity, 0.0, 1.0)) ** 2
            else:
                peak_level = 0.0
            if peak_level > voice.cap_env:
                voice.cap_env = peak_level                                      # instant attack
            else:
                voice.cap_env *= self._CAP_PEAK_DECAY ** len(samples)           # ~300 ms decay
            varicap = 1.0 - self._CAP_VARICAP_DEPTH * voice.cap_env
            fl_lpf = fl_lpf * varicap
            fl_lpf = float(np.clip(fl_lpf, 20.0, 20000.0))

        # Desktop: the cutoff of each filter step, where the envelope or LFO moves it
        steps = None
        if motion is not None and not self._IS_ARM:
            feg_octaves, lfo = motion
            if feg_octaves is not None or lfo is not None:
                base = voice.smooth_fl_lpf
                targets = np.full(-(-len(samples) // self._FILTER_STEP), base)
                if feg_octaves is not None:
                    targets = targets * 2.0 ** feg_octaves
                if lfo is not None:
                    targets = targets * lfo
                targets = np.clip(targets * varicap, 20.0, 20000.0)
                glide = math.exp(-self._FILTER_STEP / (self._FILTER_GLIDE_S * self.sample_rate))
                y = voice.filter_motion_fl if voice.filter_motion_fl > 0.0 else float(targets[0])
                steps = np.empty_like(targets)
                for i, target in enumerate(targets):
                    y = y * glide + float(target) * (1.0 - glide)
                    steps[i] = y
                voice.filter_motion_fl = y
                if steps.max() <= steps.min() * 1.005:
                    fl_lpf = float(steps[-1])           # barely moving: one pass will do
                    steps = None
                else:
                    fl_lpf = float(steps[-1])
            else:
                voice.filter_motion_fl = fl_lpf

        # ── scipy fast path: biquad IIR (C code, GIL-free, ~100x faster) ───────
        # Replaces the per-sample Python loops for both HPF and LPF stages.
        # Uses RBJ cookbook 2nd-order IIR with sosfilt state continuity across buffers.
        # Active when filter_quality == "fast" and scipy is available.
        if self.filter_quality == "fast" and self._scipy_sosfilt is not None:
            _sosfilt = self._scipy_sosfilt
            routing = self.filter_routing
            # First stage: routing selects which filter precedes the LPF.
            # "lp_lp" skips the first stage (dual-LP character, no HPF).
            if fl_hpf > 30.0 and self.hpf_cutoff_current > 30.0 and routing != "lp_lp":
                if routing == "bp_lp":
                    stage1_sos = self._design_biquad_bpf_sos(fl_hpf, self.hpf_resonance_current)
                elif routing == "notch_lp":
                    stage1_sos = self._design_biquad_notch_sos(fl_hpf, self.hpf_resonance_current)
                else:  # "lp_hp" (default) — HPF into LPF
                    stage1_sos = self._design_biquad_hpf_sos(fl_hpf, self.hpf_resonance_current)
                if rank == 1:
                    samples, voice._arm_hpf_zi_r1, voice._arm_hpf_hist_r1 = self._sosfilt_tv(
                        stage1_sos, samples, voice._arm_hpf_zi_r1, voice._arm_hpf_hist_r1)
                    samples = samples.astype(np.float32)
                else:
                    samples, voice._arm_hpf_zi_r2, voice._arm_hpf_hist_r2 = self._sosfilt_tv(
                        stage1_sos, samples, voice._arm_hpf_zi_r2, voice._arm_hpf_hist_r2)
                    samples = samples.astype(np.float32)
                # Inter-stage soft saturation: high-Q resonant peaks can reach
                # Q × input amplitude.  tanh(x/2)*2 limits stage output to ±2.0,
                # matching the slow-path Moog ladder stage behavior.
                np.multiply(samples, np.float32(0.5), out=samples)
                np.tanh(samples, out=samples)
                np.multiply(samples, np.float32(2.0), out=samples)
            # LPF stage: 2-section SOS (4-pole, 24dB/oct cascade)
            if steps is not None:
                return self._lpf_in_steps(voice, samples, steps, rank)
            lpf_sos = self._design_biquad_lpf_sos(fl_lpf, voice.smooth_resonance)
            if rank == 1:
                filtered, voice._arm_lpf_zi_r1, voice._arm_lpf_hist_r1 = self._sosfilt_tv(
                    lpf_sos, samples, voice._arm_lpf_zi_r1, voice._arm_lpf_hist_r1)
            else:
                filtered, voice._arm_lpf_zi_r2, voice._arm_lpf_hist_r2 = self._sosfilt_tv(
                    lpf_sos, samples, voice._arm_lpf_zi_r2, voice._arm_lpf_hist_r2)
            return filtered.astype(np.float32)

        # ── HPF stage: resonant Chamberlin SVF (HP output) ───────────────────
        # Reuses the per-voice svf state slots (previously for LPF-SVF mode).
        hpf_lp_s = voice.filter_state_svf1_lp if rank == 1 else voice.filter_state_svf2_lp
        hpf_bp_s = voice.filter_state_svf1_bp if rank == 1 else voice.filter_state_svf2_bp
        samples, hpf_lp_s, hpf_bp_s = self._filter_svf_hp_process(
            samples, fl_hpf, hpf_lp_s, hpf_bp_s, voice.smooth_hpf_resonance,
            routing=self.filter_routing, _out=voice._v_flt_buf)
        if rank == 1:
            voice.filter_state_svf1_lp, voice.filter_state_svf1_bp = hpf_lp_s, hpf_bp_s
        else:
            voice.filter_state_svf2_lp, voice.filter_state_svf2_bp = hpf_lp_s, hpf_bp_s

        # ── LPF stage: 4-pole Moog ladder (always) ───────────────────────────

        # Thermal noise floor — ~-100 dBFS (amplitude 1e-5), inaudible in isolation
        # but prevents filter dead-zone lock when self-oscillating at max resonance,
        # and adds a subtle analog "air" that's felt rather than heard in the mix.
        # Uses the pre-filled _thermal_noise_buf (filled once per callback in
        # _audio_callback before the voice loop) to avoid per-voice heap allocation
        # and to avoid numpy's global random state in the audio hot path.
        samples = samples + self._thermal_noise_buf[:len(samples)]

        # Inter-stage soft saturation: compress SVF HP output before the Moog ladder.
        # At high HPF resonance (Q up to ~10), the HP output amplitude at the resonant
        # peak can reach Q × input ≈ 4–10, fully saturating the ladder's tanh(input)
        # on every cycle and producing harsh square-wave clipping harmonics.
        # tanh(x/2)*2 maps: x=0.5 → 0.48 (barely changed), x=4.5 → 1.96 (compressed),
        # x=9.0 → 2.0 (smoothly bounded) — simulates MS-20 op-amp inter-stage limiting.
        np.multiply(samples, np.float32(0.5), out=samples)
        np.tanh(samples, out=samples)
        np.multiply(samples, np.float32(2.0), out=samples)

        ladder_s = voice.filter_state_ladder1 if rank == 1 else voice.filter_state_ladder2
        filtered, ladder_s = self._filter_ladder_process(
            samples, fl_lpf, ladder_s, voice.smooth_resonance, _out=voice._v_flt_buf)
        if rank == 1: voice.filter_state_ladder1 = ladder_s
        else:         voice.filter_state_ladder2 = ladder_s

        return filtered

    def _feg_level_snapshot(self, voice: Voice) -> float:
        """Return the current FEG level without advancing feg_time (no side effects).

        Used to capture the exact level at note-off so feg_release_level is correct
        regardless of which ADSR phase the FEG was in (attack, decay, or sustain=0).
        """
        return float(self._feg_levels_at(voice, np.array([voice.feg_time]))[0])

    def _feg_levels_at(self, voice: Voice, times: np.ndarray) -> np.ndarray:
        """Filter envelope levels (0.0 to 1.0) of a voice at the given envelope times."""
        if voice.feg_is_releasing:
            t_rel = np.maximum(0.0, times - voice.feg_release_start)
            return np.clip(voice.feg_release_level * np.exp(
                -t_rel * self._RELEASE_TIME_CONSTANTS / max(0.001, self.feg_release)),
                           0.0, 1.0)
        atk = max(0.001, self.feg_attack)
        dcy = max(0.001, self.feg_decay)
        sus = float(np.clip(self.feg_sustain, 0.0, 1.0))
        progress = (times - atk) / dcy
        if self._DECAY_CURVED:
            decay = sus + (1.0 - sus) * np.exp(-progress * self._RELEASE_TIME_CONSTANTS)
        else:
            decay = 1.0 - progress * (1.0 - sus)
        return np.clip(np.where(times < atk, times / atk,
                                np.where(times < atk + dcy, decay, sus)), 0.0, 1.0)

    def _feg_curve(self, voice: Voice, frame_count: int, steps: int) -> Optional[np.ndarray]:
        """The filter envelope's cutoff offset, in octaves, in the middle of each filter step.

        An octave sweep opens a low cutoff and a high one by the same musical amount;
        a sweep in Hz would be huge on a low cutoff and barely audible on a high one.
        None when the envelope is off. Advances the voice's envelope clock.
        """
        if self.feg_amount_current == 0.0 and self.feg_amount_target == 0.0:
            return None
        dt = frame_count / self.sample_rate
        times = voice.feg_time + (np.arange(steps) + 0.5) * (dt / steps)
        voice.feg_time += dt
        return self.feg_amount_current * self._FEG_MAX_OCTAVES * self._feg_levels_at(voice, times)

    def _compute_feg_value(self, voice: Voice, num_samples: int) -> float:
        """Compute the Filter EG scalar (0.0–1.0) for the current buffer.

        Returns a single representative value for the buffer rather than a
        per-sample array — consistent with the per-buffer approach used for
        cutoff/resonance smoothing throughout the engine.  Fast-path returns
        0.0 immediately when feg_amount==0.0 so existing presets pay zero cost.

        Uses the buffer midpoint time for level evaluation rather than the
        start-of-buffer time.  This eliminates the "invisible attack" bug where
        feg_attack <= buffer_duration causes buffer 0 to return 0.0 and buffer 1
        to return the full decay peak — a one-buffer step of up to feg_amount *
        _FEG_MAX_SWEEP_HZ in the smooth_fl_lpf target, producing an audible
        filter transient even through the per-voice coefficient smoother.
        Midpoint sampling distributes the FEG ramp correctly across both buffers.
        For phase transitions within a buffer (attack→decay boundary), midpoint
        sampling naturally reflects whichever phase occupies the larger portion.
        """
        if self.feg_amount_current == 0.0 and self.feg_amount_target == 0.0:
            return 0.0

        dt = num_samples / self.sample_rate
        t_start = voice.feg_time
        # Evaluate at midpoint of the buffer, not the start.  For linear segments
        # (attack, decay) this gives the exact average level across the buffer.
        # For the exponential release it is a close approximation (error < 0.1%
        # for release times greater than 50ms, which covers all practical presets).
        t_mid = t_start + dt * 0.5

        if voice.feg_is_releasing:
            # Exponential release from feg_release_level (the actual level at note-off).
            # Decaying from 1.0 unconditionally was wrong: if the FEG had already reached
            # sustain=0% before key release, the release would jump to 1.0 then decay —
            # a sudden large cutoff step that high-resonance filters amplify into a spike.
            t_rel_mid = max(0.0, t_mid - voice.feg_release_start)
            time_const = max(0.001, self.feg_release)
            level = voice.feg_release_level * np.exp(-t_rel_mid / time_const)
            voice.feg_time += dt
            return float(np.clip(level, 0.0, 1.0))
        else:
            # Attack → Decay → Sustain, evaluated at buffer midpoint.
            atk = max(0.001, self.feg_attack)
            dcy = max(0.001, self.feg_decay)
            sus = float(np.clip(self.feg_sustain, 0.0, 1.0))
            if t_mid < atk:
                level = t_mid / atk
            elif t_mid < atk + dcy:
                p = (t_mid - atk) / dcy
                level = 1.0 - p * (1.0 - sus)
            else:
                level = sus
            voice.feg_time += dt
            return float(np.clip(level, 0.0, 1.0))

    def _apply_dc_blocker(self, voice: Voice, samples: np.ndarray) -> np.ndarray:
        """First-order HPF DC blocker with frequency-adaptive pole.

        Sine and pure_sine waveforms are bypassed entirely: they have zero DC
        content by definition, and the blocker's differentiator is the primary
        source of onset clicks on sine waves (it turns the first non-zero sample
        into a high-frequency transient). Bypassing eliminates this artifact
        without any downside.

        Standard coeff=0.999 places the pole at 2.4 Hz — fine for mid/high notes
        but produces an 87.5° phase shift at 55 Hz (octave=-2 sine), causing the
        blocker to differentiate the onset waveform into a visible/audible thump.

        Adaptive strategy: above 100 Hz use the standard 0.9990 (aggressive DC
        removal, negligible phase error at the fundamental).  Below 100 Hz linearly
        interpolate toward 0.9997 (pole ≈ 0.7 Hz, phase shift at 55 Hz ≈ 83°),
        giving the blocker a softer high-pass response that distorts the onset
        shape less — the onset ramp (Fix I) hides the remaining transient.

        Coefficient table:
          f0 ≥ 100 Hz : 0.9990  (pole 2.4 Hz, phase at f0 < 5°  for most notes)
          f0 = 75 Hz  : 0.9993  (pole 1.7 Hz)
          f0 = 50 Hz  : 0.9997  (pole 0.7 Hz)
          f0 < 50 Hz  : 0.9997  (clamped — already very low pole)
        """
        # Sine, semicircle, and pointy bypass: all are AC-symmetric with no DC content.
        # The blocker's differentiator only adds onset click artifacts for these waveforms.
        if self.waveform in ("sine", "pure_sine", "semicircle", "pointy"):
            return samples
        f0 = voice.frequency or 440.0
        if f0 >= 100.0:
            coeff = 0.9990
        elif f0 >= 50.0:
            # Linear interpolation: t=0 at 50 Hz → coeff=0.9997; t=1 at 100 Hz → coeff=0.9990
            t = (f0 - 50.0) / 50.0
            coeff = 0.9997 - t * 0.0007
        else:
            coeff = 0.9997

        # scipy fast path: lfilter (C code, GIL-free).
        # DC blocker H(z) = (1 - z^-1)/(1 - coeff*z^-1); b=[1,-1], a=[1,-coeff].
        # Transposed DF-II initial state: zi[0] = -x_prev + coeff * y_prev.
        if self._scipy_lfilter is not None:
            b_dc = np.array([1.0, -1.0])
            a_dc = np.array([1.0, -coeff])
            if voice._arm_dcblock_zi is None:
                voice._arm_dcblock_zi = np.array([-voice.dc_blocker_x + coeff * voice.dc_blocker_y])
            filtered, zf = self._scipy_lfilter(b_dc, a_dc, samples.astype(np.float64),
                                               zi=voice._arm_dcblock_zi)
            voice._arm_dcblock_zi = zf
            voice.dc_blocker_x = float(samples[-1])
            voice.dc_blocker_y = float(filtered[-1])
            return filtered.astype(np.float32)

        xp, yp = voice.dc_blocker_x, voice.dc_blocker_y
        n = len(samples)
        # All Voice instances have _v_dc_buf pre-allocated in __init__ — no hasattr needed.
        filtered = voice._v_dc_buf[:n]
        for i in range(n):
            filtered[i] = samples[i] - xp + coeff * yp
            xp, yp = samples[i], filtered[i]
        voice.dc_blocker_x, voice.dc_blocker_y = xp, yp
        return filtered

    def _sanitize_signal(self, samples: np.ndarray) -> np.ndarray:
        """Replace NaN/Inf with zeros and hard-clip to ±2.0 in-place.

        Guards against NaN propagation from gain compensation at extreme alpha values.
        Called at the filter output stage — the only pipeline point where gain
        multiplication could theoretically produce Inf despite the formula clamping.
        ±2.0 ceiling is above tanh's linear region (tanh(2)≈0.964) so normal peaks
        are unaffected; only pathological values are clipped.
        In-place operations avoid allocation overhead on each per-voice call.
        """
        # Replace non-finite values (NaN/Inf/-Inf) with 0 in-place.
        np.nan_to_num(samples, copy=False, nan=0.0, posinf=0.0, neginf=0.0)
        np.clip(samples, -2.0, 2.0, out=samples)
        return samples

    def _apply_voice_budget(self):
        """Cap live POLY voices by CPU load: fade out the quietest release tails first.

        Held notes are never touched. Runs once per buffer on the audio thread.
        """
        load = self._cpu_load if self._cpu_load_override is None else self._cpu_load_override
        if load > self._LOAD_HIGH:
            self._voice_budget = max(self._VOICE_BUDGET_MIN, self._voice_budget - 2)
        elif load < self._LOAD_LOW:
            self._voice_budget = min(self.num_voices, self._voice_budget + 1)
        live = 0
        fading = 0
        tails = []
        for v in self.voices:
            if v.note_active or v.is_releasing:
                live += 1
                if v.tail_fading:
                    fading += 1
                elif v.is_releasing:
                    tails.append(v)
        need = live - self._voice_budget - fading
        if need > 0:
            tails.sort(key=lambda t: t.last_envelope_level)
            for v in tails[:need]:
                v.tail_fading = True

    def _process_midi_events(self):
        """Drain the event queue at the start of each audio callback.

        Event types and their per-buffer limits:
        - 'param_update'  : ALL drained immediately — parameters must apply
                            in the next buffer without delay, and they carry no
                            click risk because they go through smoothing ramps.
        - 'all_notes_off' : ALL drained immediately — silence must be instant.
        - 'note_on' / 'note_off' : capped at 3 per buffer to spread rapid
                            polyphony changes across consecutive buffers, giving
                            the master_gain ramp time to track the voice count
                            gradually and avoid step-discontinuity clicks.
        """
        note_events_processed = 0
        # First pass: drain ALL non-note events (params, control) with no cap.
        # These are applied on the audio thread so there is no race with the
        # DSP code that follows in the same callback invocation.
        pending_notes = []
        while True:
            try:
                e = self.midi_event_queue.get_nowait()
            except Exception:
                break
            if e['type'] == 'param_update':
                # Apply parameter writes on the audio thread — eliminates the
                # UI-thread vs audio-thread race on all 25+ shared attributes.
                for k, v in e['params'].items():
                    if hasattr(self, k):
                        if k == 'amp_level':         self.amp_level_target       = v
                        elif k == 'master_volume':   self.master_volume_target   = v
                        elif k == 'cutoff':          self.cutoff_target          = v
                        elif k == 'hpf_cutoff':      self.hpf_cutoff_target      = v
                        elif k == 'resonance':       self.resonance_target       = v
                        elif k == 'hpf_resonance':   self.hpf_resonance_target   = v
                        elif k == 'noise_level':     self.noise_level_target     = v
                        elif k == 'key_tracking':    self.key_tracking_target    = v
                        elif k == 'vel_depth':       self.vel_depth_target       = float(v)
                        elif k == 'partial_decay':
                            self.partial_decay        = float(v)
                            self.partial_decay_target = float(v)
                        elif k == 'tine_bark':       self.tine_bark = float(v)
                        elif k == 'tine_knock':      self.tine_knock = float(v)
                        elif k == 'tine_voicing':
                            self.tine_voicing = min(1.0, max(0.0, float(v)))
                        elif k == 'tine_thickness':
                            self.tine_thickness = min(1.0, max(0.0, float(v)))
                        elif k in ('piano_hardness', 'piano_detune', 'piano_body', 'piano_stiffness'):
                            setattr(self, k, min(1.0, max(0.0, float(v))))
                        elif k == 'piano_tuning':
                            self.piano_tuning = v if v in TUNINGS else "tuner"
                        elif k == 'piano_temperament':
                            self.piano_temperament = v if v in TEMPERAMENTS else "equal"
                        elif k == 'piano_key':
                            self.piano_key = int(v) % 12
                        elif k == 'piano_listen':
                            self.piano_listen = v if v in LISTENS else "player"
                            if self._piano_seat is not None:
                                self._piano_seat.set_position(self.piano_listen)
                        elif k == 'filter_drive':
                            self.filter_drive        = float(v)
                            self.filter_drive_target = float(v)
                        elif k == 'filter_routing':  self.filter_routing         = v
                        elif k == 'attack':          self.attack_target  = float(v)
                        elif k == 'decay':           self.decay_target   = float(v)
                        elif k == 'sustain':         self.sustain_target = float(v)
                        elif k == 'release':         self.release_target = float(v)
                        elif k == 'feg_attack':      self.feg_attack  = float(v)
                        elif k == 'feg_decay':       self.feg_decay   = float(v)
                        elif k == 'feg_sustain':     self.feg_sustain = float(v)
                        elif k == 'feg_release':     self.feg_release = float(v)
                        elif k == 'feg_amount':
                            self.feg_amount        = float(v)
                            self.feg_amount_target = float(v)
                        elif k == 'filter_quality':
                            # Only allow "fast" if scipy sosfilt is available
                            if v == "fast" and self._scipy_sosfilt is not None:
                                self.filter_quality = "fast"
                            elif v == "analog":
                                self.filter_quality = "analog"
                        elif k == 'voice_type':      self.voice_type             = v
                        elif k == 'filter_mode':     pass  # kept for preset backward-compat; ignored
                        else:
                            setattr(self, k, v)
                            if k == 'delay_time':
                                # Recalculate integer sample count when delay time changes.
                                self.delay_time    = float(v)
                                self._delay_samples = max(1, min(
                                    int(v * self.sample_rate),
                                    len(self._delay_buf_l) - 1))
                            elif k == 'arp_bpm':
                                self.arp_bpm = float(v); self._arp_recalc_timing()
                            elif k == 'arp_gate':
                                self.arp_gate = float(v); self._arp_recalc_timing()
                            elif k == 'arp_range':
                                self.arp_range = int(v); self._arp_rebuild_sequence()
                            elif k == 'arp_enabled':
                                self.arp_enabled = bool(v)
                                if not self.arp_enabled:
                                    if self._arp_note_playing is not None:
                                        self._release_note(self._arp_note_playing)
                                        self._arp_note_playing = None
                                self._arp_sample_counter = 0
                            elif k == 'arp_mode':
                                self.arp_mode = v
                                self._arp_index = 0; self._arp_direction = 1
            elif e['type'] == 'all_notes_off':
                self.sustain_pedal = False
                if self._sympathetic is not None:
                    self._sympathetic.reset()
                if self._piano_body is not None:
                    self._piano_body.reset()
                if self._piano_seat is not None:
                    self._piano_seat.reset()
                self._looper_sounding.clear()
                # A press queued before the silence must not put the pedal back down
                pending_notes = [p for p in pending_notes if p['type'] != 'sustain_pedal']
                # Reset voices on the audio thread — safe between DSP buffers.
                for v in self.voices:
                    v.reset()
                for g in self._ghost_voices:
                    g.reset()
                # Also clear arpeggiator state.
                self._arp_held_notes.clear(); self._arp_sequence.clear()
                self._arp_note_playing = None; self._arp_sample_counter = 0
                # Reset MONO dissolve state so next note starts clean on slot 0.
                self._mono_primary = 0; self.mono_voice_index = 0
                # Stop FX tail drain immediately — panic/all_notes_off means silence NOW.
                self._fx_tail_samples = 0
                self._pending_all_notes_off = False  # cancel any pending soft silence
                self._sample_player.stop_all()
            elif e['type'] == 'soft_all_notes_off':
                # The pedal stays as the foot left it: the looper's stop uses this
                # too. Leaving Synth mode and a MIDI disconnect lift it themselves.
                # Arm the mute ramp for a click-free 8ms fade-out, then reset all
                # voices at the bottom. Used during mode switches so notes release
                # smoothly instead of hard-cutting. No fade-in follows.
                self._mute_ramp_remaining = self._MUTE_RAMP_LEN
                self._mute_ramp_total     = self._MUTE_RAMP_LEN
                self._mute_ramp_fadein    = 0
                self._ramp_is_preset      = False
                self._pending_all_notes_off = True
                self._sample_player.stop_all()
            elif e['type'] == 'mute_gate':
                # Arm a short output fade-out so that instantly-applied params
                # (waveform, octave, envelope) from action_randomize don't click.
                # The fade-in is automatically queued when the fade-out completes
                # (see _audio_callback).  Re-arming while already fading re-starts
                # from the current ramp position so rapid randomize presses stay clean.
                self._mute_ramp_remaining = self._MUTE_RAMP_LEN
                self._mute_ramp_total     = self._MUTE_RAMP_LEN
                self._mute_ramp_fadein    = 0
                self._ramp_is_preset      = False
            elif e['type'] == 'preset_change':
                # Preset crossfade: 80ms cosine-tapered fade-out, then soft-release
                # active voices (instead of hard reset) so the old preset's notes
                # ring down naturally while new params take effect, then 80ms fade-in.
                # This lets sustained notes morph rather than cut off abruptly.
                self._pending_preset_params = e.get('params', {})
                self._mute_ramp_remaining   = self._PRESET_RAMP_LEN
                self._mute_ramp_total       = self._PRESET_RAMP_LEN
                self._mute_ramp_fadein      = 0
                self._ramp_is_preset        = True
                self._pending_all_notes_off = False  # preset_change owns the ramp bottom
            elif e['type'] == 'drum_clock_start':
                if not self._IS_ARM:
                    self._drum_clock.start(e['sequence'])
            elif e['type'] == 'drum_clock_update':
                self._drum_clock.update(e['sequence'])
            elif e['type'] == 'drum_clock_stop':
                self._drum_clock.stop()
            elif e['type'] == 'drum_clock_toggle_fill':
                self._drum_clock.toggle_fill()
            elif e['type'] == 'metronome_tick':
                # Restart the pre-generated click playback from the beginning.
                # Choosing accent vs. normal click is decided by the sender.
                self._metro_click_buf = self._metro_accent_buf if e.get('accent') else self._metro_normal_buf
                self._metro_click_pos = 0
            elif e['type'] == 'looper_record':
                self._looper.cmd_record()
            elif e['type'] == 'looper_stop':
                self._looper.cmd_stop()
                if self._looper.state == self._looper.STATE_STOPPED:
                    self._release_looper_notes()
            elif e['type'] == 'looper_play':
                self._looper.cmd_play()
            elif e['type'] == 'looper_go_to_start':
                self._looper.cmd_go_to_start()
                self._release_looper_notes()
            elif e['type'] == 'looper_clear':
                # Only the loop and its notes go. A hard all-notes-off here
                # clicked and forgot the keys still held.
                self._looper.cmd_clear()
                self._release_looper_notes()
            elif e['type'] == 'looper_set_bars':
                self._looper.cmd_set_bars(e['bars'])
            elif e['type'] == 'looper_toggle_quantize':
                self._looper.cmd_toggle_quantize()
            else:
                # note_on / note_off — collect and process below with the cap.
                pending_notes.append(e)

        # Second pass: process note events with the 3-per-buffer cap.
        # When arp is enabled, note_on/note_off update the held-note list and
        # rebuild the arp sequence rather than triggering voices directly.
        # drum_trigger events bypass the cap and are always processed immediately
        # so that all drums on a sequencer step fire in the same buffer.
        stored = self._swap_settings(self._tine_overrides())
        try:
            self._process_note_events(pending_notes, note_events_processed)
        finally:
            self._swap_settings(stored)

    def _process_note_events(self, pending_notes: list, note_events_processed: int):
        """Act on one buffer's note events, at most three of them."""
        for e in pending_notes:
            if e['type'] == 'drum_trigger':
                # Atomic drum trigger: apply this drum's params then immediately
                # trigger its note. No cap — up to 8 drums can fire per buffer.
                if self._IS_ARM:
                    self._apply_drum_params_inline(e['params'])
                    self._trigger_note(e['note'], e['velocity'] / 127.0)
                else:
                    self._trigger_drum_voice(e['note'], e['velocity'] / 127.0, e['params'])
                note_events_processed += 1
                continue
            if note_events_processed >= 3:
                # Re-enqueue remaining note events for the next buffer.
                self.midi_event_queue.put(e)
            else:
                if e['type'] == 'note_on':
                    # Capture into looper if recording or overdubbing.
                    self._looper.record_event(0, e)
                    if self.arp_enabled:
                        n = e['note']
                        if n not in self._arp_held_notes:
                            self._arp_held_notes.append(n)
                        self._arp_rebuild_sequence()
                        self.held_notes.add(n)
                    else:
                        self._trigger_note(e['note'], e['velocity'])
                    note_events_processed += 1
                elif e['type'] == 'note_off':
                    # Capture into looper if recording or overdubbing.
                    self._looper.record_event(0, e)
                    n = e['note']
                    if self.arp_enabled:
                        if n in self._arp_held_notes:
                            self._arp_held_notes.remove(n)
                        self._arp_rebuild_sequence()
                        # If all keys released, stop the current arp note
                        if not self._arp_held_notes and self._arp_note_playing is not None:
                            self._release_note(self._arp_note_playing)
                            self._arp_note_playing = None
                        self.held_notes.discard(n)
                    else:
                        self._release_note(e['note'], e.get('velocity', 0.5))
                    note_events_processed += 1
                elif e['type'] == 'sustain_pedal':
                    self._set_sustain_pedal(e['down'])

    def _apply_drum_params_inline(self, params: dict):
        """Apply drum synthesis parameters directly on the audio thread (no smoothing queue).

        Called from the drum_trigger event handler in _process_midi_events() so that
        params and their note_on are always atomically paired. Smoothed params
        (cutoff, resonance, noise_level) are snapped to their target immediately
        rather than interpolated — percussive hits are short enough that smoothing
        provides no benefit and only causes bleed between simultaneous drums.
        """
        for k, v in params.items():
            if k == 'cutoff':
                self.cutoff_target = v
                self.cutoff_current = v
            elif k == 'resonance':
                self.resonance_target = v
                self.resonance_current = v
            elif k == 'noise_level':
                self.noise_level_target = v
                self.noise_level_current = v
            elif k == 'amp_level':
                self.amp_level_target = v
                self.amp_level_current = v
            elif k == 'filter_mode':
                pass  # LPF always uses ladder; filter_mode kept for preset compat only
            elif hasattr(self, k):
                setattr(self, k, v)

    DRUM_BUS_GAIN = 0.8            # a single kick at velocity 100 peaks near -6 dBFS
    _DRUM_KNEE = 0.8
    _SHAPED_CACHE_LIMIT = 128

    def _drum_voice_sound(self, params: dict) -> dict:
        """Engine settings for one drum voice: the drum's own sound, synth colouring off."""
        return {
            'waveform':              params.get('waveform', self.waveform),
            'cutoff_current':        float(params.get('cutoff', self.cutoff_target)),
            'resonance_current':     float(params.get('resonance', self.resonance_target)),
            'noise_level_current':   float(params.get('noise_level', 0.0)),
            'octave':                0,
            'sine_mix':              0.0,
            'rank2_enabled':         False,
            'key_tracking_current':  0.0,
            'hpf_cutoff_current':    20.0,
            'hpf_resonance_current': 0.0,
            'filter_routing':        'lp_hp',
            'feg_amount_current':    0.0,
            'feg_amount_target':     0.0,
        }

    def _tine_overrides(self) -> dict:
        """The settings the tine waveform holds still, as engine attributes.

        They are swapped in while notes are handled and rendered, so what the
        player stored is still there when another waveform is chosen.
        """
        if self.waveform not in ("tine", "piano_string") or self._IS_ARM:
            return {}
        held = {name: TINE_FIXED[name]
                for name in ("filter_routing", "lfo_target", "voice_type", "rank2_enabled")}
        for name in ("attack", "decay", "sustain"):
            for attribute in (name, name + "_target", name + "_current"):
                held[attribute] = TINE_FIXED[name]
        for name in ("resonance", "hpf_resonance", "key_tracking"):
            for attribute in (name + "_target", name + "_current"):
                held[attribute] = TINE_FIXED[name]
        for attribute in ("feg_amount", "feg_amount_target", "feg_amount_current"):
            held[attribute] = TINE_FIXED["feg_amount"]
        held.update(lfo_vco_mod=0.0, lfo_vcf_mod=0.0, lfo_vca_mod=0.0)
        # Only the target: the smoothed value follows it and must keep moving
        held["hpf_cutoff_target"] = min(self.hpf_cutoff_target, TINE_HPF_MAX)
        return held

    def _swap_settings(self, settings: dict) -> dict:
        """Set engine attributes from settings and return the values they replaced."""
        replaced = {name: getattr(self, name) for name in settings}
        for name, value in settings.items():
            setattr(self, name, value)
        return replaced

    def _trigger_drum_voice(self, note: int, vel: float, params: dict, offset: int = 0):
        """Trigger a drum hit whose sound and envelope travel with its voice.

        The synth settings are shared by every voice, so drum values written to them
        would colour all drums on a step alike and overwrite the synth sound.

        offset is the sample inside the next buffer at which the hit starts to sound.
        """
        if params.get('sample') and self.drum_kit is not None:
            self._trigger_drum_sample(params['sample'], vel, offset)
            return

        sound = self._drum_voice_sound(params)
        envelope = (
            float(params.get('attack',  self.attack_target)),
            float(params.get('decay',   self.decay_target)),
            float(params.get('sustain', self.sustain_target)),
            float(params.get('release', self.release_target)),
        )
        # A hit of the same drum that still sounds is released, so it fades out under
        # the new one instead of being cut off mid-wave.
        for v in self.voices:
            if v.drum_sound is not None and v.midi_note == note and v.note_active:
                v.release(*v.drum_env[:3], 1.0)
                v.tail_fading = True

        synth_settings = self._swap_settings(sound)
        try:
            self._trigger_note(note, vel)
        finally:
            self._swap_settings(synth_settings)

        for v in self.voices:
            if v.midi_note == note and v.note_active:
                v.drum_env = envelope
                v.drum_sound = sound
                v.drum_gain = float(params.get('amp_level', 1.0))
                # Start the filter on the drum's own settings instead of gliding to them
                v.smooth_fl_lpf = sound['cutoff_current']
                v.smooth_fl_hpf = sound['hpf_cutoff_current']
                v.smooth_resonance = sound['resonance_current']
                v.smooth_hpf_resonance = sound['hpf_resonance_current']
                # A stolen voice may have been positioned inside the synth attack
                v.envelope_time = min(v.envelope_time, envelope[0])
                if offset > 0:
                    # Negative time keeps the voice silent until the hit's own sample
                    v.envelope_time = -offset / self.sample_rate
                    v.onset_samples = -offset
                # Every hit starts at the same point of the wave. A free-running phase
                # would give each hit of the same drum a different attack.
                v.phase = (-offset * 2.0 * math.pi * v.frequency / self.sample_rate) % (2.0 * math.pi)

    def _trigger_drum_sample(self, sample: dict, vel: float, offset: int):
        """Play one drum from the sample kit, shaped by its controls."""
        slot, index = sample['slot'], sample.get('index', 0)
        controls = sample.get('controls') or {}
        key = (self.drum_kit, slot, index, tuple(sorted(controls.items())))
        data = self._shaped_samples.get(key)
        if data is None:
            if len(self._shaped_samples) >= self._SHAPED_CACHE_LIMIT:
                self._shaped_samples.clear()
            data = shape_sample(self.drum_kit.sample(slot, index), self.drum_kit.sample_rate,
                                self.sample_rate, controls)
            self._shaped_samples[key] = data
        # The two hi-hats share a group, so one cuts the other off as on the real machine
        group = "hat" if slot.endswith("HH") else slot
        gain = max(0.0, min(1.0, vel)) ** 1.5 * self.drum_kit.level(slot, index)
        self._sample_player.trigger(data, gain, offset, group)

    def _mix_drum_samples(self, left: np.ndarray, right: np.ndarray):
        """Add the sampled drums to the finished synth signal.

        They bypass the synth's effects, drive and amp level; only the master volume
        applies. Peaks above the knee are rounded off so stacked hits stay below full scale.
        """
        frames = len(left)
        drum_l, drum_r = self._drum_bus_l[:frames], self._drum_bus_r[:frames]
        drum_l.fill(0.0)
        drum_r.fill(0.0)
        self._sample_player.mix(drum_l, drum_r)
        gain = np.float32(self.DRUM_BUS_GAIN * self.master_volume)
        knee = self._DRUM_KNEE
        for out, drums in ((left, drum_l), (right, drum_r)):
            out += drums * gain
            over = np.abs(out) > knee
            if over.any():
                excess = (np.abs(out[over]) - knee) / (1.0 - knee)
                out[over] = np.sign(out[over]) * (knee + (1.0 - knee) * np.tanh(excess))

    def drum_clock_start(self, sequence: dict):
        """Start the drum sequencer on the audio thread (see music/drum_clock.py)."""
        self.midi_event_queue.put({'type': 'drum_clock_start', 'sequence': sequence})

    def drum_clock_update(self, sequence: dict):
        """Replace the sequence the drum clock is playing."""
        self.midi_event_queue.put({'type': 'drum_clock_update', 'sequence': sequence})

    def drum_clock_stop(self):
        """Stop the drum sequencer."""
        self.midi_event_queue.put({'type': 'drum_clock_stop'})

    def drum_clock_toggle_fill(self):
        """Queue the sequence's fill for the next cycle, or cancel it before it starts."""
        self.midi_event_queue.put({'type': 'drum_clock_toggle_fill'})

    def get_drum_clock_fill_state(self) -> int:
        """Return whether a fill is idle, queued or playing (see music/drum_clock.py)."""
        return self._drum_clock.fill_state

    def get_drum_clock_position(self) -> tuple:
        """Return (steps fired so far, current step) of the drum clock."""
        return self._drum_clock.ticks, max(0, self._drum_clock.step)

    def _trigger_note(self, note: int, vel: float, source: str = "keys"):
        # MONO and UNISON use gate behavior: velocity is ignored, amplitude is always full.
        # The envelope acts as a pure on/off gate rather than a velocity-sensitive amplifier.
        if self.voice_type in ("mono", "unison"):
            vel = 1.0
        freq = self._midi_to_frequency(note)
        # Frequency-adaptive onset window: scale with the note period so the DC
        # blocker's startup transient is hidden under the onset ramp even for very
        # low notes.  Formula: 1.5 × period_ms, clamped [3ms, 30ms].
        # Examples: 440 Hz → 3ms (unchanged); 110 Hz → 13.5ms; 55 Hz → 27ms.
        period_ms = (1000.0 / freq) if freq > 0 else 3.0
        onset_ms_for_note = max(3.0, min(30.0, period_ms * 1.5))

        # Arm the FX tail drain counter so the audio callback continues processing
        # Delay and Chorus ring buffers even after all voices finish their release
        # envelope.  The value is set to _FX_TAIL_MAX (10s) here and decremented
        # in _audio_callback when active_count==0; it stops the early-return-to-
        # silence guard from firing while the delay echo or chorus tail is still
        # audible.  Setting it on EVERY note_on ensures re-trigger after silence
        # arms fresh headroom for the FX tail.
        self._fx_tail_samples = self._FX_TAIL_MAX

        if self.voice_type == "mono":
            # MONO with true single-voice legato for live note transitions.
            # When a new note arrives while the current voice has amplitude, the
            # same voice is updated in-place: pitch changes, ADSR restarts with
            # an 8ms crossfade from the current level, FEG restarts from 0.
            # No second voice is involved, so there is no two-voice beating or
            # cold-start filter transient.  When the note arrives from silence,
            # a standard hard trigger fires with no crossfade needed.
            old_idx = self._mono_primary
            new_idx = 1 - self._mono_primary
            old_v = self.voices[old_idx]
            new_v = self.voices[new_idx]

            # Silence any voices outside the MONO pair (should never be active, but guard).
            for i, v in enumerate(self.voices):
                if i != old_idx and i != new_idx:
                    v.release(self.attack, self.decay, self.sustain, 1.0)

            # Check for audible output using both the last rendered level AND the
            # note_active/is_releasing flags.  last_envelope_level is only valid
            # AFTER the voice has been rendered for at least one buffer.  When two
            # note-ons arrive in the same audio buffer (common at fast tempos), all
            # MIDI events are drained before any rendering, so the second note-on
            # sees last_envelope_level == 0.0 even though the first trigger already
            # set note_active=True.  Without this guard the second trigger falls
            # through to the "from silence" path, which resets phase to 0.0 and
            # pre_gate_progress to 0.0 on the CURRENTLY PLAYING voice — a guaranteed
            # click and 30ms stutter from the gate re-opening.
            has_amplitude = (old_v.note_active or old_v.is_releasing
                             or old_v.last_envelope_level > 0.001)
            if has_amplitude:
                # True single-voice legato: update the playing voice in-place rather
                # than triggering a second voice alongside the outgoing one.
                # The previous two-voice dissolve approach caused crackle artifacts:
                #   1. Old and new voices overlapped for 8ms, beating at their
                #      different frequencies and producing amplitude irregularities.
                #   2. The new voice's LPF (Moog ladder) started cold (zi=0); the
                #      first samples were near-silent, then the filter warmed up
                #      suddenly — an audible transient step.
                #   3. The HPF inherited old-voice SVF states but received near-zero
                #      LPF input, producing a ringing transient at hpf_cutoff.
                # Updating the same voice eliminates all three sources: no overlap,
                # no cold-start LPF, no HPF/SVF ringing transient.
                #
                # Amplitude: envelope continues from its current position (true
                # legato, same as UNISON steal).  Restarting envelope_time to 0
                # forces the ADSR back to the attack floor, requiring an 8ms CROSS
                # crossfade to bridge from steal_start_level down to near-zero.
                # With a 170ms attack that drop is audible as a harsh snap — exactly
                # the artifact reported.  Keeping envelope_time running eliminates
                # the amplitude discontinuity entirely.  The note pitch changes, the
                # envelope and FEG continue smoothly from where they were.
                #
                # Filter: all states (Moog ladder, HPF SVF, scipy zi, DC blocker)
                # are kept.  The filter was warm; the new pitch drives it cleanly
                # with no cold-start artifact.  The LPF settles to the new pitch
                # in ~0.2 ms — inaudible under the crossfade.
                #
                # Oscillator: phase free-runs (unchanged).
                # FEG: restart from 0 for a fresh filter envelope sweep on each note.

                # Capture old pitch before overwriting (needed for portamento).
                _old_freq = (old_v.base_frequency if old_v._glide_from_freq > 0.0
                             else old_v.frequency)

                # Update note identity and pitch.
                old_v.midi_note         = note
                old_v.base_frequency    = freq
                old_v.frequency         = freq
                old_v.pre_gate_progress = 1.0
                old_v.onset_ms          = onset_ms_for_note

                # Amplitude continuity: behaviour depends on the voice state.
                #
                # Case A — voice is in RELEASE (is_releasing=True):
                #   Setting is_releasing=False while envelope_time is already
                #   past attack+decay makes _apply_envelope compute the SUSTAIN
                #   level instead of the release level — an amplitude jump that
                #   is audible as a hard snap.  Fix: back-calculate the attack
                #   phase position that produces the current release amplitude so
                #   the new note's attack ramps up from exactly that level.
                #
                # Case B — voice is active (sustain or attack, is_releasing=False):
                #   envelope_time already maps to the correct amplitude — keep it
                #   unchanged for true legato continuation (no dip, no snap).
                if old_v.is_releasing:
                    # Compute v_int using the EXACT same formula as _apply_envelope so
                    # the back-calculated envelope_time produces precisely last_envelope_level
                    # on the first sample of the new attack (no amplitude step).
                    _v_int = max(0.001, self._velocity_level(old_v.velocity, self.vel_depth_current))
                    _atk   = max(0.001, self.attack_current)
                    _lvl   = old_v.last_envelope_level
                    _t_eq  = _atk * _lvl / _v_int
                    old_v.envelope_time = min(float(_t_eq), _atk * 0.9999)
                    # FEG restarts fresh on the new note when triggered from release.
                    old_v.tine_time         = 0.0   # a released tine is struck again
                    old_v.feg_time          = 0.0
                    old_v.feg_is_releasing  = False
                    old_v.feg_release_start = 0.0
                # Case B: envelope_time and feg_time continue unchanged.

                old_v.is_releasing = False
                old_v.note_active  = True
                old_v.drum_env     = None
                old_v.drum_sound   = None
                old_v.drum_gain    = 1.0

                # Filter state preservation: keep all filter and oversample states
                # warm across the steal.  Zeroing states causes a cold-start impulse:
                # the oscillator (at steal_start_level amplitude) suddenly feeds a
                # zeroed filter, producing an audible click on every note change.
                #
                # Scipy sosfilt zi arrays ARE the filter delay-line state and must be
                # preserved.  The SOS coefficient matrix is recomputed each buffer from
                # the smoothed cutoff target, so keeping zi with the old-pitch values
                # causes at most a 1-2 sample mismatch that decays instantly — far
                # quieter than the cold-start discontinuity from zeroing zi.
                #
                # _arm_dcblock_zi is safely reconstructed from dc_blocker_x/y (see
                # _apply_dc_blocker), so resetting it to None is fine and avoids
                # carrying a stale scipy-encoded state across cutoff changes.
                old_v._arm_dcblock_zi = None
                # smooth_fl_lpf / smooth_fl_hpf intentionally NOT snapped to the
                # new note's key-tracking target.  Snapping the coefficient while
                # filter states are warm causes a one-buffer mismatch transient:
                # states carry old-pitch energy, new alpha produces a sudden shift
                # in the filter's operating point.  Leaving the coefficient at its
                # current value lets the per-buffer smoother (_SMOOTH_K ~= 0.70)
                # glide it to the new key-tracking target over ~15ms — seamless.
                # Reset waveshaper / dynamics accumulators: old-note coloring
                # should not bleed into the new note's attack.
                old_v.cap_ws_state  = 0.0
                old_v.osc_peak_pos  = 0.0
                old_v.osc_peak_neg  = 0.0
                old_v.out_peak      = 0.0

                # Portamento: slide from old pitch to new pitch if enabled.
                # Use the captured _old_freq (not old_v.base_frequency which is
                # already overwritten above) to prevent portamento accumulation.
                if self.portamento_time > 0.0 and _old_freq and _old_freq != freq:
                    old_v._glide_from_freq = _old_freq
                    old_v._glide_elapsed   = 0
                else:
                    old_v._glide_from_freq = 0.0

                # _mono_primary stays as old_idx — the same voice continues.
                self.mono_voice_index = old_idx
                # Engine crossfade NOT armed for legato steal.  The oscillator
                # phase is continuous (free-running), filter states are preserved,
                # and all amplitude state is unchanged — there is no discontinuity
                # to hide.  Arming the crossfade blends _last_output_L (a constant
                # scalar from the old pitch) with the new pitch output for 480
                # samples, creating a 10ms false fade-in that is audible as a snap.
            else:
                # From silence: hard trigger on the primary slot, no glide.
                old_v._glide_from_freq = 0.0
                old_v.trigger(note, freq, vel)
                old_v.onset_ms = onset_ms_for_note
                old_v.phase = 0.0
                old_v.pre_gate_progress = 0.0

        elif self.voice_type == "unison":
            # Unison mode: all voices play same note with detuning spread.
            # Voices are detuned across ±unison_detune cents for the characteristic thick sound.
            n = self._unison_count
            # _legato_base_phase is set by the first voice that takes the soft-trigger
            # (legato) path.  Initialise to voice 0's current phase so that voices
            # taking the soft path always have a valid anchor even if voice 0 itself
            # fell below the amplitude threshold and took the hard-trigger path instead.
            # (Without this initialisation, if voice 0 goes hard and voice 1 goes soft,
            # reading _legato_base_phase before it is ever assigned raises UnboundLocalError.)
            for i, v in enumerate(self.voices[:n]):
                # Spread voices evenly from -unison_detune to +unison_detune cents
                if n > 1:
                    _u_pos = 2.0 * i / (n - 1) - 1.0
                    if not self._IS_ARM:
                        # Equal spacing makes the voices phase-align periodically and add into
                        # one loud peak (a click). Offsetting each voice by a fraction of the
                        # spacing keeps the order and range but breaks the alignment.
                        _u_pos += self._UNISON_JITTER[i % len(self._UNISON_JITTER)] * (2.0 / (n - 1))
                    detune_cents = self.unison_detune * _u_pos
                else:
                    detune_cents = 0.0
                detuned_freq = freq * (2.0 ** (detune_cents / 1200.0))

                # Soft trigger whenever voice has amplitude (playing OR releasing).
                # A voice that just entered release this buffer still has amplitude —
                # hard trigger would drop it to 0 next sample → click.
                # Also check note_active/is_releasing directly: if two note-ons arrive
                # in the same buffer, last_envelope_level is still 0.0 at the second
                # trigger even though note_active=True from the first trigger.
                if v.note_active or v.is_releasing or v.last_envelope_level > 0.001:
                    # True legato: envelope continues from its current position.
                    # feg_time and envelope_time are NOT reset — resetting them causes
                    # sudden filter coefficient jumps (high resonance → spike) and a
                    # double-attack dip.  pre_gate_progress is NOT reset — same reason
                    # as MONO steal (would stutter to zero on rapid re-triggers).
                    #
                    # Phase: all waveforms free-run — v.phase is NOT changed.
                    # Setting v.phase mid-note is an instantaneous discontinuity in the
                    # oscillator output.  PolyBLEP only corrects phase-wrap discontinuities;
                    # arbitrary mid-note jumps pass through unfiltered and appear as a
                    # step-change input to the biquad LPF.  The DC blocker then amplifies
                    # the mismatch between its inherited x[n-1] and the new x[n] into an
                    # audible spike.  Letting phases free-run keeps the oscillator output
                    # continuous, so the DC blocker and LPF see no discontinuity.
                    # Gate bypass on legato retrigger: same reasoning as MONO steal.
                    # The envelope does NOT reset here (legato), so the gate ramp would
                    # sit at whatever low progress it had (e.g. 0.1 from a recent steal)
                    # and multiply down an already-playing envelope — audible as a quiet,
                    # smeared transition.  Gate fully open means the CROSS crossfade is
                    # the only smoothing needed; ADSR handles all amplitude shaping.
                    v.pre_gate_progress = 1.0
                    # Arm portamento glide from current pitch to new target.
                    # Each voice carries its own detuned source and target frequency
                    # so the detune spread glides in proportion across the interval.
                    # Use base_frequency as glide source (not mid-glide frequency) to
                    # prevent accumulating pitch drift at fast tempos — same reasoning
                    # as the MONO steal above.
                    _u_glide_src = (v.base_frequency if v._glide_from_freq > 0.0
                                    else v.frequency)
                    if self.portamento_time > 0.0 and _u_glide_src and _u_glide_src != detuned_freq:
                        v._glide_from_freq = _u_glide_src
                        v._glide_elapsed   = 0
                    else:
                        v._glide_from_freq = 0.0
                    v.midi_note = note
                    v.base_frequency = detuned_freq
                    v.frequency = detuned_freq
                    v.note_active = True
                    # Amplitude continuity: same Case A / Case B logic as MONO steal.
                    # Case A — voice is in RELEASE: back-calculate attack phase position
                    # that produces the current release amplitude so the new attack starts
                    # from exactly that level with no jump.
                    # Case B — voice is active: envelope_time continues unchanged.
                    if v.is_releasing:
                        _v_int = max(0.001, self._velocity_level(v.velocity, self.vel_depth_current))
                        _atk   = max(0.001, self.attack_current)
                        _lvl   = v.last_envelope_level
                        _t_eq  = _atk * _lvl / _v_int
                        v.envelope_time = min(float(_t_eq), _atk * 0.9999)
                        # FEG restarts fresh on the new note when triggered from release.
                        v.tine_time         = 0.0   # a released tine is struck again
                        v.feg_time          = 0.0
                        v.feg_is_releasing  = False
                        v.feg_release_start = 0.0
                    # Case B: envelope_time and feg_time continue unchanged.
                    v.is_releasing = False
                    v.drum_env = None
                    v.drum_sound = None
                    v.drum_gain = 1.0
                    v.onset_ms = onset_ms_for_note
                    # velocity_target NOT updated on legato steal — same reasoning
                    # as MONO: avoids the 64ms velocity-smoothing amplitude ramp.
                    # Filter state preservation: same reasoning as MONO steal path above.
                    # Keep all filter and oversample states warm; zi arrays are the
                    # filter delay-line state and must be preserved for click-free
                    # transitions.  The SOS coefficients are recomputed each buffer so
                    # keeping old zi with new coefficients causes at most a 1-2 sample
                    # mismatch — far quieter than a cold-start click from zeroing zi.
                    # smooth_fl_lpf / smooth_fl_hpf also NOT snapped — same reasoning
                    # as MONO: let per-buffer smoother glide coefficient to new target.
                    # _arm_dcblock_zi is reconstructed from dc_blocker_x/y — safe to reset.
                    v._arm_dcblock_zi = None
                    v.cap_ws_state  = 0.0
                    v.osc_peak_pos  = 0.0
                    v.osc_peak_neg  = 0.0
                    v.out_peak      = 0.0
                    # Engine crossfade NOT armed for legato steal — same reasoning
                    # as MONO: no discontinuity exists, crossfade creates a snap.
                else:
                    # Hard trigger from true silence: full reset, no glide.
                    v._glide_from_freq = 0.0
                    v.trigger(note, detuned_freq, vel)
                    # Distribute phases evenly across one full cycle (0 to 2π).
                    # All-zero phases create a brief phase-coherent burst on attack
                    # (voices start aligned, then drift apart) — audible as a momentary
                    # strong "single sine" that transitions to the chorus spread over
                    # the first 10-20ms.  Evenly distributing phases 0, 2π/N, 4π/N, ...
                    # means voices enter already decorrelated: the sum has balanced
                    # interference from sample 0, identical to steady-state chorus.
                    # BUG NOTE: the previous code used i/n (radians not cycles), which
                    # placed all voices within a ~57° arc instead of a full 360° spread.
                    v.phase = (i / n) * 2.0 * math.pi
                    v.pre_gate_progress = 0.0
                    v.onset_ms = onset_ms_for_note

        else:  # "poly" mode (default)
            # Retrigger if already playing. The keys and the loop each keep their own
            # voice for a pitch, so neither restarts the other's note.
            for v in self.voices:
                if v.midi_note == note and v.note_active and (self._IS_ARM or v.source == source):
                    if not self._IS_ARM and v.last_envelope_level > 0.001:
                        self._strike_sounding_voice(v, note, freq, vel, onset_ms_for_note)
                        return
                    v.trigger(note, freq, vel)
                    v.onset_ms = onset_ms_for_note
                    return
            # Find available voice
            for v in self.voices:
                if v.is_available():
                    v.trigger(note, freq, vel)
                    v.source = source
                    v.onset_ms = onset_ms_for_note
                    # Spread initial oscillator phase so simultaneous chord
                    # notes don't stack their sawtooth resets at the same
                    # sample.  Uses a note-deterministic offset (golden-ratio
                    # distribution) rather than random to stay reproducible
                    # and audio-thread safe (no heap allocation or rand call).
                    # Only applied when the voice was truly silent (phase was
                    # last advanced by a different note or is at init=0.0).
                    # The onset_ramp fade-in makes the phase offset inaudible.
                    #
                    # Sine/pure_sine: force phase=0.0 so sin(0)=0 and the DC
                    # blocker sees no startup step. Sine has zero DC content,
                    # so phase spread provides no benefit and only causes
                    # transient artifacts.
                    if self.waveform in ("sine", "pure_sine", "semicircle", "pointy"):
                        # These waveforms evaluate to 0.0 at phase=0, so starting
                        # there avoids any DC blocker startup transient.
                        v.phase = 0.0
                    else:
                        _phase_spread = (note * 3.883222) % (2.0 * math.pi)
                        v.phase = (v.phase + _phase_spread) % (2.0 * math.pi)
                    return
            # Voice stealing — three-tier strategy:
            #
            # Tier 1 (safe steal): releasing voice with envelope < 5%.
            #   Nearly silent — steal directly.  No ghost needed; artifact is inaudible.
            #
            # Tier 2 (ghost promotion): steal is unavoidable but tail is still audible.
            #   Copy the stolen voice's full state into an available ghost slot so its
            #   tail drains undisturbed.  Trigger the new note in the freed real slot
            #   with a clean filter state.  Ghost release is capped at _GHOST_RELEASE_CAP
            #   so the slot comes free quickly.
            #
            # Tier 3 (brutal steal): no ghost slot free.
            #   Same as the original behaviour — accept the glitch risk.  Only happens
            #   under extreme polyphony abuse (all real + all ghost slots occupied).

            # Priority metric: higher = more stealable.
            #   3 = releasing, not held, nearly silent (< 5%)   ← safe Tier 1
            #   2 = releasing, not held, still audible
            #   1 = releasing, still held
            #   0 = active
            #
            # Within tiers 0 and 1, use inverted envelope level as tie-breaker so
            # the quietest voice is always preferred over the oldest. This mirrors
            # the analog voice assigner comparator approach: a hardware comparator
            # monitors each voice's envelope CV and flags the lowest as available.
            # Stealing a nearly-silent voice causes no audible click; stealing a
            # loud active voice causes the artifact the user heard.
            def _steal_priority(v):
                quietest = -v.last_envelope_level   # lower amplitude → higher score
                if v.is_releasing and v.midi_note not in self.held_notes:
                    return (3, v.envelope_time) if v.last_envelope_level < 0.05 else (2, v.envelope_time)
                if v.is_releasing:
                    return (1, quietest)
                # A note only the pedal holds goes before a key that is still down
                if v.sustained and v.midi_note not in self.held_notes:
                    return (1, quietest)
                return (0, quietest)

            best_v = max(self.voices, key=_steal_priority)

            # Tier 1: tail is inaudible — steal directly (original fast path).
            steal_is_safe = (best_v.is_releasing
                             and best_v.midi_note not in self.held_notes
                             and best_v.last_envelope_level < 0.05)

            _got_ghost = False
            if not steal_is_safe:
                # Tier 2: try to promote the stolen voice to a ghost slot so its
                # tail completes without interruption.
                ghost_slot = next((g for g in self._ghost_voices if g.is_available()), None)
                if ghost_slot is not None:
                    _got_ghost = True
                    # Copy all continuous state from the real voice to the ghost slot.
                    # This preserves oscillator phase, filter memory, and envelope level
                    # so the tail sounds identical to what would have played naturally.
                    ghost_slot.midi_note          = best_v.midi_note
                    ghost_slot.base_frequency     = best_v.base_frequency
                    ghost_slot.frequency          = best_v.frequency
                    ghost_slot.phase              = best_v.phase
                    ghost_slot.phase2             = best_v.phase2
                    ghost_slot.sine_phase         = best_v.sine_phase
                    ghost_slot.note_active        = best_v.note_active
                    ghost_slot.is_releasing       = best_v.is_releasing
                    ghost_slot.envelope_time      = best_v.envelope_time
                    ghost_slot.release_start_level = best_v.release_start_level
                    ghost_slot.last_envelope_level = best_v.last_envelope_level
                    ghost_slot.velocity           = best_v.velocity
                    ghost_slot.velocity_current   = best_v.velocity_current
                    ghost_slot.velocity_target    = best_v.velocity_target
                    ghost_slot.release_velocity   = best_v.release_velocity
                    ghost_slot.ear_place          = best_v.ear_place
                    ghost_slot.ears.copy_from(best_v.ears)
                    ghost_slot.dc_blocker_x       = best_v.dc_blocker_x
                    ghost_slot.dc_blocker_y       = best_v.dc_blocker_y
                    ghost_slot.filter_state_ladder1 = list(best_v.filter_state_ladder1)
                    ghost_slot.filter_state_ladder2 = list(best_v.filter_state_ladder2)
                    ghost_slot.filter_state_svf1_lp = best_v.filter_state_svf1_lp
                    ghost_slot.filter_state_svf1_bp = best_v.filter_state_svf1_bp
                    ghost_slot.filter_state_svf2_lp = best_v.filter_state_svf2_lp
                    ghost_slot.filter_state_svf2_bp = best_v.filter_state_svf2_bp
                    ghost_slot.onset_samples      = best_v.onset_samples
                    ghost_slot.feg_time           = best_v.feg_time
                    ghost_slot.feg_is_releasing   = best_v.feg_is_releasing
                    ghost_slot.feg_release_start  = best_v.feg_release_start
                    ghost_slot.feg_release_level  = best_v.feg_release_level
                    ghost_slot._oversample_history[:]      = best_v._oversample_history
                    ghost_slot._oversample_history_r2[:]   = best_v._oversample_history_r2
                    ghost_slot._oversample_history_sine[:] = best_v._oversample_history_sine
                    # Capacitor simulation state (varicap, sustain leakage, waveshaper).
                    ghost_slot.cap_env            = best_v.cap_env
                    ghost_slot.sustain_cap        = best_v.sustain_cap
                    ghost_slot.cap_ws_state       = best_v.cap_ws_state
                    # Peak detector state (oscillator peak-to-peak, output limiter).
                    ghost_slot.osc_peak_pos       = best_v.osc_peak_pos
                    ghost_slot.osc_peak_neg       = best_v.osc_peak_neg
                    ghost_slot.out_peak           = best_v.out_peak
                    ghost_slot.out_gain_prev      = best_v.out_gain_prev
                    # Smoothed filter parameters (avoid click from sudden cutoff jump).
                    ghost_slot.smooth_fl_lpf       = best_v.smooth_fl_lpf
                    ghost_slot.smooth_fl_hpf       = best_v.smooth_fl_hpf
                    ghost_slot.smooth_resonance    = best_v.smooth_resonance
                    ghost_slot.smooth_hpf_resonance = best_v.smooth_hpf_resonance
                    if not self._IS_ARM:
                        # Delay-line state of the scipy filters (the real filter state in
                        # "fast" mode), the FEG cutoff smoother, piano-string partial
                        # phases and the noise colour filter. Without these the ghost tail
                        # restarts with a cold filter and zeroed partials.
                        # Arrays are copied: the real voice is re-triggered right after.
                        ghost_slot._arm_lpf_zi_r1 = None if best_v._arm_lpf_zi_r1 is None else best_v._arm_lpf_zi_r1.copy()
                        ghost_slot._arm_lpf_zi_r2 = None if best_v._arm_lpf_zi_r2 is None else best_v._arm_lpf_zi_r2.copy()
                        ghost_slot._arm_hpf_zi_r1 = None if best_v._arm_hpf_zi_r1 is None else best_v._arm_hpf_zi_r1.copy()
                        ghost_slot._arm_hpf_zi_r2 = None if best_v._arm_hpf_zi_r2 is None else best_v._arm_hpf_zi_r2.copy()
                        ghost_slot._arm_dcblock_zi = None if best_v._arm_dcblock_zi is None else best_v._arm_dcblock_zi.copy()
                        ghost_slot._arm_lpf_hist_r1 = None if best_v._arm_lpf_hist_r1 is None else best_v._arm_lpf_hist_r1.copy()
                        ghost_slot._arm_lpf_hist_r2 = None if best_v._arm_lpf_hist_r2 is None else best_v._arm_lpf_hist_r2.copy()
                        ghost_slot._arm_hpf_hist_r1 = None if best_v._arm_hpf_hist_r1 is None else best_v._arm_hpf_hist_r1.copy()
                        ghost_slot._arm_hpf_hist_r2 = None if best_v._arm_hpf_hist_r2 is None else best_v._arm_hpf_hist_r2.copy()
                        ghost_slot._noise_lp_zi = None if best_v._noise_lp_zi is None else best_v._noise_lp_zi.copy()
                        ghost_slot.feg_offset_smooth = best_v.feg_offset_smooth
                        ghost_slot.partial_phases[:] = best_v.partial_phases
                        ghost_slot.tine_time = best_v.tine_time
                        ghost_slot.tine_state = best_v.tine_state
                        ghost_slot.tine_offset = best_v.tine_offset
                        ghost_slot.tine_strike = best_v.tine_strike
                        ghost_slot.tine_shape = best_v.tine_shape
                        ghost_slot.tine_damped = best_v.tine_damped
                        ghost_slot.tine_knock = best_v.tine_knock
                        ghost_slot.string_phases[:] = best_v.string_phases
                        ghost_slot.board_rings = [list(r) for r in best_v.board_rings]
                        ghost_slot.damper_level = best_v.damper_level
                        ghost_slot.tine_knock_pos = best_v.tine_knock_pos
                        ghost_slot.drum_env = best_v.drum_env
                        ghost_slot.drum_sound = best_v.drum_sound
                        ghost_slot.drum_gain = best_v.drum_gain
                    # If the voice was still active (not yet releasing), put the ghost
                    # into release so it fades out naturally.
                    if ghost_slot.note_active and not ghost_slot.is_releasing:
                        ghost_slot.release(self.attack, self.decay, self.sustain, 1.0)
                    # Cap ghost release to _GHOST_RELEASE_CAP so the slot frees quickly.
                    ghost_slot.release_time_cap = self._GHOST_RELEASE_CAP
                    ghost_slot.is_ghost = True
                # Tier 3: no ghost available — fall through to brutal steal below.

            # Trigger the new note in the real voice slot.
            # Filter state handling: preserve warm filter and DC-blocker state across
            # the steal for all audible voices (Tier 2 ghost and Tier 3 brutal). The
            # filter re-tunes from the old pitch to the new pitch over a few ms —
            # smooth and inaudible. Zero-state cold-start (old Tier 2 behavior) produced
            # a resonance-ringing transient at steal_start_level amplitude = click.
            # Only Tier 1 (near-silent) gets a cold start, where it is inaudible.
            _is_brutal_steal = not steal_is_safe and not _got_ghost
            # Save filter and DC blocker state for all audible steals (Tier 2 and
            # Tier 3). trigger() always zeros these; restoring them prevents the
            # cold-start settling transient (resonance ringing from zero state) from
            # playing at steal_start_level amplitude — which was the remaining click
            # after the envelope-continuity fix. For Tier 1 (near-silent), zero-start
            # is inaudible so the save is skipped.
            if not steal_is_safe:
                _bv_sl1 = list(best_v.filter_state_ladder1)
                _bv_sl2 = list(best_v.filter_state_ladder2)
                _bv_svf1lp = best_v.filter_state_svf1_lp
                _bv_svf1bp = best_v.filter_state_svf1_bp
                _bv_svf2lp = best_v.filter_state_svf2_lp
                _bv_svf2bp = best_v.filter_state_svf2_bp
                _bv_dcx = best_v.dc_blocker_x
                _bv_dcy = best_v.dc_blocker_y
            best_v.trigger(note, freq, vel)
            best_v.source = source
            if not steal_is_safe:
                best_v.filter_state_ladder1 = _bv_sl1
                best_v.filter_state_ladder2 = _bv_sl2
                best_v.filter_state_svf1_lp = _bv_svf1lp
                best_v.filter_state_svf1_bp = _bv_svf1bp
                best_v.filter_state_svf2_lp = _bv_svf2lp
                best_v.filter_state_svf2_bp = _bv_svf2bp
                best_v.dc_blocker_x = _bv_dcx
                best_v.dc_blocker_y = _bv_dcy
            # Amplitude continuity fix: back-calculate envelope_time so the new attack
            # starts from steal_start_level rather than near-zero.  The 8ms CROSS
            # crossfade blends steal_start_level → new_attack[t=8ms]; with a slow attack
            # (e.g. 170ms) new_attack[8ms] is only ~5% of peak, so the envelope drops
            # sharply from steal_start_level → 5% in 8ms — audible as the same class of
            # click as MONO/UNISON release→steal.  By positioning envelope_time at the
            # attack phase point that produces steal_start_level amplitude, the transition
            # is a continuous slope with no step.  Same technique as MONO/UNISON Case A.
            if best_v.steal_start_level > 0.001:
                _v_int = max(0.001, self._velocity_level(best_v.velocity, self.vel_depth_current))
                _atk = max(0.001, self.attack_current)
                _lvl = best_v.steal_start_level
                _t_eq = _atk * _lvl / _v_int
                best_v.envelope_time = min(float(_t_eq), _atk * 0.9999)
                best_v.steal_start_level = 0.0  # CROSS crossfade replaced by envelope continuity
            best_v.onset_ms = onset_ms_for_note
            # Stolen voice was already past its onset period — skip the onset_ramp.
            # With steal_start_level cleared above, onset_ramp is the only fade-in
            # mechanism; setting onset_samples past the buffer skips it entirely so the
            # back-calculated envelope_time is the sole amplitude source.
            best_v.onset_samples = int(self.sample_rate * onset_ms_for_note / 1000.0) + 1

    def _release_note(self, note: int, velocity: float = 0.5, source: str = "keys"):
        if self.voice_type == "mono":
            # Last-note priority: if other notes are still held, resume the most recently pressed one.
            # held_notes is already updated (note removed) by the time this is called from the queue.
            remaining = [n for n in self._held_notes_ordered if n in self.held_notes]
            if remaining:
                # Only resume when the SOUNDING note was released. Releasing an older
                # held note must not retrigger the current one (that restarts its
                # envelope and filter sweep, heard as a dip while playing fast).
                # ARM keeps the original behaviour.
                if self._IS_ARM or note == self.voices[self.mono_voice_index].midi_note:
                    resume_note = remaining[-1]
                    resume_vel = self._held_notes_vel.get(resume_note, velocity)
                    self._trigger_note(resume_note, resume_vel)
            else:
                mono_v = self.voices[self.mono_voice_index]
                if mono_v.note_active:
                    mono_v.release(self.attack, self.decay, self.sustain, 1.0, velocity)
                    mono_v.feg_release_level = self._feg_level_snapshot(mono_v)
                    mono_v.feg_is_releasing = True
                    mono_v.feg_release_start = mono_v.feg_time
        elif self.voice_type == "unison":
            # Last-note priority for unison: same logic but all 8 detuned voices.
            remaining = [n for n in self._held_notes_ordered if n in self.held_notes]
            if remaining:
                # Same rule as MONO: only the sounding note's release resumes an older one.
                if self._IS_ARM or note == self.voices[0].midi_note:
                    resume_note = remaining[-1]
                    resume_vel = self._held_notes_vel.get(resume_note, velocity)
                    self._trigger_note(resume_note, resume_vel)
            else:
                for v in self.voices:
                    if v.note_active:
                        v.release(self.attack, self.decay, self.sustain, 1.0, velocity)
                        v.feg_release_level = self._feg_level_snapshot(v)
                        v.feg_is_releasing = True
                        v.feg_release_start = v.feg_time
        else:
            for v in self.voices:
                # Only the voice its own source started: the loop letting go of a
                # pitch must not silence the same key held by hand, nor the reverse
                if (v.midi_note == note and v.note_active
                        and (self._IS_ARM or v.source == source)):
                    if self._pedal_holds():
                        v.sustained = True
                        continue
                    v.release(self.attack, self.decay, self.sustain, 1.0, velocity)
                    v.feg_release_level = self._feg_level_snapshot(v)
                    v.feg_is_releasing = True
                    v.feg_release_start = v.feg_time

    # What a voice keeps when its own note is struck again while it sounds
    _RESTRIKE_KEEPS = (
        "filter_state_ladder1", "filter_state_ladder2",
        "filter_state_svf1_lp", "filter_state_svf1_bp",
        "filter_state_svf2_lp", "filter_state_svf2_bp",
        "dc_blocker_x", "dc_blocker_y",
        "_arm_lpf_zi_r1", "_arm_lpf_zi_r2", "_arm_hpf_zi_r1", "_arm_hpf_zi_r2",
        "_arm_dcblock_zi", "_arm_lpf_hist_r1", "_arm_lpf_hist_r2",
        "_arm_hpf_hist_r1", "_arm_hpf_hist_r2", "_noise_lp_zi",
        "cap_env", "cap_ws_state", "osc_peak_pos", "osc_peak_neg", "out_peak",
    )

    def _strike_sounding_voice(self, v, note: int, freq: float, vel: float,
                               onset_ms: float) -> None:
        """Strike a POLY note again on the voice that is still sounding it.

        The pitch is the same, so the filter and DC memory stay valid and are
        kept; the new attack starts from the level the note had reached and the
        fade-in is skipped. Resetting either would step the waveform.
        """
        kept = {}
        for name in self._RESTRIKE_KEEPS:
            value = getattr(v, name)
            kept[name] = value.copy() if hasattr(value, "copy") else value
        level = v.last_envelope_level
        v.trigger(note, freq, vel)
        for name, value in kept.items():
            setattr(v, name, value)
        _v_int = max(0.001, self._velocity_level(v.velocity, self.vel_depth_current))
        _atk = max(0.001, self.attack_current)
        v.envelope_time = min(float(_atk * level / _v_int), _atk * 0.9999)
        v.steal_start_level = 0.0
        v.onset_ms = onset_ms
        v.onset_samples = int(self.sample_rate * onset_ms / 1000.0) + 1

    def _schedule_looper_clicks(self, frame_count: int) -> None:
        """Start a soft click on every beat in this buffer while armed or recording.

        Armed, the beats count from the moment of arming; recording, they count
        from the first note, which the loop starts on. Desktop only.
        """
        looper = self._looper
        state = looper.state
        if state == looper.STATE_ARMED:
            if self._looper_click_state != looper.STATE_ARMED:
                self._looper_armed_samples = 0
            start = self._looper_armed_samples
            self._looper_armed_samples += frame_count
        elif state == looper.STATE_RECORDING:
            start = looper.playback_pos
        else:
            start = None
        self._looper_click_state = state
        if start is None:
            return
        beat = 60.0 / max(self.arp_bpm, 1.0) * self.sample_rate
        # Beats are rounded to the nearest sample, so start from the one that rounds here
        k = math.ceil((start - 0.5) / beat)
        while True:
            at = int(round(k * beat))
            if at >= start + frame_count:
                break
            self._start_looper_click(at - start, k % looper.beats_per_bar == 0)
            k += 1

    def _start_looper_click(self, offset: int, accent: bool) -> None:
        """Start one click offset samples into the coming buffer."""
        self._looper_clicks.append([self._looper_click_bufs[1 if accent else 0], -offset])

    def _mix_looper_clicks(self, out_l: np.ndarray, out_r: np.ndarray, frame_count: int) -> None:
        """Add the sounding clicks to the output; a negative read position is a delay."""
        for click in self._looper_clicks:
            buf, pos = click
            first = max(0, -pos)
            src = max(0, pos)
            n = min(frame_count - first, len(buf) - src)
            if n > 0:
                out_l[first:first + n] += buf[src:src + n]
                out_r[first:first + n] += buf[src:src + n]
            click[1] = pos + frame_count
        self._looper_clicks = [c for c in self._looper_clicks if c[1] < len(c[0])]

    def _chorus_tap_delays(self, phases: np.ndarray, depth_ramp: np.ndarray,
                           rate: float) -> tuple:
        """Delays in samples of one chorus tap, for the left and the right channel.

        The delay rises from the centre and falls back, never below it, so the
        sweep never stops against a floor. The right channel sweeps against the
        left, as in analogue stereo choruses, which gives width while their sum
        stays a plain chorus. The sweep is kept slow enough that the tap never
        reads backwards in time.
        """
        centre = self._CHORUS_CENTRE_S * self.sample_rate
        sweep = min(self._CHORUS_SWEEP_S * self.sample_rate,
                    float(self.sample_rate) / (np.pi * max(0.01, float(rate))))
        lift = (0.5 * sweep) * depth_ramp
        left = np.sin(phases) * lift
        right = np.sin(phases + self._CHORUS_RIGHT_PHASE) * lift
        return ((centre + lift + left).astype(np.float32),
                (centre + lift + right).astype(np.float32))

    def _publish_looper_state(self) -> None:
        """Write the looper's state where the screen reads it.

        Layout (bytes 8204+ of the shared block, after the waveform buffer):
          8204: state byte  0=stopped 1=recording 2=playing 3=overdubbing 4=armed
          8205: current_bar (uint8, 0-based)
          8206: total_bars  (uint8)
          8207: current_beat (uint8)
          8209: quantize on (uint8, 1) or off (0)
        """
        _ls = self._looper
        _lstate = {
            _ls.STATE_STOPPED: 0, _ls.STATE_RECORDING: 1,
            _ls.STATE_PLAYING: 2, _ls.STATE_OVERDUBBING: 3,
            _ls.STATE_ARMED: 4,
        }.get(_ls.state, 0)
        struct.pack_into('BBBB', self._level_shm.buf, 8204,
                         _lstate,
                         min(_ls.current_bar, 255),
                         min(_ls.total_bars,  255),
                         min(_ls.current_beat, 255))
        struct.pack_into('B', self._level_shm.buf, 8209, 1 if _ls.quantize else 0)

    def _release_looper_notes(self) -> None:
        """Let go of the notes the loop started and has not yet ended (desktop).

        Stopping, clearing or rewinding the loop would otherwise leave them on;
        notes played by hand are not touched.
        """
        if self._IS_ARM:
            return
        for note in list(self._looper_sounding):
            self._release_note(note, 0.0, source="loop")
        self._looper_sounding.clear()

    def _finish_mute_ramp(self) -> None:
        """Act at the bottom of a fade-out: what follows depends on what armed it."""
        if self._pending_all_notes_off:
            # Mode-switch path: silence all voices at the bottom of the
            # fade, then stop. No fade-in — new mode starts from silence.
            self._looper_sounding.clear()
            for v in self.voices:
                v.reset()
            for g in self._ghost_voices:
                g.reset()
            self._arp_held_notes.clear(); self._arp_sequence.clear()
            self._arp_note_playing = None; self._arp_sample_counter = 0
            self._fx_tail_samples = 0
            self._pending_all_notes_off = False
        elif self._pending_preset_params is not None:
            # Preset crossfade path: put active voices into capped release
            # instead of hard-resetting them.  They continue to decay with
            # their current envelope state while the new preset takes effect,
            # creating a natural morph rather than an abrupt cutoff.
            # release_time_cap limits any tail to at most 200ms so long-release
            # presets don't overlap the new sound for too long.
            _MORPH_RELEASE_CAP = 0.2
            for v in self.voices:
                if v.note_active or v.is_releasing:
                    if v.note_active:
                        v.is_releasing        = True
                        v.note_active         = False
                        v.release_start_level = (v.last_envelope_level
                                                 if v.last_envelope_level > 0.0001
                                                 else 0.0)
                        v.envelope_time       = 0.0
                    v.release_time_cap = _MORPH_RELEASE_CAP
                    # Put the FEG into release so the filter sweep also
                    # decays instead of snapping to the new cutoff mid-tail.
                    if not v.feg_is_releasing:
                        v.feg_is_releasing  = True
                        v.feg_release_start = v.feg_time
                        v.feg_release_level = self._feg_level_snapshot(v)
                else:
                    v.reset()  # idle voices get a clean reset
            for g in self._ghost_voices:
                g.reset()
            self._arp_held_notes.clear(); self._arp_sequence.clear()
            self._arp_note_playing = None; self._arp_sample_counter = 0
            self._fx_tail_samples = 0
            # Reset LFO prev-trackers so the first fade-in buffer uses
            # neutral (1.0) values and doesn't inherit a stale LFO step.
            self._vca_lfo_prev = 1.0
            self._vcf_lfo_prev = 1.0
            # Re-queue params as a param_update so _process_midi_events
            # applies them at the top of the next buffer, exactly as if
            # the UI had called update_parameters() directly.
            self.midi_event_queue.put({
                'type': 'param_update',
                'params': self._pending_preset_params,
            })
            self._pending_preset_params = None
            self._mute_ramp_fadein = self._PRESET_RAMP_LEN  # arm cosine fade-in
        else:
            self._mute_ramp_fadein = self._mute_ramp_total  # arm matching fade-in

    def _pedal_holds(self) -> bool:
        """True when the sustain pedal keeps let-go keys sounding.

        It acts on POLY only: MONO and UNISON go back to the previous key, and
        the arpeggiator plays its own note lengths. The ARM build has no pedal.
        """
        return (self.sustain_pedal and self.voice_type == "poly"
                and not self.arp_enabled and not self._IS_ARM)

    def _set_sustain_pedal(self, down: bool) -> None:
        """Press or lift the pedal; lifting it releases the notes it was holding."""
        if self._IS_ARM:
            return
        self.sustain_pedal = bool(down)
        if self.sustain_pedal:
            return
        for v in self.voices:
            if v.sustained and v.note_active and v.midi_note not in self.held_notes:
                # The pedal, not a key, lets go: no key speed is known
                v.release(self.attack, self.decay, self.sustain, 1.0, 0.0)
                v.feg_release_level = self._feg_level_snapshot(v)
                v.feg_is_releasing = True
                v.feg_release_start = v.feg_time
            v.sustained = False

    def _audio_callback(self, outdata, frame_count, time, status):
        stored = {}   # settings the tine waveform replaces while this buffer is made
        try:
            # Count driver-level underruns/overruns without printing. print()
            # from the audio thread grabs the GIL and can itself cause more xruns.
            if status and self._IS_ARM:
                self._arm_xrun_count += 1

            # ARM timing probe: sample every 500 callbacks (~23 s at 2048/44100).
            # Probing every call adds measurable overhead; sparse sampling is enough
            # to track whether the engine is staying within budget.
            _arm_probe = False
            if self._IS_ARM:
                self._arm_cb_count += 1
                if self._arm_cb_count % 500 == 0:
                    _arm_probe = True
                    _cb_t0 = self._perf_counter()

            _load_t0 = self._load_clock() if not self._IS_ARM else 0.0

            # Output initial silence for ~50ms after startup to avoid filter transients
            if self._startup_silence_samples > 0:
                outdata.fill(0)
                self._startup_silence_samples -= frame_count
                return

            self._process_midi_events()
            stored = self._swap_settings(self._tine_overrides())
            self._update_voice_frequencies()
            if abs(self.amp_level_current - self.amp_level_target) > 0.0001:
                self.amp_level_current = self.amp_level_current * self.amp_smoothing + self.amp_level_target * (1.0 - self.amp_smoothing)
            else: self.amp_level_current = self.amp_level_target
            if abs(self.master_volume - self.master_volume_target) > 0.001:
                self.master_volume = self.master_volume * 0.9 + self.master_volume_target * 0.1
            else: self.master_volume = self.master_volume_target

            # --- Per-buffer parameter smoothing: cutoff, resonance, and related params ---
            # Eliminates clicks from hard parameter step-changes mid-playback.
            if abs(self.cutoff_current - self.cutoff_target) > 0.5:
                self.cutoff_current = (self.cutoff_current * self.cutoff_smoothing
                                       + self.cutoff_target * (1.0 - self.cutoff_smoothing))
            else:
                self.cutoff_current = self.cutoff_target
            if abs(self.resonance_current - self.resonance_target) > 0.001:
                self.resonance_current = (self.resonance_current * self.resonance_smoothing
                                          + self.resonance_target * (1.0 - self.resonance_smoothing))
            else:
                self.resonance_current = self.resonance_target
            if abs(self.noise_level_current - self.noise_level_target) > 0.001:
                self.noise_level_current = (self.noise_level_current * self.noise_level_smoothing
                                            + self.noise_level_target * (1.0 - self.noise_level_smoothing))
            else:
                self.noise_level_current = self.noise_level_target
            if abs(self.key_tracking_current - self.key_tracking_target) > 0.001:
                self.key_tracking_current = (self.key_tracking_current * self.key_tracking_smoothing
                                             + self.key_tracking_target * (1.0 - self.key_tracking_smoothing))
            else:
                self.key_tracking_current = self.key_tracking_target
            if abs(self.vel_depth_current - self.vel_depth_target) > 0.001:
                self.vel_depth_current = (self.vel_depth_current * self.vel_depth_smoothing
                                          + self.vel_depth_target * (1.0 - self.vel_depth_smoothing))
            else:
                self.vel_depth_current = self.vel_depth_target
            if abs(self.hpf_cutoff_current - self.hpf_cutoff_target) > 0.5:
                self.hpf_cutoff_current = (self.hpf_cutoff_current * self.hpf_cutoff_smoothing
                                           + self.hpf_cutoff_target * (1.0 - self.hpf_cutoff_smoothing))
            else:
                self.hpf_cutoff_current = self.hpf_cutoff_target
            if abs(self.hpf_resonance_current - self.hpf_resonance_target) > 0.001:
                self.hpf_resonance_current = (self.hpf_resonance_current * self.hpf_resonance_smoothing
                                              + self.hpf_resonance_target * (1.0 - self.hpf_resonance_smoothing))
            else:
                self.hpf_resonance_current = self.hpf_resonance_target
            # FEG amount smoothing: prevents audible clicks when the knob is turned
            # mid-note while the filter EG is active.  Same pattern as cutoff/resonance.
            if abs(self.feg_amount_current - self.feg_amount_target) > 0.001:
                self.feg_amount_current = (self.feg_amount_current * self.feg_amount_smoothing
                                           + self.feg_amount_target * (1.0 - self.feg_amount_smoothing))
            else:
                self.feg_amount_current = self.feg_amount_target
            # Drive is a character knob — no smoothing needed.  Instant update
            # means the user hears the effect the moment they change the value.
            self.filter_drive_current = self.filter_drive_target
            # AMP EG param smoothing: prevents zipper noise when knobs are turned
            # mid-note.  Sustain is the most sensitive (direct amplitude multiplier
            # during hold phase); attack/decay/release affect the envelope shape
            # and can cause discontinuities when changed mid-phase.
            _k = self._eg_smooth_k
            _ik = 1.0 - _k
            if abs(self.attack_current  - self.attack_target)  > 0.0001:
                self.attack_current  = self.attack_current  * _k + self.attack_target  * _ik
            else:
                self.attack_current  = self.attack_target
            if abs(self.decay_current   - self.decay_target)   > 0.0001:
                self.decay_current   = self.decay_current   * _k + self.decay_target   * _ik
            else:
                self.decay_current   = self.decay_target
            if abs(self.sustain_current - self.sustain_target) > 0.0001:
                self.sustain_current = self.sustain_current * _k + self.sustain_target * _ik
            else:
                self.sustain_current = self.sustain_target
            if abs(self.release_current - self.release_target) > 0.0001:
                self.release_current = self.release_current * _k + self.release_target * _ik
            else:
                self.release_current = self.release_target
            # Keep the raw attributes in sync so existing code that reads self.attack
            # etc. (e.g. note_on, release(), preset snapshot) always sees the intended
            # target value, not the smoothed current value.
            self.attack  = self.attack_target
            self.decay   = self.decay_target
            self.sustain = self.sustain_target
            self.release = self.release_target
            # partial_decay: gentle smoothing so sweeping the knob during a held
            # piano_string note does not cause an abrupt timbre jump.
            if abs(self.partial_decay_current - self.partial_decay_target) > 0.001:
                self.partial_decay_current = (
                    self.partial_decay_current * self.partial_decay_smoothing
                    + self.partial_decay_target * (1.0 - self.partial_decay_smoothing))
            else:
                self.partial_decay_current = self.partial_decay_target

            # ── LFO (shape-aware, single depth + target routing) ────────────
            lfo_phase_prev = self.lfo_phase
            lfo_phase_inc  = 2.0 * np.pi * self.lfo_freq * frame_count / self.sample_rate
            self.lfo_phase = (self.lfo_phase + lfo_phase_inc) % (2.0 * np.pi)
            if self.lfo_shape == "triangle":
                t_norm = lfo_phase_prev / (2.0 * np.pi)
                lfo_val = float(4.0 * abs(t_norm - 0.5) - 1.0)
            elif self.lfo_shape == "square":
                lfo_val = 1.0 if lfo_phase_prev < np.pi else -1.0
            elif self.lfo_shape == "sample_hold":
                # Phase wrap signals a new S&H period — sample a new random value.
                # Safe check: if prev > current the modulo wrapped (lfo_freq is
                # capped well below a full cycle per buffer so double-wrap can't happen).
                if lfo_phase_prev > self.lfo_phase:
                    self._lfo_sh_value = _rnd.uniform(-1.0, 1.0)
                lfo_val = self._lfo_sh_value
            else:  # "sine" (default)
                lfo_val = float(np.sin(lfo_phase_prev))
            # Route lfo_depth to the correct destination(s); legacy per-dest mods
            # (lfo_vco_mod / lfo_vcf_mod / lfo_vca_mod) are retained for backward
            # compat with old presets — new UI only writes lfo_depth + lfo_target.
            d = float(self.lfo_depth)
            if self.lfo_target == "vco":
                vco_mod, vcf_mod, vca_mod = d, 0.0, 0.0
            elif self.lfo_target == "vcf":
                vco_mod, vcf_mod, vca_mod = 0.0, d, 0.0
            elif self.lfo_target == "vca":
                vco_mod, vcf_mod, vca_mod = 0.0, 0.0, d
            else:  # "all"
                vco_mod = vcf_mod = vca_mod = d
            # Also blend in any legacy per-dest mods from old presets/API callers
            vco_lfo = 1.0 + lfo_val * (vco_mod + self.lfo_vco_mod) * 0.05
            vcf_lfo = 1.0 + lfo_val * (vcf_mod + self.lfo_vcf_mod) * 0.5
            vca_lfo = 1.0 + lfo_val * (vca_mod + self.lfo_vca_mod) * 0.3

            # Use pre-allocated buffers — fill with zeros in-place (no malloc)
            mixed_l = self._cb_mixed_l[:frame_count]
            mixed_r = self._cb_mixed_r[:frame_count]
            mixed_l.fill(0.0)
            bass_bus = self._cb_bass_bus[:frame_count]
            bass_bus.fill(0.0)
            mixed_r.fill(0.0)

            # ── Arpeggiator clock (audio-thread driven, sample-accurate) ────
            # The counter advances by frame_count each buffer; when it reaches
            # a step boundary we trigger the next note in the sequence and
            # release the previous one at the gate boundary.  The remainder is
            # carried over so the beat grid drifts by at most 1 sample over
            # any number of steps (no cumulative phase error from integer
            # rounding).
            if self.arp_enabled and self._arp_sequence:
                self._arp_sample_counter += frame_count
                # Gate-off: release the playing note once the gate window expires.
                # Known edge case: if gate_samples ≈ step_samples (gate ≈ 100%),
                # gate-off and step-trigger can fire in the same buffer.  This is
                # extremely rare at normal gate values and not worth the complexity
                # of a fix — the release transient is masked by the new note's attack.
                if (self._arp_note_playing is not None
                        and self._arp_sample_counter > self._arp_gate_samples):
                    self._release_note(self._arp_note_playing)
                    self._arp_note_playing = None
                # Step: fire the next note when a full step has elapsed
                if self._arp_sample_counter >= self._arp_step_samples:
                    # Carry the remainder so timing stays phase-accurate
                    self._arp_sample_counter -= self._arp_step_samples
                    idx  = self._arp_next_index()
                    note = self._arp_sequence[idx]
                    self._trigger_note(note, 1.0)
                    self._arp_note_playing = note

            # ── MIDI Looper playback ─────────────────────────────────────────
            # process_buffer advances the loop position and returns any events
            # whose sample offset falls within this buffer. Events are fired
            # exactly like incoming MIDI — _trigger_note / _release_note — so
            # the looped notes go through the same voice allocation and DSP path.
            if not self._IS_ARM:
                self._schedule_looper_clicks(frame_count)
            _looper_events = self._looper.process_buffer(frame_count, self.arp_bpm)
            for (_lev_offset, _lev_e) in _looper_events:
                if _lev_e['type'] == 'note_on':
                    self._trigger_note(_lev_e['note'], _lev_e['velocity'], source="loop")
                    self._looper_sounding[_lev_e['note']] = (
                        self._looper_sounding.get(_lev_e['note'], 0) + 1)
                    # Publish note event to the looper note ring so the visualizer
                    # subprocess can update held_notes / planet / asteroid / COF visuals.
                    if self._level_shm is not None:
                        try:
                            _lnr_slot = self._looper_note_wptr % 16
                            struct.pack_into('BBBx', self._level_shm.buf,
                                            8212 + _lnr_slot * 4,
                                            _lev_e['note'] & 0xFF, int(_lev_e['velocity'] * 127) & 0xFF, 0)
                            self._looper_note_wptr = (self._looper_note_wptr + 1) & 0xFF
                            struct.pack_into('B', self._level_shm.buf, 8208, self._looper_note_wptr)
                        except Exception:
                            pass
                elif _lev_e['type'] == 'note_off':
                    self._release_note(_lev_e['note'], _lev_e.get('velocity', 0.5), source="loop")
                    _left = self._looper_sounding.get(_lev_e['note'], 0) - 1
                    if _left > 0:
                        self._looper_sounding[_lev_e['note']] = _left
                    else:
                        self._looper_sounding.pop(_lev_e['note'], None)
                    if self._level_shm is not None:
                        try:
                            _lnr_slot = self._looper_note_wptr % 16
                            struct.pack_into('BBBx', self._level_shm.buf,
                                            8212 + _lnr_slot * 4,
                                            _lev_e['note'] & 0xFF, 0, 1)
                            self._looper_note_wptr = (self._looper_note_wptr + 1) & 0xFF
                            struct.pack_into('B', self._level_shm.buf, 8208, self._looper_note_wptr)
                        except Exception:
                            pass

            # ── Drum sequencer clock (desktop) ───────────────────────────────
            # Runs here so drum hits land on their exact sample, whatever the UI is
            # doing. It sits before the voice count so new hits sound in this buffer.
            if not self._IS_ARM:
                for _offset, _step, _hits in self._drum_clock.advance(frame_count, self.sample_rate):
                    for _note, _velocity, _params in _hits:
                        self._trigger_drum_voice(_note, _velocity / 127.0, _params, _offset)
                if self._level_shm is not None and len(self._level_shm.buf) >= 8288:
                    struct.pack_into('III', self._level_shm.buf, 8276,
                                     *self.get_drum_clock_position(),
                                     self.get_drum_clock_fill_state())

            # Reclaim ghost slots that have finished their release tail.
            # A ghost voice that becomes available (envelope fully decayed) is reset
            # to a clean state so its slot is ready for the next promotion.
            for g in self._ghost_voices:
                if g.is_ghost and g.is_available():
                    g.reset()

            # Pre-count active voices BEFORE mixing so master_gain_target is
            # updated from the correct count and gain_ramp covers the full
            # transition in this buffer rather than lagging one buffer behind.
            # Ghost voices are intentionally excluded: they drain release tails but
            # must not inflate the gain denominator (they already output at 0.7×).
            active_count = sum(1 for v in self.voices if v.note_active or v.is_releasing)

            # Arm crossfade when voices just went silent this buffer.
            # Without this, the last non-zero sample of a release sits in
            # _last_output_L/R but _transition_xf_remaining is 0, so the
            # next buffer's first sample jumps from that level to 0 — a hard
            # click at the tail end of every note.  Setting the crossfade here
            # blends the last output toward zero over the first 48 samples of
            # the now-silent buffer, making the tail inaudible.
            # Desktop: arm it only on the buffer where the voices FIRST go silent. While a
            # delay or chorus tail is still playing, re-arming it every buffer blended each
            # buffer's real signal with the held last sample (an amplitude ramp at buffer rate).
            if active_count == 0 and self._last_output_L != 0.0:
                if self._IS_ARM or self._had_active_voices:
                    self._transition_xf_remaining = self._TRANSITION_XF_SAMPLES
            if not self._IS_ARM:
                self._had_active_voices = active_count > 0

            # Compute gain target from the pre-counted voice count and update
            # the smoothed current value BEFORE capturing gain_prev so the ramp
            # goes from last buffer's end to this buffer's correct target.
            if active_count == 0:
                # Decay master_gain smoothly back toward 1.0 rather than snapping
                # it instantly. This prevents a gain step-jump on the next note_on
                # that arrives after a short silence (previously gain was hard-reset
                # to 1.0, so the first buffer of the new note always started too loud).
                self.master_gain_target = 1.0
                self.master_gain_current = self.master_gain_current * 0.90 + 1.0 * 0.10

                # FX tail drain: if Delay or Chorus are active and their ring buffers
                # still contain audible wet content, we must NOT early-return here.
                # Returning silence at this point would cut off the delay/chorus tails
                # even though the ring buffers still hold the echo/reverb signal.
                # Instead we fall through with mixed_l/mixed_r = zero — the voice loop
                # below produces nothing, but the Chorus and Delay DSP blocks will read
                # from their ring buffers and output the remaining wet tails naturally.
                # _fx_tail_samples is set to a generous ceiling whenever a voice is
                # triggered (in _trigger_note) and decremented here while draining so
                # the callback returns to silence naturally once the tail expires.
                if (self._fx_tail_samples <= 0 and self._metro_click_buf is None
                        and not (self._piano_body is not None and self._piano_body.awake)
                        and not (self._piano_seat is not None and self._piano_seat.awake)
                        and not self._sample_player.active and not self._looper_clicks):
                    if not self._IS_ARM and self._level_shm is not None:
                        # The screen reads the looper from here, so it must not
                        # stop changing while nothing sounds
                        self._publish_looper_state()
                    if not self._IS_ARM and self._mute_ramp_remaining > 0:
                        # Nothing is sounding, so a waiting fade has nothing to fade.
                        # Finish it now: left waiting, it would fade out and cut the
                        # next note, and a preset change would not apply until then.
                        self._mute_ramp_remaining = 0
                        self._finish_mute_ramp()
                        self._mute_ramp_fadein = 0
                    outdata.fill(0)
                    return
                self._fx_tail_samples = max(0, self._fx_tail_samples - frame_count)
                # Fall through: voices produce silence, FX blocks drain their buffers.

            # MONO voice count is always treated as 1 for gain purposes: during a
            # note dissolve two voices are briefly active (outgoing release + incoming
            # attack), but their combined amplitude is approximately constant so no
            # gain compensation is needed.  Applying 1/sqrt(2) here would cause an
            # audible volume dip in the middle of every MONO note transition.
            # UNISON mode also uses fixed gain=1.0: all 8 voices are always active
            # and already normalized by per-voice scaling (mix_scale = 1/num_voices).
            # Applying gain_ramp here would cause double attenuation (per-voice 1/8 × gain 0.354).
            #
            # For POLY, count only actively-playing (non-releasing) voices.
            # Including releasing voices in the count causes a gain snap-down on every
            # note onset in melodic play: the release tail of the previous note briefly
            # overlaps the new note onset (active_count=2), instantly dropping gain to
            # 1/sqrt(2), then the tail finishes and gain slowly recovers over ~220ms —
            # producing a visible and audible volume bump on each note.
            # Releasing voices are already decaying naturally via their envelope; they
            # don't need additional gain compensation.
            if self.voice_type == "poly" and not self._IS_ARM:
                self._apply_voice_budget()
            playing_count = sum(1 for v in self.voices if v.note_active)
            gain_count = 1 if self.voice_type in ("mono", "unison") else max(playing_count, 1)
            if self.voice_type == "poly" and not self._IS_ARM:
                # Releasing tails still add to the mix. Count each by its energy (level
                # squared) so many fast notes with long releases cannot pile up unnormalised
                # and overdrive the master stage, while a single fading tail barely moves
                # the gain at the next note onset.
                gain_count = max(1.0, playing_count + sum(
                    float(v.last_envelope_level) ** 2 for v in self.voices
                    if v.is_releasing and not v.note_active))
            self.master_gain_target = 1.0 / np.sqrt(gain_count) if gain_count > 1 else 1.0
            # Snapshot gain AFTER the target is known but BEFORE smoothing,
            # so gain_ramp interpolates from the previous buffer's settled value
            # to the new smoothed value — a true per-sample continuous transition.
            gain_prev = self.master_gain_current
            # Asymmetric smoothing: when voices join, gain must drop immediately to
            # prevent the mixed signal from overdriving tanh during the attack transient.
            # When voices release, gain rises slowly to avoid a sudden loudness jump.
            # This mirrors the compressor attack/release pattern: fast attack, slow release.
            if self.master_gain_target < self.master_gain_current:
                # More voices joined — snap gain down to target this buffer.
                self.master_gain_current = self.master_gain_target
            else:
                # Voices releasing — smooth gain up slowly (~20 buffers ≈ 220 ms).
                self.master_gain_current = self.master_gain_current * 0.95 + self.master_gain_target * 0.05
            # Per-sample gain ramp: eliminates the buffer-boundary step discontinuity
            # that caused clicks when active_count changed between buffers.
            # Built from pre-allocated buffers — no malloc in the hot path.
            gain_ramp = self._cb_gain_ramp[:frame_count]
            _gr_step = (self.master_gain_current - gain_prev) / max(1, frame_count - 1)
            np.multiply(self._cb_indices[:frame_count], _gr_step, out=gain_ramp)
            gain_ramp += gain_prev

            # Fill the shared thermal noise buffer once per callback.
            # All voices read the same buffer — avoids per-voice heap allocation
            # and uses a dedicated RNG instead of numpy's global random state.
            # Resonance-adaptive amplitude: at high resonance the filter's resonant
            # peak amplifies broadband noise significantly.  For sine/pure_sine this
            # is especially audible because there are no harmonics to mask the ring
            # at the cutoff frequency.  Scale noise down with resonance so the peak
            # has less to amplify.  At res=0.0: full 1e-5; at res=1.0: ~8% (8e-7).
            _tn_buf = self._thermal_noise_buf[:frame_count]
            self._thermal_rng.standard_normal(frame_count, dtype=np.float32, out=_tn_buf)
            _res_noise_scale = max(np.float32(0.08),
                                   np.float32(1.0) - self.resonance_current * np.float32(0.92))
            _tn_buf *= self._THERMAL_AMP * _res_noise_scale

            for vi, v in enumerate(self.voices):
                if v.note_active or v.is_releasing:
                    # Smooth velocity to prevent attack peaks when notes change
                    if abs(v.velocity_current - v.velocity_target) > 0.001:
                        v.velocity_current = (v.velocity_current * self.velocity_smoothing
                                            + v.velocity_target * (1.0 - self.velocity_smoothing))
                    else:
                        v.velocity_current = v.velocity_target
                    v.velocity = v.velocity_current  # Update the velocity used in envelope/filter calculations

                    # A drum voice is rendered with its own settings and ignores the synth LFO
                    is_drum = v.drum_sound is not None
                    drum_gain = v.drum_gain
                    synth_settings = self._swap_settings(v.drum_sound) if is_drum else None

                    p1_s, p2_s = v.phase, v.phase2

                    # Portamento glide: smoothly interpolate v.frequency from the
                    # source pitch toward base_frequency using exponential (log-linear)
                    # interpolation.  Equal-tempered intervals all take the same time
                    # regardless of size.  Updating v.frequency (not just f1) ensures
                    # the key-tracking filter cutoff also glides in sync, eliminating
                    # the abrupt coefficient jump that causes resonance spikes on note changes.
                    if v._glide_from_freq > 0.0 and v.base_frequency:
                        _glide_dur = max(1, int(self.portamento_time * self.sample_rate))
                        _t = min(1.0, v._glide_elapsed / _glide_dur)
                        # Exponential interpolation in frequency space = linear in semitones
                        v.frequency = v._glide_from_freq * (v.base_frequency / v._glide_from_freq) ** _t
                        v._glide_elapsed += frame_count
                        if v._glide_elapsed >= _glide_dur:
                            v._glide_from_freq = 0.0
                            v.frequency = v.base_frequency

                    f1 = v.frequency * (1.0 if is_drum else vco_lfo) if v.frequency else 440.0
                    if self.octave_enabled and self.octave != 0: f1 *= (2.0 ** self.octave)

                    if self.waveform == "piano_string":
                        # Additive inharmonic synthesis — partials are explicitly
                        # band-limited (all f_n < Nyquist by construction), so the
                        # 4× FIR oversampling stage is unnecessary and is skipped.
                        # _generate_piano_string updates voice.partial_phases in place.
                        if self._IS_ARM:
                            s1 = self._generate_piano_string(
                                v, frame_count, self.partial_decay_current)
                            v.phase = float(v.partial_phases[0])
                        else:
                            s1 = self._generate_struck_strings(v, f1, frame_count)
                            v.phase = float(v.string_phases[0])
                        # (v.phase is kept in sync so any crossfade / transition logic
                        # that reads it doesn't see a stale value.)
                    elif self.waveform == "tine":
                        # Its harmonics are limited by construction, so it is made at the
                        # output rate; the factor is for the sine sub-oscillator below
                        oversample_factor = self.OVERSAMPLE_FACTOR if self.ENABLE_OVERSAMPLING else 1
                        s1 = self._generate_tine(v, f1, frame_count, self.partial_decay_current)
                        v.phase = float(v.partial_phases[0])
                    else:
                        # Generate primary oscillator with optional 2× oversampling.
                        # Sine and pure_sine are already bandlimited (no harmonics above
                        # the fundamental), so oversampling provides no benefit and the
                        # FIR downsampler's warm-up from zero history produces a transient
                        # that is audible as a click on pure tones.  Skip oversampling for
                        # these waveforms regardless of the engine-level setting.
                        _is_sine_waveform = self.waveform in ("sine", "pure_sine")
                        oversample_factor = (1 if _is_sine_waveform
                                             else (self.OVERSAMPLE_FACTOR if self.ENABLE_OVERSAMPLING else 1))
                        s1, v.phase = self._generate_waveform(
                            self.waveform, f1, frame_count, p1_s,
                            oversample_factor=oversample_factor,
                            _out=v._v_osc_buf, _phases=v._v_phase_arr)

                        # Downsample oscillator output from 96 kHz to 48 kHz if oversampling enabled.
                        # Noise waveforms skip oversampling in _generate_waveform (they return
                        # frame_count samples, not frame_count * oversample_factor), so only
                        # downsample when the signal is actually at the oversampled length.
                        if self.ENABLE_OVERSAMPLING and not _is_sine_waveform and len(s1) == frame_count * oversample_factor:
                            s1 = self._downsample_polyphase_signal(s1, self.OVERSAMPLE_FACTOR, history=v._oversample_history)

                    # Pre-gate: S-curve fade-in for MONO/UNISON.  Applied between oscillator
                    # and filter so the filter sees a smoothly changing input level.
                    # Shape: (1 - cos(π·t)) / 2 gives zero slope at both endpoints —
                    # no instantaneous amplitude steps at start or finish.
                    # On voice steal, pre_gate_progress is inherited from the outgoing
                    # voice so rapid re-triggers (key bounce, half-pressed contact) do NOT
                    # reset the ramp back to zero and produce a stutter.  On first trigger
                    # from silence, progress starts at 0.0 and ramps to 1.0 over 30ms.
                    # Default progress=1.0 = fully open, no processing overhead.
                    if (self.voice_type in ("mono", "unison")
                            and v.pre_gate_progress < 1.0):
                        _GATE_RAMP_S = 0.030 * self.sample_rate  # 30ms in samples
                        _rate = 1.0 / _GATE_RAMP_S
                        _prog_start = v.pre_gate_progress
                        _prog_end = min(1.0, _prog_start + _rate * frame_count)
                        # Allocation-free pre-gate ramp using shared ramp buffers.
                        # _cb_ramp_buf holds the linear progress array [start, end].
                        # _cb_ramp_cos holds the S-curve intermediate (cos computation).
                        _prog_arr = self._fill_linspace(
                            self._cb_ramp_buf, _prog_start, _prog_end, frame_count)
                        np.clip(_prog_arr, 0.0, 1.0, out=_prog_arr)
                        # S-curve: (1 - cos(π·t)) / 2 — zero slope at both endpoints.
                        # Compute in-place: _cb_ramp_cos = cos(π * _prog_arr), then derive.
                        np.multiply(_prog_arr, np.float32(np.pi), out=self._cb_ramp_cos[:frame_count])
                        np.cos(self._cb_ramp_cos[:frame_count], out=self._cb_ramp_cos[:frame_count])
                        _gate = self._cb_ramp_cos[:frame_count]
                        _gate *= np.float32(-0.5)
                        _gate += np.float32(0.5)
                        v.pre_gate_progress = _prog_end
                        s1 = s1 * _gate

                    # Sine sub-oscillator mixed pre-filter so it's shaped by the
                    # filter (and Filter EG) alongside the primary oscillator.
                    if self.sine_mix > 0:
                        ss, v.sine_phase = self._generate_waveform(
                            "pure_sine", f1, frame_count, v.sine_phase,
                            oversample_factor=oversample_factor,
                            _out=v._v_osc_buf_sin, _phases=v._v_phase_arr)
                        if self.ENABLE_OVERSAMPLING and len(ss) == frame_count * oversample_factor:
                            ss = self._downsample_polyphase_signal(ss, self.OVERSAMPLE_FACTOR, history=v._oversample_history_sine)
                        s1 = s1 + ss * self.sine_mix

                    # Feature 3: Capacitor waveshaper — leaky integrator applied to
                    # the oscillator output at 7% wet blend. At low pitches the
                    # capacitor charges fully each cycle (near-identity). At high
                    # pitches it barely moves, softening transient peaks. Models the
                    # frequency-dependent waveshaping of a series capacitor in the
                    # signal path of a real analog circuit.
                    if v.frequency:
                        _alpha_ws = min(0.92, 2.0 * math.pi * v.frequency / self.sample_rate * self._CAP_WS_RC)
                        if self._scipy_lfilter is not None:
                            # scipy lfilter: mathematically exact IIR replacement
                            # y[n] = alpha*x[n] + (1-alpha)*y[n-1]
                            _ws_zi = np.array([v.cap_ws_state * (1.0 - _alpha_ws)], dtype=np.float64)
                            _ws_out, _ws_zi = self._scipy_lfilter(
                                [_alpha_ws], [1.0, -(1.0 - _alpha_ws)],
                                s1.astype(np.float64), zi=_ws_zi)
                            v.cap_ws_state = float(_ws_out[-1])
                            s1 = s1 * (1.0 - self._CAP_WS_BLEND) + _ws_out.astype(np.float32) * self._CAP_WS_BLEND
                        else:
                            # Fallback: per-sample Python loop
                            _cap_s    = v.cap_ws_state
                            _ws_out   = v._v_cap_ws_buf[:frame_count]
                            for _k in range(frame_count):
                                _cap_s    += _alpha_ws * (float(s1[_k]) - _cap_s)
                                _ws_out[_k] = _cap_s
                            v.cap_ws_state = _cap_s
                            s1 = s1 * (1.0 - self._CAP_WS_BLEND) + _ws_out * self._CAP_WS_BLEND

                    # Feature B: Peak-to-peak detector — models soft saturation of an
                    # analog oscillator stage exceeding its linear range. Positive and
                    # negative envelopes are tracked independently with instant attack
                    # (diode forward-bias) and ~300 ms decay. When their combined swing
                    # exceeds the threshold, a blend of gain-reduced signal is mixed in
                    # at 15% wet — very subtle, adds analog texture at high velocities.
                    _buf_max = float(np.max(s1))
                    _buf_min = float(np.min(s1))
                    _pp_decay_buf = self._CAP_PP_DECAY ** frame_count
                    if _buf_max > v.osc_peak_pos:
                        v.osc_peak_pos = _buf_max
                    else:
                        v.osc_peak_pos *= _pp_decay_buf
                    if _buf_min < v.osc_peak_neg:
                        v.osc_peak_neg = _buf_min
                    else:
                        v.osc_peak_neg *= _pp_decay_buf
                    _pp_swing = v.osc_peak_pos - v.osc_peak_neg
                    if _pp_swing > self._CAP_PP_THRESH:
                        _pp_gain = self._CAP_PP_THRESH / _pp_swing
                        s1 = s1 * (1.0 - self._CAP_PP_BLEND) + s1 * _pp_gain * self._CAP_PP_BLEND

                    # Filter EG: compute per-buffer scalar and add to vcf_lfo modulation.
                    # feg_value is 0→1; scaled by feg_amount×_FEG_MAX_SWEEP_HZ and added
                    # to the base cutoff inside _apply_filter via cutoff_mod offset.
                    # When feg_amount==0.0 _compute_feg_value fast-paths to 0.0 with no overhead.
                    # Per-voice exponential lag on the FEG offset: prevents the discrete
                    # per-buffer ADSR steps from creating zipper noise on the filter cutoff.
                    # Coefficient 0.88 ≈ 41ms settling at 256/48kHz — slower lag reduces
                    # per-buffer filter sweep rate, smoothing FEG-induced transients on
                    # MONO/UNISON note steals without killing fast FEG sweeps entirely.
                    if self._IS_ARM:
                        feg_val = self._compute_feg_value(v, frame_count)
                        _feg_target = self.feg_amount_current * self._FEG_MAX_SWEEP_HZ * feg_val
                        v.feg_offset_smooth = v.feg_offset_smooth * 0.88 + _feg_target * 0.12
                        feg_cutoff_offset = v.feg_offset_smooth
                        _motion = None
                    else:
                        # Desktop: the envelope and the filter LFO are followed every
                        # _FILTER_STEP samples instead of once per buffer through two lags
                        _steps = -(-frame_count // self._FILTER_STEP)
                        _feg_curve = self._feg_curve(v, frame_count, _steps)
                        _lfo_curve = None
                        if not is_drum and (self._vcf_lfo_prev != 1.0 or vcf_lfo != 1.0):
                            _lfo_curve = self._vcf_lfo_prev + (vcf_lfo - self._vcf_lfo_prev) * (
                                (np.arange(_steps) + 0.5) / _steps)
                        _motion = (_feg_curve, _lfo_curve)
                        feg_cutoff_offset = 0.0
                    # Pass as a combined modulator: vcf_lfo handles LFO ratio, FEG adds Hz offset.
                    # _apply_filter receives cutoff_mod as a multiplier; we encode the offset by
                    # adjusting the target cutoff temporarily per-voice via a local variable.
                    # Noise blend pre-filter: pink noise summed into the oscillator signal
                    # before the VCF so the filter shapes the noise alongside the tone.
                    # Real analog synths route the noise source into the VCF; this gives
                    # the noise breath and musicality instead of harsh full-bandwidth hiss.
                    # A pitch-tracking 1-pole LPF (cutoff = 3 × voice frequency, clamped
                    # 400–4000 Hz) colours the pink noise before mixing so the noise
                    # character matches the note: warm/dark on bass, airy on treble.
                    # This eliminates the wideband "tape hiss" quality at all levels.
                    # The tine has its own hammer knock; the noise mix is not part of it
                    if self.noise_level_current > 0 and self.waveform != "tine":
                        # The pitch-tracking colour filter is desktop only; ARM keeps the
                        # original plain pink noise mix (gain 0.25) unchanged.
                        noise_gain = math.sqrt(self.noise_level_current) * (0.25 if self._IS_ARM else 0.35)
                        pink = self._generate_pink_noise(frame_count)
                        # Pitch-tracking colour filter on noise source.
                        lp_f = min(max(3.0 * f1, 400.0), 4000.0)
                        lp_alpha = np.float32(lp_f / (lp_f + self.sample_rate / (2.0 * math.pi)))
                        if self._IS_ARM:
                            pass
                        elif self._scipy_lfilter is not None:
                            if v._noise_lp_zi is None:
                                v._noise_lp_zi = np.zeros(1)
                            pink, v._noise_lp_zi = self._scipy_lfilter(
                                [lp_alpha], [1.0, -(1.0 - lp_alpha)],
                                pink.astype(np.float64), zi=v._noise_lp_zi)
                            pink = pink.astype(np.float32)
                        else:
                            # Scalar fallback (no scipy): run the 1-pole IIR in Python.
                            state = float(v._noise_lp_zi[0]) if v._noise_lp_zi is not None else 0.0
                            a = float(lp_alpha)
                            b = 1.0 - a
                            out = np.empty(frame_count, dtype=np.float32)
                            for _i in range(frame_count):
                                state = a * float(pink[_i]) + b * state
                                out[_i] = state
                            v._noise_lp_zi = np.array([state])
                            pink = out
                        s1 = s1 + pink * noise_gain

                    # VCF LFO: blend toward the current value from the previous buffer's
                    # value.  The per-voice smooth_fl_lpf already partially absorbs steps,
                    # but this midpoint average halves the effective step size before it
                    # ever reaches the filter coefficient calculation.
                    _vcf_lfo_eff = 1.0 if is_drum else (self._vcf_lfo_prev + vcf_lfo) * 0.5
                    if _motion is not None:
                        _vcf_lfo_eff = 1.0          # the LFO travels in _motion instead

                    # A drum hit that starts inside this buffer feeds the filter silence
                    # until then, so the filter responds the same way on every hit.
                    if is_drum and v.envelope_time < 0.0:
                        s1[:int(round(-v.envelope_time * self.sample_rate))] = 0.0

                    _base_cutoff = self.cutoff_current
                    self.cutoff_current = float(np.clip(_base_cutoff + feg_cutoff_offset, 20.0, 20000.0))
                    s1 = self._sanitize_signal(self._apply_filter(v, s1, rank=1, cutoff_mod=_vcf_lfo_eff,
                                                                  motion=_motion))
                    self.cutoff_current = _base_cutoff  # restore immediately after filter call

                    if self.rank2_enabled:
                        f2 = f1 * (2.0 ** (self.rank2_detune / 1200.0))
                        _r2_is_sine = self.rank2_waveform in ("sine", "pure_sine")
                        _r2_oversample = (1 if _r2_is_sine
                                          else (self.OVERSAMPLE_FACTOR if self.ENABLE_OVERSAMPLING else 1))
                        s2, v.phase2 = self._generate_waveform(
                            self.rank2_waveform, f2, frame_count, p2_s,
                            oversample_factor=_r2_oversample,
                            _out=v._v_osc_buf_r2, _phases=v._v_phase_arr)

                        # Downsample rank 2 oscillator output if oversampling enabled.
                        # Guard length: noise waveforms return frame_count samples, not oversampled.
                        if self.ENABLE_OVERSAMPLING and not _r2_is_sine and len(s2) == frame_count * _r2_oversample:
                            s2 = self._downsample_polyphase_signal(s2, self.OVERSAMPLE_FACTOR, history=v._oversample_history_r2)

                        self.cutoff_current = float(np.clip(_base_cutoff + feg_cutoff_offset, 20.0, 20000.0))
                        s2 = self._sanitize_signal(self._apply_filter(v, s2, rank=2, cutoff_mod=_vcf_lfo_eff,
                                                                      motion=_motion))
                        self.cutoff_current = _base_cutoff
                        v_samples = s1 * (1.0 - self.rank2_mix) + s2 * self.rank2_mix
                    else:
                        v_samples = s1

                    # VCA LFO: interpolate from the previous buffer's scalar to the current
                    # one within this buffer.  Without this, any LFO rate above ~0.5 Hz
                    # produces audible amplitude stairstepping (AM zipper noise) at the
                    # buffer-boundary rate (~187 Hz at 256/48kHz).
                    _vca_lfo_ramp = np.linspace(self._vca_lfo_prev, vca_lfo, frame_count, dtype=np.float32)
                    v_samples = self._apply_envelope(
                        v, v_samples, frame_count,
                        _env_buf=v._v_env_buf, _times_buf=v._v_times_buf)
                    if not is_drum:
                        v_samples = v_samples * _vca_lfo_ramp
                    # Per-voice onset ramp: a frequency-adaptive linear fade-in applied
                    # to the post-envelope signal before the DC blocker.  The DC blocker
                    # resets to zero on every new trigger; if the signal is non-zero at
                    # sample 0 the blocker differentiates a large first step into a
                    # high-frequency click. Fading in over ONSET_RAMP samples ensures
                    # the blocker starts from near-zero signal regardless of oscillator
                    # phase or attack setting.
                    #
                    # Duration = v.onset_ms (set at trigger time to max(3ms, min(30ms,
                    # 1.5 × period_ms))).  At 440 Hz this is 3ms (~144 smp, unchanged).
                    # At 55 Hz this is 27ms (~1296 smp), covering the DC blocker's full
                    # settling time at that frequency.
                    ONSET_RAMP = int(self.sample_rate * v.onset_ms / 1000.0)
                    if v.onset_samples < ONSET_RAMP:
                        n = min(frame_count, ONSET_RAMP - v.onset_samples)
                        # Use pre-allocated onset ramp buffer.
                        # Default value is 1.0 (flat); only the first n samples need updating.
                        ramp = v._v_onset_ramp[:frame_count]
                        ramp.fill(1.0)
                        # Feature 4: RC gate curve — exponential RC charge shape
                        # replaces the linear ramp. Models a capacitor on the gate
                        # signal: fast initial rise then gradual approach to 1.0,
                        # characteristic of real analog gate circuitry.
                        _t_arr = np.linspace(v.onset_samples / ONSET_RAMP,
                                             min((v.onset_samples + n) / ONSET_RAMP, 1.0),
                                             n, dtype=np.float32)
                        np.maximum(_t_arr, 0.0, out=_t_arr)
                        ramp[:n] = 1.0 - np.exp(-_t_arr / self._CAP_GATE_TAU)
                        ramp[:n] /= np.float32(1.0 - math.exp(-1.0 / self._CAP_GATE_TAU))
                        v_samples = v_samples * ramp
                        v.onset_samples += frame_count
                    # Feature C: Output peak soft limiter — gentle dynamic ceiling.
                    # Tracks the peak of this voice's output with instant attack and
                    # ~300 ms decay. When the tracked peak exceeds the threshold, a
                    # proportional gain reduction (max 8%) is applied. Applied before
                    # the DC blocker so no gain step is injected into the blocker state.
                    _out_buf_peak = float(np.max(np.abs(v_samples)))
                    if _out_buf_peak > v.out_peak:
                        v.out_peak = _out_buf_peak
                    else:
                        v.out_peak *= self._CAP_OUT_DECAY ** frame_count
                    if v.out_peak > self._CAP_OUT_THRESH:
                        _out_excess = (v.out_peak - self._CAP_OUT_THRESH) / (1.0 - self._CAP_OUT_THRESH)
                        _out_gain = max(self._CAP_OUT_MIN_GAIN, 1.0 - self._CAP_OUT_DEPTH * _out_excess)
                        if not self._IS_ARM:
                            # Ramp from last buffer's gain: a constant gain per buffer steps
                            # the waveform at every boundary (visible dip at each peak).
                            v_samples = v_samples * np.linspace(v.out_gain_prev, _out_gain,
                                                                frame_count, dtype=np.float32)
                            v.out_gain_prev = _out_gain
                        else:
                            v_samples = v_samples * np.float32(_out_gain)
                    elif v.out_gain_prev != 1.0 and not self._IS_ARM:
                        # Level fell back under the threshold: release the gain smoothly.
                        v_samples = v_samples * np.linspace(v.out_gain_prev, 1.0,
                                                            frame_count, dtype=np.float32)
                        v.out_gain_prev = 1.0
                    if v.tail_fading:
                        _tf = v.tail_fade_prev * math.exp(-frame_count / (self.sample_rate * self._TAIL_FADE_S))
                        v_samples = v_samples * np.linspace(v.tail_fade_prev, _tf, frame_count,
                                                            dtype=np.float32)
                        v.tail_fade_prev = _tf
                    v_samples = self._apply_dc_blocker(v, v_samples)
                    side_samples = None
                    if self.waveform == "piano_string" and not self._IS_ARM:
                        side_samples = self._piano_side(v, v_samples)
                    if self.voice_type == "unison":
                        # Map each voice's detune position to the stereo field.
                        # Voice index 0 = most negative detune → full left (pan=0.0).
                        # Voice index N-1 = most positive detune → full right (pan=1.0).
                        # This links pitch position to spatial position, giving the
                        # characteristic "wide sweep" of professional unison sounds.
                        n_v = self._unison_count
                        unison_pan = min(vi / max(n_v - 1, 1), 1.0)
                        ang = unison_pan * np.pi / 2
                        # 1/sqrt(N) normalization: detuned voices are partially decorrelated
                        # (different phases + beating), so RMS sum grows as sqrt(N), not N.
                        # 1/N was too quiet; 1/sqrt(N) gives perceptually consistent loudness
                        # whether 2 or 8 voices are stacked.
                        mix_scale = 1.0 / math.sqrt(self._unison_count)
                    else:
                        pan = v.pan
                        if (self.waveform == "piano_string" and not self._IS_ARM
                                and isinstance(v.tine_shape, StringStrike)):
                            pan = v.tine_shape.pan          # a piano: bass to the left, treble to the right
                            if v.ear_place is not None:
                                pan = v.ear_place.pan       # heard from the seat: where the string lies
                        ang = pan * np.pi / 2
                        mix_scale = 1.0
                    if is_drum:
                        mix_scale *= drum_gain
                    if side_samples is not None:
                        # Mid and a decorrelated copy: the note fills the space as a recorded one does
                        ear_l = ear_r = v_samples
                        if v.ear_place is not None:
                            ear_l, ear_r = hear(v_samples, v.ear_place, v.ears, self.sample_rate)
                        spread = _PIANO_SIDE * (v.ear_place.side if v.ear_place is not None else 1.0)
                        mixed_l += (ear_l + spread * side_samples) * np.cos(ang) * mix_scale
                        mixed_r += (ear_r - spread * side_samples) * np.sin(ang) * mix_scale
                        if self.sustain_pedal and v.midi_note is not None and on_bass_bridge(v.midi_note):
                            bass_bus += v_samples * np.float32(0.5 * (np.cos(ang) + np.sin(ang)) * mix_scale)
                    else:
                        mixed_l += v_samples * np.cos(ang) * mix_scale
                        mixed_r += v_samples * np.sin(ang) * mix_scale
                    if v.tail_fading and v.tail_fade_prev < 0.02:
                        v.reset()
                    if synth_settings is not None:
                        self._swap_settings(synth_settings)

            # Update LFO previous-buffer trackers for within-buffer interpolation.
            # These are read at the start of each voice's filter and VCA processing
            # to compute ramps/midpoints that eliminate buffer-boundary zipper noise.
            self._vca_lfo_prev = vca_lfo
            self._vcf_lfo_prev = vcf_lfo

            # Ghost voice mix: draining release tails from promoted-but-stolen voices.
            # Ghost voices run the same signal chain as real voices but output at a
            # reduced gain (0.7×) and are never counted in the gain normalisation.
            # Pan uses centre (ang=π/4) so ghost tails are not spatially distracting.
            _GHOST_GAIN = 0.5
            _ghost_ang  = np.pi / 4.0   # centre pan
            for g in self._ghost_voices:
                if g.is_ghost and (g.note_active or g.is_releasing):
                    ghost_gain = _GHOST_GAIN * g.drum_gain
                    synth_settings = (self._swap_settings(g.drum_sound)
                                      if g.drum_sound is not None else None)
                    f_g = g.frequency if g.frequency else 440.0
                    if self.octave_enabled and self.octave != 0:
                        f_g *= (2.0 ** self.octave)
                    _g_is_sine = self.waveform in ("sine", "pure_sine")
                    oversample_factor = (1 if _g_is_sine
                                         else (self.OVERSAMPLE_FACTOR if self.ENABLE_OVERSAMPLING else 1))
                    gs, g.phase = self._generate_waveform(self.waveform, f_g, frame_count, g.phase, oversample_factor=oversample_factor, _out=g._v_osc_buf, _phases=g._v_phase_arr)
                    if self.ENABLE_OVERSAMPLING and not _g_is_sine and len(gs) == frame_count * oversample_factor:
                        gs = self._downsample_polyphase_signal(gs, self.OVERSAMPLE_FACTOR, history=g._oversample_history)
                    gs = self._sanitize_signal(self._apply_filter(g, gs))
                    gs = self._sanitize_signal(self._apply_envelope(g, gs, frame_count,
                                                                     _env_buf=g._v_env_buf,
                                                                     _times_buf=g._v_times_buf))
                    ONSET_RAMP = int(self.sample_rate * g.onset_ms / 1000.0)
                    if g.onset_samples < ONSET_RAMP:
                        n = min(frame_count, ONSET_RAMP - g.onset_samples)
                        ramp = g._v_onset_ramp[:frame_count]
                        ramp.fill(1.0)
                        # Feature 4: RC gate curve (ghost voice path — same formula).
                        _t_arr = np.linspace(g.onset_samples / ONSET_RAMP,
                                             min((g.onset_samples + n) / ONSET_RAMP, 1.0),
                                             n, dtype=np.float32)
                        np.maximum(_t_arr, 0.0, out=_t_arr)
                        ramp[:n] = 1.0 - np.exp(-_t_arr / self._CAP_GATE_TAU)
                        ramp[:n] /= np.float32(1.0 - math.exp(-1.0 / self._CAP_GATE_TAU))
                        gs[:n] = gs[:n] * ramp[:n]
                        g.onset_samples += frame_count
                    gs = self._apply_dc_blocker(g, gs)
                    mixed_l += gs * np.cos(_ghost_ang) * ghost_gain
                    mixed_r += gs * np.sin(_ghost_ang) * ghost_gain
                    if synth_settings is not None:
                        self._swap_settings(synth_settings)

            # Sympathetic strings: with the pedal down the other strings ring along with the piano
            if self._sympathetic is not None and self.waveform == "piano_string" and not self._IS_ARM:
                others = 0.5 * (mixed_l + mixed_r) - bass_bus
                answer_l, answer_r = self._sympathetic.process(bass_bus, others, self.sustain_pedal)
                mixed_l += answer_l
                mixed_r += answer_r

            # The piano's body: fed while the piano sounds, and left to ring out by itself
            if self._piano_body is not None and (self.waveform == "piano_string" or self._piano_body.awake):
                dry = (0.5 * (mixed_l + mixed_r) if self.waveform == "piano_string"
                       else np.zeros(frame_count, dtype=np.float32))
                bloom_l, bloom_r = self._piano_body.process(dry, self.piano_body, lean_of(mixed_l, mixed_r))
                mixed_l += bloom_l
                mixed_r += bloom_r

            # From the player's seat; once another wave is chosen only the room's last sound is added
            if self._piano_seat is not None:
                if self.waveform == "piano_string":
                    mixed_l[:], mixed_r[:] = self._piano_seat.process(mixed_l, mixed_r)
                elif self._piano_seat.awake:
                    nothing = np.zeros(frame_count, dtype=np.float32)
                    tail_l, tail_r = self._piano_seat.process(nothing, nothing)
                    mixed_l += tail_l
                    mixed_r += tail_r

            # ── BBD-style Chorus (bypass when chorus_mix == 0) ───────────────
            # All taps read from the same shared ring buffer. Four LFO phases
            # spaced 90° apart (set at init) advance every sample by
            # 2π * chorus_rate / sample_rate so the modulation is continuous
            # across buffer boundaries. Base delay 0.5ms + depth-modulated swing
            # up to ±25ms. wet/dry mix controls the blend.
            if self.ENABLE_CHORUS and self.chorus_mix > 0.0:
                n_voices  = int(np.clip(self.chorus_voices, 1, 4))
                buf_len   = len(self._chorus_buf_l)
                max_dly_s = self.sample_rate * 0.025   # 25 ms in samples
                base_dly  = max(1, int(self.sample_rate * 0.0005))   # 0.5 ms base
                phase_inc = 2.0 * np.pi * self.chorus_rate / self.sample_rate

                # ── Parameter smoothing ────────────────────────────────────
                # Depth and mix are smoothed toward their targets each buffer
                # (coefficient 0.15 ≈ 70 ms settling at 100 buf/s) so that
                # knob changes and first-engage transitions are click-free.
                # On first engage (mix_smooth was 0) snap depth immediately
                # so the fade-in uses the correct sweep range from sample 0.
                if self._chorus_mix_smooth < 0.001:
                    self._chorus_depth_smooth = float(self.chorus_depth)
                depth_prev                = self._chorus_depth_smooth
                self._chorus_depth_smooth += (float(self.chorus_depth) - self._chorus_depth_smooth) * 0.15
                mix_prev                  = self._chorus_mix_smooth
                self._chorus_mix_smooth   += (float(self.chorus_mix)   - self._chorus_mix_smooth)   * 0.15
                # Per-buffer linear ramp: depth and mix transition smoothly
                # within the buffer as well as between buffers.
                depth_ramp = np.linspace(depth_prev, self._chorus_depth_smooth, frame_count, dtype=np.float32)
                mix_ramp   = np.linspace(mix_prev,   self._chorus_mix_smooth,   frame_count, dtype=np.float32)

                # ── Anti-backward-read cap ─────────────────────────────────
                # The delay tap moves at rate:  depth * 2π * rate * max_dly_s / sr
                # samples/sample. If that exceeds 1.0 the tap travels backward
                # in time, producing metallic pitch-reversal artifacts.  Cap the
                # effective sweep window so the worst-case tap speed stays < 1.
                max_safe_dly_s = min(
                    max_dly_s,
                    float(self.sample_rate) / (2.0 * np.pi * max(0.01, float(self.chorus_rate))),
                )

                # ── Ring buffer write ──────────────────────────────────────
                # Vectorized: compute all frame_count write positions at once.
                idx_fc = self._cb_indices[:frame_count]
                np.add(float(self._chorus_write), idx_fc, out=self._cb_idx_f[:frame_count])
                np.mod(self._cb_idx_f[:frame_count], float(buf_len), out=self._cb_idx_f[:frame_count])
                self._cb_cho_wr_idx[:frame_count] = self._cb_idx_f[:frame_count]
                write_pos = self._cb_cho_wr_idx[:frame_count]
                self._chorus_buf_l[write_pos] = mixed_l
                self._chorus_buf_r[write_pos] = mixed_r

                # ── Tap reads with fractional interpolation ────────────────
                wet_l = self._cb_wet_l[:frame_count]
                wet_r = self._cb_wet_r[:frame_count]
                wet_l.fill(0.0)
                wet_r.fill(0.0)
                sample_f = idx_fc + 1.0
                for vi in range(n_voices):
                    phases  = (self._chorus_phases[vi] + phase_inc * sample_f) % (2.0 * np.pi)
                    if self._IS_ARM:
                        # Fractional delay using the smoothed depth ramp and the
                        # rate-limited sweep window. Linear interpolation between
                        # adjacent buffer samples eliminates zipper noise from
                        # integer-quantized read positions.
                        delay_f = np.clip(
                            float(base_dly) + np.sin(phases) * depth_ramp * max_safe_dly_s,
                            1.0, float(buf_len - 2),
                        ).astype(np.float32)
                        delays = (delay_f, delay_f)
                    else:
                        delays = self._chorus_tap_delays(phases, depth_ramp, self.chorus_rate)
                    for delay_f, buf, wet in ((delays[0], self._chorus_buf_l, wet_l),
                                              (delays[1], self._chorus_buf_r, wet_r)):
                        delay_i = delay_f.astype(np.int32)
                        frac    = delay_f - delay_i
                        rp0 = (write_pos - delay_i    ) % buf_len
                        rp1 = (write_pos - delay_i - 1) % buf_len
                        wet += buf[rp0] * (1.0 - frac) + buf[rp1] * frac
                    self._chorus_phases[vi] = float(phases[-1])
                self._chorus_write = int((write_pos[-1] + 1) % buf_len)

                # ── Wet/dry blend with smoothed mix ramp ───────────────────
                scale = np.float32(1.0 / n_voices)
                cho_l = self._cb_cho_l[:frame_count]
                cho_r = self._cb_cho_r[:frame_count]
                np.multiply(mixed_l, 1.0 - mix_ramp, out=cho_l)
                cho_l += wet_l * (scale * mix_ramp)
                np.multiply(mixed_r, 1.0 - mix_ramp, out=cho_r)
                cho_r += wet_r * (scale * mix_ramp)
                mixed_l = cho_l
                mixed_r = cho_r

            # ── FX Delay (stereo; bypass when delay_mix == 0) ─────────────────
            # Per-sample feedback loop writes input + feedback into the ring
            # buffer and reads back the delayed copy ds samples ago. Feedback
            # coefficient controls echo density; mix blends wet on top of dry.
            if self.ENABLE_DELAY and self.delay_mix > 0.0:
                buf_len = len(self._delay_buf_l)
                dm  = float(self.delay_mix)
                fb  = float(self.delay_feedback)
                ds  = int(self._delay_samples)
                if ds >= frame_count:
                    # Vectorized path: read positions are at least frame_count samples
                    # behind write positions, so no intra-buffer feedback aliasing.
                    # Replaces O(frame_count) Python iterations with numpy array ops.
                    # Minimum useful delay time = frame_count/sample_rate = ~5.3ms at
                    # 256 samples; any musically meaningful delay exceeds this easily.
                    idx_fc = self._cb_indices[:frame_count]
                    # Tier 2: pre-allocated int32 array for delay write positions.
                    np.add(float(self._delay_write), idx_fc, out=self._cb_idx_f[:frame_count])
                    np.mod(self._cb_idx_f[:frame_count], float(buf_len), out=self._cb_idx_f[:frame_count])
                    self._cb_dly_wr_idx[:frame_count] = self._cb_idx_f[:frame_count]
                    write_pos = self._cb_dly_wr_idx[:frame_count]
                    read_pos  = (write_pos - ds) % buf_len
                    wet_l = self._delay_buf_l[read_pos]
                    wet_r = self._delay_buf_r[read_pos]
                    self._delay_buf_l[write_pos] = mixed_l + fb * wet_l
                    self._delay_buf_r[write_pos] = mixed_r + fb * wet_r
                    mixed_l[:] = mixed_l * (1.0 - dm) + wet_l * dm
                    mixed_r[:] = mixed_r * (1.0 - dm) + wet_r * dm
                    self._delay_write = int((write_pos[-1] + 1) % buf_len)
                else:
                    # Short delay (< frame_count samples): per-sample loop required
                    # to correctly propagate intra-buffer feedback. Rare in practice.
                    for i in range(frame_count):
                        wp  = self._delay_write % buf_len
                        rp  = (wp - ds) % buf_len
                        wet_l = self._delay_buf_l[rp]
                        wet_r = self._delay_buf_r[rp]
                        self._delay_buf_l[wp] = mixed_l[i] + fb * wet_l
                        self._delay_buf_r[wp] = mixed_r[i] + fb * wet_r
                        mixed_l[i] = mixed_l[i] * (1.0 - dm) + wet_l * dm
                        mixed_r[i] = mixed_r[i] * (1.0 - dm) + wet_r * dm
                        self._delay_write = (wp + 1) % buf_len

            # comp normalises waveform RMS to roughly the same perceived loudness.
            # Kept intentionally modest (≤1.0 for sine) so that at default amp_level
            # (0.75) and sustain (0.7) the pre-tanh drive stays below ~0.5 — well
            # inside tanh's linear region.  This prevents the attack transient from
            # saturating harder than the sustain, which was causing the visible
            # peak-then-sag shape in recorded waveforms.

            # --- Filter mode switch anti-click: fade in the mix over ~10.7 ms ---
            # Applied before tanh so the linear ramp is not distorted by high drive.
            if self._filter_ramp_remaining > 0:
                ramp_start = 1.0 - (self._filter_ramp_remaining / self._FILTER_RAMP_LEN)
                ramp_end   = 1.0 - max(0, self._filter_ramp_remaining - frame_count) / self._FILTER_RAMP_LEN
                ramp = self._fill_linspace(self._cb_ramp_buf, ramp_start, ramp_end, frame_count)
                mixed_l *= ramp
                mixed_r *= ramp
                self._filter_ramp_remaining = max(0, self._filter_ramp_remaining - frame_count)

            # --- Mute gate / preset crossfade ramps ---
            # Two ramp types share this logic:
            #   mute_gate / soft_all_notes_off: ~8ms linear (fast, for randomize / mode switch)
            #   preset_change: ~80ms cosine-tapered (smooth S-curve, for musical transitions)
            #
            # _mute_ramp_total holds the denominator matching whichever ramp was armed so
            # the fraction calculation is correct regardless of ramp length.
            # _ramp_is_preset selects the cosine shape vs. the default linear shape.
            if self._mute_ramp_remaining > 0:
                _t = self._mute_ramp_total   # denominator (avoids repeated attribute lookup)
                _lin_s = self._mute_ramp_remaining / _t
                _lin_e = max(0, self._mute_ramp_remaining - frame_count) / _t
                if self._ramp_is_preset:
                    # Cosine taper: fade-out goes 1→0 with zero slope at both ends.
                    # t_elapsed = 1 - linear_fraction (0 at start, 1 at bottom).
                    # gain = 0.5 * (1 + cos(pi * t_elapsed))
                    ramp_start = 0.5 * (1.0 + math.cos(math.pi * (1.0 - _lin_s)))
                    ramp_end   = 0.5 * (1.0 + math.cos(math.pi * (1.0 - _lin_e)))
                else:
                    ramp_start = _lin_s
                    ramp_end   = _lin_e
                ramp = self._fill_linspace(self._cb_ramp_buf, ramp_start, ramp_end, frame_count)
                mixed_l *= ramp
                mixed_r *= ramp
                self._mute_ramp_remaining = max(0, self._mute_ramp_remaining - frame_count)
                if self._mute_ramp_remaining == 0:
                    self._finish_mute_ramp()

            if self._mute_ramp_fadein > 0:
                _t = self._mute_ramp_total
                _lin_s = 1.0 - (self._mute_ramp_fadein / _t)
                _lin_e = 1.0 - max(0, self._mute_ramp_fadein - frame_count) / _t
                if self._ramp_is_preset:
                    # Cosine taper: fade-in goes 0→1 with zero slope at both ends.
                    # t_fadein = 1 - fadein_fraction (0 at start of fade-in, 1 at full).
                    # gain = 0.5 * (1 - cos(pi * t_fadein))
                    ramp_start = 0.5 * (1.0 - math.cos(math.pi * _lin_s))
                    ramp_end   = 0.5 * (1.0 - math.cos(math.pi * _lin_e))
                else:
                    ramp_start = _lin_s
                    ramp_end   = _lin_e
                ramp = self._fill_linspace(self._cb_ramp_buf, ramp_start, ramp_end, frame_count)
                mixed_l *= ramp
                mixed_r *= ramp
                self._mute_ramp_fadein = max(0, self._mute_ramp_fadein - frame_count)

            # Waveform saturation ceiling: controls how early the tanh soft-clips.
            # Square has high RMS relative to peak so its ceiling is lower (less headroom
            # = more compression at the same drive level, taming harshness).
            # Sine/pure_sine get a ceiling of 0.95 — slightly below saw unity (1.0) to
            # give sine a marginally softer saturation knee, while staying close enough
            # in level that the difference is inaudible at normal drive settings.
            # Saw and triangle are at unity (1.0); same RMS, same saturation character.
            comp = 0.95 if self.waveform in ["sine", "pure_sine", "semicircle", "pointy"] else (0.75 if self.waveform == "square" else 1.0)

            # Perceptual loudness compensation for octave position.
            # Low octaves (32', 16') lose perceived punch due to the ear's reduced
            # sensitivity at low frequencies (equal-loudness / Fletcher-Munson effect).
            # A small pre-tanh gain boost compensates. Applied before drive so the
            # boost feeds naturally into the saturation curve at high drive values,
            # adding warmth rather than just raw level. Higher octaves (4', 2') are
            # already bright and perceived as louder — no compensation needed.
            _OCTAVE_COMP = {-2: 1.25, -1: 1.12, 0: 1.0, 1: 1.0, 2: 1.0}
            octave_comp = _OCTAVE_COMP.get(self.octave, 1.0)

            # Mix metronome clicks into the synth signal BEFORE saturation.
            # This ensures they go through the normal tanh curve and are never lost
            # to clipping. The clicks are audible even with high synth levels.
            if self._metro_click_buf is not None and self._metro_click_pos < len(self._metro_click_buf):
                remaining = len(self._metro_click_buf) - self._metro_click_pos
                n_click = min(frame_count, remaining)
                chunk = self._metro_click_buf[self._metro_click_pos:self._metro_click_pos + n_click]
                mixed_l[:n_click] += chunk
                mixed_r[:n_click] += chunk
                self._metro_click_pos += n_click
                if self._metro_click_pos >= len(self._metro_click_buf):
                    self._metro_click_buf = None

            # Voice-count gain ramp normalises poly voice sum, then tanh soft-clips
            # at ±ceiling. filter_drive (applied post-ladder per voice) pushes the
            # mixed signal above the ceiling, causing progressive saturation.
            # At drive=1.0 the signal sits well below ceiling — gentle saturation.
            # Saturation ceiling is fixed at comp (waveform RMS compensation only).
            # amp_level is applied as a post-tanh linear gain so that changing the amp
            # knob only scales loudness — it never reshapes the tanh saturation curve,
            # which would cause audible waveform-character artifacts mid-note.
            ceiling = max(comp, 0.01)
            mixed_l *= gain_ramp
            mixed_r *= gain_ramp
            mixed_l *= octave_comp
            mixed_r *= octave_comp
            # Makeup gain: constant-power stereo panning (cos/sin at 45°) costs
            # ~3 dB per channel on centre-panned voices.  Combined with conservative
            # per-voice normalization this leaves roughly -8 dBFS of headroom unused
            # at normal playing levels.  A pre-saturation boost of 1.4× (~+3 dB)
            # fills that headroom while letting the tanh work a little harder for
            # natural analog warmth.  Applied before drive so high-drive presets
            # are unaffected (tanh already saturates fully at drive >= 2).
            _MAKEUP_GAIN = 1.4 if self._IS_ARM else 1.08   # desktop: cooler, less saturated master
            mixed_l *= _MAKEUP_GAIN
            mixed_r *= _MAKEUP_GAIN
            # Drive applied here — after _sanitize_signal has already guarded per-voice
            # filter output. Multiplying the summed mix by filter_drive pushes the signal
            # above ceiling into tanh saturation. drive=1.0 leaves the signal near the
            # linear region (gentle warmth). drive=8.0 pushes it 8× above ceiling,
            # producing heavy clipping and rich odd/even harmonics.
            mixed_l *= self.filter_drive_current
            mixed_r *= self.filter_drive_current
            mixed_l = np.tanh(mixed_l / ceiling) * ceiling * self.amp_level_current * self.master_volume
            mixed_r = np.tanh(mixed_r / ceiling) * ceiling * self.amp_level_current * self.master_volume

            # Engine-level inter-buffer crossfade: blend from the last buffer's final
            # post-tanh output toward the new output over _TRANSITION_XF_SAMPLES samples.
            # This hides FIR frequency-change transients at MONO/UNISON note transitions.
            # Applied post-tanh so _last_output_L/R stores the actual output value —
            # guarantees exact sample-0 continuity regardless of drive or gain_ramp changes.
            if self._transition_xf_remaining > 0:
                n_xf = min(self._transition_xf_remaining, frame_count)
                p = self._fill_linspace(self._cb_ramp_buf,
                                        0.0, float(n_xf) / self._TRANSITION_XF_SAMPLES, n_xf)
                mixed_l[:n_xf] = self._last_output_L * (1.0 - p) + mixed_l[:n_xf] * p
                mixed_r[:n_xf] = self._last_output_R * (1.0 - p) + mixed_r[:n_xf] * p
                self._transition_xf_remaining -= n_xf
            # Subsonic high-pass (20 Hz, 1-pole IIR) on the stereo mix bus.
            # Recurrence: y[n] = (1-alpha)*y[n-1] + (1-alpha)*(x[n] - x[n-1])
            # Equivalent to: y[n] = x[n] - x[n-1] + (1-alpha)*y[n-1]
            # Applied in-place; state persists across buffer boundaries.
            _hp_a   = self._sub_hp_alpha
            _hp_1ma = 1.0 - _hp_a
            _xl, _yl = self._sub_hp_x_l, self._sub_hp_y_l
            _xr, _yr = self._sub_hp_x_r, self._sub_hp_y_r
            for _i in range(frame_count):
                _xl_new = mixed_l[_i]
                _yl_new = _xl_new - _xl + _hp_1ma * _yl
                mixed_l[_i] = _yl_new
                _xl, _yl = _xl_new, _yl_new
                _xr_new = mixed_r[_i]
                _yr_new = _xr_new - _xr + _hp_1ma * _yr
                mixed_r[_i] = _yr_new
                _xr, _yr = _xr_new, _yr_new
            self._sub_hp_x_l, self._sub_hp_y_l = _xl, _yl
            self._sub_hp_x_r, self._sub_hp_y_r = _xr, _yr

            # Tier 3: in-place clip — avoids creating two new 480-element arrays per buffer.
            # mixed_l/mixed_r already live in pre-allocated _cb_mixed_l/r; clip to ±1 in-place.
            np.clip(mixed_l, -1.0, 1.0, out=mixed_l)
            np.clip(mixed_r, -1.0, 1.0, out=mixed_r)
            clipped_l = mixed_l
            clipped_r = mixed_r

            # Mix metronome click into the output after saturation/clipping so
            # it always sounds clean and is not coloured by the synth signal chain.
            if self._metro_click_buf is not None and self._metro_click_pos < len(self._metro_click_buf):
                remaining = len(self._metro_click_buf) - self._metro_click_pos
                n_click = min(frame_count, remaining)
                chunk = self._metro_click_buf[self._metro_click_pos:self._metro_click_pos + n_click]
                clipped_l[:n_click] = np.clip(clipped_l[:n_click] + chunk, -1.0, 1.0)
                clipped_r[:n_click] = np.clip(clipped_r[:n_click] + chunk, -1.0, 1.0)
                self._metro_click_pos += n_click
                if self._metro_click_pos >= len(self._metro_click_buf):
                    self._metro_click_buf = None
            # The looper's click, clean like the metronome's
            if self._looper_clicks:
                self._mix_looper_clicks(clipped_l, clipped_r, frame_count)
                np.clip(clipped_l, -1.0, 1.0, out=clipped_l)
                np.clip(clipped_r, -1.0, 1.0, out=clipped_r)

            # --- Output transformer: one-pole 18 kHz LP + even harmonic ---
            # The LP softens extreme highs (analog output transformer roundness).
            # Even harmonic x += k*x² injects 2nd harmonic warmth with no per-
            # sample Python loop: scipy lfilter fast path (C/GIL-free) when
            # available; scalar ARM fallback otherwise. Pre-allocated _xfmr_sq_buf
            # avoids temporary array creation on the hot path.
            _fc = frame_count
            if self._scipy_lfilter is not None:
                _tl, self._XFMR_LP_ZI_L = self._scipy_lfilter(
                    self._XFMR_LP_B, self._XFMR_LP_A,
                    clipped_l[:_fc].astype(np.float64), zi=self._XFMR_LP_ZI_L)
                clipped_l[:_fc] = _tl.astype(np.float32)
                _tr, self._XFMR_LP_ZI_R = self._scipy_lfilter(
                    self._XFMR_LP_B, self._XFMR_LP_A,
                    clipped_r[:_fc].astype(np.float64), zi=self._XFMR_LP_ZI_R)
                clipped_r[:_fc] = _tr.astype(np.float32)
            else:
                # Scalar loop for ARM / no-scipy. 512 iters, no allocation.
                _xc  = -float(self._XFMR_LP_A[1])
                _xg  = 1.0 - _xc
                _xsl = float(self._XFMR_LP_ZI_L[0])
                _xsr = float(self._XFMR_LP_ZI_R[0])
                for _xi in range(_fc):
                    _xsl = _xg * clipped_l[_xi] + _xc * _xsl
                    _xsr = _xg * clipped_r[_xi] + _xc * _xsr
                    clipped_l[_xi] = _xsl
                    clipped_r[_xi] = _xsr
                self._XFMR_LP_ZI_L[0] = _xsl
                self._XFMR_LP_ZI_R[0] = _xsr
            # Even harmonic: x += k*x² — pre-alloc buf reused for both channels.
            _sq = self._xfmr_sq_buf[:_fc]
            np.multiply(clipped_l[:_fc], clipped_l[:_fc], out=_sq)
            clipped_l[:_fc] += self._XFMR_EVEN * _sq
            np.multiply(clipped_r[:_fc], clipped_r[:_fc], out=_sq)
            clipped_r[:_fc] += self._XFMR_EVEN * _sq
            np.clip(clipped_l[:_fc], -1.0, 1.0, out=clipped_l[:_fc])
            np.clip(clipped_r[:_fc], -1.0, 1.0, out=clipped_r[:_fc])

            # --- Tube compressor: warm RMS compression at the output ---
            # Per-buffer RMS via np.dot (BLAS, zero temp allocation) drives a
            # scalar envelope follower and gain computer — no per-sample work.
            # 2nd harmonic injection (x += k2*x²) scales with gain reduction so
            # warmth is audible only when the compressor is actively squashing.
            _dot_sum = (float(np.dot(clipped_l[:_fc], clipped_l[:_fc])) +
                        float(np.dot(clipped_r[:_fc], clipped_r[:_fc])))
            _rms = math.sqrt(_dot_sum * (0.5 / _fc))
            if _rms > self._comp_env:
                self._comp_env += self._COMP_ENV_ATK * (_rms - self._comp_env)
            else:
                self._comp_env += self._COMP_ENV_REL * (_rms - self._comp_env)
            _env = max(self._comp_env, 1e-6)
            _gtgt = (((self._COMP_THRESH / _env) ** self._COMP_RATIO_EXP)
                     if _env > self._COMP_THRESH else 1.0)
            if _gtgt < self._comp_gain:
                self._comp_gain += self._COMP_GAIN_ATK * (_gtgt - self._comp_gain)
            else:
                self._comp_gain += self._COMP_GAIN_REL * (_gtgt - self._comp_gain)
            _fg = self._comp_gain * self._COMP_MAKEUP
            if self._IS_ARM or _fg == self._comp_fg_prev:
                clipped_l[:_fc] *= _fg
                clipped_r[:_fc] *= _fg
            else:
                # Interpolate from last buffer's gain: one constant per buffer would
                # step the output at every boundary while the level is changing.
                _gr = self._fill_linspace(self._cb_ramp_buf, self._comp_fg_prev, _fg, _fc)
                clipped_l[:_fc] *= _gr
                clipped_r[:_fc] *= _gr
            self._comp_fg_prev = _fg
            # 2nd harmonic: only active during compression — gate prevents overhead
            # on silence or quiet passages where comp_gain stays near 1.0.
            if self._comp_gain < 0.98:
                _k2 = (1.0 - self._comp_gain) * self._COMP_HARMONIC
                np.multiply(clipped_l[:_fc], clipped_l[:_fc], out=_sq)
                clipped_l[:_fc] += _k2 * _sq
                np.multiply(clipped_r[:_fc], clipped_r[:_fc], out=_sq)
                clipped_r[:_fc] += _k2 * _sq
                np.clip(clipped_l[:_fc], -1.0, 1.0, out=clipped_l[:_fc])
                np.clip(clipped_r[:_fc], -1.0, 1.0, out=clipped_r[:_fc])

            # --- Brickwall true-peak limiter ---
            # Runs after the compressor. Finds the per-buffer peak; if it
            # exceeds the threshold, the gain is snapped down immediately (one
            # buffer attack) to bring the peak within bounds. Gain recovers
            # slowly buffer-by-buffer so the reduction sounds like a soft duck,
            # not a click. Keeps any transient that survived earlier processing
            # from reaching the DAC above ±0.93 FS.
            _lim_peak = max(float(np.max(np.abs(clipped_l[:_fc]))),
                            float(np.max(np.abs(clipped_r[:_fc]))))
            if _lim_peak > self._LIMITER_THRESH:
                # Instantaneous attack: snap gain to just below threshold.
                self._limiter_gain = min(self._limiter_gain,
                                         self._LIMITER_THRESH / max(_lim_peak, 1e-6))
            else:
                # Slow release: recover toward 1.0 one step per buffer.
                self._limiter_gain = min(1.0, self._limiter_gain + self._LIMITER_REL)
            if self._IS_ARM:
                if self._limiter_gain < 0.999:
                    clipped_l[:_fc] *= self._limiter_gain
                    clipped_r[:_fc] *= self._limiter_gain
            elif self._limiter_gain < 0.999 or self._limiter_gain_prev < 0.999:
                _lr = self._fill_linspace(self._cb_ramp_buf, self._limiter_gain_prev,
                                          self._limiter_gain, _fc)
                clipped_l[:_fc] *= _lr
                clipped_r[:_fc] *= _lr
            self._limiter_gain_prev = self._limiter_gain

            self._last_output_L = float(clipped_l[-1])
            self._last_output_R = float(clipped_r[-1])

            # Sampled drums join after the synth's own processing and level bookkeeping.
            if self._sample_player.active:
                self._mix_drum_samples(clipped_l, clipped_r)

            # Cache VU meter levels for visualizer (thread-safe float write).
            # Max amplitude of this buffer for left/right channels.
            self.level_l = float(np.max(np.abs(clipped_l)))
            self.level_r = float(np.max(np.abs(clipped_r)))
            if self._level_shm is not None:
                struct.pack_into('ff', self._level_shm.buf, 0, self.level_l, self.level_r)
                # Write mono-mix samples into the circular waveform buffer.
                # Layout: bytes 8-11 = write_pos (i32), bytes 12+ = 2048 x f32 samples.
                _WF_N = 2048
                mono = ((clipped_l + clipped_r) * 0.5).astype(np.float32)
                n = len(mono)
                wp = struct.unpack_from('i', self._level_shm.buf, 8)[0]
                wf_arr = np.ndarray((_WF_N,), dtype=np.float32,
                                    buffer=self._level_shm.buf, offset=12)
                end = wp + n
                if end <= _WF_N:
                    wf_arr[wp:end] = mono
                else:
                    first = _WF_N - wp
                    wf_arr[wp:] = mono[:first]
                    wf_arr[:end - _WF_N] = mono[first:]
                struct.pack_into('i', self._level_shm.buf, 8, end % _WF_N)
                self._publish_looper_state()

            # TPDF dither (airwindows-inspired independent channel design).
            # One double-length random buffer per channel; first half is r1,
            # second half r2.  noise = (r1 - r2) * AMP has triangular
            # distribution on (-AMP, +AMP) = one 16-bit LSB width.
            # Two generator calls instead of four — see __init__ comment.
            fc = frame_count
            buf_l = self._dither_buf_l[:2 * fc]
            buf_r = self._dither_buf_r[:2 * fc]
            self._dither_rng_l.random(2 * fc, dtype=np.float32, out=buf_l)
            self._dither_rng_r.random(2 * fc, dtype=np.float32, out=buf_r)
            dither_l = (buf_l[:fc] - buf_l[fc:]) * self._DITHER_AMP
            dither_r = (buf_r[:fc] - buf_r[fc:]) * self._DITHER_AMP
            outdata[:fc, 0] = np.clip(clipped_l + dither_l, -1.0, 1.0)
            outdata[:fc, 1] = np.clip(clipped_r + dither_r, -1.0, 1.0)

            if not self._IS_ARM:
                # Smoothed share of the buffer time spent rendering; drives the voice budget.
                _ratio = (self._load_clock() - _load_t0) * self.sample_rate / frame_count
                self._cpu_load += 0.2 * (_ratio - self._cpu_load)

            if _arm_probe:
                _cb_ms = (self._perf_counter() - _cb_t0) * 1000.0
                _deadline_ms = frame_count / self.sample_rate * 1000.0
                if _cb_ms > _deadline_ms * 0.5:
                    self._arm_slow_cb_count += 1
        except Exception:
            import traceback; traceback.print_exc()
            outdata.fill(0)
        finally:
            if stored:
                self._swap_settings(stored)
                # These mirror the stored targets, as they do after any buffer
                self.attack, self.decay, self.sustain = (
                    self.attack_target, self.decay_target, self.sustain_target)

    def note_on(self, note: int, velocity: int = 127):
        self.held_notes.add(note)
        # Maintain ordered stack for MONO/UNISON last-note priority.
        # Re-insert at end so the most recently pressed note is always last.
        if note in self._held_notes_ordered:
            self._held_notes_ordered.remove(note)
        self._held_notes_ordered.append(note)
        self._held_notes_vel[note] = velocity / 127.0
        self.midi_event_queue.put({'type': 'note_on', 'note': note, 'velocity': velocity / 127.0})

    def note_off(self, note: int, velocity: int = 0):
        self.held_notes.discard(note)
        if note in self._held_notes_ordered:
            self._held_notes_ordered.remove(note)
        self._held_notes_vel.pop(note, None)
        self.midi_event_queue.put({'type': 'note_off', 'note': note, 'velocity': velocity / 127.0})

    def sustain_pedal_change(self, down: bool):
        """Press (True) or lift (False) the sustain pedal. Called from the UI thread."""
        self.midi_event_queue.put({'type': 'sustain_pedal', 'down': bool(down)})

    def all_notes_off(self):
        """Silence all voices. Called from the UI thread (mode switch, panic).

        Routes the reset through the event queue so it executes on the audio
        thread at the start of the next buffer — never mid-callback, which
        previously caused torn voice state and crackles during mode switches.
        """
        self.held_notes.clear()
        self._held_notes_ordered.clear()
        self._held_notes_vel.clear()
        self.midi_event_queue.put({'type': 'all_notes_off'})

    def soft_all_notes_off(self):
        """Click-free mode-switch silence: 8ms fade-out then reset all voices.

        Uses the existing mute ramp to ramp the output to zero before cutting,
        eliminating the amplitude discontinuity that causes audible clicks when
        switching modes while notes are sounding. No fade-in follows — the new
        mode starts from silence. Use all_notes_off() for panic/emergency cuts.
        """
        self.held_notes.clear()
        self._held_notes_ordered.clear()
        self._held_notes_vel.clear()
        self.midi_event_queue.put({'type': 'soft_all_notes_off'})

    def pitch_bend_change(self, value: int): self.pitch_bend_target = ((value - 8192) / 8192.0) * 2.0

    def modulation_change(self, value: int): self.mod_wheel = value / 127.0

    def get_current_params(self) -> dict:
        """Return a snapshot of the current synth parameter state from the UI thread.

        Reads the live engine attributes directly (safe for reading scalars from
        the UI thread between audio callbacks). Used by modes that need to save
        and restore state around a temporary parameter override (e.g. piano mode).
        """
        return {
            "waveform":       self.waveform,
            "octave":         self.octave,
            "noise_level":    self.noise_level_target,
            "amp_level":      self.amp_level,
            "cutoff":         self.cutoff,
            "hpf_cutoff":     self.hpf_cutoff,
            "resonance":      self.resonance,
            "hpf_resonance":  self.hpf_resonance,
            "key_tracking":   self.key_tracking_target,
            "vel_depth":      self.vel_depth_target,
            "tine_bark":      self.tine_bark,
            "tine_knock":     self.tine_knock,
            "tine_voicing":   self.tine_voicing,
            "tine_thickness": self.tine_thickness,
            "piano_hardness":  self.piano_hardness,
            "piano_detune":    self.piano_detune,
            "piano_body":      self.piano_body,
            "piano_stiffness": self.piano_stiffness,
            "piano_tuning":    self.piano_tuning,
            "piano_temperament": self.piano_temperament,
            "piano_key":       self.piano_key,
            "piano_listen":    self.piano_listen,
            "attack":         self.attack,
            "decay":          self.decay,
            "sustain":        self.sustain,
            "release":        self.release,
            "rank2_enabled":  self.rank2_enabled,
            "rank2_waveform": self.rank2_waveform,
            "rank2_detune":   self.rank2_detune,
            "rank2_mix":      self.rank2_mix,
            "sine_mix":       self.sine_mix,
            "lfo_freq":       self.lfo_freq,
            "lfo_vco_mod":    self.lfo_vco_mod,
            "lfo_vcf_mod":    self.lfo_vcf_mod,
            "lfo_vca_mod":    self.lfo_vca_mod,
            "lfo_shape":      self.lfo_shape,
            "lfo_target":     self.lfo_target,
            "lfo_depth":      self.lfo_depth,
            "delay_time":     self.delay_time,
            "delay_feedback": self.delay_feedback,
            "delay_mix":      self.delay_mix,
            "chorus_rate":    self.chorus_rate,
            "chorus_depth":   self.chorus_depth,
            "chorus_mix":     self.chorus_mix,
            "chorus_voices":  self.chorus_voices,
            "arp_enabled":    self.arp_enabled,
            "arp_mode":       self.arp_mode,
            "arp_gate":       self.arp_gate,
            "arp_range":      self.arp_range,
            "voice_type":     self.voice_type,
            "feg_attack":     self.feg_attack,
            "feg_decay":      self.feg_decay,
            "feg_sustain":    self.feg_sustain,
            "feg_release":    self.feg_release,
            "feg_amount":     self.feg_amount,
            "filter_drive":   self.filter_drive_target,
            "filter_routing": self.filter_routing,
        }

    def update_parameters(self, **kwargs):
        """Update synth parameters from the UI thread.

        All writes are enqueued and applied on the audio thread at the start
        of the next buffer via _process_midi_events(). This eliminates the
        25+ shared-attribute race conditions between the Textual UI event loop
        and the PyAudio callback thread that caused clicks when knobs were
        moved while notes were playing.
        """
        self.midi_event_queue.put({'type': 'param_update', 'params': kwargs})

    def drum_trigger(self, note: int, velocity: int, params: dict):
        """Enqueue an atomic drum trigger: params + note_on bundled as one event.

        Unlike calling update_parameters() + note_on() separately, this ensures
        the drum's synthesis parameters are applied immediately before its note_on
        in the same audio-thread operation. This prevents parameter cross-
        contamination when multiple drums trigger on the same sequencer step
        (e.g. Kick + HiHat: without this, the last drum's params apply to ALL voices).
        """
        self.midi_event_queue.put({
            'type': 'drum_trigger',
            'note': note,
            'velocity': velocity,
            'params': params,
        })

    def get_arm_diagnostics(self):
        """Return ARM audio health counters as (xruns, slow_callbacks, total_callbacks).

        All values are zero on non-ARM platforms. Safe to call from the UI thread.
        """
        if not self._IS_ARM:
            return (0, 0, 0)
        return (self._arm_xrun_count, self._arm_slow_cb_count, self._arm_cb_count)

    def close(self):
        self.running = False
        if self.stream:
            self.stream.stop()
            self.stream.close()

    def is_available(self) -> bool: return AUDIO_AVAILABLE and self.running

    def warm_up(self):
        if not self.is_available():
            return
        if self._IS_ARM:
            import time as _time
            # Pre-heat all voice code paths so the user's first note plays
            # without a stutter. On ARM, first-run numpy/scipy setup adds
            # 50-100 ms per voice. Cycling through all voices at very low
            # velocity here forces that work to happen before the UI loads.
            for i in range(self.num_voices):
                self.note_on(60 + i, 8)
            _time.sleep(0.30)   # ~6 buffers at 2048/44100 = ~276 ms budget
            self.all_notes_off()
            _time.sleep(0.08)   # let release tails drain
        else:
            import time as _time
            # Desktop warm_up: trigger one inaudible note (velocity=1) on all
            # waveforms to force numpy and scipy to finish any first-call overhead
            # before the user's first real note. The 80 ms sleep guarantees that
            # the startup_silence_samples period (50 ms) has expired, so events
            # are drained and the DSP paths actually execute.
            for _wf in ("sine", "sawtooth", "square", "triangle", "semicircle", "pointy"):
                self.update_parameters(waveform=_wf)
                self.note_on(60, 1)
                _time.sleep(0.005)
                self.note_off(60)
            _time.sleep(0.085)  # outlast 50 ms startup silence + small margin
            # Restore default waveform so the UI preset loads on top cleanly.
            self.update_parameters(waveform="sine")
            # Reset FX tail counter so the audio callback can take the idle
            # early-return path immediately after warmup. Without this, the
            # note_on above sets _fx_tail_samples = _FX_TAIL_MAX (10 seconds),
            # keeping all 4 CPU cores at 40-50% for 10 full seconds post-launch.
            self._fx_tail_samples = 0
