#!/usr/bin/env python3
"""Publish selected library books to a Kubo node and record their CIDs.

This is deliberately separate from ingest.  Ingest defaults to a private
shelf; publishing is an explicit action:

    python3 apps/library/publish.py --library ~/Repo/library/data/library

The default target is the local Kubo API at http://127.0.0.1:5001.
Run it on the machine that owns the IPFS node, or over an SSH tunnel.
Never expose the Kubo API to a tablet.
"""
from __future__ import annotations

import argparse
import json
import mimetypes
import sys
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Optional

import ingest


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


def add_file(api: str, path: Path, timeout: float = 300.0) -> str:
    boundary = "----fleet-library-" + uuid.uuid4().hex
    chunks: list[bytes] = []
    chunks.append(f"--{boundary}\r\n".encode())
    chunks.append(
        f'Content-Disposition: form-data; name="file"; '
        f'filename="{path.name}"\r\n'.encode())
    chunks.append(b"Content-Type: application/octet-stream\r\n\r\n")
    chunks.append(path.read_bytes())
    chunks.append(f"\r\n--{boundary}--\r\n".encode())
    body = b"".join(chunks)
    url = (api.rstrip("/") + "/api/v0/add?"
           "pin=true&cid-version=1&quieter=true")
    request = urllib.request.Request(url, data=body, method="POST")
    request.add_header("Content-Type",
                       f"multipart/form-data; boundary={boundary}")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = response.read().decode("utf-8", "replace")
    except urllib.error.URLError as exc:
        raise SystemExit(f"ipfs add {path.name}: {exc}") from exc
    lines = [line for line in payload.splitlines() if line.strip()]
    if not lines:
        raise SystemExit(f"ipfs add {path.name}: empty response")
    try:
        result = json.loads(lines[-1])
    except ValueError as exc:
        raise SystemExit(f"ipfs add {path.name}: {exc}") from exc
    cid = result.get("Hash") or result.get("hash")
    if not cid:
        raise SystemExit(f"ipfs add {path.name}: no CID in response")
    return str(cid)


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--library", type=Path,
                        default=Path.home() / "Repo/library/data/library")
    parser.add_argument("--api", default="http://127.0.0.1:5001",
                        help="Kubo HTTP API (local or SSH tunnel)")
    parser.add_argument("--id", action="append", default=[],
                        help="publish one book id; may be repeated")
    parser.add_argument("--all", action="store_true",
                        help="consider every book, not just shelf=public")
    parser.add_argument("--allow-private", action="store_true",
                        help="required with --all for private books")
    parser.add_argument("--force", action="store_true",
                        help="republish books that already have a CID")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    library = args.library.expanduser()
    if not library.is_dir():
        raise SystemExit(f"no library at {library}")
    if args.all and not args.allow_private:
        raise SystemExit("--all would publish private books; "
                         "pass --allow-private if that is intentional")

    selected: list[tuple[Path, dict[str, str]]] = []
    for meta in sorted((library / "books").glob("*/meta")):
        fields = read_meta(meta)
        if args.id:
            if fields.get("id") not in args.id:
                continue
        elif not args.all and fields.get("shelf") != "public":
            continue
        if fields.get("cid") and not args.force:
            continue
        selected.append((meta, fields))

    if not selected:
        print("no books selected")
        return 0

    for meta, fields in selected:
        book_dir = meta.parent
        book_file = book_dir / fields.get("file", "")
        if not book_file.is_file():
            print(f"skip {fields.get('id')}: missing {book_file}",
                  file=sys.stderr)
            continue
        cid = "dry-run-cid"
        if not args.dry_run:
            cid = add_file(args.api, book_file)
            (book_dir / "cid").write_text(cid + "\n")
            fields["cid"] = cid
            fields["shelf"] = "public"
            write_meta(meta, fields)
        print(f"{fields.get('id')}  {cid}  {fields.get('title', '')}")

    if not args.dry_run:
        ingest.write_index(library, library.parent)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
