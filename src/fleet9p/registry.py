"""Post the fleet's services to an Inferno registry.

A pod is a 9P service, and a registry (registry(4), the server 9p.zone
runs at tcp!registry.9p.zone!6675) is where clients find one.  fleetd
writes one entry per service that has a healthy replica:

    tcp!host!5662 name payload type fileserver source local runtime 9vm

and keeps the entry's ``new`` file open.  The registry strikes an entry
off when that file closes, so a service that scales to zero or loses its
last healthy replica leaves the registry, and so does every service of a
fleetd that stops or dies.  Clients use ``find`` to select by attribute
and mount the dial string, as they would anything else on 9p.zone.

The registry serves 9P on a dial string, so it can be any registry(4):
``ndb/registry`` under emu, 9p.zone's own, or the fleet store's
``/fleet`` view once that exists.
"""
from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field
from typing import Optional

from py9p import Client
from py9p.client import RemoteError
from py9p.constants import OWRITE

log = logging.getLogger("fleet9p.registry")


def parse_dial(addr: str) -> tuple[str, int]:
    """Split ``tcp!host!port`` into a host and a port."""
    parts = addr.split("!")
    if len(parts) != 3 or parts[0] != "tcp" or not parts[1]:
        raise ValueError(f"registry address must be tcp!host!port: {addr!r}")
    try:
        port = int(parts[2])
    except ValueError:
        raise ValueError(f"registry port is not a number: {addr!r}") from None
    if not 0 < port < 65536:
        raise ValueError(f"registry port out of range: {addr!r}")
    return parts[1], port


def quote(word: str) -> str:
    """Quote one word the way registry(4) reads it (sh(1) style)."""
    if word and not any(c in word for c in " \t\n'"):
        return word
    return "'" + word.replace("'", "''") + "'"


def entry_text(attrs: dict[str, str]) -> str:
    return " ".join(f"{quote(k)} {quote(v)}" for k, v in attrs.items())


@dataclass
class Posted:
    dial: str
    attrs: dict[str, str]
    fid: int


@dataclass
class Poster:
    """Hold one registry connection and an open entry per service.

    ``sync`` is the whole interface: give it the entries that should be
    registered now and it posts the new ones, updates changed attributes
    on the open entry, and closes the ones that should go.  A lost
    connection drops every entry with it; the next ``sync`` reconnects
    and posts them again.
    """
    addr: str
    uname: str = "fleetd"
    timeout: float = 5.0
    posted: dict[str, Posted] = field(default_factory=dict)
    error: Optional[str] = None
    _client: Optional[Client] = None
    _next_fid: int = 1
    _closed: bool = False
    _lock: threading.Lock = field(default_factory=threading.Lock)

    @property
    def connected(self) -> bool:
        return self._client is not None

    def _connect(self) -> Client:
        if self._client is None:
            host, port = parse_dial(self.addr)
            client = Client.connect_tcp(host, port, timeout=self.timeout)
            try:
                client.negotiate()
                client.attach(fid=0, uname=self.uname, aname="")
            except Exception:
                client.close()
                raise
            self._client = client
            self._next_fid = 1
            log.info("registry %s: connected", self.addr)
        return self._client

    def _fid(self) -> int:
        fid = self._next_fid
        self._next_fid += 1
        return fid

    def _drop(self) -> None:
        if self._client is not None:
            try:
                self._client.close()
            except Exception:
                pass
        self._client = None
        self.posted.clear()

    def _post(self, client: Client, name: str, dial: str,
              attrs: dict[str, str]) -> None:
        fid = self._fid()
        client.walk(0, fid, "new")
        client.open(fid, int(OWRITE))
        line = quote(dial)
        if attrs:
            line += " " + entry_text(attrs)
        try:
            client.write(fid, line.encode())
        except Exception:
            client.clunk(fid)
            raise
        self.posted[name] = Posted(dial, dict(attrs), fid)
        log.info("registry %s: posted %s", self.addr, line)

    def _unpost(self, client: Client, name: str) -> None:
        entry = self.posted.pop(name)
        client.clunk(entry.fid)
        log.info("registry %s: withdrew %s", self.addr, entry.dial)

    def sync(self, wanted: dict[str, tuple[str, dict[str, str]]]) -> None:
        """Make the registry hold exactly ``wanted``: name -> (dial, attrs)."""
        with self._lock:
            if not self._closed:
                self._sync(wanted)

    def _sync(self, wanted: dict[str, tuple[str, dict[str, str]]]) -> None:
        try:
            client = self._connect()
            for name in list(self.posted):
                entry = self.posted[name]
                want = wanted.get(name)
                # A write can add and change attributes but not remove
                # one, and the dial string is the entry's name: either
                # change means a new entry.
                if (want is None or want[0] != entry.dial or
                        not set(entry.attrs) <= set(want[1])):
                    self._unpost(client, name)
            for name, (dial, attrs) in wanted.items():
                entry = self.posted.get(name)
                if entry is None:
                    try:
                        self._post(client, name, dial, attrs)
                    except Exception as exc:
                        if not isinstance(exc, RemoteError):
                            raise
                        # Most often another poster holds the same dial
                        # string; try again on the next sync.
                        log.warning("registry %s: %s: %s",
                                    self.addr, dial, exc)
                    continue
                changed = {k: v for k, v in attrs.items()
                           if entry.attrs.get(k) != v}
                if changed:
                    client.write(entry.fid, entry_text(changed).encode())
                    entry.attrs.update(changed)
            self.error = None
        except Exception as exc:
            if self.error != str(exc):
                log.warning("registry %s: %s", self.addr, exc)
            self.error = str(exc) or type(exc).__name__
            self._drop()

    def close(self) -> None:
        """Withdraw every entry (closing the connection closes them all).

        A pass still running finishes first, and none starts after.
        """
        with self._lock:
            self._closed = True
            self._drop()
