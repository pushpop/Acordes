# ABOUTME: Sample-accurate MIDI looper that runs on the audio thread.
# ABOUTME: Records, quantizes to full bars, overdubs, and replays MIDI events in a loop.

import bisect
import math
from collections import deque


def _order(stored: tuple) -> tuple:
    """Sort key of a stored event: its position, then note-offs before note-ons."""
    return stored[0], stored[1]


class MidiLooper:
    """MIDI looper driven from the audio callback.

    All methods that mutate state are called exclusively from the audio thread
    (via _process_midi_events and process_buffer). The UI thread only sends
    commands through the engine event queue and reads state from shared memory.

    States:
      stopped     -- no loop recorded or loop cleared
      armed       -- waiting for first note_on before starting to record
      recording   -- capturing incoming MIDI events; position advances each buffer
      playing     -- replaying recorded events; position wraps at loop end
      overdubbing -- playing back existing events AND capturing new ones
    """

    STATE_STOPPED     = "stopped"
    STATE_ARMED       = "armed"
    STATE_RECORDING   = "recording"
    STATE_PLAYING     = "playing"
    STATE_OVERDUBBING = "overdubbing"

    def __init__(self, sample_rate: int):
        self.sample_rate  = sample_rate
        self.state        = self.STATE_STOPPED

        # Recorded events, kept in playing order: (sample_offset_in_loop, rank, event_dict).
        # rank 0 for a note_off and 1 for anything else, so at the same moment a
        # note ends before it starts again.
        self._events: list = []

        # Keys pressed in the current recording or overdub pass and not yet let go:
        # note -> how many times. Their releases are recorded; any still held when
        # the pass stops are released at that point of the loop.
        self._held: dict = {}

        # Quantize: play each note from the nearest step of the loop's grid,
        # keeping its length. The recorded events are never changed, so turning
        # it off brings back the timing as played.
        self.quantize: bool = False
        self.quantize_steps_per_beat: int = 4      # sixteenth notes
        # The events as quantize plays them; None until needed again
        self._quantized: list = None

        # Loop length in samples (0 until first recording completes)
        self.loop_length_samples: int = 0

        # Pre-set bar count cap chosen by the user before recording
        self.loop_bars: int = 2

        # Time signature numerator (beats per bar); updated from engine
        self.beats_per_bar: int = 4

        # BPM synced from arp_bpm / config each buffer
        self.bpm: float = 120.0

        # Current playback head position in samples (0..loop_length_samples-1)
        self.playback_pos: int = 0

        # Sample position where the current recording pass started
        # (relative to playback_pos at the moment REC was pressed)
        self._record_start_pos: int = 0

        # UI-readable position info written each buffer (safe to read from UI thread
        # between callbacks because these are plain Python ints — atomic under the GIL)
        self.current_bar:  int = 0
        self.current_beat: int = 0
        self.total_bars:   int = 0

    # ── Derived timing ────────────────────────────────────────────────────────

    def samples_per_bar(self) -> int:
        """Samples in one bar at current BPM and time signature."""
        return max(1, int((60.0 / max(self.bpm, 1.0)) * self.beats_per_bar * self.sample_rate))

    def max_loop_samples(self) -> int:
        """Hard cap on recording length in samples."""
        return self.samples_per_bar() * self.loop_bars

    # ── Command handlers (called from audio thread) ───────────────────────────

    def cmd_record(self):
        """Arm for recording or begin overdubbing if a loop already exists.

        From stopped: enters armed state; recording begins only when the first
        note_on arrives (so the loop starts exactly on the first played note).
        From playing: enters overdubbing immediately (loop already timed).
        """
        if self.state == self.STATE_STOPPED:
            self._events             = []
            self._held               = {}
            self.loop_length_samples = 0
            self.playback_pos        = 0
            self._record_start_pos   = 0
            self.state               = self.STATE_ARMED
        elif self.state == self.STATE_PLAYING:
            self._held             = {}
            self._record_start_pos = self.playback_pos
            self.state             = self.STATE_OVERDUBBING

    def cmd_stop(self):
        """Cancel arm, stop recording (quantizing to full bar), or stop playback."""
        if self.state == self.STATE_ARMED:
            self.state = self.STATE_STOPPED
            return
        if self.state == self.STATE_RECORDING:
            recorded = self.playback_pos - self._record_start_pos
            if recorded <= 0:
                self.state = self.STATE_STOPPED
                return
            spb  = self.samples_per_bar()
            bars = math.ceil(recorded / spb)
            bars = max(1, min(bars, self.loop_bars))
            self.loop_length_samples = spb * bars
            self.total_bars          = bars
            # Keys still down are let go where recording stopped (at the latest the
            # loop's last sample), or they would sound on for ever
            self._release_held(min(self.playback_pos, self.loop_length_samples) - 1)
            # Wrap playback head into the new loop boundary
            self.playback_pos        = self.playback_pos % self.loop_length_samples
            self.state               = self.STATE_PLAYING
        elif self.state == self.STATE_OVERDUBBING:
            self._release_held((self.playback_pos - 1) % self.loop_length_samples)
            self.state = self.STATE_PLAYING
        elif self.state == self.STATE_PLAYING:
            self.state = self.STATE_STOPPED

    def cmd_play(self):
        """Start playback if a loop exists and we are stopped."""
        if self.state == self.STATE_STOPPED and self.loop_length_samples > 0:
            self.state = self.STATE_PLAYING

    def cmd_go_to_start(self):
        """Reset playback head to bar 1 beat 1."""
        self.playback_pos = 0
        self._update_position()

    def cmd_clear(self):
        """Erase all events and reset to stopped state."""
        self._events             = []
        self._held               = {}
        self.loop_length_samples = 0
        self.playback_pos        = 0
        self.total_bars          = 0
        self.current_bar         = 0
        self.current_beat        = 0
        self.state               = self.STATE_STOPPED

    def cmd_toggle_quantize(self):
        """Turn quantize on or off; it stays as set when the loop is cleared."""
        self.quantize = not self.quantize
        self._quantized = None

    def cmd_set_bars(self, bars: int):
        """Update the pre-set bar count cap (1, 2, 4, or 8)."""
        self.loop_bars = max(1, int(bars))

    # ── Recording input ───────────────────────────────────────────────────────

    def record_event(self, offset_in_buffer: int, event: dict):
        """Capture a MIDI event arriving during this buffer.

        offset_in_buffer: sample index within the current buffer (0-based).
        event: dict with keys 'type', 'note', 'velocity' (same format as the
               engine event queue).

        When armed, a note_on transitions the looper into active recording so
        the loop starts exactly on the first played note.
        """
        if self.state == self.STATE_ARMED:
            if event.get('type') == 'note_on':
                # First note: start recording now, time-stamp from this buffer offset.
                self.playback_pos      = 0
                self._record_start_pos = 0
                self.state             = self.STATE_RECORDING
                self._keep(0, event)
            return

        if self.state not in (self.STATE_RECORDING, self.STATE_OVERDUBBING):
            return
        pos = self.playback_pos + offset_in_buffer
        if self.loop_length_samples > 0:
            pos = pos % self.loop_length_samples
        self._keep(pos, event)

    def _keep(self, pos: int, event: dict):
        """Record one event of the current pass.

        A release is kept only for a key pressed in this pass: one held since
        before it would otherwise cut the loop's own note of that pitch.
        """
        note = event.get('note')
        if event.get('type') == 'note_on':
            self._held[note] = self._held.get(note, 0) + 1
        elif event.get('type') == 'note_off':
            if not self._held.get(note):
                return
            self._held[note] -= 1
        self._store(pos, event)

    def _release_held(self, pos: int):
        """Let go, at pos, of every key the pass recorded going down and not up."""
        for note, count in self._held.items():
            for _ in range(count):
                self._store(pos, {'type': 'note_off', 'note': note, 'velocity': 0.0})
        self._held = {}

    def _store(self, pos: int, event: dict):
        """Put an event into the loop in playing order."""
        rank = 0 if event.get('type') == 'note_off' else 1
        bisect.insort(self._events, (pos, rank, dict(event)), key=_order)
        self._quantized = None

    def events(self) -> list:
        """The recorded events in playing order, as (position, event) pairs."""
        return [(pos, event) for pos, _, event in self._events]

    def playing_events(self) -> list:
        """The events as playback plays them (quantized when on), as (position, event)."""
        return [(pos, event) for pos, _, event in self._sounding()]

    def _sounding(self) -> list:
        """The stored events playback reads: as recorded, or moved onto the grid."""
        if not self.quantize or self.loop_length_samples <= 0:
            return self._events
        if self._quantized is None:
            self._quantized = self._on_grid()
        return self._quantized

    def _on_grid(self) -> list:
        """Move each note to start on the nearest step of the grid, keeping its length.

        A note-off moves with the note-on it ends. One that comes before its
        note-on in the loop (a note held across the loop's end) is matched on a
        second pass, with the notes started late in the loop.
        """
        loop = self.loop_length_samples
        steps = max(1, self.total_bars * self.beats_per_bar * self.quantize_steps_per_beat)
        step = loop / steps
        shifts = {}                                 # event index -> samples to move it
        started = {}                                # note -> moves of notes not yet ended
        for second_pass in (False, True):
            for i, (pos, _, event) in enumerate(self._events):
                note, kind = event.get('note'), event.get('type')
                if kind == 'note_on':
                    if not second_pass:
                        shifts[i] = int(round(round(pos / step) * step)) - pos
                        started.setdefault(note, deque()).append(shifts[i])
                elif kind == 'note_off' and i not in shifts:
                    if started.get(note):
                        shifts[i] = started[note].popleft()
                    elif second_pass:
                        shifts[i] = 0                # no note-on to follow
        moved = [((pos + shifts.get(i, 0)) % loop, rank, event)
                 for i, (pos, rank, event) in enumerate(self._events)]
        moved.sort(key=_order)
        return moved

    # ── Per-buffer processing (called from _audio_callback) ───────────────────

    def process_buffer(self, frame_count: int, bpm: float) -> list:
        """Advance the looper by frame_count samples and return events to fire.

        bpm: current BPM from the engine (arp_bpm); kept in sync each buffer.

        Returns a list of (sample_offset_in_buffer, event_dict) pairs for events
        that fall inside [playback_pos, playback_pos + frame_count). The caller
        fires these exactly like incoming MIDI events.
        """
        self.bpm = bpm

        if self.state == self.STATE_ARMED:
            # Waiting for first note; position does not advance yet.
            return []

        if self.state == self.STATE_RECORDING:
            # During recording, advance position; auto-stop at the bar cap.
            self.playback_pos += frame_count
            if self.playback_pos >= self.max_loop_samples():
                self.cmd_stop()
                # The bar limit falls part-way through this buffer, and the rest of
                # the buffer is already the start of the loop's first pass: play
                # what lies there, or the first note would wait a whole pass
                started = min(self.playback_pos, frame_count)
                due = bisect.bisect_left(self._sounding(), started, key=lambda stored: stored[0])
                return [(frame_count - started + pos, event)
                        for pos, _, event in self._sounding()[:due]]
            self._update_position()
            return []

        if self.state not in (self.STATE_PLAYING, self.STATE_OVERDUBBING):
            return []

        if self.loop_length_samples <= 0:
            return []

        to_fire: list = []
        pos = self.playback_pos
        end = pos + frame_count
        loop = self.loop_length_samples

        # The events are sorted, so only those inside this buffer are looked at
        events = self._sounding()
        first = bisect.bisect_left(events, pos, key=lambda stored: stored[0])
        last = bisect.bisect_left(events, end, key=lambda stored: stored[0], lo=first)
        for ev_pos, _, ev in events[first:last]:
            to_fire.append((ev_pos - pos, ev))
        if end > loop:
            # Buffer crosses the loop boundary: the start of the loop follows
            wrapped = bisect.bisect_left(events, end - loop, key=lambda stored: stored[0])
            for ev_pos, _, ev in events[:wrapped]:
                to_fire.append((loop - pos + ev_pos, ev))

        self.playback_pos = end % loop
        self._update_position()
        return to_fire

    # ── Internal helpers ──────────────────────────────────────────────────────

    def _update_position(self):
        """Recompute current_bar and current_beat from playback_pos.

        During recording, loop_length_samples is 0 (finalized only when
        recording stops), so we use max_loop_samples() as the denominator
        so the playhead and bar/beat counters advance visibly while recording.
        """
        if self.state == self.STATE_RECORDING:
            spb = self.samples_per_bar()
            spp = max(1, spb // max(1, self.beats_per_bar))
            self.current_bar  = self.playback_pos // spb
            self.current_beat = (self.playback_pos % spb) // spp
            return
        if self.loop_length_samples <= 0:
            self.current_bar  = 0
            self.current_beat = 0
            return
        spb = self.samples_per_bar()
        spp = max(1, spb // max(1, self.beats_per_bar))
        self.current_bar  = self.playback_pos // spb
        self.current_beat = (self.playback_pos % spb) // spp
