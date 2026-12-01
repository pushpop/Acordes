# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Running the app

The app uses **`uv`** to manage Python versions and dependencies across all platforms (Windows, Linux, macOS). This ensures consistent, reproducible builds regardless of which Python version you have installed.

```bash
# Install uv (one-time setup)
# See README.md for platform-specific installation instructions

# Run via launcher (auto-manages Python version + dependencies)
.\run.ps1         # Windows (PowerShell)
./run.sh          # Linux / macOS

# Or run directly
uv run python main.py
```

**Python version:** `uv python pin` ensures Python 3.12 (falls back to 3.11 if unavailable). python-rtmidi has no pre-built wheels for 3.13+, so `uv` automatically selects the compatible version and installs it if needed.

**Project Configuration:**
- `pyproject.toml`;Modern Python project setup (PEP 517), defines metadata and dependencies
- `requirements.txt`;Kept for reference; `uv sync` uses `pyproject.toml`
- `.python-version`;Auto-created by `uv python pin` (do not edit manually)

Tests live in `tests/` (run `uv run python -m pytest tests -q -n auto`; the `-n auto` runs them in parallel with pytest-xdist, about 70 s instead of 8 min): `test_voice_regression.py` covers the synth engine (voice stealing, ghost voices, MONO/UNISON legato click ratio) and `tests/arm_ui/` covers the ARM UI. `tests/bench_voice_count.py` is a voice-count benchmark. There is no linting config and no CI pipeline.

Which tests to run:
- **While working:** the test files for the area being changed, plus `tests/test_engine_proxy.py`.
- **Before a commit:** the full suite when shared code changed (`music/synth_engine.py`, `music/engine_proxy.py`, `main.py`, `config_manager.py`, the preset manager) or the change reaches across modes. A change kept to one mode's screen, its presets, or one module with its own tests needs only that area's tests.
- **Always** say which tests ran when reporting or committing.
- Tests must not depend on machine speed: `make_engine` fixes the measured CPU load at idle, and a test that needs load sets `_cpu_load_override` itself.

## Architecture

### Entry point & mode switching

`main.py` owns the Textual `App` and `MainScreen`. All shared components (synth engine, MIDI handler, config, chord library) are created here and passed into modes via constructor parameters or the `app_context` dict.

Mode switching happens in `MainScreen._switch_mode()`: it calls `synth_engine.all_notes_off()`, removes all children from the `#content-area` container, then mounts the new mode widget. Modes are fully unmounted/remounted on every switch;there is no caching.

### Modes (`modes/`)

Each mode is a Textual `Widget` subclass. Modes use `on_mount()` / `on_unmount()` for lifecycle. Modes that need MIDI input call `midi_handler.set_callbacks(...)` in `on_mount` to register note-on/note-off/pitch-bend handlers, and must clear them in `on_unmount`.

**Widget lifecycle:** `compose()` yields child widgets in order (determines initial layout), then `on_mount()` is called (can mount additional widgets or start timers). Set `can_focus = True` and define `BINDINGS` list if the mode needs keyboard input; `_switch_mode()` will call `widget.focus()` after mounting to activate key bindings.

Key modes:
- **`synth_mode.py`**;The most complex mode. Manages 10 UI sections (OSCILLATOR, FILTER, FILTER EG, AMP EG, VIDEO, LFO, CHORUS, FX, ARPEGGIO, MIXER) rendered as a parameter grid. Has two input sub-modes: *focus mode* (WASD cursor + Q/E value change + `_` randomize focused param) and *legacy mode* (letter keys mapped to individual params). All parameter changes go through `_push_params_to_engine()` → `synth_engine.update_parameters(**kwargs)`.
- **`piano_mode.py`**;Visualises the MIDI keyboard, runs chord detection, also drives synth.
- **`metronome_mode.py`**;Shares BPM with the arpeggiator via `config_manager.get_bpm()` / `set_bpm()`.
- **`tambor/tambor_mode.py`**;Drum machine sequencer (16-step sequencer, 8 drum sounds, pattern management, fills, humanize). Integrated from standalone Tambor project. Uses the shared Acordes `SynthEngine` to generate drum sounds via MIDI triggers. Pattern playback enqueues note-on/off events to `synth_engine.midi_event_queue` for sample-accurate timing. BPM syncs with metronome via `config_manager`.

