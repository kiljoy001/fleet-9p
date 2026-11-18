#!/usr/bin/env python3
"""Build a 9vm-servable library tree from local books and PDFs.

The output is ordinary files, so an Inferno `export` pod can publish it
without a database:

    <out>/
      status
      index                 libtab catalog, one record per book
      books/<id>/
        meta                title, authors, format, sha256, cid, shelf
        book.pdf            hardlink or copy of the source
        cover.png           first page / EPUB cover, when available

The default shelf is **private**.  Nothing is published to IPFS by this
script; it only records a stable id and leaves `cid=` empty for a later
publish step.  Dropbox contains personal and copyrighted material, so
private-by-default is intentional.
"""
from __future__ import annotations

import argparse
import hashlib
import mimetypes
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional
from xml.etree import ElementTree

BOOK_SUFFIXES = {
    ".pdf", ".epub", ".mobi", ".azw", ".azw3", ".djvu",
    ".cbz", ".cbr", ".txt", ".md",
}
SKIP_DIRS = {
    ".git", ".hg", ".svn", "node_modules", "__pycache__",
    "Camera Uploads", "Apps", ".dropbox.cache",
}
MIME = {
    ".pdf": "application/pdf",
    ".epub": "application/epub+zip",
    ".mobi": "application/x-mobipocket-ebook",
    ".azw": "application/vnd.amazon.ebook",
    ".azw3": "application/vnd.amazon.ebook",
    ".djvu": "image/vnd.djvu",
    ".cbz": "application/vnd.comicbook+zip",
    ".cbr": "application/vnd.comicbook-rar",
    ".txt": "text/plain",
    ".md": "text/markdown",
}
MAX_SIZE = 1 << 30


@dataclass
class Book:
    id: str
    source: Path
    title: str
    authors: str = ""
    year: str = ""
    fmt: str = ""
    mime: str = ""
    size: int = 0
    pages: str = ""
    sha256: str = ""
    shelf: str = "private"
    cover: bool = False
    file_name: str = ""
    duplicates: list[str] = field(default_factory=list)


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def clean_title(value: str) -> str:
    value = re.sub(r"\s+", " ", value or "").strip()
    return value[:200]


def title_from_name(path: Path) -> str:
    name = path.stem
    name = re.sub(r"[_]+", " ", name)
    name = re.sub(r"\s*[-–]\s*", " - ", name)
    name = re.sub(r"\s+", " ", name).strip()
    return clean_title(name)


