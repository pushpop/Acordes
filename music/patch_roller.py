# ABOUTME: Rolls a complete synth patch for Random All: picks an archetype (bass, lead, pad, ...) and
# ABOUTME: draws every section from ranges that suit it, so each roll is a different, usable sound.
import math
import random
from typing import Callable, Dict, Optional, Tuple

WAVEFORMS_RICH = ["sawtooth", "square", "pointy"]
WAVEFORMS_SOFT = ["triangle", "sine", "semicircle"]
# Partial ratios of a struck bar or bell, as cents above the fundamental
BELL_PARTIALS = [round(1200.0 * math.log2(r), 1) for r in (2.0, 2.76, 3.0, 4.07, 5.4)]
FIFTH = 702.0
OCTAVE = 1200.0


def _log(rng: random.Random, low: float, high: float, digits: int = 4) -> float:
    return round(10 ** rng.uniform(math.log10(low), math.log10(high)), digits)


def _lin(rng: random.Random, low: float, high: float, digits: int = 2) -> float:
    return round(rng.uniform(low, high), digits)


def _chance(rng: random.Random, probability: float) -> bool:
    return rng.random() < probability


def _layer(rng: random.Random, waveform: str, detune: float, mix: Tuple[float, float]) -> dict:
    return {"rank2_enabled": True, "rank2_waveform": waveform, "rank2_detune": detune,
            "rank2_mix": _lin(rng, *mix)}


def _chorus(rng: random.Random, mix: Tuple[float, float], voices=(2, 4)) -> dict:
    return {"chorus_mix": _lin(rng, *mix), "chorus_depth": _lin(rng, 0.4, 0.75),
            "chorus_rate": _lin(rng, 0.3, 0.8), "chorus_voices": rng.randint(*voices)}


def _echo(rng: random.Random, time: Tuple[float, float], feedback: Tuple[float, float],
          mix: Tuple[float, float]) -> dict:
    return {"delay_time": _lin(rng, *time), "delay_feedback": _lin(rng, *feedback),
            "delay_mix": _lin(rng, *mix)}


# amount is a sweep in octaves of the cutoff, 6 octaves at 1.0; the decay range is given as
# a straight-line time and the curve takes about 2.7 times as long to sound as long
def _filter_motion(rng: random.Random, amount: Tuple[float, float], attack: Tuple[float, float],
                   decay: Tuple[float, float], sustain: Tuple[float, float]) -> dict:
    return {"feg_amount": _lin(rng, *amount), "feg_attack": _log(rng, *attack),
            "feg_decay": _log(rng, decay[0] * 2.7, decay[1] * 2.7), "feg_sustain": _lin(rng, *sustain),
            "feg_release": _log(rng, 0.6, 3.0)}


def _bass(rng: random.Random) -> dict:
    p = {"waveform": rng.choice(WAVEFORMS_RICH + ["sine"]), "octave": rng.choice([-2, -1, -1]),
         "voice_type": rng.choices(["mono", "poly"], [65, 35])[0],
         "cutoff": _log(rng, 250, 1100, 1), "resonance": _lin(rng, 0.15, 0.5),
         "attack": _log(rng, 0.008, 0.02), "decay": _log(rng, 0.27, 1.08),
         "sustain": _lin(rng, 0.4, 0.9), "release": _log(rng, 0.3, 0.8),
         "filter_drive": round(rng.choice([1.0, 1.0, 1.3, 1.6]), 1)}
    p.update(_filter_motion(rng, (0.2, 0.4), (0.008, 0.02), (0.1, 0.35), (0.0, 0.2)))
    if _chance(rng, 0.5):
        p.update(_layer(rng, rng.choice(["sine", "square"]), rng.choice([0.0, 6.0, -OCTAVE]),
                        (0.3, 0.5)))
    if _chance(rng, 0.3):
        p.update(_chorus(rng, (0.1, 0.25), voices=(2, 2)))
    return p


def _lead(rng: random.Random) -> dict:
    p = {"waveform": rng.choice(WAVEFORMS_RICH), "octave": rng.choice([0, 0, 1]),
         "voice_type": rng.choices(["mono", "unison", "poly"], [50, 30, 20])[0],
         "cutoff": _log(rng, 1800, 8000, 1), "resonance": _lin(rng, 0.15, 0.5),
         "attack": _log(rng, 0.008, 0.03), "decay": _log(rng, 0.54, 1.62),
         "sustain": _lin(rng, 0.6, 0.9), "release": _log(rng, 0.6, 1.5),
         "filter_drive": round(rng.choice([1.0, 1.3, 1.6]), 1)}
    p.update(_filter_motion(rng, (0.08, 0.25), (0.008, 0.05), (0.2, 0.6), (0.2, 0.6)))
    if _chance(rng, 0.7):
        p.update(_layer(rng, p["waveform"], _lin(rng, 5.0, 14.0), (0.35, 0.6)))
    p.update(_chorus(rng, (0.15, 0.45)))
    if _chance(rng, 0.6):
        p.update(_echo(rng, (0.15, 0.45), (0.25, 0.5), (0.15, 0.3)))
    if _chance(rng, 0.5):
        p.update({"lfo_target": "vco", "lfo_shape": "sine", "lfo_freq": _lin(rng, 4.5, 6.5),
                  "lfo_depth": _lin(rng, 0.05, 0.2)})
    return p