### MIDI flow

```
MIDI hardware
  → mido/python-rtmidi (mido.open_input)
  → MIDIInputHandler.poll_messages()   [called on a Textual timer in each mode]
  → mode callbacks (_on_note_on / _on_note_off)
  → SynthEngine.note_on() / note_off() [enqueues to midi_event_queue]
  → _audio_callback() [sounddevice audio thread, drains queue each buffer]
```

`MIDIInputHandler` (`midi/input_handler.py`) is a thin wrapper around `mido`. It maintains an `active_notes` set (protected by `notes_lock`) and dispatches to registered callbacks. Polling is non-blocking (`iter_pending()`).

### Gamepad controller flow (`gamepad/`)

Xbox-style gamepad support is platform-agnostic via a three-tier architecture:

```
Hardware (Xbox controller, PS4, generic XInput)
  ↓
Platform Backend (XInput/evdev/Pygame)
  → xinput_backend.py    [Windows: native XInput API via ctypes]
  → evdev_backend.py     [Linux ARM/x86: direct /dev/input/event* polling]
  → pygame_backend.py    [macOS/Linux x86: SDL2 controller system]
  ↓
GamepadHandler (gamepad/input_handler.py)
  → Button callback dispatch (global + per-mode)
  → Combo detection (sorted by specificity, largest first)
  → D-pad auto-repeat (400ms initial, 100ms interval)
  → Axis normalization (triggers 0.0-1.0, sticks -1.0..1.0)
  → _held set tracking (for combo detection, button-up cleanup)
  ↓
Mode callbacks
  → Global: set_global_button_callback() [Start, Back_btn, combos]
  → Per-mode: set_button_callback() [DPAD, triggers, action buttons]
  → Cleared on mode pause via clear_callbacks()
```

**Key files**:
- `gamepad/input_handler.py`: Main polling loop (called via `set_interval(0.016, gp.poll)` in MainScreen)
- `gamepad/xinput_backend.py`: Windows XInput via ctypes (no SDL, no keyboard injection)
- `gamepad/evdev_backend.py`: Linux direct event file polling
- `gamepad/pygame_backend.py`: Pygame-based (macOS/x86 Linux fallback)
- `gamepad/actions.py`: String constants (GP.CONFIRM, GP.BACK, GP.DPAD_UP, etc.)
- `gamepad/button_maps.py`: Backend-specific button-to-action mappings

**Critical design decisions**:
1. **No event loop dependency**: Backends poll synchronously; GamepadHandler calls _safe_call() to wrap callbacks and catch exceptions
2. **Button-up detection**: All backends fire `_fire_button_up_callback` on release to clear `_held` set and stop D-pad repeat
3. **Combo priority**: Iterate combos sorted by size (largest first) so LB+RB+Start fires config before LB+RB panic
4. **Multi-screen guards**: Check `self.app.screen_stack` in `push_screen` calls to prevent stacking duplicate dialogs
5. **Per-mode registration**: Modes register callbacks in `on_mount` → `_register_gamepad_callbacks()`, clear in `on_mode_pause()`

**For new mode development**: Add a `gamepad_handler=None` parameter to `__init__`, then implement `_register_gamepad_callbacks()` to call `gp.set_button_callback()` for each action. The gamepad handler is always available via `self.app.gamepad_handler` as a fallback.

### Audio engine (`music/synth_engine.py`)

