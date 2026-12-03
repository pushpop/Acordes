# ABOUTME: Pins the sound of the quick PSTR string renderer against the plain way of working it out, one
# ABOUTME: oscillator per partial and sample. Run: uv run python -m pytest tests/test_piano_render_speed.py -q
import math

import numpy as np
import pytest

from music.piano_seat import keybed_thump
from music.piano_strings import (_CONTROL_STEP, _DAMPER_SECONDS, _POLARISATION_CENTS, MAX_PARTIALS,
                                 render_strings, strike_model)

RATE = 48000


def plain_render(model, frequency, age, frame_count, phases, since_release=None):
    """The same sound the long way round: every partial's cosine and sine at every sample."""
    count = len(model.amps)
    nodes = -(-frame_count // _CONTROL_STEP) + 1
    local = np.arange(nodes) * _CONTROL_STEP / RATE
    t = age + local
    hz = frequency * model.freq_scale
    apart = hz[None, :] * (2.0 ** (model.string_cents / 1200.0) - 1.0)[:, None]
    if model.beat_scale is not None:
        apart = apart * model.beat_scale[None, :]
    angle = 2.0 * math.pi * apart[:, :, None] * t[None, None, :] + model.string_phase[:, :, None]
    beating = (model.string_weights[:, None, None] * np.exp(1j * angle)).sum(axis=0)
    other = (hz * (2.0 ** (_POLARISATION_CENTS / 1200.0) - 1.0))[:, None]
    polarised = np.exp(1j * (2.0 * math.pi * other * t[None, :] + model.pol_phase[:, None]))
    prompt = model.fast_share[:, None] * np.exp(-t / model.fast_tau[:, None])
    after = ((1.0 - model.fast_share - model.pol_share)[:, None] * np.exp(-t / model.slow_tau[:, None]) * beating
             + model.pol_share * np.exp(-t / model.pol_tau[:, None]) * polarised)
    gain = (prompt + after) * (1.0 - np.exp(-t / model.rise_tau[:, None])) * model.amps[:, None]
    if since_release is not None:
        gain = gain * np.exp(-(since_release + local)[None, :] * np.arange(count)[:, None] / _DAMPER_SECONDS)
    n = np.arange(frame_count)
    position = n / _CONTROL_STEP
    nodes_at = np.arange(nodes)
    full = np.array([np.interp(position, nodes_at, g.real) + 1j * np.interp(position, nodes_at, g.imag)
                     for g in gain])
    increments = 2.0 * math.pi * hz / RATE
    turn = phases[:count, None] + increments[:, None] * n[None, :]
    drift = 0.0
    if model.glide > 0.0:
        lift = lambda s: model.glide * model.glide_tau * (1.0 - np.exp(-s / model.glide_tau))
        turn = turn + 2.0 * math.pi * hz[:, None] * (lift(age + n / RATE) - lift(age))[None, :]
        drift = 2.0 * math.pi * hz * (lift(age + frame_count / RATE) - lift(age))
    signal = (full * np.exp(1j * turn)).real.sum(axis=0)
    ahead = phases.copy()
    ahead[:count] = np.mod(phases[:count] + increments * frame_count + drift, 2.0 * math.pi)
    return signal.astype(np.float32), ahead


@pytest.mark.parametrize("note, velocity, frames", [(33, 1.0, 480), (60, 0.8, 480), (60, 0.3, 256),
                                                    (84, 1.0, 1024), (48, 0.7, 100), (96, 0.5, 2048)])
@pytest.mark.parametrize("released", [False, True])
def test_the_quick_renderer_sounds_the_same(note, velocity, frames, released):
    frequency = 440.0 * 2 ** ((note - 69) / 12)
    model = strike_model(note, velocity, frequency, 0.5, RATE, np.random.default_rng(4), 1.0)
    quick = plain = np.zeros(MAX_PARTIALS)
    quick[:len(model.amps)] = model.start_phase
    plain = quick.copy()
    for block in range(6):
        age = block * frames / RATE
        since = age if released else None
        a, quick = render_strings(model, frequency, age, frames, RATE, quick, since)
        b, plain = plain_render(model, frequency, age, frames, plain, since)
        assert a.dtype == np.float32 and len(a) == frames
        # Within 55 dB of the same: the pitch glide is drawn straight between control points
        assert np.sqrt(np.mean((a - b) ** 2)) < 0.0018 * np.sqrt(np.mean(b ** 2)) + 1e-6
        assert np.allclose(np.angle(np.exp(1j * (quick - plain))), 0.0, atol=1e-6)


def test_a_bent_note_or_another_buffer_size_still_sounds_the_same():
    # What is kept from one buffer to the next must follow the pitch and the buffer size
    model = strike_model(60, 0.8, 261.6, 0.5, RATE, np.random.default_rng(4), 1.0)
    quick = np.zeros(MAX_PARTIALS)
    quick[:len(model.amps)] = model.start_phase
    plain, age = quick.copy(), 0.0
    for frequency, frames in [(261.6, 480), (270.0, 480), (270.0, 256), (261.6, 480)]:
        a, quick = render_strings(model, frequency, age, frames, RATE, quick)
        b, plain = plain_render(model, frequency, age, frames, plain)
        age += frames / RATE
        assert np.sqrt(np.mean((a - b) ** 2)) < 0.0018 * np.sqrt(np.mean(b ** 2)) + 1e-6


def test_the_key_s_thud_is_the_same_shape_every_time_and_the_caller_may_write_on_it():
    first = keybed_thump(0.8, RATE)
    kept = first.copy()
    first[:] = 0.0
    assert np.array_equal(keybed_thump(0.8, RATE), kept)
    softer = keybed_thump(0.3, RATE)
    assert np.allclose(softer / np.abs(softer).max(), kept / np.abs(kept).max(), atol=1e-6)
