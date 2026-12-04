# ABOUTME: Where everything is in the PSTR piano, seen from above: each key's string length and slant, the bass
# ABOUTME: strings crossing the tenor, the two bridges, and from where a note reaches the listener's two ears.
import functools
import math
from typing import NamedTuple, Tuple

import numpy as np

# Typical concert grand dimensions in metres, not the measurements of one instrument
FIRST_LONG_BRIDGE_KEY = 41           # below it the wound bass strings cross over to their own bridge
_LENGTH_MIDI = np.array([21.0, 33.0, 40.0, 41.0, 48.0, 60.0, 72.0, 84.0, 96.0, 108.0])
_LENGTH = np.array([2.01, 1.75, 1.52, 1.45, 1.12, 0.65, 0.34, 0.175, 0.095, 0.052])
_KEY_WIDTH = 0.01405                 # from one key's strings to the next along the hammer line
_MIDDLE_KEY = 64.5
_STRUCK_AT = 0.12                    # the share of a string on the player's side of the hammer
# Slant of the strings in degrees, away from the player and towards the right
_BASS_MIDI, _BASS_SLANT = np.array([21.0, 40.0]), np.array([24.0, 18.0])
_LONG_MIDI, _LONG_SLANT = np.array([41.0, 60.0, 84.0]), np.array([-16.0, -6.0, 0.0])
_SOURCE_ALONG = 0.2                  # how far from the hammer towards the bridge a note seems to come from
_BLEND_KEYS = 4                      # keys each side whose slants are heard together, so the break is no leap

# The listener: metres behind the hammer line, and above the strings. Close listening places nothing
_SEATS = {"player": (0.45, 0.45), "room": (3.0, 0.7)}
_HALF_HEAD = 0.09                    # from the middle of the head to an ear
_SOUND_SPEED = 343.0
_PAN_PER_SINE = 0.50                 # how far off centre a note is put, by the sine of its direction
_PAN_MOST = 0.25
_DELAY_SHARE = 0.45                  # of the true time between the ears, so mono does not turn hollow
_DELAY_MOST = 0.0003
_DELAY_CYCLES = 0.12                 # and never more than this share of the note's own period
_SHADE_PER_SINE = 0.6                # how much of the far ear's sound passes behind the head
# Binaural listening, for headphones: the player's seat with a round head between the ears
_HEAD_RADIUS = 0.0875
_NEAR_BRIGHTER, _FAR_DULLER = 1.1, 1.3      # the highs at each ear, by the sine of the direction
_FARTHEST_HIGHS = 0.18               # what is left of them at the most shaded ear
_HEAD_SIDE = 0.0                     # no stereo spread: it would pull the low notes off the head's side


class Placement(NamedTuple):
    pan: float                       # 0 left, 1 right
    delay_left: float                # seconds each ear hears it after the other (one of them is 0)
    delay_right: float
    shade_left: float                # share of each ear's sound dulled by the head
    shade_right: float
    side: float = 1.0                # share of the usual stereo spread


class HeadPlacement(NamedTuple):
    """How a note reaches the two ears of a round head: for headphones."""
    delay_left: float                # seconds each ear hears it after the other (one of them is 0)
    delay_right: float
    bright_left: float               # how strong the highs are at each ear; the lows go round the head
    bright_right: float
    pan: float = 0.5                 # the head sets left and right, no pan control does
    side: float = _HEAD_SIDE


def _head(note: int) -> HeadPlacement:
    behind, above = _SEATS["player"]
    x, y = _source(note)
    ahead = math.hypot(y + behind, above)
    angle = math.atan2(x, ahead)                      # to the right of straight ahead
    sine = math.sin(angle)
    later = _HEAD_RADIUS / _SOUND_SPEED * (abs(angle) + abs(sine))      # round the head, as Woodworth has it
    near, far = 1.0 + _NEAR_BRIGHTER * abs(sine), max(_FARTHEST_HIGHS, 1.0 - _FAR_DULLER * abs(sine))
    even = math.sqrt(0.5 * (near * near + far * far))     # the two ears' highs together stay as strong
    near, far = near / even, far / even
    return HeadPlacement(later if sine > 0.0 else 0.0, later if sine < 0.0 else 0.0,
                         far if sine > 0.0 else near, near if sine > 0.0 else far)


def string_length(note: int) -> float:
    """Speaking length in metres."""
    return float(np.interp(note, _LENGTH_MIDI, _LENGTH))


def on_bass_bridge(note: int) -> bool:
    return note < FIRST_LONG_BRIDGE_KEY


def hammer_point(note: int) -> Tuple[float, float]:
    """Where the hammer meets the strings: (metres right of the middle, metres away from the player)."""
    return ((note - _MIDDLE_KEY) * _KEY_WIDTH, 0.0)


def _along(note: int, share: float) -> Tuple[float, float]:
    """The point a share of the way from the hammer to the bridge."""
    slant = (np.interp(note, _BASS_MIDI, _BASS_SLANT) if on_bass_bridge(note)
             else np.interp(note, _LONG_MIDI, _LONG_SLANT))
    reach = share * (1.0 - _STRUCK_AT) * string_length(note)
    x, y = hammer_point(note)
    return (x + reach * math.sin(math.radians(slant)), y + reach * math.cos(math.radians(slant)))


def bridge_point(note: int) -> Tuple[float, float]:
    return _along(note, 1.0)


def _source(note: int) -> Tuple[float, float]:
    """Where a note seems to come from. Its neighbours' strings share the board around it, so their
    sideways reach is averaged in."""
    around = range(max(21, note - _BLEND_KEYS), min(108, note + _BLEND_KEYS) + 1)
    leans = [_along(k, _SOURCE_ALONG)[0] - hammer_point(k)[0] for k in around]
    return (hammer_point(note)[0] + sum(leans) / len(leans), _along(note, _SOURCE_ALONG)[1])


@functools.lru_cache(maxsize=512)
def placement(note: int, position: str):
    """How a note reaches a listener's ears: a Placement from the seat or the room, a HeadPlacement
    for binaural listening, None when listening close."""
    if position == "binaural":
        return _head(note)
    if position not in _SEATS:
        return None
    behind, above = _SEATS[position]
    x, y = _source(note)
    ahead = y + behind
    sine = x / math.sqrt(x * x + ahead * ahead + above * above)
    left, right = (math.sqrt((x - ear) ** 2 + ahead ** 2 + above ** 2) for ear in (-_HALF_HEAD, _HALF_HEAD))
    most = min(_DELAY_MOST, _DELAY_CYCLES / (440.0 * 2.0 ** ((note - 69) / 12.0)))
    later = max(-most, min(most, _DELAY_SHARE * (right - left) / _SOUND_SPEED))
    shade = _SHADE_PER_SINE * abs(sine)
    pan = 0.5 + max(-_PAN_MOST, min(_PAN_MOST, _PAN_PER_SINE * sine))
    return Placement(pan, max(0.0, -later), max(0.0, later),
                     shade if sine > 0.0 else 0.0, shade if sine < 0.0 else 0.0)
