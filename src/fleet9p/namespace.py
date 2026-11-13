"""A writable 9P namespace for the fleet control plane.

The tablet mounts one prefix (``fleet``) and expects three things from
it: a home-screen registry (``apps``), a summary (``status``), and the
service trees themselves (``calendar/index``, ``calendar.status``, and
so on).  This module publishes all three from one 9P2000 server.

The control files are what make the fleet agentic:

    /apps                 libtab app registry, rendered from live pods
    /pods                 pod definitions
    /pods/<name>          write a pod to apply it; remove it to delete it
    /ctl                  write scale/restart/delete/reload commands
    /status               fleet summary

Everything else is a merged view of the service roots.  A service that
exports ``calendar/`` and ``calendar.status`` contributes those names at
the top level, so ``fleet/calendar/index`` reaches the calendar replica
without the tablet knowing which replica answered.

The server commits a create or a write when the fid is clunked, so a
normal ``open + write + clunk`` is atomic from the client's side.  A
failed pod parse is returned as an ``Rerror`` on clunk.
"""
from __future__ import annotations

import hashlib
import logging
import socket
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Optional

from py9p import (
    Dir,
    Qid,
    Rattach,
    Rclunk,
    Rcreate,
    Rerror,
    Rflush,
    Ropen,
    Rread,
    Rremove,
    Rstat,
    Rversion,
    Rwalk,
    Rwrite,
    Tattach,
    Tauth,
    Tclunk,
    Tcreate,
    Tflush,
    Topen,
    Tread,
    Tremove,
    Tstat,
    Tversion,
    Twalk,
    Twrite,
    Twstat,
    read_message,
    write_message,
)
from py9p.constants import (
    DMDIR,
    DMEXEC,
    DMREAD,
    DMWRITE,
    IOHDRSZ,
    MAXWELEM,
    OEXEC,
    OREAD,
    OTRUNC,
    OWRITE,
    QTDIR,
)

RESERVED = {"apps", "pods", "ctl", "status", "autonomy", "pending",
            "approve", "abort", "audit"}

log = logging.getLogger("fleet9p.namespace")

CTL_HELP = (
    "scale <name> <replicas>\n"
    "restart <name>\n"
    "delete <name>\n"
    "reload\n"
    "\n"
    "# autonomy, pending, approve, abort are separate files\n"
)

_QID_MASK = (1 << 63) - 1


def _qid_path(*parts: str) -> int:
    digest = hashlib.blake2b("\0".join(parts).encode(), digest_size=8).digest()
    return int.from_bytes(digest, "little") & _QID_MASK or 1


def _slice_dirs(data: bytes, offset: int, count: int) -> bytes:
    entries: list[bytes] = []
    pos = 0
    while pos + 2 <= len(data):
        size = int.from_bytes(data[pos:pos + 2], "little") + 2
        if size <= 2 or pos + size > len(data):
            break
        entries.append(data[pos:pos + size])
        pos += size

    start = 0
    index = 0
    while index < len(entries) and start < offset:
        start += len(entries[index])
        index += 1
    if start != offset:
        if offset >= len(data):
            return b""
        raise ValueError("unaligned directory read")

    out = bytearray()
    while index < len(entries) and len(out) + len(entries[index]) <= count:
        out += entries[index]
        index += 1
    if not out and index < len(entries):
        raise ValueError("read count too small for directory entry")
    return bytes(out)


