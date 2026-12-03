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
    assert model.freq_scale[1] > 2.0 and model.freq_scale[4] > 5.0         # stretched upwards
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
    # Gently: a piano's highs hold on far longer than a plucked string's
    assert share(0.6, 1.1) < share(0.05, 0.55) * 0.75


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
    shared = min(len(a.amps), len(b.amps))
    assert not np.allclose(a.amps[:shared], b.amps[:shared]) and not np.allclose(a.string_cents, b.string_cents)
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
    audio = play(strike(note=60, velocity=1.0), seconds=0.3)       # the hardest blow
    level = float(np.sqrt(np.mean(audio[int(0.02 * RATE):] ** 2)))
    assert 0.2 < level < 0.7
    assert np.abs(audio).max() < 2.5          # the strike is peaky; the output stage rounds it off


# ── Voicing knobs: each sits at 0.5 for the sound above ──────────

def voiced(**knobs):
    return strike_model(60, 0.7, frequency(60), 0.5, RATE, np.random.default_rng(1), 0.0, **knobs)


def test_the_voicing_knobs_at_the_middle_change_nothing():
    plain = strike(note=60, velocity=0.7)
    middle = voiced(hardness=0.5, detune=0.5, body=0.5, stiffness=0.5)
    assert np.allclose(plain.amps, middle.amps) and np.allclose(plain.freq_scale, middle.freq_scale)
    assert np.allclose(plain.string_cents, middle.string_cents)


def test_harder_felt_is_brighter_at_the_same_touch():
    soft, hard = voiced(hardness=0.1), voiced(hardness=0.9)
    reach = lambda m: float((m.amps ** 2 * m.freq_scale).sum() / (m.amps ** 2).sum())
    assert reach(hard) > reach(soft) * 1.4


def test_detune_zero_makes_clean_unisons_and_one_makes_them_wide():
    clean, wide = voiced(detune=0.0), voiced(detune=1.0)
    assert np.allclose(clean.string_cents, 0.0)
    assert np.ptp(wide.string_cents) > 2 * np.ptp(voiced(detune=0.5).string_cents) * 0.9


def test_stiffness_stretches_the_partials():
    loose, stiff = voiced(stiffness=0.0), voiced(stiffness=1.0)
    assert stiff.freq_scale[7] > loose.freq_scale[7] * 1.01
    assert loose.freq_scale[7] < voiced().freq_scale[7] < stiff.freq_scale[7]


def test_body_scales_the_soundboard_colour_and_the_knock():
    dry, wet = voiced(body=0.0), voiced(body=1.0)
    shared = min(len(dry.amps), len(wet.amps))
    assert not np.allclose(dry.amps[:shared], wet.amps[:shared])
    quiet = hammer_knock(60, 0.8, RATE, np.random.default_rng(3), 0.0, body=0.0)
    loud = hammer_knock(60, 0.8, RATE, np.random.default_rng(3), 0.0, body=1.0)
    assert np.abs(loud).max() > np.abs(quiet).max() * 2


# ── The sound builds up, and thick strings glide ─────────────────

def level_at(audio, hz, start, end):
    part = audio[int(start * RATE):int(end * RATE)]
    t = np.arange(len(part)) / RATE
    return float(abs(np.dot(part * np.hanning(len(part)), np.exp(-2j * np.pi * hz * t))))


def test_the_low_partials_build_up_over_a_few_tens_of_milliseconds():
    model = strike(note=40, velocity=0.8)
    audio = play(model, note=40, seconds=0.4)
    f = frequency(40)
    assert level_at(audio, f, 0.0, 0.012) < 0.5 * level_at(audio, f, 0.05, 0.062)


def test_higher_partials_and_higher_keys_build_up_sooner():
    assert strike(note=40).rise_tau[0] > strike(note=40).rise_tau[6]
    assert strike(note=40).rise_tau[0] > strike(note=84).rise_tau[0] * 3
    assert strike(note=40, velocity=0.2).rise_tau[0] > strike(note=40, velocity=1.0).rise_tau[0]


def pitch_of(audio, f, a, b):
    part = audio[int(a * RATE):int(b * RATE)]
    mags = np.abs(np.fft.rfft(part * np.hanning(len(part)), 1 << 21))
    freqs = np.fft.rfftfreq(1 << 21, 1 / RATE)
    near = (freqs > f * 0.98) & (freqs < f * 1.02)
    return freqs[near][np.argmax(mags[near])]


