# ABOUTME: Converts the shipped presets back to the settings scales the ARM engine still uses (cutoff at low
# ABOUTME: resonance, filter EG Amount in Hz, Release as a time constant), so ARM sounds as it always has.
import math
from typing import Dict

# Desktop scales: Release is the time to fall 60 dB (ARM: the time constant of the fade),
# the filter EG Amount is octaves at 6 per 100% (ARM: up to 8000 Hz), and the cutoff is the
# -3 dB point at low resonance (ARM: where the two filter sections each lose 3 dB)
RELEASE_TIME_CONSTANTS = math.log(1000.0)
FEG_MAX_OCTAVES = 6.0
# Desktop Decay falls exponentially; this many times the straight-line time of ARM keeps
# a sound about as long (90% of the way to the sustain level in the same time)
DECAY_TIME_SCALE = 2.7
FEG_MAX_SWEEP_HZ = 8000.0
CALIBRATION_ACROSS_RESONANCE = 0.1
CALIBRATION_AT_ZERO = 0.247


def to_arm_scale(settings: Dict) -> Dict:
    """Return a copy of a shipped preset's settings, on the scales the ARM engine uses."""
    out = dict(settings)
    cutoff = settings.get("cutoff")
    if cutoff is not None:
        resonance = settings.get("resonance", 0.3)
        calibration = 1.0 + CALIBRATION_AT_ZERO * max(0.0, 1.0 - resonance / CALIBRATION_ACROSS_RESONANCE)
        out["cutoff"] = round(cutoff * calibration, 1)
        amount = settings.get("feg_amount", 0.0)
        if amount:
            out["feg_amount"] = round(cutoff * (2.0 ** (FEG_MAX_OCTAVES * amount) - 1.0) / FEG_MAX_SWEEP_HZ, 3)
    if settings.get("waveform") != "tine":
        if "release" in settings:
            out["release"] = round(max(0.008, settings["release"] / RELEASE_TIME_CONSTANTS), 4)
        if "feg_release" in settings:
            out["feg_release"] = round(max(0.005, settings["feg_release"] / RELEASE_TIME_CONSTANTS), 4)
        for key in ("decay", "feg_decay"):
            if key in settings:
                out[key] = round(max(0.005, settings[key] / DECAY_TIME_SCALE), 4)
    return out


def to_desktop_scale(settings: Dict) -> Dict:
    """Return a copy of settings written for the ARM scales, on the desktop scales."""
    out = dict(settings)
    cutoff = settings.get("cutoff")
    if cutoff is not None:
        resonance = settings.get("resonance", 0.3)
        calibration = 1.0 + CALIBRATION_AT_ZERO * max(0.0, 1.0 - resonance / CALIBRATION_ACROSS_RESONANCE)
        out["cutoff"] = round(cutoff / calibration, 1)
        amount = settings.get("feg_amount", 0.0)
        if amount:
            octaves = math.log2(max(20.0, min(20000.0, out["cutoff"] + FEG_MAX_SWEEP_HZ * amount)) / out["cutoff"])
            out["feg_amount"] = round(max(-1.0, min(1.0, octaves / FEG_MAX_OCTAVES)), 3)
    if settings.get("waveform") != "tine":
        for key in ("release", "feg_release"):
            if key in settings:
                out[key] = round(max(0.035, min(12.0, settings[key] * RELEASE_TIME_CONSTANTS)), 3)
        for key in ("decay", "feg_decay"):
            if key in settings:
                out[key] = round(max(0.005, min(12.0, settings[key] * DECAY_TIME_SCALE)), 3)
    return out
