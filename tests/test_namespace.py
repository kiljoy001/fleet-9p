from __future__ import annotations

import asyncio
import json
import socket
import sys
import threading
import time
from pathlib import Path

from py9p import Client, OREAD, OWRITE

from fleet9p.agent import Agent


def _free_port() -> int:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = int(sock.getsockname()[1])
    sock.close()
    return port


def _free_base(count: int = 4) -> int:
    for base in range(24000, 40000, 10):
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
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.connect(str(path))
        client.sendall((json.dumps(request) + "\n").encode())
        data = b""
        while not data.endswith(b"\n"):
            chunk = client.recv(65536)
            if not chunk:
                break
            data += chunk
    return json.loads(data)


def _wait(predicate, timeout: float = 15.0) -> None:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return
        time.sleep(0.1)
    raise AssertionError("timed out")


def _read(client: Client, path: str) -> bytes:
    client.walk(0, 1, path)
    client.open(1, int(OREAD))
    data = b""
    offset = 0
    while True:
        chunk = client.read(1, 8192, offset)
        if not chunk:
            break
        data += chunk
        offset += len(chunk)
    client.clunk(1)
    return data


def _try_read(client: Client, path: str) -> bytes:
    try:
        return _read(client, path)
    except Exception:
        return b""


def _write_new(client: Client, directory: str, name: str,
               data: bytes) -> None:
    client.walk(0, 1, directory)
    client.create(1, name, 0o666, int(OWRITE))
    client.write(1, data)
    client.clunk(1)


def _write_file(client: Client, path: str, data: bytes) -> None:
    client.walk(0, 1, path)
    client.open(1, int(OWRITE) | 16)
    client.write(1, data)
    client.clunk(1)


def _pod(base_port: int, name: str, title: str) -> str:
    return f"""schema=fleet
kind=pod
name={name}
replicas=1

runtime=process
base_port={base_port}
listen_host=127.0.0.1
listen_port=0
command={sys.executable} -m fleet9p.testbackend --port {{port}} --id {{index}} --dir {name}
workdir={Path.cwd()}
health.path={name}/status
health.timeout=1

app.title={title}
app.dis={name}
"""


def _start(tmp_path: Path):
    base = _free_base(8)
    pods = tmp_path / "pods"
    pods.mkdir()
    (pods / "base.pod").write_text(_pod(base, "base", "Base"))
    sock = tmp_path / "fleetd.sock"
    state = tmp_path / "state"
    state.mkdir(exist_ok=True)
    # These tests exercise applied changes; the gate itself is covered by
    # test_watch_gate_holds_a_tile_until_approved, which writes its own mode.
    (state / "autonomy").write_text("execute\n")
    port = _free_port()
    agent = Agent(pods, sock, state, interval=0.2, restart_delay=0.2,
                  namespace_port=port)
    loop = asyncio.new_event_loop()
    thread = threading.Thread(
        target=lambda: loop.run_until_complete(agent.start()), daemon=True)
    thread.start()
    _wait(lambda: sock.exists() and (state / "fleet.addr").exists())
    return agent, sock, port, loop, thread, base


def _stop(agent: Agent, sock: Path, loop, thread) -> None:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as ctl:
        ctl.connect(str(sock))
        ctl.sendall((json.dumps({"cmd": "stop"}) + "\n").encode())
        ctl.recv(65536)
    thread.join(timeout=10)
    loop.close()
    assert not thread.is_alive()


def test_namespace_registry_and_proxy(tmp_path: Path) -> None:
    agent, sock, port, loop, thread, _base = _start(tmp_path)
    try:
        _wait(lambda: "base" in agent.services and
              all(r.healthy for r in agent.services["base"].replicas.values()))

        with Client.connect_tcp("127.0.0.1", port, timeout=5) as client:
            client.negotiate()
            client.attach(fid=0)
            _wait(lambda: b"name=base" in _read(client, "apps"))
            apps = _read(client, "apps").decode()
            assert "title=Base" in apps
            assert "snap=fleet/base.status" in apps

            # A service root is merged at the top of the fleet tree.
            assert _read(client, "base/status") == b"0\n"
            assert b"Fri 13" in _read(client, "base/calendar/index")
            assert b"2 days" in _read(client, "base.status")

            status = _read(client, "status").decode()
            assert status.startswith("fleet up")
    finally:
        _stop(agent, sock, loop, thread)


def test_agent_creates_and_removes_a_tile_over_9p(tmp_path: Path) -> None:
    agent, sock, port, loop, thread, base = _start(tmp_path)
    created = base + 20
    try:
        with Client.connect_tcp("127.0.0.1", port, timeout=5) as client:
            client.negotiate()
            client.attach(fid=0)
            _wait(lambda: b"name=base" in _read(client, "apps"))

            _write_new(client, "pods", "extra", _pod(
                created, "extra", "Extra").encode())

            _wait(lambda: "extra" in agent.services)
            _wait(lambda: b"name=extra" in _read(client, "apps"))
            _wait(lambda: all(r.healthy
                              for r in agent.services["extra"].replicas.values()))
            _wait(lambda: _try_read(client, "extra/status") == b"0\n")
            assert b"2 days" in _read(client, "extra.status")

            apps = _read(client, "apps").decode()
            assert "name=extra" in apps
            assert "title=Extra" in apps

            client.walk(0, 1, "pods/extra")
            client.remove(1)

            _wait(lambda: "extra" not in agent.services)
            _wait(lambda: b"name=extra" not in _read(client, "apps"))
            assert not (tmp_path / "pods" / "extra.pod").exists()
    finally:
        _stop(agent, sock, loop, thread)