def test_a_string_struck_hard_starts_sharp_and_falls_as_it_quietens():
    # The tension a big swing adds raises the pitch; it falls away with the swing
    hard, soft = strike(note=36, velocity=1.0), strike(note=36, velocity=0.2)
    assert hard.glide > 10.0 * soft.glide > 0.0
    assert 0.004 < hard.glide < 0.006                         # about 7 to 10 cents at the strongest
    assert hard.glide_tau > 0.25
    audio = play(hard, note=36, seconds=1.2)
    assert pitch_of(audio, frequency(36), 0.0, 0.15) > pitch_of(audio, frequency(36), 0.9, 1.2) * 1.0008


def test_the_treble_glides_too_only_a_little_less():
    bass, middle, treble = (strike(note=n, velocity=1.0).glide for n in (36, 73, 96))
    assert bass >= middle > treble > 0.3 * bass
    model = strike(note=73, velocity=1.0)
    audio = play(model, note=73, seconds=1.2)
    assert pitch_of(audio, frequency(73), 0.0, 0.15) > pitch_of(audio, frequency(73), 0.9, 1.2) * 1.0008


def extra_loss(note, hz):
    """How much faster than the fundamental the partial nearest `hz` dies (per second)."""
    model = strike(note=note)
    sideways = len(model.amps) - model.phantoms - model.longitudinal
    k = int(np.argmin(np.abs(model.freq_scale[:sideways] * frequency(note) - hz)))
    return 1.0 / model.slow_tau[k] - 1.0 / model.slow_tau[0], model.freq_scale[k] * frequency(note)


def test_a_partial_dies_by_its_frequency_not_its_number():
    # The losses grow with frequency (Chabassier et al. 2012): partials near the same pitch of two notes
    # die about as fast, whatever their number
    (a, fa), (b, fb) = extra_loss(66, 2200.0), extra_loss(78, 2200.0)
    assert abs(fa - fb) < 250.0
    assert abs(a - b) < 0.2 * max(a, b)


def test_the_losses_climb_steeply_in_the_highs():
    low, _ = extra_loss(66, 4000.0)
    high, _ = extra_loss(66, 8000.0)
    assert high > 2.5 * low > 0.0


def test_thick_strings_lose_their_highs_faster():
    # At the same frequency a wound bass string loses more than a plain one
    assert extra_loss(33, 1000.0)[0] > 1.5 * extra_loss(70, 1000.0)[0]


# ── Round, not glassy, in the high register ──────────────────────

def test_the_highest_partials_of_the_treble_are_rounded_off():
    for note in (84, 96, 100):
        model = strike(note=note, velocity=1.0)
        power = model.amps ** 2
        hz = model.freq_scale * frequency(note)
        assert power[hz > 8000].sum() / power.sum() < 0.06


def test_the_treble_hammer_knock_has_a_wooden_body():
    knock = hammer_knock(90, 1.0, RATE, np.random.default_rng(1), 0.0)
    power = np.abs(np.fft.rfft(knock, 4096)) ** 2
    freqs = np.fft.rfftfreq(4096, 1 / RATE)
    assert power[(freqs > 300) & (freqs < 1500)].sum() / power.sum() > 0.02


# ── Coupled strings: a loud prompt sound, a soft long aftersound ─

def test_each_string_has_a_second_polarisation_that_rings_longer():
    model = strike(note=60)
    assert model.pol_share > 0.0
    assert np.all(model.pol_tau > 2.0 * model.slow_tau)


