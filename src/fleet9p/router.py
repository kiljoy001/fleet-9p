"""A 9P-aware TCP router with health-aware backend selection.

The router is the stable service endpoint.  It speaks enough 9P to
negotiate a version and choose a backend for each attach, then forwards
frames unchanged between the client and that backend.  A backend
selection is made per TCP connection, so fids and tags need no mapping.

Policies:

``round-robin``
    Each new connection goes to the next healthy backend.

``user-hash``
    Hash the attach's ``uname``/``aname`` so a user stays on the same
    replica.  Useful for stateful per-user namespaces.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
from dataclasses import dataclass
from typing import Callable, Iterable, Optional

from py9p import NOFID, Rattach, Rerror, Rversion, Tauth, Tattach, Tversion
from py9p.native import decode_message, encode_message

log = logging.getLogger("fleet9p.router")

MAX_MSIZE = 8192
MAX_FRAME = 16 * 1024 * 1024


@dataclass
class Backend:
    host: str
    port: int
    index: int = 0
    healthy: bool = True
    restarts: int = 0
    pid: Optional[int] = None
    name: str = ""

    @property
    def address(self) -> str:
        return f"{self.host}:{self.port}"

    @property
    def key(self) -> tuple[str, int]:
        return (self.host, self.port)


@dataclass
class RouterConfig:
    name: str
    host: str = "127.0.0.1"
    port: int = 0
    policy: str = "round-robin"
    msize: int = MAX_MSIZE


async def _read_frame(reader: asyncio.StreamReader) -> bytes:
    header = await reader.readexactly(4)
    size = int.from_bytes(header, "little")
    if size < 7 or size > MAX_FRAME:
        raise ValueError(f"invalid 9P frame size {size}")
    return header + await reader.readexactly(size - 4)


def _write_frame(writer: asyncio.StreamWriter, frame: bytes) -> None:
    writer.write(frame)


def _close(writer: Optional[asyncio.StreamWriter]) -> None:
    if writer is not None:
        try:
            writer.close()
        except Exception:
            pass


class Router:
    """Serve one service endpoint and route each connection to a backend."""

    def __init__(
        self,
        config: RouterConfig,
        backends: Callable[[], Iterable[Backend]],
    ) -> None:
        self.config = config
        self._backends = backends
        self._server: Optional[asyncio.AbstractServer] = None
        self._rr = 0
        self.port = config.port
        self.connections = 0
        self.failures = 0

    async def start(self) -> "Router":
        self._server = await asyncio.start_server(
            self._handle, self.config.host, self.config.port)
        sockets = self._server.sockets or ()
        if sockets:
            self.port = sockets[0].getsockname()[1]
        log.info("%s: listening on %s:%d (%s)",
                 self.config.name, self.config.host, self.port,
                 self.config.policy)
        return self

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    def healthy(self) -> list[Backend]:
        return [b for b in self._backends() if b.healthy]

    def _pick(self, uname: str, aname: str,
              exclude: set[tuple[str, int]]) -> Optional[Backend]:
        candidates = [b for b in self.healthy() if b.key not in exclude]
        if not candidates:
            return None
        if self.config.policy == "user-hash":
            digest = hashlib.blake2b(
                (uname + "\0" + aname).encode(), digest_size=8).digest()
            index = int.from_bytes(digest, "little") % len(candidates)
            return candidates[index]
        backend = candidates[self._rr % len(candidates)]
        self._rr += 1
        return backend

    async def _connect(self, backend: Backend):
        reader, writer = await asyncio.open_connection(
            backend.host, backend.port)
        try:
            _write_frame(writer, encode_message(
                Tversion(msize=self.config.msize, version="9P2000")))
            await writer.drain()
            reply = decode_message(await _read_frame(reader))
        except Exception:
            _close(writer)
            raise
        if not isinstance(reply, Rversion) or reply.version != "9P2000":
            _close(writer)
            raise ConnectionError(
                f"backend {backend.address} refused 9P2000")
        return reader, writer

    async def _handshake(self, reader: asyncio.StreamReader,
                         writer: asyncio.StreamWriter):
        """Negotiate and attach.  Return (backend_reader, backend_writer)."""
        backend: Optional[Backend] = None
        br: Optional[asyncio.StreamReader] = None
        bw: Optional[asyncio.StreamWriter] = None
        fixed = False
        tried: set[tuple[str, int]] = set()

        while True:
            frame = await _read_frame(reader)
            message = decode_message(frame)

            if isinstance(message, Tversion):
                msize = min(int(message.msize), self.config.msize)
                _write_frame(writer, encode_message(
                    Rversion(msize=msize, version="9P2000")))
                await writer.drain()
                continue

            if isinstance(message, Tauth):
                while True:
                    backend = self._pick(message.uname, message.aname, tried)
                    if backend is None:
                        _write_frame(writer, encode_message(
                            Rerror(ename="no healthy backends",
                                   tag=message.tag)))
                        await writer.drain()
                        return None
                    tried.add(backend.key)
                    try:
                        br, bw = await self._connect(backend)
                        break
                    except Exception as exc:
                        log.warning("%s: connect %s: %s",
                                    self.config.name, backend.address, exc)
                        self.failures += 1
                        backend = None
                fixed = True
                _write_frame(bw, frame)
                await bw.drain()
                reply_frame = await _read_frame(br)
                _write_frame(writer, reply_frame)
                await writer.drain()
                continue

            if isinstance(message, Tattach):
                if fixed and bw is not None:
                    # Keep the auth connection for the attach.
                    _write_frame(bw, frame)
                    await bw.drain()
                    reply_frame = await _read_frame(br)
                    reply = decode_message(reply_frame)
                    _write_frame(writer, reply_frame)
                    await writer.drain()
                    if isinstance(reply, Rattach):
                        return br, bw
                    return None

                last_error: Optional[bytes] = None
                while True:
                    chosen = self._pick(message.uname, message.aname, tried)
                    if chosen is None:
                        break
                    tried.add(chosen.key)
                    try:
                        br, bw = await self._connect(chosen)
                    except Exception as exc:
                        log.warning("%s: connect %s: %s",
                                    self.config.name, chosen.address, exc)
                        self.failures += 1
                        continue
                    try:
                        _write_frame(bw, frame)
                        await bw.drain()
                        reply_frame = await _read_frame(br)
                    except Exception as exc:
                        log.warning("%s: attach %s: %s",
                                    self.config.name, chosen.address, exc)
                        self.failures += 1
                        _close(bw)
                        br = bw = None
                        continue
                    reply = decode_message(reply_frame)
                    if isinstance(reply, Rattach):
                        _write_frame(writer, reply_frame)
                        await writer.drain()
                        log.debug("%s: client -> %s",
                                  self.config.name, chosen.address)
                        return br, bw
                    last_error = reply_frame
                    _close(bw)
                    br = bw = None

                if last_error is None:
                    _write_frame(writer, encode_message(
                        Rerror(ename="no healthy backends", tag=message.tag)))
                else:
                    _write_frame(writer, last_error)
                await writer.drain()
                return None

            # Before attach, no fid exists on the backend.
            _write_frame(writer, encode_message(
                Rerror(ename="attach required", tag=message.tag)))
            await writer.drain()

    async def _forward(self, reader: asyncio.StreamReader,
                       writer: asyncio.StreamWriter,
                       br: asyncio.StreamReader,
                       bw: asyncio.StreamWriter) -> None:
        async def pipe(src: asyncio.StreamReader,
                       dst: asyncio.StreamWriter) -> None:
            try:
                while True:
                    dst.write(await _read_frame(src))
                    await dst.drain()
            finally:
                _close(dst)

        task_client = asyncio.create_task(pipe(reader, bw))
        task_backend = asyncio.create_task(pipe(br, writer))
        done, pending = await asyncio.wait(
            {task_client, task_backend},
            return_when=asyncio.FIRST_COMPLETED)
        for task in pending:
            task.cancel()
        for task in done:
            try:
                task.result()
            except Exception:
                pass

    async def _handle(self, reader: asyncio.StreamReader,
                      writer: asyncio.StreamWriter) -> None:
        self.connections += 1
        pair = None
        try:
            pair = await self._handshake(reader, writer)
            if pair is not None:
                await self._forward(reader, writer, pair[0], pair[1])
        except (asyncio.IncompleteReadError, ConnectionError, OSError):
            pass
        except Exception as exc:
            log.warning("%s: client error: %s", self.config.name, exc)
        finally:
            _close(writer)
            if pair is not None:
                _close(pair[1])
            self.connections -= 1