def _pad(rng: random.Random) -> dict:
    p = {"waveform": rng.choice(WAVEFORMS_RICH[:2] + ["triangle"]), "octave": rng.choice([-1, 0, 0]),
         "voice_type": "poly",
         "cutoff": _log(rng, 500, 2500, 1), "resonance": _lin(rng, 0.1, 0.35),
         "attack": _log(rng, 0.4, 1.6), "decay": _log(rng, 1.35, 4.05),
         "sustain": _lin(rng, 0.7, 0.95), "release": _log(rng, 3.0, 6.0),
         "hpf_cutoff": _log(rng, 40, 200, 1)}
    p.update(_filter_motion(rng, (0.05, 0.2), (0.6, 1.5), (1.5, 3.0), (0.4, 0.7)))
    p.update(_layer(rng, rng.choice(["sawtooth", p["waveform"]]), _lin(rng, 4.0, 10.0), (0.4, 0.6)))
    p.update(_chorus(rng, (0.35, 0.55), voices=(3, 4)))
    if _chance(rng, 0.5):
        p.update(_echo(rng, (0.3, 0.55), (0.35, 0.55), (0.15, 0.25)))
    p.update({"lfo_target": "vcf", "lfo_shape": "sine", "lfo_freq": _lin(rng, 0.1, 0.4),
              "lfo_depth": _lin(rng, 0.1, 0.3)})
    return p


def _pluck(rng: random.Random) -> dict:
    p = {"waveform": rng.choice(WAVEFORMS_RICH + ["triangle"]), "octave": rng.choice([0, 0, 1]),
         "voice_type": "poly",
         "cutoff": _log(rng, 900, 3500, 1), "resonance": _lin(rng, 0.2, 0.55),
         "attack": 0.008, "decay": _log(rng, 0.32, 0.94), "sustain": _lin(rng, 0.0, 0.12),
         "release": _log(rng, 0.4, 1.0)}
    p.update(_filter_motion(rng, (0.25, 0.5), (0.008, 0.012), (0.1, 0.3), (0.0, 0.05)))
    if _chance(rng, 0.4):
        p.update(_layer(rng, p["waveform"], _lin(rng, 5.0, 12.0), (0.3, 0.5)))
    if _chance(rng, 0.5):
        p.update(_echo(rng, (0.2, 0.4), (0.25, 0.45), (0.15, 0.3)))
    if _chance(rng, 0.4):
        p.update(_chorus(rng, (0.15, 0.35), voices=(2, 2)))
    return p


def _keys(rng: random.Random) -> dict:
    p = {"waveform": rng.choice(WAVEFORMS_SOFT), "octave": 0, "voice_type": "poly",
         "cutoff": _log(rng, 2500, 9000, 1), "resonance": _lin(rng, 0.05, 0.2),
         "attack": _log(rng, 0.008, 0.02), "decay": _log(rng, 0.81, 2.43),
         "sustain": _lin(rng, 0.5, 0.9), "release": _log(rng, 0.4, 1.5)}
    p.update(_filter_motion(rng, (0.05, 0.15), (0.008, 0.02), (0.2, 0.5), (0.3, 0.6)))
    if _chance(rng, 0.6):
        p.update(_layer(rng, rng.choice(["sine", "square"]), rng.choice([OCTAVE, OCTAVE, FIFTH + OCTAVE]),
                        (0.2, 0.4)))
    p.update(_chorus(rng, (0.2, 0.4), voices=(2, 2)))
    if _chance(rng, 0.4):
        p.update({"lfo_target": "vca", "lfo_shape": "sine", "lfo_freq": _lin(rng, 3.0, 6.0),
                  "lfo_depth": _lin(rng, 0.3, 0.6)})
    return p


