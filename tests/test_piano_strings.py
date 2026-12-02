# ABOUTME: Tests the struck-string piano model of the PSTR wave: strings per note, the hammer's spectrum and
# ABOUTME: touch, decay of each partial on its own clock, beating. Run: uv run python -m pytest tests/test_piano_strings.py -q
import numpy as np
import pytest

from music.piano_strings import (MAX_PARTIALS, body_gain, hammer_knock, render_strings, string_count,
                                 strike_model)

RATE = 48000


def frequency(note):
    return 440.0 * 2.0 ** ((note - 69) / 12.0)


def strike(note=60, velocity=0.7, decay=0.5, variation=0.0, seed=1):
    return strike_model(note, velocity, frequency(note), decay, RATE, np.random.default_rng(seed), variation)


def play(model, note=60, seconds=1.0, since_release=None):
    phases = np.zeros(MAX_PARTIALS)
    phases[:len(model.start_phase)] = model.start_phase
    out, age, size = [], 0.0, 256
    for _ in range(int(seconds * RATE / size)):
        block, phases = render_strings(model, frequency(note), age, size, RATE, phases, since_release)
        out.append(block)
        age += size / RATE
        if since_release is not None:
            since_release += size / RATE
    return np.concatenate(out)


def spectrum(audio, start, end):
    part = audio[int(start * RATE):int(end * RATE)]
    return np.abs(np.fft.rfft(part * np.hanning(len(part)))), np.fft.rfftfreq(len(part), 1 / RATE)


def partial_level(audio, hz, start, end, width=4.0):
    mags, freqs = spectrum(audio, start, end)
    return float(mags[np.abs(freqs - hz) < width].max())


def test_strings_per_note_go_from_one_in_the_bass_to_three_in_the_treble():
    assert string_count(24) == 1 and string_count(40) == 2
    assert string_count(60) == 3 and string_count(100) == 3


def test_partials_are_inharmonic_and_stay_below_nyquist():
    model = strike(note=96)
    assert model.freq_scale[1] > 2.0 and model.freq_scale[5] > 6.0         # stretched upwards
    assert all(frequency(96) * s < 0.45 * RATE for s in model.freq_scale)
    assert len(strike(note=36).freq_scale) > len(strike(note=96).freq_scale) > 2
    assert len(strike(note=36).freq_scale) <= MAX_PARTIALS


def test_a_harder_key_is_brighter():
    soft, hard = strike(velocity=0.2), strike(velocity=1.0)
    def brightness(m):
        share = m.amps ** 2
        return float((share * m.freq_scale).sum() / share.sum())
    assert brightness(hard) > brightness(soft) * 1.5


def test_the_hammer_strike_point_weakens_the_partials_it_sits_on():
    model = strike(note=60, velocity=1.0)
    x0 = model.strike_point
    n = int(round(1.0 / x0))                                # the partial with a node at the hammer
    neighbours = (model.amps[n - 2] + model.amps[n]) / 2
    assert model.amps[n - 1] < neighbours * 0.5


def test_higher_partials_die_before_lower_ones():
    model = strike(note=60)
    assert model.slow_tau[0] > model.slow_tau[3] > model.slow_tau[8]
    assert model.slow_tau[0] > strike(note=84).slow_tau[0] > strike(note=100).slow_tau[0]


def test_the_partial_decay_control_sets_how_fast_the_highs_fade():
    bright, dull = strike(decay=0.0), strike(decay=1.0)
    assert dull.slow_tau[6] < bright.slow_tau[6] * 0.5


def test_a_note_rings_on_without_the_envelope_and_fades_by_itself():
    audio = play(strike(note=60), seconds=4.0)
    rms = lambda a, b: float(np.sqrt(np.mean(audio[int(a * RATE):int(b * RATE)] ** 2)))
    assert 0.015 < rms(3.4, 4.0) / rms(0.1, 0.4) < 0.6


def test_highs_fade_faster_than_the_fundamental():
    model = strike(note=60)
    audio = play(model, seconds=3.0)
    f = frequency(60)
    share = lambda a, b: (partial_level(audio, model.freq_scale[3] * f, a, b, 6.0)
                          / partial_level(audio, f, a, b, 6.0))
    assert share(0.6, 1.1) < share(0.05, 0.55) * 0.5


def test_unison_strings_beat():
    model = strike(note=60, velocity=0.7)
    audio = play(model, seconds=3.0)
    f = frequency(60)
    # The level of the fundamental swells and falls as the strings drift apart and together
    block = RATE // 20
    t = np.arange(len(audio)) / RATE
    track = np.array([np.abs(np.dot(audio[i:i + block], np.exp(-2j * np.pi * f * t[i:i + block]))) for i in
                      range(int(0.3 * RATE), len(audio) - block, block)])
    slow = np.convolve(track, np.ones(5) / 5, mode="valid")
    assert (slow.max() - slow.min()) / slow.mean() > 0.04


def test_a_bass_note_has_a_single_steady_string():
    model = strike(note=24)
    assert len(model.string_cents) == 1


def test_every_strike_differs_a_little_unless_variation_is_off():
    a, b = strike(variation=1.0, seed=1), strike(variation=1.0, seed=2)
    assert not np.allclose(a.amps, b.amps) and not np.allclose(a.string_cents, b.string_cents)
    c, d = strike(variation=0.0, seed=1), strike(variation=0.0, seed=2)
    assert np.allclose(c.amps, d.amps) and np.allclose(c.string_cents, d.string_cents)


def test_the_damper_takes_the_highs_first():
    model = strike(note=60)
    held = play(model, seconds=1.5)
    damped = play(model, seconds=1.5, since_release=0.0)
    f = frequency(60)
    drop = lambda hz: partial_level(damped, hz, 1.0, 1.4, 8.0) / partial_level(held, hz, 1.0, 1.4, 8.0)
    assert drop(5 * f) < drop(f) * 0.5


def test_the_soundboard_thins_the_deep_bass_and_adds_a_few_resonances():
    gains = body_gain(np.array([30.0, 60.0, 300.0, 1000.0, 9000.0]))
    assert gains[0] < gains[1] < gains[2]
    assert gains.max() < 2.5 and gains.min() > 0.0


def test_the_hammer_knock_is_short_and_louder_for_a_harder_key():
    soft, hard = (hammer_knock(60, v, RATE, np.random.default_rng(3), 0.0) for v in (0.2, 1.0))
    assert len(hard) < 0.12 * RATE
    assert np.abs(hard).max() > np.abs(soft).max() * 4
    assert abs(hard[-1]) < 1e-3 * np.abs(hard).max() + 1e-6


def test_the_level_is_near_the_other_waves():
    audio = play(strike(note=60, velocity=0.8), seconds=0.3)
    level = float(np.sqrt(np.mean(audio[int(0.02 * RATE):] ** 2)))
    assert 0.2 < level < 0.7
    assert np.abs(audio).max() < 2.5          # the strike is peaky; the output stage rounds it off
