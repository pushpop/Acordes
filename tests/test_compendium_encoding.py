# ABOUTME: Tests that the Compendium reads its data correctly whatever the computer's default encoding.
# ABOUTME: Run with: uv run python -m pytest tests/test_compendium_encoding.py -q
import asyncio
import builtins
import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from textual.app import App
from textual.widgets import Tree

from modes.compendium_mode import CompendiumDataManager, CompendiumMode
from music.chord_library import ChordLibrary

DATA_DIR = Path(__file__).parent.parent / "data" / "compendium"
FILES = ("categories", "chords", "scales", "modes", "instruments", "genres")


@pytest.fixture
def western_windows(monkeypatch):
    """Behave like a computer whose default text encoding is cp1252."""
    original = builtins.open

    def open_as_cp1252(file, mode="r", *args, **kwargs):
        if "b" not in mode and not args[1:2] and kwargs.get("encoding") is None:
            kwargs["encoding"] = "cp1252"
        return original(file, mode, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", open_as_cp1252)


def stored_items(name):
    return json.loads((DATA_DIR / f"{name}.json").read_bytes().decode("utf-8"))["items"]


@pytest.mark.parametrize("name", FILES)
def test_every_data_file_is_read_as_written(western_windows, name):
    loaded = getattr(CompendiumDataManager(), name)
    assert loaded == {item["id"]: item for item in stored_items(name)}


def test_the_tree_shows_the_category_icons(western_windows):
    class CompendiumApp(App):
        def compose(self):
            yield CompendiumMode(ChordLibrary(), synth_engine=MagicMock())

    async def main():
        async with CompendiumApp().run_test(size=(120, 40)) as pilot:
            await pilot.pause(0.5)
            tree = pilot.app.query_one(Tree)
            return [str(node.label) for node in tree.root.children]

    labels = asyncio.run(main())
    icons = {item["id"]: item["icon"] for item in stored_items("categories")}
    names = ("chords", "scales", "modes", "instruments", "genres")
    assert [label.split(" ")[0] for label in labels] == [icons[name] for name in names]