def _brass(rng: random.Random) -> dict:
    p = {"waveform": "sawtooth", "octave": rng.choice([-1, 0, 0]), "voice_type": "poly",
         "cutoff": _log(rng, 700, 1800, 1), "resonance": _lin(rng, 0.15, 0.4),
         "attack": _log(rng, 0.02, 0.09), "decay": _log(rng, 0.81, 1.89),
         "sustain": _lin(rng, 0.7, 0.9), "release": _log(rng, 0.6, 1.5),
         "filter_drive": round(rng.choice([1.0, 1.3, 1.5]), 1)}
    p.update(_filter_motion(rng, (0.1, 0.25), (0.03, 0.12), (0.3, 0.6), (0.4, 0.6)))
    p.update(_layer(rng, "sawtooth", _lin(rng, 6.0, 12.0), (0.4, 0.55)))
    p.update(_chorus(rng, (0.1, 0.25), voices=(2, 2)))
    return p


def _bell(rng: random.Random) -> dict:
    p = {"waveform": rng.choice(["sine", "pure_sine", "triangle"]), "octave": rng.choice([0, 1]),
         "voice_type": "poly",
         "cutoff": _log(rng, 6000, 16000, 1), "resonance": _lin(rng, 0.0, 0.1),
         "hpf_cutoff": _log(rng, 100, 300, 1),
         "attack": 0.008, "decay": _log(rng, 2.7, 6.75), "sustain": 0.0,
         "release": _log(rng, 3.0, 6.0)}
    p.update(_layer(rng, rng.choice(["sine", "triangle"]), rng.choice(BELL_PARTIALS), (0.25, 0.45)))
    p.update(_echo(rng, (0.3, 0.5), (0.3, 0.5), (0.15, 0.3)))
    if _chance(rng, 0.5):
        p.update(_chorus(rng, (0.2, 0.35), voices=(2, 2)))
    return p


def _ambient(rng: random.Random) -> dict:
    p = {"waveform": rng.choice(["sine", "triangle", "sawtooth"]), "octave": rng.choice([-1, 0, 0, 1]),
         "voice_type": "poly",
         "cutoff": _log(rng, 600, 4000, 1), "resonance": _lin(rng, 0.1, 0.35),
         "attack": _log(rng, 0.8, 2.0), "decay": _log(rng, 2.16, 5.4),
         "sustain": _lin(rng, 0.8, 1.0), "release": _log(rng, 5.0, 10.0)}
    p.update(_filter_motion(rng, (0.05, 0.15), (0.8, 1.8), (1.5, 3.0), (0.5, 0.8)))
    p.update(_layer(rng, rng.choice(["sine", "triangle", "sawtooth"]),
                    rng.choice([_lin(rng, 7.0, 20.0), FIFTH, OCTAVE]), (0.35, 0.55)))
    p.update(_chorus(rng, (0.3, 0.5), voices=(3, 4)))
    p.update(_echo(rng, (0.35, 0.6), (0.5, 0.7), (0.3, 0.45)))
    p.update({"lfo_target": "vcf", "lfo_shape": rng.choice(["sine", "sine", "sample_hold"]),
                  "lfo_freq": _lin(rng, 0.1, 0.5), "lfo_depth": _lin(rng, 0.2, 0.45)})
    return p


ARCHETYPES: Dict[str, Callable[[random.Random], dict]] = {
    "Bass": _bass, "Lead": _lead, "Pad": _pad, "Pluck": _pluck,
    "Keys": _keys, "Brass": _brass, "Bell": _bell, "Ambient": _ambient,
}

# What a roll resets before it applies its own choices, so nothing is left from the sound before
QUIET = {
    "noise_level": 0.0, "hpf_cutoff": 20.0, "hpf_resonance": 0.0, "filter_drive": 1.0,
    "filter_routing": "lp_hp",
    "rank2_enabled": False, "rank2_waveform": "sawtooth", "rank2_detune": 5.0, "rank2_mix": 0.5,
    "lfo_freq": 1.0, "lfo_depth": 0.0, "lfo_shape": "sine", "lfo_target": "all",
    "delay_time": 0.25, "delay_feedback": 0.3, "delay_mix": 0.0,
    "chorus_rate": 0.5, "chorus_depth": 0.0, "chorus_mix": 0.0, "chorus_voices": 2,
    "feg_attack": 0.01, "feg_decay": 0.3, "feg_sustain": 0.0, "feg_release": 0.3, "feg_amount": 0.0,
}


def roll_patch(rng: Optional[random.Random] = None, archetype: Optional[str] = None
               ) -> Tuple[str, dict]:
    """Return (archetype name, settings) for a complete patch of that archetype."""
    rng = rng or random.Random()
    name = archetype or rng.choice(list(ARCHETYPES))
    settings = dict(QUIET)
    settings.update(ARCHETYPES[name](rng))
    settings["amp_level"] = 0.95
    return name, settings
