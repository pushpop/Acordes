# ABOUTME: Records the raw velocities a MIDI keyboard sends while its player goes from very soft to very hard, so
# ABOUTME: the PSTR hammer can be fitted to that keyboard and touch. Run: uv run python tools/velocity_log.py
import json
import sys
from pathlib import Path

import mido
import numpy as np

_ROOT = Path(__file__).resolve().parent.parent
_OUTPUT = Path(__file__).resolve().parent / "velocity_log.json"

PASSES = (
    ("very soft", "play 15 or more notes as softly as your keyboard will sound them"),
    ("soft", "play 15 or more soft notes, as in a quiet passage"),
    ("medium", "play 15 or more notes at your usual strength"),
    ("hard", "play 15 or more strong notes"),
    ("very hard", "play 15 or more notes as hard as you would ever play"),
    ("free playing", "play anything for a minute, with all the expression you like"),
)


def struck(messages) -> list:
    """The key presses among some MIDI messages, as (note, velocity)."""
    return [(m.note, m.velocity) for m in messages if m.type == "note_on" and m.velocity > 0]


def summarize(notes: list) -> dict:
    """Where the velocities of one pass lie."""
    if not notes:
        return {"count": 0}
    velocities = np.array([velocity for _, velocity in notes])
    low, middle, high = (int(round(float(x))) for x in np.percentile(velocities, (10, 50, 90)))
    return {"count": len(notes), "lowest": int(velocities.min()), "low_tenth": low, "middle": middle,
            "high_tenth": high, "highest": int(velocities.max())}


def report(summaries: dict) -> str:
    lines = [f"{'pass':<14}{'notes':>6}{'lowest':>8}{'10%':>6}{'middle':>8}{'90%':>6}{'highest':>9}"]
    for name, found in summaries.items():
        if not found["count"]:
            lines.append(f"{name:<14}   no notes")
            continue
        lines.append(f"{name:<14}{found['count']:>6}{found['lowest']:>8}{found['low_tenth']:>6}"
                     f"{found['middle']:>8}{found['high_tenth']:>6}{found['highest']:>9}")
    return "\n".join(lines)


def matching(names: list, chosen) -> str:
    """The input carrying the keyboard chosen in Acordes, or None."""
    return next((name for name in names if chosen and chosen in name), None)


def _device_name() -> str:
    """The keyboard chosen in Acordes; if it is not there, the player picks."""
    names = mido.get_input_names()
    if not names:
        sys.exit("No MIDI input found. Connect the keyboard and try again.")
    try:
        chosen = json.loads((_ROOT / "config.json").read_text(encoding="utf-8")).get("selected_midi_device")
    except (OSError, ValueError):
        chosen = None
    found = matching(names, chosen)
    if found:
        return found
    print(f"The keyboard chosen in Acordes ({chosen}) is not connected. Inputs now:")
    for number, name in enumerate(names, 1):
        print(f"  {number}. {name}")
    answer = input("Number of your keyboard (or plug it in and run again): ").strip()
    if answer.isdigit() and 1 <= int(answer) <= len(names):
        return names[int(answer) - 1]
    sys.exit("No keyboard picked.")


def main() -> None:
    name = _device_name()
    print(f"Recording raw velocities from: {name}")
    print("Close Acordes first: only one program can hold the keyboard.\n")
    recorded = {}
    with mido.open_input(name) as port:
        for title, request in PASSES:
            input(f"[{title}] Press Enter, then {request}.")
            list(port.iter_pending())                       # whatever came before does not count
            input("    ... and press Enter again when you are done.")
            recorded[title] = struck(port.iter_pending())
            print(f"    {len(recorded[title])} notes\n")
    summaries = {title: summarize(notes) for title, notes in recorded.items()}
    _OUTPUT.write_text(json.dumps({"device": name, "summaries": summaries, "notes": recorded}, indent=1),
                       encoding="utf-8")
    print(report(summaries))
    print(f"\nSaved to {_OUTPUT}")


if __name__ == "__main__":
    main()
