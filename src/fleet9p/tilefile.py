"""Tile source files.

A tile is easier to author as one file or one directory than as a pod.
The format is deliberately small:

    name=weather
    title=Weather
    # optional: context=, mode=service|once, dis=, ttl=, replicas=
    ---
    sunny
    18 C

The body is the tile's index text; the first non-empty line becomes the
status snapshot.  A directory may instead contain a ``tile`` metadata
file, an ``index`` file, and arbitrary extra files which become
``files=`` entries under the tile.

``fleetctl tile apply PATH`` turns either form into the daemon's
``cmd=tile`` request; ``fleetctl tile new NAME`` writes a starter file.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

MAX_BYTES = 1 << 20
META_NAMES = ("tile", "tile.tab", "tile.conf")
INDEX_NAMES = ("index", "index.gmi", "index.md", "content", "README")


class TileError(ValueError):
    pass


@dataclass
class Tile:
    name: str
    title: str = ""
    content: str = ""
    files: dict[str, str] = field(default_factory=dict)
    context: str = ""
    mode: str = "service"
    dis: str = ""
    replicas: int = 1
    ttl: int = 0

    def request(self) -> dict:
        return {
            "cmd": "tile",
            "name": self.name,
            "title": self.title or None,
            "content": self.content,
            "files": self.files,
            "context": self.context,
            "mode": self.mode,
            "dis": self.dis,
            "replicas": self.replicas,
            "ttl_seconds": self.ttl,
        }


def _meta(text: str) -> tuple[dict[str, str], str]:
    meta: dict[str, str] = {}
    body: list[str] = []
    in_body = False
    for line in text.splitlines():
        if not in_body:
            stripped = line.strip()
            if stripped == "---":
                in_body = True
                continue
            if not stripped or stripped.startswith("#"):
                continue
            key, sep, value = stripped.partition("=")
            if sep:
                meta[key.strip()] = value.strip()
            continue
        body.append(line)
    return meta, "\n".join(body).rstrip() + ("\n" if body else "")


def _number(meta: dict[str, str], key: str, default: int) -> int:
    try:
        return int(meta.get(key, ""))
    except (TypeError, ValueError):
        return default


def _tile(meta: dict[str, str], name: str, content: str,
          files: dict[str, str]) -> Tile:
    title = meta.get("title", "")
    mode = meta.get("mode", "service")
    if mode not in ("service", "once", "launcher"):
        raise TileError(f"invalid mode {mode!r}")
    replicas = _number(meta, "replicas", 1)
    ttl = _number(meta, "ttl", 0)
    return Tile(
        name=name,
        title=title,
        content=content,
        files=files,
        context=meta.get("context", ""),
        mode=mode,
        dis=meta.get("dis", ""),
        replicas=max(0, replicas),
        ttl=max(0, ttl),
    )


def _safe_rel(path: str) -> str:
    rel = Path(path)
    if rel.is_absolute() or ".." in rel.parts or not rel.parts:
        raise TileError(f"invalid tile file path {path!r}")
    return str(rel)


def parse_file(path: Path) -> Tile:
    try:
        text = path.read_text()
    except OSError as exc:
        raise TileError(f"cannot read {path}: {exc}") from exc
    meta, content = _meta(text)
    name = meta.get("name") or path.stem
    if not name:
        raise TileError("tile has no name")
    return _tile(meta, name, content, {})


def parse_dir(path: Path) -> Tile:
    meta: dict[str, str] = {}
    for candidate in META_NAMES:
        meta_path = path / candidate
        if meta_path.is_file():
            meta, _ = _meta(meta_path.read_text())
            break
    name = meta.get("name") or path.name
    content = ""
    for candidate in INDEX_NAMES:
        index_path = path / candidate
        if index_path.is_file():
            content = index_path.read_text()
            break
    files: dict[str, str] = {}
    total = len(content.encode())
    for item in sorted(path.rglob("*")):
        if not item.is_file():
            continue
        if item.parent == path and item.name in META_NAMES + INDEX_NAMES:
            continue
        rel = _safe_rel(str(item.relative_to(path)))
        try:
            text = item.read_text()
        except (OSError, UnicodeDecodeError) as exc:
            raise TileError(f"{item}: not a readable text file: {exc}") from exc
        total += len(text.encode())
        if total > MAX_BYTES:
            raise TileError("tile content is larger than 1 MiB")
        files[rel] = text
    return _tile(meta, name, content, files)


def parse_path(path: Path) -> Tile:
    if path.is_dir():
        return parse_dir(path)
    if path.is_file():
        return parse_file(path)
    raise TileError(f"no tile at {path}")


def template(name: str) -> str:
    return f"""name={name}
title={name.replace('-', ' ').replace('_', ' ').title()}
# context=
# mode=service
# dis=/dis/wada/{name}.dis
# ttl=0
---
{name} is ready
"""
