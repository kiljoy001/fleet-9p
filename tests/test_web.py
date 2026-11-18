from __future__ import annotations

import base64
import importlib.util
import os
import stat
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))

spec = importlib.util.spec_from_file_location(
    "fleet_web", SCRIPTS / "fleet_web.py")
assert spec is not None and spec.loader is not None
fleet_web = importlib.util.module_from_spec(spec)
sys.modules["fleet_web"] = fleet_web
spec.loader.exec_module(fleet_web)


def _state(tmp_path: Path, read_only: bool = False,
           content: Path | None = None) -> fleet_web.WebState:
    config = fleet_web.WebConfig(
        state=tmp_path / "state",
        socket=tmp_path / "fleetd.sock",
        manifest=tmp_path / "manifest.pod",
        content=content or (tmp_path / "content"),
        content_port=1,
        registry=tmp_path / "apps",
        server_apps=tmp_path / "server-apps",
        token_file=tmp_path / "token",
        hosts=["127.0.0.1"],
        port=0,
        read_only=read_only,
    )
    config.state.mkdir(parents=True, exist_ok=True)
    return fleet_web.WebState(config=config, token="secret")


def test_parse_libtab_and_audit() -> None:
    schema, records = fleet_web.parse_libtab(
        "schema=app\n\nname=media\ntitle=Media Player\n\n"
        "name=calendar\ntitle=Calendar\n")
    assert schema == "app"
    assert [record["name"] for record in records] == ["media", "calendar"]
    assert records[0]["title"] == "Media Player"

    audit = fleet_web.parse_audit(
        "100 proposed create tile weather\n"
        "200 executed create tile weather\n")
    assert audit[0]["decision"] == "executed"
    assert audit[0]["summary"] == "create tile weather"

    web = fleet_web.parse_web_audit(
        "100\tcookie@127.0.0.1\tscale\tdemo=2\tok\n")
    assert web[0]["actor"] == "cookie@127.0.0.1"
    assert web[0]["target"] == "demo=2"


def test_extract_vm_args_ignores_binary() -> None:
    info = fleet_web._extract_vm_args([
        "/home/scott/Repo/9vm/9vm", "-m", "64", "-c",
        "bootargs=local!#9/0 nobootprompt=local console=0",
        "-disk", "/tmp/9vm-inferno/root.img",
        "/tmp/9vm-inferno/ipc.elf",
    ])
    assert info["kernel"] == "/tmp/9vm-inferno/ipc.elf"
    assert info["disk"] == "/tmp/9vm-inferno/root.img"
    assert info["bootargs"].startswith("bootargs=local!#9/0")
    assert "host_root" not in info


def test_tree_stats_counts_nested_collections(tmp_path: Path) -> None:
    play = tmp_path / "play"
    (play / "Popeye").mkdir(parents=True)
    (play / "Popeye" / "a.mp4").write_bytes(b"x" * 10)
    (play / "Popeye" / "b.mp4").write_bytes(b"y" * 20)
    (play / "index.txt").write_bytes(b"idx")
    files, size = fleet_web._tree_stats(play)
    assert files == 3
    assert size == 33


def test_tail_reads_the_end(tmp_path: Path) -> None:
    log = tmp_path / "demo-0.log"
    log.write_text("".join(f"line {index}\n" for index in range(10)))
    text = fleet_web._tail(log, lines=3)
    assert text == "line 7\nline 8\nline 9\n"


def test_read_service_log_rejects_traversal(tmp_path: Path) -> None:
    state = _state(tmp_path)
    log = state.config.state / "demo-0.log"
    log.write_text("hello\n")
    text, info = fleet_web.read_service_log(state.config, "demo", 0)
    assert text == "hello\n"
    assert info["name"] == "demo-0.log"

    for service, index in (("../evil", 0), ("demo", -1), ("demo", 10000)):
        try:
            fleet_web.read_service_log(state.config, service, index)
        except ValueError:
            pass
        else:
            raise AssertionError(f"accepted {service}[{index}]")

    try:
        fleet_web.read_service_log(state.config, "missing", 0)
    except FileNotFoundError:
        pass
    else:
        raise AssertionError("accepted a missing log")


def test_probe_content_reads_static_fleet(tmp_path: Path) -> None:
    content = tmp_path / "content"
    (content / "media" / "play" / "Popeye").mkdir(parents=True)
    (content / "media" / "play" / "Popeye" / "a.mp4").write_bytes(b"a" * 5)
    (content / "media" / "thumbs").mkdir(parents=True)
    (content / "media" / "thumbs" / "a.png").write_bytes(b"t" * 3)
    (content / "apps").write_text(
        "schema=app\n\nname=media\ntitle=Media Player\ndis=files\n"
        "mode=once\ncontext=media:remote/babyfs/usr/scott/cartoons\n")
    (content / "status").write_text("fleet up · media ready\napps=1\n")
    (content / "media.status").write_text("10 collections · 200 cartoons\n")
    (content / "calendar.status").write_text("1 year · 360 events\n")

    probe = fleet_web.probe_content(content, port=1)
    assert probe["available"] is True
    assert probe["apps"][0]["name"] == "media"
    assert probe["media"]["play_files"] == 1
    assert probe["media"]["thumb_files"] == 1
    assert probe["status_fields"]["apps"] == "1"
    assert probe["http"]["serving"] is False