@dataclass
class VNode:
    """A node in the served tree.

    Directories compute their children on demand; files compute their
    bytes on demand.  That is what lets ``/apps`` and ``/pods`` change
    as the reconciler starts and stops services.
    """

    name: str
    path: str
    is_dir: bool = False
    mode: int = 0o666
    length: Callable[[], int] | int = 0
    mtime: float = field(default_factory=time.time)
    children: Optional[Callable[[], dict[str, "VNode"]]] = None
    read: Optional[Callable[[int, int], bytes]] = None
    write: Optional[Callable[[bytes], None]] = None
    create: Optional[Callable[[str, int, int], "VNode"]] = None
    remove: Optional[Callable[[], None]] = None

    def __post_init__(self) -> None:
        if self.is_dir:
            self.mode = int(DMDIR | DMREAD | DMWRITE | DMEXEC)
        else:
            self.mode = int(self.mode | DMREAD)
            if self.write is not None:
                self.mode |= DMWRITE

    @classmethod
    def directory(cls, name: str, path: str,
                  children: Callable[[], dict[str, "VNode"]],
                  create: Optional[Callable[[str, int, int], "VNode"]] = None,
                  remove: Optional[Callable[[], None]] = None,
                  **kwargs) -> "VNode":
        return cls(name=name, path=path, is_dir=True, children=children,
                   create=create, remove=remove, **kwargs)

    @classmethod
    def file(cls, name: str, path: str,
             read: Callable[[int, int], bytes],
             write: Optional[Callable[[bytes], None]] = None,
             length: Callable[[], int] | int = 0,
             remove: Optional[Callable[[], None]] = None,
             **kwargs) -> "VNode":
        return cls(name=name, path=path, is_dir=False, read=read,
                   write=write, length=length, remove=remove, **kwargs)

    def qid(self) -> Qid:
        kind = QTDIR if self.is_dir else 0
        return Qid(type=int(kind), vers=0, path=_qid_path(self.path))

    def size(self) -> int:
        if self.is_dir:
            return 0
        return int(self.length() if callable(self.length) else self.length)

    def dir(self) -> Dir:
        now = int(self.mtime)
        return Dir(
            type=0,
            dev=0,
            qid=self.qid(),
            mode=self.mode,
            atime=now,
            mtime=now,
            length=self.size(),
            name=self.name,
            uid="fleet",
            gid="fleet",
            muid="fleet",
        )

    def listing(self) -> dict[str, "VNode"]:
        if not self.is_dir or self.children is None:
            return {}
        return self.children()

    def directory_bytes(self) -> bytes:
        return b"".join(
            child.dir().to_bytes()
            for child in sorted(self.listing().values(),
                                key=lambda node: node.name)
        )


@dataclass
class _Fid:
    node: VNode
    opened: bool = False
    buffer: Optional[bytearray] = None
    dirty: bool = False