def test_bad_pod_is_rejected_at_clunk(tmp_path: Path) -> None:
    agent, sock, port, loop, thread, _base = _start(tmp_path)
    try:
        with Client.connect_tcp("127.0.0.1", port, timeout=5) as client:
            client.negotiate()
            client.attach(fid=0)
            _wait(lambda: b"name=base" in _read(client, "apps"))

            client.walk(0, 1, "pods")
            client.create(1, "broken", 0o666, int(OWRITE))
            client.write(1, b"name=broken\nbase_port=not-a-number\n")
            try:
                client.clunk(1)
            except Exception as exc:
                assert "invalid" in str(exc) or "not-a-number" in str(exc)
            else:
                raise AssertionError("bad pod was accepted")

            assert "broken" not in agent.services
            assert b"name=broken" not in _read(client, "apps")
            assert not (tmp_path / "pods" / "broken.pod").exists()
    finally:
        _stop(agent, sock, loop, thread)


def test_launcher_tile_needs_no_replicas(tmp_path: Path) -> None:
    agent, sock, port, loop, thread, _base = _start(tmp_path)
    try:
        with Client.connect_tcp("127.0.0.1", port, timeout=5) as client:
            client.negotiate()
            client.attach(fid=0)
            _wait(lambda: b"name=base" in _read(client, "apps"))

            text = """schema=fleet
kind=pod
name=weather
replicas=0
app.title=Weather
app.dis=/dis/wada/weather.dis
app.mode=once
"""
            _write_new(client, "pods", "weather", text.encode())

            _wait(lambda: "weather" in agent.services)
            assert not agent.services["weather"].replicas
            apps = _read(client, "apps").decode()
            assert "name=weather" in apps
            assert "dis=/dis/wada/weather.dis" in apps
            assert "mode=once" in apps
    finally:
        _stop(agent, sock, loop, thread)


def test_control_socket_apply_and_delete(tmp_path: Path) -> None:
    agent, sock, port, loop, thread, base = _start(tmp_path)
    try:
        pod = tmp_path / "extra.pod"
        pod.write_text(_pod(base + 20, "extra", "Extra"))

        response = _ctl(sock, {"cmd": "apply", "name": "extra",
                               "text": pod.read_text()})
        assert response["ok"], response
        _wait(lambda: "extra" in agent.services)

        with Client.connect_tcp("127.0.0.1", port, timeout=5) as client:
            client.negotiate()
            client.attach(fid=0)
            _wait(lambda: b"name=extra" in _read(client, "apps"))

        deleted = _ctl(sock, {"cmd": "delete", "service": "extra"})
        assert deleted["ok"], deleted
        _wait(lambda: "extra" not in agent.services)
    finally:
        _stop(agent, sock, loop, thread)


def test_watch_gate_holds_a_tile_until_approved(tmp_path: Path) -> None:
    agent, sock, port, loop, thread, _base = _start(tmp_path)
    try:
        with Client.connect_tcp("127.0.0.1", port, timeout=5) as client:
            client.negotiate()
            client.attach(fid=0)
            _wait(lambda: b"name=base" in _read(client, "apps"))

            _write_file(client, "autonomy", b"suggest\n")
            assert _read(client, "autonomy") == b"suggest\n"

            response = _ctl(sock, {
                "cmd": "tile", "name": "radio", "title": "Radio",
                "mode": "once", "dis": "/dis/wada/radio.dis",
            })
            assert response["ok"], response
            assert "pending" in response, response
            assert "radio" not in agent.services

            pending = _read(client, "pending").decode()
            assert "summary=create tile radio: Radio" in pending
            pid = next(line.split("=", 1)[1]
                       for line in pending.splitlines()
                       if line.startswith("id="))
            assert b"name=radio" not in _read(client, "apps")

            _write_file(client, "approve", pid.encode())
            _wait(lambda: "radio" in agent.services)
            assert b"name=radio" in _read(client, "apps")
            assert "id=" not in _read(client, "pending").decode()
            assert "approved" in _read(client, "audit").decode()

            _write_file(client, "autonomy", b"observe\n")
            ghost = _ctl(sock, {
                "cmd": "tile", "name": "ghost", "title": "Ghost",
                "mode": "once", "dis": "/dis/wada/ghost.dis",
            })
            assert ghost["ok"] and ghost.get("observed"), ghost
            assert "ghost" not in agent.services
            assert "observed" in _read(client, "audit").decode()

            _write_file(client, "autonomy", b"execute\n")
            real = _ctl(sock, {
                "cmd": "tile", "name": "real", "title": "Real",
                "mode": "once", "dis": "/dis/wada/real.dis",
            })
            assert real["ok"] and real.get("applied"), real
            _wait(lambda: "real" in agent.services)
    finally:
        _stop(agent, sock, loop, thread)


def test_expiring_tile_removes_itself(tmp_path: Path) -> None:
    agent, sock, port, loop, thread, _base = _start(tmp_path)
    try:
        response = _ctl(sock, {
            "cmd": "tile", "name": "ephemeral", "title": "Ephemeral",
            "mode": "once", "dis": "/dis/wada/ephemeral.dis",
            "ttl_seconds": 1,
        })
        assert response["ok"], response
        _wait(lambda: "ephemeral" in agent.services)
        _wait(lambda: "ephemeral" not in agent.services, timeout=15)
        assert not (tmp_path / "pods" / "ephemeral.pod").exists()
    finally:
        _stop(agent, sock, loop, thread)