def test_collect_overview_combines_socket_and_host_state(
        tmp_path: Path, monkeypatch) -> None:
    content = tmp_path / "content"
    content.mkdir()
    (content / "apps").write_text("schema=app\n\nname=media\ntitle=Media\n")
    state = _state(tmp_path, content=content)

    def fake_ctl(request, socket_path=None, timeout=15.0):
        command = request.get("cmd")
        if command == "status":
            return {"ok": True, "services": {
                "demo": {
                    "desired": 2, "runtime": "process",
                    "listen": "127.0.0.1:5700", "policy": "round-robin",
                    "replicas": [
                        {"index": 0, "port": 5701, "healthy": True,
                         "failures": 0, "restarts": 0, "pid": 10},
                        {"index": 1, "port": 5702, "healthy": False,
                         "failures": 1, "restarts": 2, "pid": 11},
                    ],
                },
            }}
        if command == "pending":
            return {"ok": True, "pending": [], "text": "", "audit": ""}
        if command == "autonomy":
            return {"ok": True, "autonomy": "suggest"}
        if command == "apps":
            return {"ok": True, "apps": "schema=app\n\nname=demo\n",
                    "namespace": "127.0.0.1:5658"}
        if command == "tiles":
            return {"ok": True, "tiles": [{"name": "demo"}]}
        raise AssertionError(f"unexpected command {command}")

    monkeypatch.setattr(fleet_web.fleetclient, "ctl", fake_ctl)
    monkeypatch.setattr(fleet_web, "probe_vm", lambda: {
        "available": False, "vms": [], "host": {}})

    overview = fleet_web.collect_overview(state)
    assert overview["ok"] is True
    assert overview["fleetd"]["running"] is True
    assert overview["fleetd"]["autonomy"] == "suggest"
    assert overview["summary"] == {
        "services": 1, "desired": 2, "replicas": 2, "healthy": 1,
        "tiles": 1, "apps": 1, "fleet_apps": 1, "pending": 0,
    }
    assert overview["config"]["read_only"] is False
    assert overview["config"]["mcp_server"].endswith("fleet_mcp.py")


def test_collect_overview_survives_fleetd_down(tmp_path: Path,
                                              monkeypatch) -> None:
    state = _state(tmp_path)

    def down(request, socket_path=None, timeout=15.0):
        raise fleet_web.fleetclient.FleetError("no socket")

    monkeypatch.setattr(fleet_web.fleetclient, "ctl", down)
    monkeypatch.setattr(fleet_web, "probe_vm", lambda: {
        "available": False, "vms": [], "host": {}})
    overview = fleet_web.collect_overview(state)
    assert overview["ok"] is True
    assert overview["fleetd"]["running"] is False
    assert "no socket" in overview["fleetd"]["error"]
    assert overview["summary"]["services"] == 0


def test_ensure_token_creates_private_file(tmp_path: Path) -> None:
    path = tmp_path / "config" / "web-token"
    token = fleet_web.ensure_token(path)
    assert len(token) > 20
    assert path.read_text().strip() == token
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert fleet_web.ensure_token(path) == token


def test_result_summarizes_errors() -> None:
    assert fleet_web._result({"ok": True}) == "ok"
    assert fleet_web._result({"ok": False, "error": "nope"}) == "nope"
    assert fleet_web._result(None) == "no response"


def test_decode_upload() -> None:
    raw = b"dis bytecode"
    encoded = base64.b64encode(raw).decode()
    data, filename = fleet_web._decode_upload(
        {"data": encoded, "filename": "weather.dis"})
    assert data == raw
    assert filename == "weather.dis"

    for body in (
        {"data": encoded, "filename": "../weather.dis"},
        {"data": encoded, "filename": "weather.bin"},
        {"data": "not base64!", "filename": "weather.dis"},
        {"data": encoded},
    ):
        try:
            fleet_web._decode_upload(body)
        except ValueError:
            pass
        else:
            raise AssertionError(f"accepted {body}")


def test_server_pod_is_not_a_client_tile(tmp_path: Path) -> None:
    payload = tmp_path / "notes.dis"
    pod = fleet_web.server_pod_text(
        "notes-server", payload, replicas=2, ram=256,
        health_path="notes/status")
    assert "runtime=9vm" in pod
    assert f"payload={payload}" in pod
    assert "guest_dis=/n/host/payload.dis" in pod
    assert "health.path=notes/status" in pod
    assert "app." not in pod
    assert "persistent=true" not in pod
    assert "persistent=true" in fleet_web.server_pod_text(
        "notes-server", payload, persistent=True)


def test_server_pod_validation(tmp_path: Path) -> None:
    payload = tmp_path / "notes.dis"
    for kwargs in ({"replicas": 0}, {"ram": 64},
                   {"health_path": "../escape"}, {"health_path": "/abs"}):
        try:
            fleet_web.server_pod_text("notes-server", payload, **kwargs)
        except ValueError:
            pass
        else:
            raise AssertionError(f"accepted {kwargs}")


def test_probe_clients(monkeypatch) -> None:
    class Result:
        returncode = 0
        stdout = (
            "List of devices attached\n"
            "3100146cbf369500 device product:goyavewifi model:SM_T113 "
            "device:goyavewifi transport_id:1\n"
        )
        stderr = ""

    monkeypatch.setattr(fleet_web.shutil, "which", lambda _: "/usr/bin/adb")
    monkeypatch.setattr(fleet_web.subprocess, "run",
                        lambda *args, **kwargs: Result())
    probe = fleet_web.probe_clients()
    assert probe["available"] is True
    assert probe["devices"][0]["serial"] == "3100146cbf369500"
    assert probe["devices"][0]["model"] == "SM_T113"
