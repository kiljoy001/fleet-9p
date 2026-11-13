from __future__ import annotations

import asyncio
import json
import socket
import sys
import threading
import time
from pathlib import Path

from py9p import Client, OREAD

from fleet9p.agent import Agent


def _free_base(count: int) -> int:
    for base in range(20000, 40000, 10):
        socks = []
        try:
            for index in range(count):
                sock = socket.socket()
                sock.bind(("127.0.0.1", base + index))
                socks.append(sock)
            return base
        except OSError:
            continue
        finally:
            for sock in socks:
                sock.close()
    raise RuntimeError("no free port range")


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


def _read_id(port: int) -> str:
    with Client.connect_tcp("127.0.0.1", port, timeout=2) as client:
        client.negotiate()
        client.attach(fid=0)
        client.walk(0, 1, "id")
        client.open(1, int(OREAD))
        data = client.read(1, 128)
        client.clunk(1)
        return data.decode().strip()


def _wait(predicate, timeout: float = 10.0) -> None:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return
        time.sleep(0.1)
    raise AssertionError("timed out")


def test_agent_scales_and_reconciles(tmp_path: Path) -> None:
    base = _free_base(6)
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({
        "services": {
            "test": {
                "replicas": 2,
                "base_port": base,
                "listen_port": 0,
                "command": [
                    sys.executable, "-m", "fleet9p.testbackend",
                    "--port", "{port}", "--id", "{index}",
                ],
                "health": {"path": "status", "timeout": 1.0},
            }
        }
    }))
    sock = tmp_path / "fleetd.sock"
    state = tmp_path / "state"
    agent = Agent(manifest, sock, state, interval=0.2, restart_delay=0.2)
    loop = asyncio.new_event_loop()
    thread = threading.Thread(
        target=lambda: loop.run_until_complete(agent.start()), daemon=True)
    thread.start()

    try:
        _wait(lambda: sock.exists())
        _wait(lambda: len(agent.services["test"].replicas) == 2)
        _wait(lambda: all(r.healthy for r in agent.services["test"].replicas.values()))
        status = _ctl(sock, {"cmd": "status"})
        assert status["ok"]
        service = status["services"]["test"]
        port = int(service["listen"].rsplit(":", 1)[1])
        assert {_read_id(port) for _ in range(6)} == {"0", "1"}

        scaled = _ctl(sock, {"cmd": "scale", "service": "test", "replicas": 3})
        assert scaled["ok"]
        _wait(lambda: len(agent.services["test"].replicas) == 3)
        _wait(lambda: all(r.healthy for r in agent.services["test"].replicas.values()))
        assert {_read_id(port) for _ in range(8)} == {"0", "1", "2"}
        saved = json.loads(manifest.read_text())
        assert saved["services"]["test"]["replicas"] == 3

        _ctl(sock, {"cmd": "scale", "service": "test", "replicas": 1})
        _wait(lambda: len(agent.services["test"].replicas) == 1)
        _wait(lambda: all(r.healthy for r in agent.services["test"].replicas.values()))
        assert {_read_id(port) for _ in range(4)} == {"0"}
    finally:
        _ctl(sock, {"cmd": "stop"})
        thread.join(timeout=10)
        loop.close()
    assert not thread.is_alive()
