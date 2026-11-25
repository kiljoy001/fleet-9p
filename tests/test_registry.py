from __future__ import annotations

import asyncio
import json
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from py9p import Client, OREAD
from py9p.constants import ORDWR

from fleet9p.agent import Agent
from fleet9p.registry import Poster, entry_text, parse_dial, quote

PURGATORIO = Path("/home/scott/Repo/purgatorio")
EMU = PURGATORIO / "Linux/386/bin/emu-g"


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _wait(predicate, timeout: float = 15.0) -> None:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return
        time.sleep(0.1)
    raise AssertionError("timed out")


def _ask(port: int, name: str, query: str = "") -> str:
    """Read the registry's index, or find's answer to a query."""
    with Client.connect_tcp("127.0.0.1", port, timeout=5) as client:
        client.negotiate()
        client.attach(fid=0, uname="test")
        client.walk(0, 1, name)
        if query:
            client.open(1, int(ORDWR))
            client.write(1, query.encode())
        else:
            client.open(1, int(OREAD))
        return client.read(1, 4096, 0).decode()


def _reachable(port: int) -> bool:
    try:
        _ask(port, "index")
        return True
    except Exception:
        return False


@pytest.fixture
def registry():
    """A real registry(4): ndb/registry under emu, exported as 9p.zone does."""
    if not EMU.exists():
        pytest.skip("no emu-g to run ndb/registry")
    port = _free_port()
    script = ("ndb/cs; mkdir -p /tmp/reg; mount {ndb/registry} /tmp/reg; "
              f"listen -A 'tcp!127.0.0.1!{port}' {{export /tmp/reg &}}; "
              "sleep 3600")
    proc = subprocess.Popen([str(EMU), "-r", str(PURGATORIO), "sh", "-c",
                             script],
                            stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)
    try:
        _wait(lambda: _reachable(port))
        yield port
    finally:
        proc.kill()
        proc.wait()


def test_quoting_matches_registry() -> None:
    assert quote("plain") == "plain"
    assert quote("") == "''"
    assert quote("two words") == "'two words'"
    assert quote("it's") == "'it''s'"
    assert entry_text({"name": "a", "description": "a b"}) == \
        "name a description 'a b'"


def test_parse_dial() -> None:
    assert parse_dial("tcp!registry.9p.zone!6675") == ("registry.9p.zone", 6675)
    for bad in ("registry.9p.zone:6675", "udp!h!1", "tcp!!1", "tcp!h!x",
                "tcp!h!0", "tcp!h!70000"):
        with pytest.raises(ValueError):
            parse_dial(bad)


def test_poster_posts_updates_and_withdraws(registry: int) -> None:
    poster = Poster(f"tcp!127.0.0.1!{registry}")
    try:
        poster.sync({
            "notes": ("tcp!host!5662", {"name": "notes", "type": "fileserver",
                                        "description": "my notes"}),
            "media": ("tcp!host!5663", {"name": "media", "type": "fileserver"}),
        })
        assert poster.error is None
        index = _ask(registry, "index")
        assert "tcp!host!5662 " in index and "tcp!host!5663 " in index
        assert "'my notes'" in index
        assert _ask(registry, "find", "name notes").startswith("tcp!host!5662 ")

        # A changed attribute is written to the open entry.
        poster.sync({
            "notes": ("tcp!host!5662", {"name": "notes", "type": "fileserver",
                                        "description": "my notes",
                                        "replicas": "2"}),
            "media": ("tcp!host!5663", {"name": "media", "type": "fileserver"}),
        })
        assert "replicas 2" in _ask(registry, "find", "name notes")

        # A service that goes is struck off; a new dial string is reposted.
        poster.sync({
            "notes": ("tcp!host!5700", {"name": "notes", "type": "fileserver"}),
        })
        index = _ask(registry, "index")
        assert "tcp!host!5663" not in index
        assert "tcp!host!5662" not in index
        assert "tcp!host!5700 " in index
        assert "description" not in index
    finally:
        poster.close()
    assert _ask(registry, "index") == ""
    # A pass that arrives after close, as one from fleetd's loop may at
    # shutdown, posts nothing.
    poster.sync({"late": ("tcp!host!5800", {"name": "late"})})
    assert _ask(registry, "index") == "" and not poster.connected