All parameter changes from the UI thread are enqueued via `synth_engine.update_parameters(**kwargs)` and applied at the top of `_audio_callback()` by `_process_midi_events()`. **Never write directly to engine attributes from the UI thread**;this causes data races.

Signal chain per buffer (inside `_audio_callback`):
1. Drain MIDI event queue (param updates, note on/off, all-notes-off)
2. LFO tick (shape-aware: SIN/TRI/SQR/S&H → routes to VCO/VCF/VCA)
3. Arpeggiator clock (sample-accurate, audio-thread driven)
4. Voice loop: oscillator → filter (default `filter_quality="fast"`: scipy sosfilt biquads with persistent `zi` state; "analog": per-sample ZDF Moog ladder) → envelope → onset ramp → DC blocker → pan → stereo mix
5. Chorus DSP (BBD-style ring buffer, bypass if `chorus_mix == 0`)
6. Delay DSP (stereo feedback loop, bypass if `delay_mix == 0`)
7. Filter-switch anti-click ramp
8. Randomize mute gate
9. `tanh` soft-clip + master volume → int16 PCM output

FX tails (delay echoes, chorus) continue playing after all voices release via `_fx_tail_samples` counter set in `_trigger_note()`. `all_notes_off()` resets it to 0 for immediate silence.

The audio callback runs at elevated OS priority (`SetPriorityClass` on Windows, `SCHED_FIFO` on Linux, `THREAD_TIME_CONSTRAINT_POLICY` on macOS).

### Preset system (`music/preset_manager.py`, `presets/`)

Presets are JSON files in `presets/`. `PresetManager` loads all `.json` files; factory presets are listed first (alphabetically), then user presets. Saving creates a new file with a randomly generated musical name. `config_manager` persists the last-used preset name across restarts.

### Config persistence (`config_manager.py`)

`ConfigManager` loads/saves `config.json` (gitignored). Stores: selected MIDI device, last synth preset name, full synth parameter state (`synth_state`), and shared metronome/arpeggiator BPM. Every setter writes to disk immediately.

### Pattern system (Tambor - `modes/tambor/music/`)

Patterns are JSON files stored in `presets/tambor/` (separate from synth presets). Each pattern file contains drum step data, BPM, pre-scale, mute/solo state, and humanize settings. `PatternManager` handles file I/O; `PatternSaver`/`PatternLoader` use a background thread pool for non-blocking saves/loads to avoid UI freezes during file I/O. The UI thread enqueues save requests; the background thread processes them asynchronously.

## Documentation Style

- Avoid em dashes in all documentation and comments. Use these alternatives instead:
  - Commas for brief asides or additional information
  - Periods to separate complete thoughts
  - Semicolons to connect related independent clauses
  - Parentheses for supplementary information
  - Colons to introduce explanations or lists

## Key conventions

- **Thread safety:** UI thread ↔ audio thread communicate exclusively through `synth_engine.midi_event_queue`. The `param_update` event type is the only safe way to change synth parameters mid-playback.
- **Textual key bindings:** Textual 0.75+ maps Shift+Minus to the key name `"underscore"` (not `"shift+minus"`). Special characters follow Textual's `_character_to_key()` translation.
- **Textual CSS selectors:** ID selectors (`#help-bar`) and element selectors (`TamborMode > HelpBar`) behave differently in widget layout. Yielding a widget in `compose()` places it in the parent's children list in order; re-mounting widgets via `mount()` appends them to the end. Use ID selectors for styling that should be independent of parent type.
- **Textual rendering performance:** Set `TEXTUAL_FPS=60` for responsive focus/navigation updates. Lower values (30 FPS) cause laggy button highlighting and menu interaction. See [PERFORMANCE.md](PERFORMANCE.md) for optimization strategies on ARM and other platforms.
- **`requirements-windows.txt`** is an outdated stub; `requirements.txt` is the authoritative file for all platforms.
- **`venv/`** is gitignored. The launcher scripts recreate it automatically.
