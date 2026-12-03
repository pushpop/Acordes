"""Real-time MIDI input processing."""
# ABOUTME: Handles MIDI input reading, note tracking, and velocity curve remapping.
# ABOUTME: Velocity is remapped through the user-selected curve (and humanized) before callbacks fire.
import ctypes
import platform
import re
import sys

import mido
from typing import Set, Optional, Callable
from threading import Lock
from music.velocity_curves import apply_curve
from music.humanize import VelocityHumanizer

IS_ARM = platform.machine() in ("armv7l", "aarch64")


def _keep_forever(port) -> None:
    """Give up a port without ever destroying it; the system takes it back when the program ends."""
    ctypes.pythonapi.Py_IncRef(ctypes.py_object(port))


def _unplugged(port) -> bool:
    """True when the keyboard behind an open port is no longer there."""
    # Windows ends each name with a number that moves as other devices come and go
    plain = lambda name: re.sub(r" \d+$", "", str(name))
    try:
        present = {plain(name) for name in mido.get_input_names()}
    except Exception:
        return False
    return plain(getattr(port, "name", "")) not in present


class MIDIInputHandler:
    """Handles MIDI input reading and note tracking."""

    def __init__(self, config_manager=None):
        self.port: Optional[mido.ports.BaseInput] = None
        self.active_notes: Set[int] = set()
        self.notes_lock = Lock()
        self._note_on_callback: Optional[Callable[[int, int], None]] = None
        self._note_off_callback: Optional[Callable[[int], None]] = None
        self._pitch_bend_callback: Optional[Callable[[int], None]] = None
        self._control_change_callback: Optional[Callable[[int, int], None]] = None
        # Called once when the MIDI port raises an error (device disconnected)
        self._disconnect_callback: Optional[Callable] = None
        # Optional config_manager reference for velocity curve lookup
        self._config_manager = config_manager
        self._humanizer = VelocityHumanizer()
        # Called on any NOTE_ON to signal user activity (idle detection hook).
        self._activity_callback: Optional[Callable] = None

    def open_device(self, device_name: str) -> bool:
        """Open a MIDI input device.

        Args:
            device_name: Name of the MIDI device to open (must not be None).

        Returns:
            True if device opened successfully, False otherwise.
        """
        if not device_name:
            self.close_device()
            return True  # Silently skip if no device name provided

        try:
            self.close_device()
            self.port = mido.open_input(device_name)
            return True
        except Exception as e:
            print(f"Error opening MIDI device: {e}")
            return False

    def close_device(self):
        """Close the current MIDI input device."""
        if self.port:
            try:
                # Windows: closing an unplugged keyboard fails inside the MIDI driver, and
                # trying again as the port is destroyed corrupts memory and crashes the program
                if sys.platform == "win32" and _unplugged(self.port):
                    _keep_forever(self.port)
                else:
                    self.port.close()
            except Exception as e:
                print(f"Error closing MIDI device: {e}")
                if sys.platform == "win32":
                    _keep_forever(self.port)
            finally:
                self.port = None

        with self.notes_lock:
            self.active_notes.clear()

    def set_callbacks(self, note_on: Callable[[int, int], None] = None,
                     note_off: Callable[[int], None] = None,
                     pitch_bend: Callable[[int], None] = None,
                     control_change: Callable[[int, int], None] = None):
        """Set callbacks for MIDI events.

        Args:
            note_on: Callback function called when a note is pressed (note, velocity).
            note_off: Callback function called when a note is released (note).
            pitch_bend: Callback function called for pitch bend changes (value 0-16383).
            control_change: Callback function called for CC messages (controller, value).
        """
        if note_on is not None:
            self._note_on_callback = note_on
        if note_off is not None:
            self._note_off_callback = note_off
        if pitch_bend is not None:
            self._pitch_bend_callback = pitch_bend
        if control_change is not None:
            self._control_change_callback = control_change

    def poll_messages(self):
        """Poll for pending MIDI messages (non-blocking).

        Should be called regularly to process incoming MIDI data.
        """
        if not self.port:
            return

        try:
            for msg in self.port.iter_pending():
                if msg.type == 'note_on' and msg.velocity > 0:
                    self._handle_note_on(msg.note, msg.velocity)
                elif msg.type == 'note_off':
                    self._handle_note_off(msg.note, msg.velocity)
                elif msg.type == 'note_on' and msg.velocity == 0:
                    # Note on with velocity 0 is also a note off (MIDI spec)
                    self._handle_note_off(msg.note, 0)
                elif msg.type == 'pitchwheel':
                    self._handle_pitch_bend(msg.pitch)
                elif msg.type == 'control_change':
                    self._handle_control_change(msg.control, msg.value)
        except Exception as e:
            print(f"MIDI device disconnected: {e}")
            # Close the dead port so future polls are no-ops instead of
            # spamming errors every 10ms until the user notices.
            self.close_device()
            if self._disconnect_callback:
                self._disconnect_callback()

    def _handle_note_on(self, note: int, velocity: int):
        """Handle NOTE_ON message with velocity.

        Velocity is remapped through the currently selected velocity curve
        before the callback fires, so all modes receive curve-adjusted velocity.
        """
        with self.notes_lock:
            self.active_notes.add(note)

        if self._activity_callback:
            self._activity_callback()

        if self._note_on_callback:
            mapped_velocity = velocity
            if self._config_manager is not None and velocity > 0:
                curve_name = self._config_manager.get_velocity_curve()
                mapped_velocity = apply_curve(velocity, curve_name)
                if not IS_ARM:
                    mapped_velocity = self._humanizer.apply(
                        mapped_velocity, self._config_manager.get_velocity_humanize())
            self._note_on_callback(note, mapped_velocity)

    def _handle_note_off(self, note: int, velocity: int = 0):
        """Handle NOTE_OFF message with optional release velocity."""
        with self.notes_lock:
            self.active_notes.discard(note)

        if self._note_off_callback:
            self._note_off_callback(note, velocity)

    def _handle_pitch_bend(self, value: int):
        """Handle PITCH_BEND message.

        Args:
            value: Pitch bend value from mido (-8192 to +8191, center = 0)
        """
        if self._pitch_bend_callback:
            # Convert from mido format (-8192 to +8191) to MIDI format (0 to 16383)
            midi_value = value + 8192
            self._pitch_bend_callback(midi_value)

    def _handle_control_change(self, controller: int, value: int):
        """Handle CONTROL_CHANGE message.

        Args:
            controller: Controller number (0-127)
            value: Controller value (0-127)
        """
        if self._control_change_callback:
            self._control_change_callback(controller, value)

    def get_active_notes(self) -> Set[int]:
        """Get set of currently pressed notes.

        Returns:
            Set of MIDI note numbers currently pressed.
        """
        with self.notes_lock:
            return self.active_notes.copy()

    def is_device_open(self) -> bool:
        """Check if a MIDI device is currently open.

        Returns:
            True if a device is open.
        """
        return self.port is not None