class _Connection:
    def __init__(self, server: "NamespaceServer", sock: socket.socket) -> None:
        self.server = server
        self.sock = sock
        self.fids: dict[int, _Fid] = {}
        self.msize = server.msize

    def run(self) -> None:
        try:
            while True:
                try:
                    request = read_message(self.sock, max_size=self.msize)
                except (EOFError, OSError):
                    return
                try:
                    response = self.handle(request)
                except Exception as exc:
                    response = Rerror(ename=str(exc) or "server error",
                                      tag=request.tag)
                write_message(self.sock, response)
        finally:
            try:
                self.sock.close()
            except OSError:
                pass

    def _fid(self, fid: int) -> _Fid:
        entry = self.fids.get(fid)
        if entry is None:
            raise ValueError("unknown fid")
        return entry

    def _commit(self, fid: _Fid) -> None:
        if not fid.dirty or fid.buffer is None:
            return
        if fid.node.write is None:
            raise ValueError("permission denied")
        fid.node.write(bytes(fid.buffer))
        fid.dirty = False

    def handle(self, request):
        tag = request.tag

        if isinstance(request, Tversion):
            self.fids.clear()
            requested = int(request.msize)
            if requested < 256:
                return Rerror(ename="msize too small", tag=tag)
            self.msize = min(self.server.msize, requested)
            version = ("9P2000" if request.version.startswith("9P2000")
                       else "unknown")
            return Rversion(msize=self.msize, version=version, tag=tag)

        if isinstance(request, Tauth):
            return Rerror(ename="authentication not required", tag=tag)

        if isinstance(request, Tattach):
            root = self.server.root
            self.fids[request.fid] = _Fid(root)
            return Rattach(qid=root.qid(), tag=tag)

        if isinstance(request, Twalk):
            entry = self._fid(request.fid)
            if request.newfid != request.fid and request.newfid in self.fids:
                return Rerror(ename="fid in use", tag=tag)
            node = entry.node
            qids: list[Qid] = []
            for index, name in enumerate(request.wname):
                if index >= MAXWELEM:
                    break
                if name == ".":
                    qids.append(node.qid())
                    continue
                listing = node.listing() if node.is_dir else {}
                child = listing.get(name)
                if child is None:
                    if not qids:
                        return Rerror(ename="file not found", tag=tag)
                    break
                node = child
                qids.append(node.qid())
            self.fids[request.newfid] = _Fid(node)
            return Rwalk(wqid=tuple(qids), tag=tag)

        if isinstance(request, Topen):
            entry = self._fid(request.fid)
            mode = int(request.mode)
            # OEXEC is 3, so it also carries the OWRITE bit; treat the
            # low two bits explicitly (0 read, 1 write, 2 rdwr, 3 exec).
            access = mode & 3
            wants_write = bool(mode & int(OTRUNC)) or access in (1, 2)
            if entry.node.is_dir:
                if wants_write:
                    return Rerror(ename="is a directory", tag=tag)
            elif wants_write:
                if entry.node.write is None:
                    return Rerror(ename="permission denied", tag=tag)
                entry.buffer = bytearray()
                if not (mode & int(OTRUNC)) and entry.node.read is not None:
                    entry.buffer += entry.node.read(0, entry.node.size())
                entry.dirty = bool(mode & int(OTRUNC))
            elif access == 3 and entry.node.read is None:
                return Rerror(ename="permission denied", tag=tag)
            entry.opened = True
            iounit = max(0, self.msize - IOHDRSZ)
            return Ropen(qid=entry.node.qid(), iounit=iounit, tag=tag)

        if isinstance(request, Tcreate):
            parent = self._fid(request.fid)
            if not parent.node.is_dir or parent.node.create is None:
                return Rerror(ename="permission denied", tag=tag)
            if int(request.perm) & int(DMDIR):
                return Rerror(ename="directories not supported", tag=tag)
            child = parent.node.create(
                request.name, int(request.perm), int(request.mode))
            fid = _Fid(child, opened=True, buffer=bytearray(), dirty=True)
            self.fids[request.fid] = fid
            iounit = max(0, self.msize - IOHDRSZ)
            return Rcreate(qid=child.qid(), iounit=iounit, tag=tag)

        if isinstance(request, Tread):
            entry = self._fid(request.fid)
            if not entry.opened:
                return Rerror(ename="fid not open", tag=tag)
            count = max(0, min(int(request.count),
                               max(0, self.msize - IOHDRSZ)))
            offset = max(0, int(request.offset))
            if entry.buffer is not None:
                data = bytes(entry.buffer)[offset:offset + count]
            elif entry.node.is_dir:
                data = _slice_dirs(entry.node.directory_bytes(),
                                   offset, count)
            elif entry.node.read is not None:
                data = entry.node.read(offset, count)
            else:
                data = b""
            return Rread(data=data, tag=tag)

        if isinstance(request, Twrite):
            entry = self._fid(request.fid)
            if not entry.opened:
                return Rerror(ename="fid not open", tag=tag)
            data = bytes(request.data)
            if entry.buffer is None:
                if entry.node.write is None:
                    return Rerror(ename="permission denied", tag=tag)
                entry.node.write(data)
            else:
                offset = int(request.offset)
                if offset > len(entry.buffer):
                    return Rerror(ename="write offset too large", tag=tag)
                entry.buffer[offset:offset + len(data)] = data
                entry.dirty = True
            return Rwrite(count=len(data), tag=tag)

        if isinstance(request, Tstat):
            entry = self._fid(request.fid)
            return Rstat(stat=entry.node.dir(), tag=tag)

        if isinstance(request, Tclunk):
            entry = self._fid(request.fid)
            try:
                self._commit(entry)
            finally:
                self.fids.pop(request.fid, None)
            return Rclunk(tag=tag)

        if isinstance(request, Tremove):
            entry = self._fid(request.fid)
            if entry.node.remove is None:
                return Rerror(ename="permission denied", tag=tag)
            entry.node.remove()
            self.fids.pop(request.fid, None)
            return Rremove(tag=tag)

        if isinstance(request, Tflush):
            return Rflush(tag=tag)

        if isinstance(request, Twstat):
            return Rerror(ename="wstat not supported", tag=tag)

        return Rerror(ename="unsupported request", tag=tag)


