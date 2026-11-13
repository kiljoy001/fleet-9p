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


def test_agent_text_pod_reload_and_scale(tmp_path: Path) -> None:
    base = _free_base(4)
    pods = tmp_path / "pods"
    pods.mkdir()
    pod = pods / "test.pod"
    pod.write_text(f"""schema=fleet
kind=pod
name=test
replicas=1

runtime=process
base_port={base}
listen_host=127.0.0.1
listen_port=0
command={sys.executable} -m fleet9p.testbackend --port {{port}} --id {{index}}
workdir={Path.cwd()}
health.path=status
health.timeout=1
""")
    sock = tmp_path / "fleetd.sock"
    state = tmp_path / "state"
    agent = Agent(pods, sock, state, interval=0.2, restart_delay=0.2)
    loop = asyncio.new_event_loop()
    thread = threading.Thread(
        target=lambda: loop.run_until_complete(agent.start()), daemon=True)
    thread.start()

    try:
        _wait(lambda: sock.exists())
        _wait(lambda: len(agent.services["test"].replicas) == 1)
        _wait(lambda: all(r.healthy for r in agent.services["test"].replicas.values()))
        status = _ctl(sock, {"cmd": "status"})
        port = int(status["services"]["test"]["listen"].rsplit(":", 1)[1])
        assert _read_id(port) == "0"
        assert "replicas=1" in pod.read_text()

        pod.write_text(pod.read_text().replace("replicas=1", "replicas=2", 1))
        reloaded = _ctl(sock, {"cmd": "reload"})
        assert reloaded["ok"]
        _wait(lambda: len(agent.services["test"].replicas) == 2)
        _wait(lambda: all(r.healthy for r in agent.services["test"].replicas.values()))
        assert {_read_id(port) for _ in range(8)} == {"0", "1"}

        _ctl(sock, {"cmd": "scale", "service": "test", "replicas": 1})
        _wait(lambda: len(agent.services["test"].replicas) == 1)
        assert "replicas=1" in pod.read_text()
    finally:
        _ctl(sock, {"cmd": "stop"})
        thread.join(timeout=10)
        loop.close()
    assert not thread.is_alive()


def test_agent_restarts_on_liveness_failure(tmp_path: Path) -> None:
    base = _free_base(2)
    pods = tmp_path / "pods"
    pods.mkdir()
    pod = pods / "test.pod"
    pod.write_text(f"""name=test
replicas=1
base_port={base}
listen_host=127.0.0.1
listen_port=0
runtime=process
command=sleep 300
health.path=status
health.timeout=0.2
health.failures=2
""")
    sock = tmp_path / "fleetd.sock"
    state = tmp_path / "state"
    agent = Agent(pods, sock, state, interval=0.2, restart_delay=0.1)
    loop = asyncio.new_event_loop()
    thread = threading.Thread(
        target=lambda: loop.run_until_complete(agent.start()), daemon=True)
    thread.start()
    try:
        _wait(lambda: sock.exists())
        _wait(lambda: len(agent.services["test"].replicas) == 1)
        first = agent.services["test"].replicas[0].process.pid
        _wait(lambda: agent.services["test"].replicas[0].restarts >= 1,
              timeout=10)
        replica = agent.services["test"].replicas[0]
        assert replica.process is not None
        assert replica.process.pid != first
        assert replica.failures == 0 or replica.failures < 2
    finally:
        _ctl(sock, {"cmd": "stop"})
        thread.join(timeout=10)
        loop.close()
    assert not thread.is_alive()


def test_reap_stale_9vm(tmp_path: Path) -> None:
    import shutil
    import subprocess

    fake = tmp_path / "9vm"
    shutil.copy2("/bin/sleep", fake)
    state = tmp_path / "state"
    state.mkdir()
    proc = subprocess.Popen([str(fake), "300", "-r", str(state / "old-vm")])
    agent = Agent(tmp_path / "unused.pod", tmp_path / "unused.sock", state)
    try:
        agent._reap_stale()
        proc.wait(timeout=5)
        assert proc.returncode is not None
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
