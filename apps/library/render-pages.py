#!/usr/bin/env python3
"""Render PDF pages to JPEG for the tablet reader.

The Wada browser already turns text PDFs into gemtext.  This script is
for the other case: scanned pages, heavy layout, or a page-by-page
reader.  It writes:

    books/<id>/pages/0001.jpg
    books/<id>/pages/0002.jpg
    books/<id>/pages/index

Run it on the Linux side that has mutool and ImageMagick:

    python3 apps/library/render-pages.py --id <book-id> --max-pages 8
    python3 apps/library/render-pages.py --all
"""
from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Optional


def read_meta(path: Path) -> dict[str, str]:
    fields: dict[str, str] = {}
    for line in path.read_text(errors="replace").splitlines():
        key, sep, value = line.partition("=")
        if sep and key and not key.startswith("#"):
            fields[key] = value
    return fields


def write_meta(path: Path, fields: dict[str, str]) -> None:
    order = [
        "id", "title", "authors", "year", "format", "mime", "size",
        "pages", "sha256", "shelf", "cover", "file", "cid", "source",
        "duplicates",
    ]
    lines = ["schema=book", ""]
    for key in order:
        if fields.get(key):
            lines.append(f"{key}={fields[key]}")
    for key, value in fields.items():
        if key not in order and value:
            lines.append(f"{key}={value}")
    path.write_text("\n".join(lines) + "\n")


def render(book_dir: Path, source: Path, dpi: int, quality: int,
           max_pages: int) -> int:
    mutool = shutil.which("mutool")
    convert = shutil.which("convert")
    if mutool is None or convert is None:
        raise SystemExit("render-pages needs mutool and ImageMagick convert")
    pages = book_dir / "pages"
    pages.mkdir(parents=True, exist_ok=True)
    for old in pages.glob("*.jpg"):
        old.unlink()
    with tempfile.TemporaryDirectory(prefix="library-pages-") as temporary:
        pattern = str(Path(temporary) / "%04d.png")
        command = [mutool, "draw", "-q", "-r", str(dpi),
                   "-o", pattern, str(source)]
        if max_pages > 0:
            command.append(f"1-{max_pages}")
        result = subprocess.run(command, capture_output=True, text=True)
        if result.returncode != 0:
            raise RuntimeError(result.stderr.strip() or "mutool failed")
        images = sorted(Path(temporary).glob("*.png"))
        for index, image in enumerate(images, start=1):
            target = pages / f"{index:04d}.jpg"
            converted = subprocess.run(
                [convert, str(image), "-quality", str(quality), str(target)],
                capture_output=True, text=True)
            if converted.returncode != 0:
                raise RuntimeError(converted.stderr.strip() or "convert failed")
    count = len(list(pages.glob("*.jpg")))
    (pages / "index").write_text(
        "schema=pages\n"
        f"count={count}\n"
        f"dpi={dpi}\n"
        "format=jpeg\n")
    return count


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--library", type=Path,
                        default=Path.home() / "Repo/library/data/library")
    parser.add_argument("--id", action="append", default=[])
    parser.add_argument("--all", action="store_true")
    parser.add_argument("--dpi", type=int, default=110)
    parser.add_argument("--quality", type=int, default=82)
    parser.add_argument("--max-pages", type=int, default=0,
                        help="render at most N pages; 0 means all")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    library = args.library.expanduser()
    if not library.is_dir():
        raise SystemExit(f"no library at {library}")
    selected = []
    for meta in sorted((library / "books").glob("*/meta")):
        fields = read_meta(meta)
        if fields.get("format") != "PDF":
            continue
        if args.id and fields.get("id") not in args.id:
            continue
        if not args.all and not args.id:
            continue
        pages = meta.parent / "pages"
        if pages.is_dir() and not args.force:
            continue
        selected.append((meta, fields))
    if not selected:
        print("no PDF books selected")
        return 0

    for meta, fields in selected:
        source = meta.parent / fields.get("file", "")
        print(f"{fields.get('id')}  {fields.get('title', '')}")
        if args.dry_run:
            continue
        count = render(meta.parent, source, args.dpi, args.quality,
                       args.max_pages)
        fields["pages"] = str(count)
        fields["pages_dir"] = "pages"
        write_meta(meta, fields)
        print(f"  {count} pages")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