class NamespaceServer:
    """Threaded 9P2000 server for a :class:`VNode` tree."""

    def __init__(self, root: VNode, host: str = "127.0.0.1",
                 port: int = 0, msize: int = 8192) -> None:
        self.root = root
        self.host = host
        self.port = int(port)
        self.msize = max(1024, int(msize))
        self._sock: Optional[socket.socket] = None
        self._thread: Optional[threading.Thread] = None
        self._closed = threading.Event()

    def start(self) -> "NamespaceServer":
        family = socket.AF_INET6 if ":" in self.host else socket.AF_INET
        sock = socket.socket(family, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((self.host, self.port))
        sock.listen(16)
        self._sock = sock
        self.port = int(sock.getsockname()[1])
        self._thread = threading.Thread(
            target=self._accept_loop, name="fleet-namespace", daemon=True)
        self._thread.start()
        return self

    def _accept_loop(self) -> None:
        assert self._sock is not None
        self._sock.settimeout(0.5)
        while not self._closed.is_set():
            try:
                client, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            threading.Thread(target=_Connection(self, client).run,
                             name="fleet-namespace-client",
                             daemon=True).start()

    def stop(self) -> None:
        self._closed.set()
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
        if (self._thread is not None and
                self._thread is not threading.current_thread()):
            self._thread.join(timeout=2)


class FleetNamespace:
    """Build the fleet control tree on top of a running :class:`Agent`."""

    CACHE_SECONDS = 1.0
    ROOT_CACHE_SECONDS = 5.0

    def __init__(self, agent, host: str = "127.0.0.1",
                 port: int = 0) -> None:
        self.agent = agent
        self._log = log
        self._reads: dict[tuple[str, str], tuple[float, bytes]] = {}
        self._lists: dict[tuple[str, str], tuple[float, list]] = {}
        self._roots: tuple[float, dict[str, VNode]] = (0.0, {})
        self.server = NamespaceServer(self._root(), host=host, port=port)

    @property
    def port(self) -> int:
        return self.server.port

    def start(self) -> "FleetNamespace":
        self.server.start()
        return self

    def stop(self) -> None:
        self.server.stop()

    def invalidate(self) -> None:
        """Drop cached service listings after a pod is added or removed."""
        self._invalidate()

    # ---- tree ----

    def _root(self) -> VNode:
        return VNode.directory("", "", children=self._root_children,
                               create=None)

    def _root_children(self) -> dict[str, VNode]:
        nodes = {
            "apps": VNode.file(
                "apps", "apps",
                read=lambda offset, count: self._apps()[offset:offset + count],
                length=lambda: len(self._apps())),
            "status": VNode.file(
                "status", "status",
                read=lambda offset, count:
                    self._status()[offset:offset + count],
                length=lambda: len(self._status())),
            "ctl": VNode.file(
                "ctl", "ctl",
                read=lambda offset, count: CTL_HELP.encode()[
                    offset:offset + count],
                write=self._control,
                length=len(CTL_HELP)),
            "autonomy": VNode.file(
                "autonomy", "autonomy",
                read=lambda offset, count:
                    self._autonomy()[offset:offset + count],
                write=self._set_autonomy,
                length=lambda: len(self._autonomy())),
            "pending": VNode.file(
                "pending", "pending",
                read=lambda offset, count:
                    self._pending()[offset:offset + count],
                length=lambda: len(self._pending())),
            "approve": VNode.file(
                "approve", "approve",
                read=lambda offset, count: b"write a pending id\n"[
                    offset:offset + count],
                write=self._approve,
                length=len("write a pending id\n")),
            "abort": VNode.file(
                "abort", "abort",
                read=lambda offset, count: b"write a pending id\n"[
                    offset:offset + count],
                write=self._abort,
                length=len("write a pending id\n")),
            "audit": VNode.file(
                "audit", "audit",
                read=lambda offset, count:
                    self._audit_text()[offset:offset + count],
                length=lambda: len(self._audit_text())),
            "pods": VNode.directory(
                "pods", "pods", children=self._pod_children,
                create=self._create_pod),
        }
        now = time.monotonic()
        cached_at, cached = self._roots
        if now - cached_at > self.ROOT_CACHE_SECONDS or not cached:
            cached = self._service_roots()
            self._roots = (now, cached)
        for name, node in cached.items():
            if name in RESERVED:
                continue
            nodes.setdefault(name, node)
        return nodes

    def _service_roots(self) -> dict[str, VNode]:
        out: dict[str, VNode] = {}
        for service in self.agent.service_names():
            if not self.agent.service_ready(service):
                continue
            try:
                entries = self._list(service, "")
            except Exception as exc:
                self._log.warning("%s: namespace root unavailable: %s",
                                  service, exc)
                continue
            for entry in entries:
                if entry.name in out or entry.name in RESERVED:
                    continue
                out[entry.name] = self._proxy(service, entry.name, entry)
        return out

    def _proxy(self, service: str, path: str, entry) -> VNode:
        mode = int(entry.mode)
        is_dir = bool(mode & int(DMDIR)) or bool(int(entry.qid.type) & int(QTDIR))
        if is_dir:
            return VNode.directory(
                entry.name, f"{service}/{path}",
                children=lambda: self._proxy_children(service, path),
                create=lambda name, perm, flags:
                    self._proxy_create(service, path, name, perm),
                remove=lambda: self._proxy_remove(service, path),
                mtime=entry.mtime or time.time())
        return VNode.file(
            entry.name, f"{service}/{path}",
            read=lambda offset, count:
                self._read(service, path)[offset:offset + count],
            write=lambda data: self._write(service, path, data),
            remove=lambda: self._proxy_remove(service, path),
            length=int(entry.length),
            mtime=entry.mtime or time.time())

    def _proxy_children(self, service: str, path: str) -> dict[str, VNode]:
        out: dict[str, VNode] = {}
        try:
            entries = self._list(service, path)
        except Exception:
            return out
        for entry in entries:
            child = (entry.name if not path else f"{path}/{entry.name}")
            out[entry.name] = self._proxy(service, child, entry)
        return out

    def _proxy_create(self, service: str, directory: str, name: str,
                      perm: int) -> VNode:
        path = name if not directory else f"{directory}/{name}"
        return VNode.file(
            name, f"{service}/{path}",
            read=lambda offset, count: b"",
            write=lambda data: self._create_proxy_file(
                service, directory, name, perm, data),
            remove=lambda: self._proxy_remove(service, path))

    # ---- control files ----

    def _apps(self) -> bytes:
        return self.agent.apps_document().encode()

    def _status(self) -> bytes:
        return self.agent.status_text().encode()

    def _control(self, data: bytes) -> None:
        self.agent.control_text(data.decode(errors="replace"))

    def _autonomy(self) -> bytes:
        return (self.agent.autonomy + "\n").encode()

    def _set_autonomy(self, data: bytes) -> None:
        self.agent.set_autonomy(data.decode(errors="replace"))

    def _pending(self) -> bytes:
        return self.agent.pending_text().encode()

    def _audit_text(self) -> bytes:
        return self.agent.audit_text().encode()

    def _approve(self, data: bytes) -> None:
        pid = data.decode(errors="replace").strip() or None
        self.agent._submit(self.agent.approve(pid))

    def _abort(self, data: bytes) -> None:
        pid = data.decode(errors="replace").strip() or None
        self.agent._submit(self.agent.abort(pid))

    def _pod_children(self) -> dict[str, VNode]:
        out: dict[str, VNode] = {}
        for name in self.agent.pod_names():
            out[name] = self._pod(name)
        return out

    def _pod(self, name: str) -> VNode:
        return VNode.file(
            name, f"pods/{name}",
            read=lambda offset, count:
                self.agent.pod_text(name)[offset:offset + count],
            write=lambda data: self._apply(name, data),
            remove=lambda: self._delete(name),
            length=lambda: len(self.agent.pod_text(name)))

    def _create_pod(self, name: str, perm: int, mode: int) -> VNode:
        return VNode.file(
            name, f"pods/{name}",
            read=lambda offset, count:
                self.agent.pod_text(name)[offset:offset + count],
            write=lambda data: self._apply(name, data),
            remove=lambda: self._delete(name),
            length=0)

    def _apply(self, name: str, data: bytes) -> None:
        self.agent._submit(self.agent.apply_pod(
            name, data.decode(errors="replace")))
        self._invalidate()

    def _delete(self, name: str) -> None:
        self.agent._submit(self.agent.delete_pod(name))
        self._invalidate()

    # ---- service access ----

    def _read(self, service: str, path: str) -> bytes:
        key = (service, path)
        now = time.monotonic()
        hit = self._reads.get(key)
        if hit is not None and now - hit[0] <= self.CACHE_SECONDS:
            return hit[1]
        data = self.agent.proxy_read(service, path)
        self._reads[key] = (now, data)
        return data

    def _list(self, service: str, path: str) -> list:
        key = (service, path)
        now = time.monotonic()
        hit = self._lists.get(key)
        if hit is not None and now - hit[0] <= self.CACHE_SECONDS:
            return hit[1]
        entries = self.agent.proxy_list(service, path)
        self._lists[key] = (now, entries)
        return entries

    def _write(self, service: str, path: str, data: bytes) -> None:
        self.agent.proxy_write(service, path, data)
        self._invalidate()

    def _create_proxy_file(self, service: str, directory: str, name: str,
                           perm: int, data: bytes) -> None:
        self.agent.proxy_create(service, directory, name, perm, int(OWRITE))
        path = name if not directory else f"{directory}/{name}"
        if data:
            self.agent.proxy_write(service, path, data)
        self._invalidate()

    def _proxy_remove(self, service: str, path: str) -> None:
        self.agent.proxy_remove(service, path)
        self._invalidate()

    def _invalidate(self) -> None:
        self._reads.clear()
        self._lists.clear()
        self._roots = (0.0, {})
