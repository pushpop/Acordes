# ABOUTME: The synth settings the "tine" electric piano holds still, shared by the engine and the Synth screen.
# ABOUTME: Stored settings are never overwritten; these values apply only while the tine waveform is chosen.

# An electric piano has its own strike and fade, no filter envelope or resonance,
# a tremolo that moves only the volume, one voice for every key and no second oscillator
TINE_FIXED = {
    "attack": 0.008,
    "decay": 0.01,
    "sustain": 1.0,
    "feg_amount": 0.0,
    "resonance": 0.05,
    "hpf_resonance": 0.0,
    "filter_routing": "lp_hp",
    "key_tracking": 0.5,
    "lfo_target": "vca",
    "voice_type": "poly",
    "rank2_enabled": False,
}
# The bass cut stays a tone control: higher would take the note away
TINE_HPF_MAX = 300.0
