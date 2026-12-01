# ABOUTME: Tests the tine's geometry (length and thickness of a clamped rod) and how it shapes the sound.
# ABOUTME: Run with: uv run python -m pytest tests/test_tine_beam.py -q
import numpy as np
import pytest

from music.preset_manager import DEFAULT_PARAMS
from music.tine_beam import mode_ratios, tine_geometry
from tests.test_epiano_presets import RATE, loudness, render
from tests.test_tine_waveform import decibels, frequency, play

NOTES = range(21, 109)


# ── The rod ──────────────────────────────────────────────────────

def test_a_plain_clamped_rod_has_the_textbook_overtones():
    second, third = mode_ratios(0.0)
    assert second == pytest.approx(6.267, abs=0.002)
    assert third == pytest.approx(17.55, abs=0.01)


def test_a_weight_at_the_tip_spreads_the_overtones():
    second, third = mode_ratios(0.2)
    assert second == pytest.approx((4.2671 / 1.6164) ** 2, rel=0.002)
    assert third == pytest.approx((7.3184 / 1.6164) ** 2, rel=0.002)


def test_middle_c_at_the_usual_thickness_sounds_as_before():
    tine = tine_geometry(60, 0.5)
    assert tine.overtone_ratio == pytest.approx(7.11, abs=0.01)
    for value in (tine.length, tine.overtone_strength, tine.swing, tine.ring):
        assert value == pytest.approx(1.0, abs=0.001)


def test_lower_notes_have_longer_tines():
    lengths = [tine_geometry(n, 0.5).length for n in NOTES]
    assert all(a > b for a, b in zip(lengths, lengths[1:]))
    assert tine_geometry(36, 0.5).length == pytest.approx(2.0, rel=0.001)


def test_a_thicker_tine_is_longer_rings_longer_and_swings_less():
    thin, usual, thick = (tine_geometry(55, t) for t in (0.0, 0.5, 1.0))
    assert thin.length < usual.length < thick.length
    assert thin.ring < usual.ring < thick.ring
    assert thin.swing > usual.swing > thick.swing


def test_the_overtone_shifts_along_the_keyboard():
    ratios = [tine_geometry(n, 0.5).overtone_ratio for n in (28, 48, 60, 72, 96)]
    assert all(a < b for a, b in zip(ratios, ratios[1:]))
    assert 6.27 < ratios[0] < 6.8 and 8.0 < ratios[-1] < 11.0


def test_long_tines_swing_wider():
    assert tine_geometry(36, 0.5).swing > 1.05 > 0.95 > tine_geometry(84, 0.5).swing


def test_the_clank_belongs_to_the_low_notes():
    low, middle, high = (tine_geometry(n, 0.5).clank_strength for n in (33, 60, 90))
    assert low > middle * 2 and middle > high


@pytest.mark.parametrize("thickness", [0.0, 0.5, 1.0])
def test_every_note_gets_sensible_values(thickness):
    for note in NOTES:
        values = np.array(tine_geometry(note, thickness))
        assert np.isfinite(values).all() and (values >= 0).all()
        tine = tine_geometry(note, thickness)
        assert 0.3 < tine.overtone_strength < 2.5
        assert 0.5 < tine.swing < 1.7 and 0.5 < tine.ring < 1.6


# ── The sound ────────────────────────────────────────────────────

def test_the_overtone_is_heard_where_the_geometry_puts_it():
    f = frequency(43)
    tine = tine_geometry(43, 0.5)
    audio = play(note=43, velocity=120, tine_voicing=1.0, seconds=0.3)
    found = decibels(audio, tine.overtone_ratio * f, 0.01, 0.07, f)
    elsewhere = decibels(audio, 7.5 * f, 0.01, 0.07, f)
    assert found > elsewhere + 6


def test_a_low_note_clanks_briefly():
    f = frequency(36)
    hz = tine_geometry(36, 0.5).clank_ratio * f
    audio = play(note=36, velocity=127, tine_voicing=1.0, seconds=0.6)
    assert decibels(audio, hz, 0.0, 0.04, f) > decibels(audio, hz, 0.3, 0.5, f) + 15
    assert decibels(audio, hz, 0.0, 0.04, f) > -48


def test_a_thin_tine_is_brighter_than_a_thick_one():
    thin, thick = (play(note=55, velocity=110, tine_thickness=t, seconds=0.4)
                   for t in (0.0, 1.0))
    f = frequency(55)
    assert decibels(thin, 2 * f, 0.08, 0.35, f) > decibels(thick, 2 * f, 0.08, 0.35, f) + 2


def test_a_thick_tine_rings_longer_than_a_thin_one():
    kept = []
    for thickness in (0.0, 1.0):
        audio = play(note=60, tine_thickness=thickness, seconds=2.5)
        kept.append(loudness(audio, 2.0, 2.5) / loudness(audio, 0.05, 0.3))
    assert kept[1] > kept[0] * 1.2


@pytest.mark.parametrize("note, thickness", [(24, 0.0), (93, 0.0), (100, 1.0), (108, 0.0)])
def test_no_thickness_adds_tones_between_the_harmonics(note, thickness):
    f = frequency(note)
    audio = play(note=note, velocity=127, tine_bark=1.0, tine_thickness=thickness,
                 seconds=0.8)
    assert np.isfinite(audio).all()
    if note < 60:
        return
    part = audio.mean(axis=1)[int(0.35 * RATE):]
    spectrum = np.abs(np.fft.rfft(part * np.blackman(len(part))))
    frequencies = np.fft.rfftfreq(len(part), 1 / RATE)
    between = frequencies > 100
    for multiple in range(1, int(RATE / 2 / f) + 1):
        between &= np.abs(frequencies - multiple * f) > 60
    assert spectrum[between].max() < spectrum.max() * 0.003


def test_a_new_thickness_applies_from_the_next_key_press():
    from tests.test_tine_waveform import PLAIN
    from tests.test_voice_regression import make_engine

    def held(change):
        engine = make_engine(**PLAIN)
        engine._tine_variation = 0.0
        engine._tine_rng = np.random.default_rng(3)
        engine.note_on(55, 100)
        first = render(engine, 0.5)
        if change:
            engine.update_parameters(tine_thickness=1.0)
        return np.concatenate([first, render(engine, 0.5)])

    assert np.array_equal(held(False), held(True))


def test_thickness_is_a_preset_parameter():
    from tests.test_voice_regression import make_engine
    assert DEFAULT_PARAMS["tine_thickness"] == 0.5
    engine = make_engine(tine_thickness=0.8)
    assert engine.tine_thickness == 0.8
    assert engine.get_current_params()["tine_thickness"] == 0.8
    assert make_engine(tine_thickness=-1.0).tine_thickness == 0.0