def test_the_prompt_sound_does_not_beat_but_the_aftersound_does():
    audio = play(strike(note=60), seconds=3.0)
    f = frequency(60)
    block = RATE // 20
    t = np.arange(len(audio)) / RATE
    def track(a, b):
        return np.array([np.abs(np.dot(audio[i:i + block], np.exp(-2j * np.pi * f * t[i:i + block])))
                         for i in range(int(a * RATE), int(b * RATE) - block, block // 2)])
    early, late = track(0.05, 0.4), track(1.0, 2.8)
    swing = lambda v: float((v.max() - v.min()) / v.mean())
    # While the strings are still moving together the level only falls; later it swells and dips
    assert np.all(np.diff(np.convolve(early, np.ones(3) / 3, mode="valid")) < 0.02 * early.max())
    assert swing(late) > 0.08


def test_a_note_with_three_strings_has_a_loud_prompt_sound_and_a_soft_aftersound():
    audio = play(strike(note=60, velocity=0.8), seconds=2.5)
    rms = lambda a, b: float(np.sqrt(np.mean(audio[int(a * RATE):int(b * RATE)] ** 2)))
    assert rms(0.05, 0.2) > 2.0 * rms(0.8, 1.0)                  # the prompt sound dies away
    assert rms(1.8, 2.0) > 0.3 * rms(0.8, 1.0)                    # the aftersound lingers


# ── Stretch tuning, calmer high partials, longitudinal partials ──

def cents(model):
    return 1200.0 * np.log2(model.freq_scale[0] / np.sqrt(1.0 + model.stiffness))


def test_a_key_is_tuned_by_the_tuning_table():
    from music.piano_tuning import tuning_table
    table = tuning_table("tuner", "equal", 0)
    for note in (21, 60, 105):
        assert cents(strike(note=note)) == pytest.approx(table[note], abs=1e-6)
    assert cents(strike(note=21)) < -10.0 and cents(strike(note=105)) > 10.0


def test_a_strike_can_be_given_its_tuning():
    tuned = strike_model(64, 0.7, frequency(64), 0.5, RATE, np.random.default_rng(1), 0.0, tune_cents=-13.7)
    assert cents(tuned) == pytest.approx(-13.7, abs=1e-6)


def test_high_partials_beat_more_slowly_than_their_pitch_would_make_them():
    model = strike(note=58)
    assert model.beat_scale[0] == 1.0
    assert model.beat_scale[7] < 0.5
    assert np.all(np.diff(model.beat_scale) <= 0.0)


def test_a_thick_string_struck_hard_adds_longitudinal_partials():
    hard, soft = strike(note=33, velocity=1.0), strike(note=33, velocity=0.3)
    assert hard.phantoms > 0
    assert strike(note=84, velocity=1.0).phantoms == 0
    first = len(hard.amps) - hard.phantoms
    sums = [a + b for i, a in enumerate(hard.freq_scale[:8]) for b in hard.freq_scale[i:8]]
    for scale in hard.freq_scale[first:]:
        assert min(abs(scale - s) for s in sums) < 1e-9          # sums of two transverse partials
        assert np.min(np.abs(hard.freq_scale[:first] - scale)) > 1e-5       # not on a partial itself
    share = lambda m: float((m.amps[len(m.amps) - m.phantoms:] ** 2).sum() / (m.amps ** 2).sum())
    assert share(soft) < share(hard) * 0.6
    assert len(hard.amps) <= MAX_PARTIALS
    assert np.all(hard.slow_tau[first:] < hard.slow_tau[0])


# ── Longitudinal partials: the string stretching along its length ─

def longitudinal(model):
    first = len(model.amps) - model.phantoms - model.longitudinal
    return slice(first, first + model.longitudinal)


def test_a_bass_string_struck_hard_sounds_its_longitudinal_series():
    model = strike(note=36, velocity=1.0)
    assert model.longitudinal >= 2
    series = model.freq_scale[longitudinal(model)]
    assert 11.0 < series[0] < 17.0                      # about 14 times the note, as measured on a grand
    assert np.allclose(series / series[0], np.arange(1, len(series) + 1))     # a plain harmonic series
    assert len(model.amps) <= MAX_PARTIALS


def test_longitudinal_partials_grow_with_the_square_of_the_blow_and_belong_to_the_bass():
    share = lambda m: float((m.amps[longitudinal(m)] ** 2).sum() / (m.amps ** 2).sum())
    assert share(strike(note=36, velocity=0.4)) < 0.2 * share(strike(note=36, velocity=1.0))
    assert strike(note=84, velocity=1.0).longitudinal == 0


def test_the_longitudinal_wave_arrives_first_and_dies_sooner():
    # It travels ten to twenty times faster than the sideways wave: the "precursor" of a bass note
    model = strike(note=36, velocity=1.0)
    part = longitudinal(model)
    assert np.all(model.rise_tau[part] < 0.002)
    assert np.all(model.rise_tau[part] < 0.1 * model.rise_tau[0])
    assert np.all(model.slow_tau[part] < 0.5 * model.slow_tau[0])
