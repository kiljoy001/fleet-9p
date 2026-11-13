"""A tiny py9p backend used by the fleet tests and demos."""

from __future__ import annotations

import argparse

from py9p import FileServer, Node


def tree(ident: str) -> Node:
    day = Node.file("2026-11-13", b"16:30  Nine VM Net  (9vm)\n")
    calendar = Node.directory("calendar", [
        Node.file("index", b"schema=calendar\n\ndate=2026-11-13\n"
                            b"title=Fri 13\nstatus=1 event\n"),
        day,
    ])
    return Node.directory("", [
        Node.file("id", f"{ident}\n".encode()),
        Node.file("status", f"{ident}\n".encode()),
        calendar,
        Node.file("calendar.status", b"2 days \xc2\xb7 1 events\n"),
    ])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--id", default="backend")
    parser.add_argument("--dir", default="",
                        help="namespace the tree under this directory")
    parser.add_argument("--host", default="127.0.0.1")
    args = parser.parse_args(argv)
    root = tree(args.id)
    if args.dir:
        # Mirror a real app: one named subtree plus <dir>.status, so
        # several backends can share a merged fleet namespace.
        root = Node.directory("", [
            Node.directory(args.dir, list(root.children.values())),
            Node.file(f"{args.dir}.status", b"2 days \xc2\xb7 1 events\n"),
        ])
    server = FileServer(root, host=args.host, port=args.port)
    with server:
        server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