def test_poster_reports_a_missing_registry_and_recovers(registry: int) -> None:
    poster = Poster(f"tcp!127.0.0.1!{_free_port()}", timeout=1.0)
    poster.sync({"a": ("tcp!h!1", {"name": "a"})})
    assert poster.error and not poster.connected and not poster.posted

    poster.addr = f"tcp!127.0.0.1!{registry}"
    poster.sync({"a": ("tcp!h!1", {"name": "a"})})
    try:
        assert poster.error is None
        assert _ask(registry, "find", "name a").startswith("tcp!h!1 ")
    finally:
        poster.close()


def test_poster_skips_a_dial_string_held_by_another(registry: int) -> None:
    other = Poster(f"tcp!127.0.0.1!{registry}")
    mine = Poster(f"tcp!127.0.0.1!{registry}")
    try:
        other.sync({"x": ("tcp!h!9", {"name": "theirs"})})
        mine.sync({"x": ("tcp!h!9", {"name": "mine"}),
                   "y": ("tcp!h!10", {"name": "y"})})
        assert mine.error is None and mine.connected
        assert set(mine.posted) == {"y"}
        assert "theirs" in _ask(registry, "index")

        other.close()
        mine.sync({"x": ("tcp!h!9", {"name": "mine"}),
                   "y": ("tcp!h!10", {"name": "y"})})
        assert set(mine.posted) == {"x", "y"}
        assert _ask(registry, "find", "name mine").startswith("tcp!h!9 ")
    finally:
        other.close()
        mine.close()


def _ctl(path: Path, request: dict) -> dict:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.connect(str(path))
        sock.sendall((json.dumps(request) + "\n").encode())
        data = b""
        while not data.endswith(b"\n"):
            chunk = sock.recv(65536)
            if not chunk:
                break
            data += chunk
    return json.loads(data)


def test_agent_posts_healthy_services(tmp_path: Path, registry: int) -> None:
    pods = tmp_path / "pods"
    pods.mkdir()
    backend = (f"{sys.executable} -m fleet9p.testbackend "
               "--port {port} --id {index}")
    (pods / "notes.pod").write_text(
        "schema=fleet\nkind=pod\nname=notes\nreplicas=1\n"
        f"base_port={_free_port()}\nlisten_port=0\n"
        f"command={backend}\nhealth.path=status\nhealth.timeout=1\n"
        "registry.description=my notes\nregistry.mode=ro\n")
    (pods / "hidden.pod").write_text(
        "schema=fleet\nkind=pod\nname=hidden\nreplicas=1\n"
        f"base_port={_free_port()}\nlisten_port=0\n"
        f"command={backend}\nhealth.path=status\nhealth.timeout=1\n"
        "registry=off\n")
    sock = tmp_path / "fleetd.sock"
    agent = Agent(pods, sock, tmp_path / "state", interval=0.2,
                  restart_delay=0.2, registry=f"tcp!127.0.0.1!{registry}")
    loop = asyncio.new_event_loop()
    thread = threading.Thread(
        target=lambda: loop.run_until_complete(agent.start()), daemon=True)
    thread.start()
    try:
        _wait(lambda: "name notes" in _ask(registry, "index"))
        port = agent.services["notes"].router.port
        found = _ask(registry, "find", "type fileserver source local")
        assert found.startswith(f"tcp!127.0.0.1!{port} ")
        assert "'my notes'" in found and "mode ro" in found
        assert "runtime process" in found
        assert "hidden" not in _ask(registry, "index")
        status = _ctl(sock, {"cmd": "status"})["services"]
        assert status["notes"]["registered"] == f"tcp!127.0.0.1!{port}"
        assert status["hidden"]["registered"] is None

        # What a client does with the entry: mount the dial string.
        with Client.connect_tcp("127.0.0.1", port, timeout=2) as client:
            client.negotiate()
            client.attach(fid=0)
            client.walk(0, 1, "id")
            client.open(1, int(OREAD))
            assert client.read(1, 16) == b"0\n"

        # No healthy replica, no entry.
        _ctl(sock, {"cmd": "scale", "service": "notes", "replicas": 0})
        _wait(lambda: "notes" not in _ask(registry, "index"))
        _ctl(sock, {"cmd": "scale", "service": "notes", "replicas": 1})
        _wait(lambda: "name notes" in _ask(registry, "index"))
    finally:
        _ctl(sock, {"cmd": "stop"})
        thread.join(timeout=10)
        loop.close()
    assert not thread.is_alive()
    # A fleetd that stops takes its entries with it.
    _wait(lambda: _ask(registry, "index") == "")
