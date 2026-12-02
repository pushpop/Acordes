# ABOUTME: Converts the shipped presets back to the settings scales the ARM engine still uses (cutoff at low
# ABOUTME: resonance, filter EG Amount in Hz, Release as a time constant), so ARM sounds as it always has.
import math
from typing import Dict

# Desktop scales: Release is the time to fall 60 dB (ARM: the time constant of the fade),
# the filter EG Amount is octaves at 6 per 100% (ARM: up to 8000 Hz), and the cutoff is the
# -3 dB point at low resonance (ARM: where the two filter sections each lose 3 dB)
RELEASE_TIME_CONSTANTS = math.log(1000.0)
FEG_MAX_OCTAVES = 6.0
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
    return out