def pdf_meta(path: Path) -> dict[str, str]:
    info: dict[str, str] = {}
    pdfinfo = shutil.which("pdfinfo")
    if pdfinfo is None:
        return info
    try:
        result = subprocess.run([pdfinfo, str(path)], capture_output=True,
                                text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return info
    for line in result.stdout.splitlines():
        key, sep, value = line.partition(":")
        if sep:
            info[key.strip().lower()] = value.strip()
    return info


def write_cover_image(source: Path, book_dir: Path) -> bool:
    """Write cover.thumb (160x120 RGBA) and a small cover.jpg."""
    convert = shutil.which("convert")
    if convert is None:
        return False
    thumb = book_dir / "cover.thumb"
    try:
        result = subprocess.run(
            [convert, str(source), "-resize", "160x120^",
             "-gravity", "center", "-extent", "160x120",
             "-depth", "8", "rgba:-"],
            capture_output=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return False
    if result.returncode != 0 or len(result.stdout) != 160 * 120 * 4:
        return False
    thumb.write_bytes(struct.pack("<II", 160, 120) + result.stdout)
    subprocess.run(
        [convert, str(source), "-resize", "400x400>",
         "-quality", "82", str(book_dir / "cover.jpg")],
        capture_output=True, timeout=30)
    return True


def pdf_cover(path: Path, book_dir: Path) -> bool:
    mutool = shutil.which("mutool")
    if mutool is None:
        return False
    handle, name = tempfile.mkstemp(suffix=".png", prefix="library-cover-")
    os.close(handle)
    temporary = Path(name)
    try:
        result = subprocess.run(
            [mutool, "draw", "-q", "-o", str(temporary),
             "-r", "72", str(path), "1"],
            capture_output=True, text=True, timeout=60)
        if result.returncode != 0 or not temporary.is_file():
            return False
        return write_cover_image(temporary, book_dir)
    finally:
        try:
            temporary.unlink()
        except OSError:
            pass


def epub_meta(path: Path) -> tuple[dict[str, str], Optional[bytes]]:
    meta: dict[str, str] = {}
    cover: Optional[bytes] = None
    try:
        with zipfile.ZipFile(path) as archive:
            container = archive.read("META-INF/container.xml")
            root = ElementTree.fromstring(container)
            rootfile = None
            for element in root.iter():
                if element.tag.endswith("rootfile"):
                    rootfile = element.attrib.get("full-path")
                    break
            if not rootfile:
                return meta, None
            opf = ElementTree.fromstring(archive.read(rootfile))
            ns = "{http://purl.org/dc/elements/1.1/}"
            for key, tag in (("title", "title"), ("authors", "creator"),
                             ("year", "date"), ("language", "language"),
                             ("identifier", "identifier")):
                value = None
                for element in opf.iter():
                    if element.tag == ns + tag and element.text:
                        value = element.text.strip()
                        break
                if value:
                    meta[key] = value
            cover_id = ""
            cover_href = ""
            base = Path(rootfile).parent
            for element in opf.iter():
                if element.tag.endswith("meta") and \
                        element.attrib.get("name") == "cover":
                    cover_id = element.attrib.get("content", "")
                if element.tag.endswith("item") and \
                        "cover-image" in element.attrib.get("properties", ""):
                    cover_href = element.attrib.get("href", "")
            if not cover_href and cover_id:
                for element in opf.iter():
                    if element.tag.endswith("item") and \
                            element.attrib.get("id") == cover_id:
                        cover_href = element.attrib.get("href", "")
                        break
            if cover_href:
                target = (base / cover_href).as_posix()
                try:
                    cover = archive.read(target)
                except KeyError:
                    cover = None
    except (OSError, zipfile.BadZipFile, ElementTree.ParseError, KeyError):
        pass
    return meta, cover


def collect(paths: list[Path], out: Path, shelf: str,
            limit: int = 0, no_cover: bool = False) -> list[Book]:
    books: list[Book] = []
    seen: dict[str, Book] = {}
    library = out / "library"
    for root in paths:
        root = root.expanduser()
        if not root.exists():
            print(f"skip: {root} does not exist", file=sys.stderr)
            continue
        for current, dirs, files in os.walk(root):
            dirs[:] = [name for name in dirs
                       if name not in SKIP_DIRS and not name.startswith(".")]
            for name in sorted(files):
                path = Path(current) / name
                if path.suffix.lower() not in BOOK_SUFFIXES:
                    continue
                try:
                    if path.stat().st_size > MAX_SIZE or path.is_symlink():
                        continue
                except OSError:
                    continue
                digest = sha256(path)
                if digest in seen:
                    seen[digest].duplicates.append(str(path))
                    continue
                book = Book(
                    id=digest[:16],
                    source=path,
                    title=title_from_name(path),
                    fmt=path.suffix.lower().lstrip(".").upper(),
                    mime=MIME.get(path.suffix.lower(),
                                  mimetypes.guess_type(name)[0] or ""),
                    size=path.stat().st_size,
                    sha256=digest,
                    shelf=shelf,
                    file_name=f"book{path.suffix.lower()}",
                )
                if path.suffix.lower() == ".pdf":
                    info = pdf_meta(path)
                    if info.get("title"):
                        book.title = clean_title(info["title"])
                    book.authors = clean_title(info.get("author", ""))
                    book.pages = info.get("pages", "")
                    created = info.get("creationdate", "")
                    match = re.search(r"(19|20)\d{2}", created)
                    if match:
                        book.year = match.group(0)
                elif path.suffix.lower() == ".epub":
                    meta, cover_data = epub_meta(path)
                    if meta.get("title"):
                        book.title = clean_title(meta["title"])
                    book.authors = clean_title(meta.get("authors", ""))
                    book.year = clean_title(meta.get("year", ""))[:10]
                    book_dir = library / "books" / book.id
                    book_dir.mkdir(parents=True, exist_ok=True)
                    if cover_data and not no_cover:
                        suffix = ".img"
                        if cover_data.startswith(b"\x89PNG"):
                            suffix = ".png"
                        elif cover_data.startswith(b"\xff\xd8"):
                            suffix = ".jpg"
                        tmp = book_dir / ("cover-source" + suffix)
                        tmp.write_bytes(cover_data)
                        book.cover = write_cover_image(tmp, book_dir)
                        try:
                            tmp.unlink()
                        except OSError:
                            pass
                seen[digest] = book
                books.append(book)
                if limit and len(books) >= limit:
                    return books
    return books


def link_or_copy(source: Path, target: Path, hardlink: bool) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        return
    if hardlink:
        try:
            os.link(source, target)
            return
        except OSError:
            pass
    shutil.copyfile(source, target)


def write_meta(book: Book, book_dir: Path, cid: str = "") -> None:
    lines = [
        "schema=book",
        "",
        f"id={book.id}",
        f"title={book.title}",
        f"authors={book.authors}",
        f"year={book.year}",
        f"format={book.fmt}",
        f"mime={book.mime}",
        f"size={book.size}",
        f"pages={book.pages}",
        f"sha256={book.sha256}",
        f"shelf={book.shelf}",
        f"cover={'cover.thumb' if book.cover else ''}",
        f"file={book.file_name}",
        f"cid={cid}",
        f"source={book.source}",
    ]
    if book.duplicates:
        lines.append("duplicates=" + "\t".join(book.duplicates[:20]))
    (book_dir / "meta").write_text("\n".join(lines) + "\n")


def write_index(library: Path, data_root: Path) -> tuple[int, int]:
    records = []
    authors = set()
    total = 0
    for meta in sorted((library / "books").glob("*/meta")):
        fields = {}
        for line in meta.read_text(errors="replace").splitlines():
            key, sep, value = line.partition("=")
            if sep and key and not key.startswith("#"):
                fields[key] = value
        if not fields.get("id"):
            continue
        records.append(fields)
        if fields.get("authors"):
            authors.add(fields["authors"].split(",")[0].strip())
        try:
            total += int(fields.get("size") or 0)
        except ValueError:
            pass
    lines = ["schema=book", ""]
    for fields in sorted(records, key=lambda item: item.get("title", "").lower()):
        for key in ("id", "title", "authors", "year", "format", "size",
                    "shelf", "cover", "file", "cid"):
            if fields.get(key):
                lines.append(f"{key}={fields[key]}")
        lines.append("")
    (library / "index").write_text("\n".join(lines).rstrip() + "\n")
    status = (f"library · {len(records)} books · {len(authors)} authors · "
              f"{total / (1 << 30):.1f} GiB\n")
    (library / "status").write_text(status)
    (data_root / "library.status").write_text(status)
    return len(records), len(authors)


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("paths", nargs="*", type=Path,
                        help="directories to scan (default: Dropbox and Documents/books)")
    parser.add_argument("--out", type=Path,
                        default=Path.home() / "Repo/library/data",
                        help="library tree to write")
    parser.add_argument("--shelf", choices=("private", "public"),
                        default="private")
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--no-cover", action="store_true")
    parser.add_argument("--copy", action="store_true",
                        help="copy instead of hardlink")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    paths = args.paths or [
        Path.home() / "Documents/books",
        Path.home() / "Dropbox/scott's personal documents/Books",
    ]
    out = args.out.expanduser()
    books = collect(paths, out, args.shelf, args.limit, args.no_cover)
    print(f"found {len(books)} unique books")
    if args.dry_run:
        for book in books:
            print(f"{book.id}  {book.fmt:5}  {book.title}")
        return 0

    out.mkdir(parents=True, exist_ok=True)
    library = out / "library"
    library.mkdir(parents=True, exist_ok=True)
    for book in books:
        book_dir = library / "books" / book.id
        book_dir.mkdir(parents=True, exist_ok=True)
        link_or_copy(book.source, book_dir / book.file_name,
                     hardlink=not args.copy)
        if book.fmt == "PDF" and not args.no_cover and not (book_dir / "cover.thumb").exists():
            book.cover = pdf_cover(book.source, book_dir)
        write_meta(book, book_dir)
    count, authors = write_index(library, out)
    print(f"library: {count} books, {authors} authors -> {library}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
