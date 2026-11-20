from pathlib import Path

import pytest

from fleet9p import tilefile


def test_single_file_tile(tmp_path: Path) -> None:
    text = """name=weather
title=Weather
context=calendar:
mode=service
ttl=60
---
sunny
18 C
"""
    path = tmp_path / "weather.tile"
    path.write_text(text)
    tile = tilefile.parse_file(path)
    assert tile.name == "weather"
    assert tile.title == "Weather"
    assert tile.context == "calendar:"
    assert tile.mode == "service"
    assert tile.ttl == 60
    assert tile.content == "sunny\n18 C\n"
    assert tile.request()["cmd"] == "tile"


def test_directory_tile_collects_files(tmp_path: Path) -> None:
    (tmp_path / "tile").write_text("name=notes\ntitle=Notes\n")
    (tmp_path / "index").write_text("notebook\n")
    nested = tmp_path / "extra"
    nested.mkdir()
    (nested / "today").write_text("a line\n")
    (tmp_path / "rootfile").write_text("root\n")

    tile = tilefile.parse_dir(tmp_path)
    assert tile.name == "notes"
    assert tile.title == "Notes"
    assert tile.content == "notebook\n"
    assert tile.files == {"extra/today": "a line\n", "rootfile": "root\n"}


def test_template_is_a_parseable_tile(tmp_path: Path) -> None:
    path = tmp_path / "demo.tile"
    path.write_text(tilefile.template("demo"))
    tile = tilefile.parse_file(path)
    assert tile.name == "demo"
    assert tile.content.startswith("demo is ready")


def test_bad_mode(tmp_path: Path) -> None:
    (tmp_path / "tile").write_text("name=x\nmode=wat\n")
    with pytest.raises(tilefile.TileError):
        tilefile.parse_dir(tmp_path)
