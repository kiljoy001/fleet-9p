from __future__ import annotations

import asyncio
import threading
import time

from py9p import Client, FileServer, Node, OREAD

from fleet9p.router import Backend, Router, RouterConfig


def _backend(ident: str, nested: bool = False) -> FileServer:
    children = [Node.file("id", f"{ident}\n".encode())]
    if nested:
        children.append(Node.directory("dir", [
            Node.file("value", f"{ident}-nested\n".encode()),
        ]))
    return FileServer(Node.directory("", children), port=0).start()


def _read(client: Client, path: str) -> str:
    client.walk(0, 1, path)
    client.open(1, int(OREAD))
    data = client.read(1, 4096)
    client.clunk(1)
    return data.decode().strip()


def _start_router(backends: list[Backend]):
    loop = asyncio.new_event_loop()
    router = Router(RouterConfig(name="test", port=0), lambda: backends)
    loop.run_until_complete(router.start())
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    time.sleep(0.05)
    return loop, router, thread


def _stop_router(loop, router, thread) -> None:
    future = asyncio.run_coroutine_threadsafe(router.stop(), loop)
    future.result(timeout=5)
    loop.call_soon_threadsafe(loop.stop)
    thread.join(timeout=5)
    loop.close()


def test_round_robin_and_nested_paths() -> None:
    a = _backend("a", nested=True)
    b = _backend("b", nested=True)
    backends = [
        Backend("127.0.0.1", a.port, index=0),
        Backend("127.0.0.1", b.port, index=1),
    ]
    loop, router, thread = _start_router(backends)
    try:
        seen = []
        for _ in range(6):
            with Client.connect_tcp("127.0.0.1", router.port) as client:
                client.negotiate()
                client.attach(fid=0)
                seen.append(_read(client, "id"))
        assert set(seen) == {"a", "b"}

        with Client.connect_tcp("127.0.0.1", router.port) as client:
            client.negotiate()
            client.attach(fid=0)
            value = _read(client, "dir/value")
            assert value in {"a-nested", "b-nested"}
    finally:
        _stop_router(loop, router, thread)
        a.stop()
        b.stop()


def test_unhealthy_backend_is_skipped() -> None:
    a = _backend("a")
    b = _backend("b")
    backends = [
        Backend("127.0.0.1", a.port, index=0),
        Backend("127.0.0.1", b.port, index=1),
    ]
    loop, router, thread = _start_router(backends)
    try:
        backends[1].healthy = False
        for _ in range(4):
            with Client.connect_tcp("127.0.0.1", router.port) as client:
                client.negotiate()
                client.attach(fid=0)
                assert _read(client, "id") == "a"
    finally:
        _stop_router(loop, router, thread)
        a.stop()
        b.stop()


def test_user_hash_is_stable() -> None:
    a = _backend("a")
    b = _backend("b")
    backends = [
        Backend("127.0.0.1", a.port, index=0),
        Backend("127.0.0.1", b.port, index=1),
    ]
    loop = asyncio.new_event_loop()
    router = Router(RouterConfig(name="test", port=0, policy="user-hash"),
                    lambda: backends)
    loop.run_until_complete(router.start())
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    time.sleep(0.05)
    try:
        values = []
        for _ in range(4):
            with Client.connect_tcp("127.0.0.1", router.port) as client:
                client.negotiate()
                client.attach(fid=0, uname="alice", aname="calendar")
                values.append(_read(client, "id"))
        assert len(set(values)) == 1
    finally:
        _stop_router(loop, router, thread)
        a.stop()
        b.stop()


def test_no_healthy_backends_returns_rerror() -> None:
    a = _backend("a")
    backends = [Backend("127.0.0.1", a.port, index=0, healthy=False)]
    loop, router, thread = _start_router(backends)
    try:
        with Client.connect_tcp("127.0.0.1", router.port) as client:
            client.negotiate()
            try:
                client.attach(fid=0)
            except Exception as exc:
                assert "no healthy backends" in str(exc)
            else:
                raise AssertionError("attach should fail")
    finally:
        _stop_router(loop, router, thread)
        a.stop()
