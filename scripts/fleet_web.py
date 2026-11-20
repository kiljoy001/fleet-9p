#!/usr/bin/env python3
"""Admin web panel and install surface for the fleet-9p control plane.

This is deliberately the *only* HTTP component in the stack.  The
tablet, the MCP edge, and every service keep speaking 9P or the fleetd
Unix socket.  The browser needs something it can render, so this process
translates the socket/9P world into a small JSON API and a static page.

Two install flows are intentionally separate:

* **server app** — a Dis program that runs inside a 9vm pod and serves
  9P; installed as a fleetd pod with no ``app.*`` tile metadata.
* **client app** — a Dis program that runs on a Wada client; the
  ``.dis`` is pushed over adb and an entry is written to the app
  registry the tablet mounts.

    browser ── HTTP + JSON ──> fleet-web ── Unix socket ──> fleetd
                                    └──── /proc, state files, static fleet

Security model:

* one shared admin token, read from ``~/.config/fleetd/web-token``
  (generated on first run, mode 0600);
* loopback by default; pass ``--host`` once per additional address;
* ``HttpOnly`` ``SameSite=Strict`` cookie plus a custom request header
  and an Origin check for every mutating request;
* ``--read-only`` disables every POST action.

Run it with the repository virtualenv so it can share ``fleetclient``:

    .venv/bin/python scripts/fleet_web.py --host 127.0.0.1 --port 5661

The panel is an ops surface, not a user surface.  Dis applications
(Media Player, Calendar, Files, Chat, Watch) remain the user interface.
"""
from __future__ import annotations

import argparse
import base64
import hmac
import json
import os
import pwd
import re
import secrets
import shlex
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fleetclient  # noqa: E402

try:
    from fleet9p import apps as appcatalog  # noqa: E402
except ImportError:  # running from a checkout without the package installed
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
    from fleet9p import apps as appcatalog  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
WEB_DIR = REPO / "web"
COOKIE = "fleet_admin"
MAX_BODY = 6 << 20
MAX_DIS = 2 << 20
LOG_TAIL_LIMIT = 2000
FILE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")

SERVICE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,62}$")
LOG_RE = re.compile(r"^(?P<name>[A-Za-z0-9][A-Za-z0-9_.-]*)-"
                    r"(?P<index>\d+)\.log$")


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

@dataclass
class WebConfig:
    state: Path
    socket: Path
    manifest: Path
    content: Path
    content_port: int
    registry: Path
    server_apps: Path
    token_file: Path
    hosts: list[str]
    port: int
    read_only: bool = False
    namespace_port: int = 5658
    grid: Path = Path.home() / ".local/state/fleetd/grid"


@dataclass
class WebState:
    config: WebConfig
    token: str
    audit_lock: threading.Lock = field(default_factory=threading.Lock)
    started: float = field(default_factory=time.time)


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def _text(path: Path, limit: int = 1 << 20) -> str:
    try:
        with open(path, "rb") as handle:
            return handle.read(limit).decode("utf-8", "replace")
    except OSError:
        return ""


def _readlink(path: Path) -> str:
    try:
        return os.readlink(path)
    except OSError:
        return ""


def _tail(path: Path, lines: int = 200, limit: int = 512 * 1024) -> str:
    """Return the last ``lines`` lines without loading a huge log."""
    try:
        size = path.stat().st_size
        with open(path, "rb") as handle:
            if size > limit:
                handle.seek(size - limit)
                data = handle.read()
                # Drop the partial first line after the seek.
                if b"\n" in data:
                    data = data.split(b"\n", 1)[1]
            else:
                data = handle.read()
    except OSError as exc:
        raise FileNotFoundError(str(exc)) from exc
    text = data.decode("utf-8", "replace")
    rows = text.splitlines()
    if lines > 0:
        rows = rows[-lines:]
    return "\n".join(rows) + ("\n" if rows else "")


def _tail_text(path: Path, lines: int = 2000) -> str:
    try:
        return _tail(path, lines)
    except FileNotFoundError:
        return ""


def parse_libtab(text: str) -> tuple[str, list[dict[str, str]]]:
    """Parse the simple libtab documents used by the fleet.

    Blank lines separate records.  ``#`` starts a comment; the first
    record's ``schema`` key is returned separately.  This intentionally
    does not try to be a general tab parser.
    """
    schema = ""
    records: list[dict[str, str]] = []
    current: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            if current:
                records.append(current)
                current = {}
            continue
        if line.startswith("#"):
            continue
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if key == "schema" and not schema and not records and not current:
            schema = value
            continue
        current[key] = value
    if current:
        records.append(current)
    return schema, records


def parse_audit(text: str, limit: int = 50) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for line in text.splitlines()[-limit:]:
        parts = line.split(None, 2)
        if len(parts) < 2:
            continue
        try:
            when = int(parts[0])
        except ValueError:
            when = 0
        rows.append({
            "time": when,
            "decision": parts[1],
            "summary": parts[2] if len(parts) > 2 else "",
        })
    return list(reversed(rows))


def parse_web_audit(text: str, limit: int = 50) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for line in text.splitlines()[-limit:]:
        parts = line.split("\t")
        if len(parts) < 5:
            continue
        try:
            when = int(parts[0])
        except ValueError:
            when = 0
        rows.append({
            "time": when, "actor": parts[1], "action": parts[2],
            "target": parts[3], "result": parts[4],
        })
    return list(reversed(rows))


def _result(response: Any) -> str:
    """Short audit result for a fleetd response."""
    if not isinstance(response, dict):
        return "no response"
    if response.get("ok"):
        return "ok"
    return str(response.get("error") or "error")[:300]


def web_audit(state: WebState, actor: str, action: str, target: str,
              result: str) -> None:
    clean_result = (result.replace("\t", " ").replace("\n", " ")
                    .replace("\r", " ")[:300])
    line = (f"{int(time.time())}\t{actor}\t{action}\t{target}\t"
            f"{clean_result}\n")
    path = state.config.state / "web-audit.log"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with state.audit_lock:
            with open(path, "a") as out:
                out.write(line)
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Host probes: sockets, logs, standalone 9vm
# ---------------------------------------------------------------------------

def _decode_proc_addr(value: str, family: int) -> str:
    """Decode ``/proc/net/tcp`` little-endian addresses."""
    host_hex, _, _ = value.partition(":")
    try:
        raw = bytes.fromhex(host_hex)
    except ValueError:
        return host_hex
    if family == socket.AF_INET and len(raw) == 4:
        return socket.inet_ntop(socket.AF_INET, raw[::-1])
    if family == socket.AF_INET6 and len(raw) == 16:
        # /proc stores IPv6 as four little-endian 32-bit words.
        words = b"".join(raw[i:i + 4][::-1] for i in range(0, 16, 4))
        return socket.inet_ntop(socket.AF_INET6, words)
    return host_hex


def _proc_sockets() -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for name, family in (("/proc/net/tcp", socket.AF_INET),
                         ("/proc/net/tcp6", socket.AF_INET6)):
        text = _text(Path(name), 4 << 20)
        for line in text.splitlines()[1:]:
            fields = line.split()
            if len(fields) < 10:
                continue
            local, remote = fields[1], fields[2]
            address, _, text_port = local.partition(":")
            try:
                port = int(text_port, 16)
            except ValueError:
                continue
            entries.append({
                "proto": "tcp6" if family == socket.AF_INET6 else "tcp",
                "address": _decode_proc_addr(address + ":", family),
                "port": port,
                "state": fields[3],
                "inode": fields[9],
            })
    return entries


def listening_ports() -> list[dict[str, Any]]:
    seen = set()
    out: list[dict[str, Any]] = []
    for entry in _proc_sockets():
        if entry["state"] != "0A":
            continue
        key = (entry["proto"], entry["address"], entry["port"])
        if key in seen:
            continue
        seen.add(key)
        out.append({"proto": entry["proto"], "address": entry["address"],
                    "port": entry["port"]})
    return sorted(out, key=lambda item: (item["port"], item["address"]))


def _pid_sockets(pid: int, sockets: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_inode = {entry["inode"]: entry for entry in sockets}
    found = {}
    fd_dir = Path(f"/proc/{pid}/fd")
    try:
        names = os.listdir(fd_dir)
    except OSError:
        return []
    for name in names:
        target = _readlink(fd_dir / name)
        if not target.startswith("socket:["):
            continue
        inode = target[len("socket:["):-1]
        entry = by_inode.get(inode)
        if entry is None:
            continue
        key = (entry["proto"], entry["address"], entry["port"],
               entry["state"])
        found[key] = entry
    return [
        {"proto": key[0], "address": key[1], "port": key[2],
         "state": _tcp_state(key[3])}
        for key in sorted(found)
    ]


def _tcp_state(code: str) -> str:
    return {
        "01": "established", "02": "syn-sent", "03": "syn-recv",
        "04": "fin-wait-1", "05": "fin-wait-2", "06": "time-wait",
        "07": "close", "08": "close-wait", "09": "last-ack",
        "0A": "listen", "0B": "closing",
    }.get(code, code)


def _proc_start_epoch(pid: int, boot_epoch: float) -> Optional[float]:
    text = _text(Path(f"/proc/{pid}/stat"), 8192)
    if ")" not in text:
        return None
    rest = text.rsplit(")", 1)[1].split()
    if len(rest) < 20:
        return None
    try:
        ticks = int(rest[19])
        hz = os.sysconf("SC_CLK_TCK")
    except (ValueError, OSError):
        return None
    return boot_epoch + ticks / hz


def _proc_status(pid: int) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in _text(Path(f"/proc/{pid}/status"), 65536).splitlines():
        key, sep, value = line.partition(":")
        if sep:
            out[key.strip()] = value.strip()
    return out


def _extract_vm_args(argv: list[str]) -> dict[str, str]:
    """Pull the interesting 9vm command-line fields out of argv."""
    info: dict[str, str] = {}
    positional: list[str] = []
    index = 1  # argv[0] is the 9vm binary itself
    while index < len(argv):
        arg = argv[index]
        if arg in ("-disk", "-d") and index + 1 < len(argv):
            info["disk"] = argv[index + 1]
            index += 2
            continue
        if arg in ("-c", "-a") and index + 1 < len(argv):
            value = argv[index + 1]
            if value.startswith("bootargs=") or "bootargs=" in value:
                info["bootargs"] = value
            index += 2
            continue
        if arg.startswith("bootargs="):
            info["bootargs"] = arg
        elif not arg.startswith("-"):
            positional.append(arg)
        index += 1
    if positional:
        info["kernel"] = positional[-1]
    return info


def probe_vm(now: Optional[float] = None) -> dict[str, Any]:
    """Describe standalone 9vm processes.

    The test VM is intentionally *not* a fleet pod, so this is a
    read-only /proc probe.  Nothing here starts, stops, or restarts it.
    """
    now = time.time() if now is None else now
    try:
        uptime = float(_text(Path("/proc/uptime"), 128).split()[0])
    except (OSError, IndexError, ValueError):
        uptime = 0.0
    boot_epoch = now - uptime
    sockets = _proc_sockets()
    vms: list[dict[str, Any]] = []
    try:
        entries = list(Path("/proc").iterdir())
    except OSError:
        entries = []
    for entry in entries:
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        raw = _text(entry / "cmdline", 65536)
        argv = [part for part in raw.split("\0") if part]
        exe = _readlink(entry / "exe")
        if not argv and not exe:
            continue
        if Path(argv[0]).name != "9vm" and Path(exe).name != "9vm":
            continue
        status = _proc_status(pid)
        started = _proc_start_epoch(pid, boot_epoch)
        uid = status.get("Uid", "").split()
        try:
            user = pwd.getpwuid(int(uid[0])).pw_name if uid else ""
        except (KeyError, ValueError):
            user = uid[0] if uid else ""
        info = _extract_vm_args(argv)
        vms.append({
            "pid": pid,
            "user": user,
            "state": status.get("State", ""),
            "exe": exe,
            "cwd": _readlink(entry / "cwd"),
            "tty": _readlink(entry / "fd/0"),
            "argv": argv,
            "cmdline": " ".join(shlex.quote(arg) for arg in argv),
            "started": started,
            "uptime_seconds": max(0.0, now - started) if started else None,
            "rss_kb": _int_prefix(status.get("VmRSS", "")),
            "threads": _int_prefix(status.get("Threads", "")),
            "sockets": _pid_sockets(pid, sockets),
            "managed": False,
            **info,
        })
    vms.sort(key=lambda vm: vm["pid"])
    return {
        "available": bool(vms),
        "vms": vms,
        "host": {
            "uptime_seconds": uptime,
            "boot": boot_epoch,
            "cpus": os.cpu_count(),
            "load": list(os.getloadavg()) if hasattr(os, "getloadavg") else [],
        },
        "note": ("Standalone test VM. Not a fleetd pod, so scale, restart, "
                 "and delete are intentionally unavailable."),
    }


def _int_prefix(value: str) -> Optional[int]:
    token = value.split()[0] if value.split() else ""
    try:
        return int(token)
    except ValueError:
        return None


def _count_dir(path: Path) -> Optional[int]:
    try:
        return sum(1 for _ in os.scandir(path))
    except OSError:
        return None


def _tree_stats(path: Path, limit: int = 5000, depth: int = 0
                ) -> tuple[Optional[int], Optional[int]]:
    """Count files and bytes below ``path``, bounded for huge trees."""
    if depth > 3:
        return 0, 0
    files = 0
    total = 0
    try:
        entries = list(os.scandir(path))[:limit]
    except OSError:
        return None, None
    for entry in entries:
        try:
            if entry.is_dir(follow_symlinks=False):
                sub_files, sub_bytes = _tree_stats(
                    Path(entry.path), limit, depth + 1)
                if sub_files is None:
                    continue
                files += sub_files
                total += sub_bytes or 0
            elif entry.is_file(follow_symlinks=False):
                files += 1
                total += entry.stat(follow_symlinks=False).st_size
        except OSError:
            pass
    return files, total


def probe_content(content: Path, port: int = 5655) -> dict[str, Any]:
    if not content.is_dir():
        return {
            "available": False,
            "path": str(content),
            "error": f"content fleet directory not found: {content}",
        }
    schema, apps = parse_libtab(_text(content / "apps", 256 * 1024))
    status_text = _text(content / "status", 64 * 1024).strip()
    status_lines: dict[str, str] = {}
    for line in status_text.splitlines():
        key, sep, value = line.partition("=")
        if sep and " " not in key:
            status_lines[key.strip()] = value.strip()
    listeners = listening_ports()
    serving = any(item["port"] == port for item in listeners)
    media = content / "media"
    play_files, play_bytes = _tree_stats(media / "play")
    thumb_files, thumb_bytes = _tree_stats(media / "thumbs")
    mirror_files, mirror_bytes = _tree_stats(media / "media")
    files = []
    for name in ("status", "apps", "media.status", "calendar.status",
                 "autonomy"):
        path = content / name
        if path.is_file():
            files.append({
                "name": name,
                "size": path.stat().st_size,
                "mtime": path.stat().st_mtime,
            })
    return {
        "available": True,
        "path": str(content),
        "status": status_text,
        "status_fields": status_lines,
        "apps_schema": schema,
        "apps": apps,
        "files": files,
        "media": {
            "present": media.is_dir(),
            "status": _text(content / "media.status", 64 * 1024).strip(),
            "play_files": play_files,
            "play_bytes": play_bytes,
            "thumb_files": thumb_files,
            "thumb_bytes": thumb_bytes,
            "mirror_files": mirror_files,
            "mirror_bytes": mirror_bytes,
        },
        "calendar": {
            "status": _text(content / "calendar.status", 64 * 1024).strip(),
            "files": _count_dir(content / "calendar"),
        },
        "http": {
            "serving": serving,
            "port": port,
            "listeners": [item for item in listeners if item["port"] == port],
        },
        "note": "Read-only: the static fleet is the user content namespace.",
    }


def probe_clients() -> dict[str, Any]:
    """List adb-visible Wada clients."""
    adb = shutil.which("adb")
    if adb is None:
        return {"available": False, "devices": [],
                "error": "adb is not on PATH"}
    try:
        result = subprocess.run([adb, "devices", "-l"],
                                capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"available": False, "devices": [], "error": str(exc)}
    if result.returncode != 0:
        return {"available": False, "devices": [],
                "error": result.stderr.strip() or "adb devices failed"}
    devices: list[dict[str, str]] = []
    for line in result.stdout.splitlines()[1:]:
        fields = line.split()
        if len(fields) < 2:
            continue
        device: dict[str, str] = {
            "serial": fields[0],
            "state": fields[1],
        }
        for field in fields[2:]:
            key, sep, value = field.partition(":")
            if sep:
                device[key] = value
        devices.append(device)
    return {"available": True, "devices": devices,
            "error": None if devices else "no connected adb devices"}


def _decode_upload(body: dict[str, Any]) -> tuple[bytes, str]:
    """Decode a browser file upload: base64 data plus a safe filename."""
    encoded = str(body.get("data") or "")
    filename = str(body.get("filename") or "").strip()
    if not encoded:
        return b"", ""
    if not filename:
        raise ValueError("filename is required with an uploaded file")
    if FILE_RE.match(filename) is None:
        raise ValueError(f"invalid filename {filename!r}")
    if not filename.endswith(".dis"):
        raise ValueError("uploaded file must end in .dis")
    try:
        raw = base64.b64decode(encoded, validate=True)
    except (ValueError, TypeError) as exc:
        raise ValueError("invalid base64 file data") from exc
    if len(raw) > MAX_DIS:
        raise ValueError(f"uploaded file is larger than {MAX_DIS} bytes")
    if not raw:
        raise ValueError("uploaded file is empty")
    return raw, filename


def server_pod_text(name: str, payload: Path, replicas: int = 1,
                    ram: int = 512, health_path: str = "",
                    persistent: bool = False) -> str:
    """Build a 9vm pod for a server-side Dis application.

    Server apps are infrastructure: no ``app.*`` keys, so they do not
    create a client tile.  Pair them with a client app if a Wada UI is
    wanted.
    """
    if SERVICE_RE.match(name) is None:
        raise ValueError("invalid server app name")
    if replicas < 1 or replicas > 16:
        raise ValueError("replicas must be between 1 and 16")
    if ram < 128 or ram > 4096:
        raise ValueError("ram must be between 128 and 4096")
    health = health_path or f"{name}/status"
    if (health.startswith("/") or ".." in Path(health).parts or
            not re.match(r"^[A-Za-z0-9_./-]+$", health)):
        raise ValueError("invalid health path")
    lines = [
        "schema=fleet",
        "kind=pod",
        f"name={name}",
        f"replicas={replicas}",
        "runtime=9vm",
        "listen_host=0.0.0.0",
        f"vm.ram={ram}",
        f"payload={payload}",
        "guest_dis=/n/host/payload.dis",
        f"health.path={health}",
        "health.timeout=8",
        "health.failures=3",
    ]
    if persistent:
        lines.append("persistent=true")
    return "\n".join(lines) + "\n"


def service_logs(state: WebConfig) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    try:
        entries = list(state.state.glob("*.log"))
    except OSError:
        entries = []
    for path in entries:
        match = LOG_RE.match(path.name)
        if match is None:
            continue
        try:
            info = path.stat()
        except OSError:
            continue
        out.append({
            "service": match.group("name"),
            "index": int(match.group("index")),
            "name": path.name,
            "size": info.st_size,
            "mtime": info.st_mtime,
        })
    return sorted(out, key=lambda row: (row["service"], row["index"]))


def read_service_log(config: WebConfig, service: str,
                     index: int) -> tuple[str, dict[str, Any]]:
    if SERVICE_RE.match(service) is None:
        raise ValueError("invalid service name")
    if index < 0 or index > 9999:
        raise ValueError("invalid replica index")
    name = f"{service}-{index}.log"
    path = config.state / name
    root = config.state.resolve()
    try:
        resolved = path.resolve()
    except OSError:
        raise FileNotFoundError(f"no log for {service}[{index}]") from None
    if resolved.parent != root or not resolved.is_file():
        raise FileNotFoundError(f"no log for {service}[{index}]")
    info = resolved.stat()
    return _tail(resolved, LOG_TAIL_LIMIT), {
        "service": service,
        "index": index,
        "name": name,
        "size": info.st_size,
        "mtime": info.st_mtime,
        "path": str(resolved),
    }


# ---------------------------------------------------------------------------
# Fleet data collection
# ---------------------------------------------------------------------------

def _safe_ctl(request: dict[str, Any],
              socket_path: Path) -> tuple[Optional[dict[str, Any]], Optional[str]]:
    try:
        return fleetclient.ctl(request, socket_path, timeout=8.0), None
    except fleetclient.FleetError as exc:
        return None, str(exc)


def _start_command(config: WebConfig) -> str:
    candidate = Path(sys.executable).parent / "fleetd"
    executable = str(candidate) if candidate.exists() else "fleetd"
    parts = [
        executable,
        "--manifest", str(config.manifest),
        "--socket", str(config.socket),
        "--state", str(config.state),
        "--namespace-port", str(config.namespace_port),
    ]
    return f"cd {shlex.quote(str(REPO))} && " + " ".join(
        shlex.quote(part) for part in parts)


def collect_overview(state: WebState) -> dict[str, Any]:
    config = state.config
    errors: list[str] = []
    fleet: dict[str, Any] = {
        "running": False,
        "socket": str(config.socket),
        "namespace": "",
        "autonomy": None,
        "services": {},
        "tiles": [],
        "apps": "",
        "pending": [],
        "pending_text": "",
        "audit_text": "",
        "error": None,
    }

    status, error = _safe_ctl({"cmd": "status"}, config.socket)
    if status is None or not status.get("ok"):
        fleet["error"] = error or (status or {}).get("error") or "status failed"
    else:
        fleet["running"] = True
        fleet["services"] = status.get("services") or {}
        requests = {
            "pending": {"cmd": "pending"},
            "autonomy": {"cmd": "autonomy"},
            "apps": {"cmd": "apps"},
            "tiles": {"cmd": "tiles"},
        }
        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = {
                key: pool.submit(_safe_ctl, request, config.socket)
                for key, request in requests.items()
            }
            results = {key: future.result() for key, future in futures.items()}
        for key, (response, err) in results.items():
            if response is None or not response.get("ok"):
                errors.append(f"{key}: {err or (response or {}).get('error')}")
                continue
            if key == "pending":
                fleet["pending"] = response.get("pending") or []
                fleet["pending_text"] = response.get("text") or ""
                fleet["audit_text"] = response.get("audit") or ""
            elif key == "autonomy":
                fleet["autonomy"] = response.get("autonomy")
            elif key == "apps":
                fleet["apps"] = response.get("apps") or ""
                fleet["namespace"] = response.get("namespace") or ""
            elif key == "tiles":
                fleet["tiles"] = response.get("tiles") or []

    services = fleet["services"]
    replicas = [replica for service in services.values()
                for replica in service.get("replicas", [])]
    apps_schema, apps = parse_libtab(fleet["apps"] or "")
    fleet["app_records"] = apps
    fleet["app_schema"] = apps_schema

    try:
        vm = probe_vm()
    except Exception as exc:  # /proc can race with process exit
        vm = {"available": False, "vms": [], "error": str(exc)}
        errors.append(f"vm probe: {exc}")
    try:
        content = probe_content(config.content, config.content_port)
    except Exception as exc:
        content = {"available": False, "path": str(config.content),
                   "error": str(exc)}
        errors.append(f"content probe: {exc}")

    audit_path = config.state / "audit.log"
    web_audit_path = config.state / "web-audit.log"

    return {
        "ok": True,
        "time": time.time(),
        "fleetd": fleet,
        "summary": {
            "services": len(services),
            "desired": sum(int(s.get("desired") or 0)
                           for s in services.values()),
            "replicas": len(replicas),
            "healthy": sum(1 for replica in replicas if replica.get("healthy")),
            "tiles": len(fleet["tiles"]),
            "apps": len(content.get("apps") or [])
            if content.get("available") else 0,
            "fleet_apps": len(apps),
            "pending": len(fleet["pending"]),
        },
        "vm": vm,
        "content": content,
        "audit": parse_audit(_tail_text(audit_path)),
        "web_audit": parse_web_audit(_tail_text(web_audit_path)),
        "logs": service_logs(config),
        "grid": collect_grid(config),
        "config": {
            "socket": str(config.socket),
            "state": str(config.state),
            "manifest": str(config.manifest),
            "content": str(config.content),
            "content_port": config.content_port,
            "registry": str(config.registry),
            "server_apps": str(config.server_apps),
            "grid": str(config.grid),
            "read_only": config.read_only,
            "namespace_port": config.namespace_port,
            "start_command": _start_command(config),
            "mcp_server": str(REPO / "scripts/fleet_mcp.py"),
            "http_note": ("HTTP exists only at this browser edge; the "
                          "control plane and services stay 9P/socket."),
        },
        "errors": errors,
    }


def _grid_assign(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for raw in _text(path).splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        fields = line.split()
        if len(fields) < 4:
            rows.append({"name": fields[0] if fields else "?",
                         "error": "expected name addr spec port"})
            continue
        rows.append({"name": fields[0], "addr": fields[1],
                     "spec": fields[2], "port": fields[3]})
    return rows


def collect_grid(config: WebConfig) -> dict[str, Any]:
    """Read the grid management directory.

    The host agent owns vms/ and the VMs write status/; the panel and the
    manager write assign/.  Everything here is files: no grid daemon is
    required just to look at the state.
    """
    root = config.grid
    out: dict[str, Any] = {
        "available": root.is_dir(),
        "path": str(root),
        "vms": [],
        "mounts": [],
        "assign": {},
        "table": "",
        "errors": [],
    }
    if not root.is_dir():
        out["errors"].append(f"no grid directory at {root}")
        return out

    assigns: dict[str, list[dict[str, Any]]] = {}
    adir = root / "assign"
    if adir.is_dir():
        for path in sorted(adir.iterdir()):
            if not path.is_file() or path.name.endswith(".tmp"):
                continue
            rows = _grid_assign(path)
            assigns[path.name] = rows
            out["assign"][path.name] = rows
            for row in rows:
                if row.get("error"):
                    out["errors"].append(
                        f"{path.name}: {row['name']}: {row['error']}")
    else:
        out["errors"].append(f"no {adir}")

    statuses: dict[tuple[str, str], dict[str, str]] = {}
    sdir = root / "status"
    if sdir.is_dir():
        for path in sorted(sdir.iterdir()):
            if not path.is_file():
                continue
            for raw in _text(path).splitlines():
                line = raw.strip()
                if not line or line.startswith("vm="):
                    continue
                fields = line.split()
                if len(fields) < 2:
                    continue
                record = {"name": fields[0], "state": fields[1]}
                for field in fields[2:]:
                    key, _, value = field.partition("=")
                    if key:
                        record[key] = value
                statuses[(path.name, fields[0])] = record
    else:
        out["errors"].append(f"no {sdir}")

    names = set(assigns)
    names.update(vm for vm, _ in statuses)
    vdir = root / "vms"
    if vdir.is_dir():
        names.update(path.name for path in vdir.iterdir() if path.is_dir())

    for vm in sorted(names):
        meta = vdir / vm
        workers = sum(1 for svm, _ in statuses if svm == vm)
        state = _text(meta / "state").strip()
        if not state:
            state = "running" if workers else "unknown"
        out["vms"].append({
            "id": vm,
            "host": _text(meta / "host").strip(),
            "state": state,
            "desired": _text(meta / "desired").strip(),
            "capacity": _text(meta / "capacity").strip(),
            "workers": workers,
            "mounts": len([r for r in assigns.get(vm, []) if not r.get("error")]),
        })

    seen: dict[str, str] = {}
    for vm, rows in assigns.items():
        for row in rows:
            if row.get("error"):
                continue
            name = row["name"]
            if name in seen and seen[name] != vm:
                out["errors"].append(
                    f"mount {name} is assigned to both {seen[name]} and {vm}")
            seen[name] = vm
            status = statuses.get((vm, name), {})
            out["mounts"].append({
                "name": name,
                "vm": vm,
                "state": status.get("state") or "starting",
                "pid": status.get("pid") or "",
                "port": status.get("port") or row["port"],
                "addr": status.get("addr") or row["addr"],
                "spec": status.get("spec") or row["spec"],
                "desired_port": row["port"],
                "desired_addr": row["addr"],
                "error": status.get("err") or "",
            })
    for (vm, name), status in statuses.items():
        if name in seen and seen.get(name) == vm:
            continue
        out["mounts"].append({
            "name": name,
            "vm": vm,
            "state": status.get("state") or "unknown",
            "pid": status.get("pid") or "",
            "port": status.get("port") or "",
            "addr": status.get("addr") or "",
            "spec": status.get("spec") or "",
            "desired_port": "",
            "desired_addr": "",
            "error": status.get("err") or "not in the assignment",
        })
    out["mounts"].sort(key=lambda row: (row["name"], row["vm"]))
    out["table"] = _text(root / "table")
    return out


def _grid_rows(config: WebConfig, vm: str) -> list[dict[str, Any]]:
    if SERVICE_RE.match(vm) is None:
        raise ValueError("invalid VM name")
    return [row for row in _grid_assign(config.grid / "assign" / vm)
            if not row.get("error")]


def _grid_write(config: WebConfig, vm: str,
                rows: list[dict[str, Any]]) -> None:
    if SERVICE_RE.match(vm) is None:
        raise ValueError("invalid VM name")
    path = config.grid / "assign" / vm
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "".join(
        f"{row['name']} {row['addr']} {row['spec']} {row['port']}\n"
        for row in rows)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(text)
    os.replace(temporary, path)


def _grid_check_mount(name: str, addr: str, spec: str, port: Any) -> int:
    if SERVICE_RE.match(name) is None:
        raise ValueError("invalid mount name")
    if not addr or len(addr) > 256 or any(c.isspace() for c in addr):
        raise ValueError("invalid mount address")
    if spec and (len(spec) > 256 or any(c.isspace() for c in spec)):
        raise ValueError("invalid attach spec")
    try:
        number = int(port)
    except (TypeError, ValueError):
        raise ValueError("port must be an integer")
    if number < 1 or number > 65535:
        raise ValueError("port must be between 1 and 65535")
    return number


def grid_move(config: WebConfig, name: str, source: str,
              target: str) -> None:
    if source == target:
        raise ValueError("source and target are the same VM")
    rows = _grid_rows(config, source)
    moved = [row for row in rows if row["name"] == name]
    if not moved:
        raise ValueError(f"{name} is not assigned to {source}")
    remain = [row for row in rows if row["name"] != name]
    target_rows = _grid_rows(config, target)
    if any(row["name"] == name for row in target_rows):
        raise ValueError(f"{name} is already assigned to {target}")
    _grid_write(config, source, remain)
    _grid_write(config, target, target_rows + [moved[0]])


def grid_remove(config: WebConfig, vm: str, name: str) -> None:
    rows = _grid_rows(config, vm)
    remain = [row for row in rows if row["name"] != name]
    if len(remain) == len(rows):
        raise ValueError(f"{name} is not assigned to {vm}")
    _grid_write(config, vm, remain)


def grid_add(config: WebConfig, vm: str, name: str, addr: str,
             spec: str, port: Any) -> None:
    number = _grid_check_mount(name, addr, spec, port)
    assign = config.grid / "assign"
    if assign.is_dir():
        for path in assign.iterdir():
            if path.is_file() and not path.name.endswith(".tmp") and any(
                    row["name"] == name for row in _grid_assign(path)):
                raise ValueError(f"{name} is already assigned to {path.name}")
    rows = _grid_rows(config, vm)
    rows.append({"name": name, "addr": addr,
                 "spec": spec or "-", "port": str(number)})
    _grid_write(config, vm, rows)


def grid_vm(config: WebConfig, vm: str, desired: str) -> None:
    if SERVICE_RE.match(vm) is None:
        raise ValueError("invalid VM name")
    if desired not in ("running", "stopped", "draining"):
        raise ValueError("desired must be running, stopped, or draining")
    path = config.grid / "vms" / vm / "desired"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(desired + "\n")


def collect_service(state: WebState, name: str) -> dict[str, Any]:
    if SERVICE_RE.match(name) is None:
        raise ValueError("invalid service name")
    config = state.config
    status, error = _safe_ctl({"cmd": "status"}, config.socket)
    service = None
    if status and status.get("ok"):
        service = (status.get("services") or {}).get(name)
    pod, pod_error = _safe_ctl({"cmd": "pod", "name": name}, config.socket)
    logs = [row for row in service_logs(config) if row["service"] == name]
    return {
        "ok": True,
        "name": name,
        "fleetd_running": bool(status and status.get("ok")),
        "error": error or (pod_error if pod is None else None),
        "service": service,
        "pod": (pod or {}).get("text") or "",
        "logs": logs,
    }


# ---------------------------------------------------------------------------
# HTTP edge
# ---------------------------------------------------------------------------

_STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/login": ("login.html", "text/html; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "application/javascript; charset=utf-8"),
    "/favicon.svg": ("favicon.svg", "image/svg+xml"),
}


class FleetHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int],
                 handler: type[BaseHTTPRequestHandler],
                 state: WebState) -> None:
        self.state = state
        super().__init__(address, handler)


class FleetHTTPServer6(FleetHTTPServer):
    address_family = socket.AF_INET6


class Handler(BaseHTTPRequestHandler):
    server: FleetHTTPServer
    protocol_version = "HTTP/1.1"
    server_version = "fleet-web/0.1"

    # -- plumbing ---------------------------------------------------------

    def log_message(self, fmt: str, *args: Any) -> None:
        sys.stderr.write("%s [%s] %s\n" % (
            self.log_date_time_string(), self.client_address[0],
            fmt % args))

    def _state(self) -> WebState:
        return self.server.state

    def _send(self, status: int, body: bytes, content_type: str,
              extra: Optional[dict[str, str]] = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self'; style-src 'self'; "
            "img-src 'self' data:; connect-src 'self'; base-uri 'none'; "
            "frame-ancestors 'none'")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, payload: Any, status: int = 200) -> None:
        self._send(status, (json.dumps(payload) + "\n").encode(),
                   "application/json; charset=utf-8")

    def _error(self, status: int, message: str) -> None:
        self._json({"ok": False, "error": message}, status)

    def _redirect(self, location: str, extra: Optional[dict[str, str]] = None
                  ) -> None:
        self._send(HTTPStatus.SEE_OTHER, b"",
                   "text/plain; charset=utf-8",
                   {"Location": location, **(extra or {})})

    def _cookies(self) -> SimpleCookie:
        cookie = SimpleCookie()
        try:
            cookie.load(self.headers.get("Cookie", ""))
        except Exception:
            pass
        return cookie

    def _actor(self) -> str:
        cookie = self._cookies()
        if COOKIE in cookie and hmac.compare_digest(
                cookie[COOKIE].value, self._state().token):
            return f"cookie@{self.client_address[0]}"
        return f"bearer@{self.client_address[0]}"

    def _authorized(self) -> bool:
        token = self._state().token
        header = self.headers.get("Authorization", "")
        if header.startswith("Bearer "):
            if hmac.compare_digest(header[7:].strip(), token):
                return True
        supplied = self.headers.get("X-Fleet-Token", "")
        if supplied and hmac.compare_digest(supplied.strip(), token):
            return True
        cookie = self._cookies()
        if COOKIE in cookie:
            return hmac.compare_digest(cookie[COOKIE].value, token)
        return False

    def _same_origin(self) -> bool:
        origin = self.headers.get("Origin")
        if not origin:
            return True
        parsed = urlsplit(origin)
        host = self.headers.get("Host", "")
        return bool(parsed.netloc) and parsed.netloc == host

    def _body(self) -> dict[str, Any]:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            raise ValueError("invalid Content-Length")
        if length < 0 or length > MAX_BODY:
            raise ValueError("request body too large")
        raw = self.rfile.read(length) if length else b""
        if not raw:
            return {}
        content_type = self.headers.get("Content-Type", "")
        if content_type.startswith("application/x-www-form-urlencoded"):
            fields = parse_qs(raw.decode("utf-8", "replace"))
            return {key: values[-1] for key, values in fields.items() if values}
        try:
            body = json.loads(raw)
        except ValueError as exc:
            raise ValueError(f"invalid JSON: {exc}") from exc
        if not isinstance(body, dict):
            raise ValueError("JSON body must be an object")
        return body

    def _static(self, path: str) -> None:
        entry = _STATIC.get(path)
        if entry is None:
            self._error(HTTPStatus.NOT_FOUND, "not found")
            return
        name, content_type = entry
        try:
            body = (WEB_DIR / name).read_bytes()
        except OSError:
            self._error(HTTPStatus.NOT_FOUND, f"missing web asset {name}")
            return
        self._send(HTTPStatus.OK, body, content_type)

    # -- GET --------------------------------------------------------------

    def do_HEAD(self) -> None:
        self.do_GET()

    def do_GET(self) -> None:
        parsed = urlsplit(self.path)
        path = parsed.path
        try:
            if path == "/api/health":
                self._json({"ok": True, "service": "fleet-web",
                            "read_only": self._state().config.read_only})
                return
            if path in ("/style.css", "/app.js", "/favicon.svg"):
                self._static(path)
                return
            if path == "/login":
                if self._authorized():
                    self._redirect("/")
                else:
                    self._static("/login")
                return
            if path == "/logout":
                self._redirect("/login", {
                    "Set-Cookie": f"{COOKIE}=; Path=/; Max-Age=0; "
                                  "HttpOnly; SameSite=Strict"})
                return
            if not self._authorized():
                if path.startswith("/api/"):
                    self._error(HTTPStatus.UNAUTHORIZED, "authentication required")
                else:
                    target = "/login"
                    if path not in ("/", "/index.html"):
                        target += "?next=" + path
                    self._redirect(target)
                return
            if path in ("/", "/index.html"):
                self._static("/")
                return
            if path == "/api/grid":
                self._json({"ok": True,
                            **collect_grid(self._state().config)})
                return
            if path == "/api/overview":
                self._json(collect_overview(self._state()))
                return
            if path == "/api/logs":
                self._json({"ok": True,
                            "logs": service_logs(self._state().config)})
                return
            if path.startswith("/api/logs/"):
                parts = path.strip("/").split("/")
                if len(parts) != 4:
                    self._error(HTTPStatus.BAD_REQUEST,
                                "expected /api/logs/<service>/<index>")
                    return
                _, _, service, index_text = parts
                try:
                    index = int(index_text)
                    text, info = read_service_log(
                        self._state().config, service, index)
                except ValueError as exc:
                    self._error(HTTPStatus.BAD_REQUEST, str(exc))
                    return
                except FileNotFoundError as exc:
                    self._error(HTTPStatus.NOT_FOUND, str(exc))
                    return
                self._json({"ok": True, "text": text, **info})
                return
            if path.startswith("/api/services/"):
                name = path[len("/api/services/"):].strip("/")
                if not name or "/" in name:
                    self._error(HTTPStatus.BAD_REQUEST, "invalid service name")
                    return
                try:
                    self._json(collect_service(self._state(), name))
                except ValueError as exc:
                    self._error(HTTPStatus.BAD_REQUEST, str(exc))
                return
            if path == "/api/clients":
                self._json({"ok": True, **probe_clients()})
                return
            if path == "/api/vm":
                self._json({"ok": True, **probe_vm()})
                return
            if path == "/api/content":
                self._json({"ok": True, **probe_content(
                    self._state().config.content,
                    self._state().config.content_port)})
                return
            if path == "/api/config":
                state = self._state()
                self._json({"ok": True, **collect_overview(state)["config"]})
                return
            self._error(HTTPStatus.NOT_FOUND, "not found")
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as exc:
            self._error(HTTPStatus.INTERNAL_SERVER_ERROR, str(exc))

    # -- POST -------------------------------------------------------------

    def do_POST(self) -> None:
        path = urlsplit(self.path).path
        if path == "/login":
            self._login()
            return
        if path == "/logout":
            self._redirect("/login", {
                "Set-Cookie": f"{COOKIE}=; Path=/; Max-Age=0; "
                              "HttpOnly; SameSite=Strict"})
            return
        if not path.startswith("/api/"):
            self._error(HTTPStatus.NOT_FOUND, "not found")
            return
        if not self._authorized():
            self._error(HTTPStatus.UNAUTHORIZED, "authentication required")
            return
        if self.headers.get("X-Fleet-Request") != "1":
            self._error(HTTPStatus.FORBIDDEN,
                        "missing X-Fleet-Request header")
            return
        if not self._same_origin():
            self._error(HTTPStatus.FORBIDDEN, "cross-origin request refused")
            return
        state = self._state()
        if state.config.read_only:
            self._error(HTTPStatus.FORBIDDEN,
                        "fleet-web is running read-only")
            return
        try:
            body = self._body()
            payload = self._action(path, body)
            if payload is None:
                self._error(HTTPStatus.NOT_FOUND, "not found")
                return
            self._json(payload)
        except (BrokenPipeError, ConnectionResetError):
            return
        except ValueError as exc:
            self._error(HTTPStatus.BAD_REQUEST, str(exc))
        except fleetclient.FleetError as exc:
            self._error(HTTPStatus.BAD_GATEWAY, str(exc))
        except Exception as exc:
            self._error(HTTPStatus.INTERNAL_SERVER_ERROR, str(exc))

    def _login(self) -> None:
        # A login POST only sets a cookie when the supplied token already
        # matches, so a cross-site form post cannot do anything without
        # knowing the token.  Keep the Origin check for mutating API
        # calls, but not here: some browsers send ``Origin: null`` for a
        # same-origin form submission.
        try:
            body = self._body()
        except ValueError as exc:
            self._error(HTTPStatus.BAD_REQUEST, str(exc))
            return
        supplied = str(body.get("token") or "").strip()
        if not hmac.compare_digest(supplied, self._state().token):
            self._send(HTTPStatus.UNAUTHORIZED, """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>fleet · invalid token</title>
<link rel="stylesheet" href="/style.css"></head>
<body class="login-body"><main class="login-wrap"><div class="login-card">
<div class="brand"><div class="mark">9</div><div class="brand-text">
<strong>fleet</strong><span>control plane</span></div></div>
<h1>Invalid token</h1>
<p class="muted">The admin token did not match. Read it from
<code>~/.config/fleetd/web-token</code> and try again.</p>
<p><a class="btn" href="/login">Try again</a></p>
</div></main></body></html>
""".encode(), "text/html; charset=utf-8")
            return
        self._redirect("/", {
            "Set-Cookie": f"{COOKIE}={self._state().token}; Path=/; "
                          "HttpOnly; SameSite=Strict; Max-Age=604800"})

    def _require_confirm(self, body: dict[str, Any], expected: str) -> None:
        supplied = str(body.get("confirm") or "")
        if not hmac.compare_digest(supplied, expected):
            raise ValueError(f"confirmation must match {expected!r}")

    def _ctl(self, request: dict[str, Any]) -> dict[str, Any]:
        return fleetclient.ctl(request, self._state().config.socket)

    def _action(self, path: str, body: dict[str, Any]
                ) -> Optional[dict[str, Any]]:
        state = self._state()
        actor = self._actor()

        if path == "/api/autonomy":
            mode = str(body.get("mode") or "")
            response = self._ctl({"cmd": "autonomy", "mode": mode})
            web_audit(state, actor, "autonomy", mode, _result(response))
            return response

        if path in ("/api/approve", "/api/abort"):
            action = path.rsplit("/", 1)[1]
            response = self._ctl({"cmd": action, "id": body.get("id")})
            web_audit(state, actor, action,
                      str(body.get("id") or "oldest"), _result(response))
            return response

        if path == "/api/tiles":
            name = str(body.get("name") or "").strip()
            if SERVICE_RE.match(name) is None:
                raise ValueError("invalid tile name")
            content = str(body.get("content") or "")
            if len(content) > (1 << 20):
                raise ValueError("tile content is larger than 1 MiB")
            mode = str(body.get("mode") or "service")
            if mode not in ("service", "once", "launcher"):
                raise ValueError("mode must be service, once, or launcher")
            try:
                ttl = int(body.get("ttl_seconds") or 0)
            except (TypeError, ValueError):
                raise ValueError("ttl_seconds must be an integer")
            if ttl < 0:
                raise ValueError("ttl_seconds must not be negative")
            self._require_confirm(body, name)
            request = {
                "cmd": "tile", "name": name,
                "title": str(body.get("title") or "") or None,
                "content": content,
                "files": {},
                "context": str(body.get("context") or ""),
                "mode": mode,
                "dis": str(body.get("dis") or ""),
                "replicas": int(body.get("replicas") or 1),
                "ttl_seconds": ttl,
            }
            response = self._ctl(request)
            web_audit(state, actor, "tile-create",
                      f"{name} ({mode})", _result(response))
            return response

        if path == "/api/grid/move":
            name = str(body.get("name") or "")
            source = str(body.get("from") or "")
            target = str(body.get("to") or "")
            if not name:
                raise ValueError("name is required")
            self._require_confirm(body, name)
            grid_move(state.config, name, source, target)
            web_audit(state, actor, "grid-move",
                      f"{name}: {source} -> {target}", "ok")
            return {"ok": True, "grid": collect_grid(state.config)}

        if path == "/api/grid/remove":
            name = str(body.get("name") or "")
            vm = str(body.get("vm") or "")
            if not name:
                raise ValueError("name is required")
            self._require_confirm(body, name)
            grid_remove(state.config, vm, name)
            web_audit(state, actor, "grid-remove", f"{name}@{vm}", "ok")
            return {"ok": True, "grid": collect_grid(state.config)}

        if path == "/api/grid/add":
            name = str(body.get("name") or "")
            vm = str(body.get("vm") or "")
            addr = str(body.get("addr") or "")
            spec = str(body.get("spec") or "")
            if not name:
                raise ValueError("name is required")
            self._require_confirm(body, name)
            grid_add(state.config, vm, name, addr, spec,
                     body.get("port"))
            web_audit(state, actor, "grid-add", f"{name}@{vm}: {addr}", "ok")
            return {"ok": True, "grid": collect_grid(state.config)}

        if path == "/api/grid/vm":
            vm = str(body.get("vm") or "")
            desired = str(body.get("desired") or "")
            self._require_confirm(body, vm)
            grid_vm(state.config, vm, desired)
            web_audit(state, actor, "grid-vm", f"{vm}: {desired}", "ok")
            return {"ok": True, "grid": collect_grid(state.config)}

        if path == "/api/scale":
            service = str(body.get("service") or "")
            if SERVICE_RE.match(service) is None:
                raise ValueError("invalid service name")
            self._require_confirm(body, service)
            try:
                replicas = int(body.get("replicas"))
            except (TypeError, ValueError):
                raise ValueError("replicas must be an integer")
            if replicas < 0 or replicas > 64:
                raise ValueError("replicas must be between 0 and 64")
            response = self._ctl({"cmd": "scale", "service": service,
                                  "replicas": replicas})
            web_audit(state, actor, "scale", f"{service}={replicas}",
                      _result(response))
            return response

        if path in ("/api/restart", "/api/delete"):
            service = str(body.get("service") or "")
            if SERVICE_RE.match(service) is None:
                raise ValueError("invalid service name")
            action = "restart" if path.endswith("restart") else "delete"
            self._require_confirm(body, service)
            response = self._ctl({"cmd": action, "service": service})
            web_audit(state, actor, action, service, _result(response))
            return response

        if path == "/api/reload":
            self._require_confirm(body, "reload")
            response = self._ctl({"cmd": "reload"})
            web_audit(state, actor, "reload", "all", _result(response))
            return response

        if path == "/api/server/add":
            name = str(body.get("name") or "").strip()
            if SERVICE_RE.match(name) is None:
                raise ValueError("invalid server app name")
            self._require_confirm(body, name)
            raw, filename = _decode_upload(body)
            source = str(body.get("source") or "").strip()
            target_dir = state.config.server_apps / name
            if raw:
                target_dir.mkdir(parents=True, exist_ok=True)
                dis_path = target_dir / filename
                dis_path.write_bytes(raw)
            elif source:
                src = Path(source).expanduser()
                if not src.is_file():
                    raise ValueError(f"no .dis file at {source}")
                if not src.name.endswith(".dis"):
                    raise ValueError(".dis file must end in .dis")
                target_dir.mkdir(parents=True, exist_ok=True)
                dis_path = target_dir / src.name
                shutil.copyfile(src, dis_path)
            else:
                raise ValueError("upload a .dis or give a host path")

            try:
                replicas = int(body.get("replicas", 1))
                ram = int(body.get("ram", 512))
            except (TypeError, ValueError):
                raise ValueError("replicas and ram must be integers")
            existing, _ = _safe_ctl({"cmd": "status"},
                                    state.config.socket)
            installed = bool(existing and existing.get("ok") and
                             name in (existing.get("services") or {}))
            if installed and not bool(body.get("force")):
                raise ValueError(f"{name} is already installed; use force")

            pod = server_pod_text(
                name, dis_path, replicas=replicas, ram=ram,
                health_path=str(body.get("health_path") or ""),
                persistent=bool(body.get("persistent")))
            response = self._ctl({"cmd": "apply", "name": name, "text": pod})
            web_audit(state, actor, "server-add", name,
                      f"{dis_path} -> {_result(response)}")
            return {
                "ok": bool(response.get("ok")),
                "name": name,
                "dis": str(dis_path),
                "pod": pod,
                "service": response.get("service"),
                "error": response.get("error"),
            }

        if path == "/api/apps/add":
            name = str(body.get("name") or "").strip()
            raw, filename = _decode_upload(body)
            source = str(body.get("source") or "").strip()
            if not name or (not raw and not source):
                raise ValueError("name and a .dis upload or path are required")
            self._require_confirm(body, name)
            push = bool(body.get("push", True))
            if raw and not push:
                raise ValueError("an uploaded .dis needs push enabled")
            device = str(body.get("device") or "").strip()
            temporary: Optional[Path] = None
            source_path: Optional[Path] = None
            dis = ""
            pushed_to: list[str] = []
            try:
                if raw:
                    if not filename:
                        raise ValueError("filename is required")
                    handle, name_on_disk = tempfile.mkstemp(
                        prefix=f"fleet-{name}-", suffix=".dis")
                    os.write(handle, raw)
                    os.close(handle)
                    temporary = Path(name_on_disk)
                    source_path = temporary
                elif source:
                    candidate = Path(source).expanduser()
                    if candidate.is_file():
                        source_path = candidate
                    elif push:
                        raise ValueError(f"no .dis file at {source}")
                    else:
                        dis = source

                if source_path is not None:
                    if not push:
                        dis = (f"{appcatalog.DEFAULT_DIS_ROOT}/"
                               f"{filename or source_path.name}")
                    else:
                        if device == "all":
                            clients = probe_clients()
                            devices = [item["serial"]
                                       for item in clients.get("devices", [])
                                       if item.get("state") == "device"]
                            if not devices:
                                raise ValueError(
                                    "no connected adb devices to install on")
                        else:
                            devices = [device or None]
                        for serial in devices:
                            dis = appcatalog.push_dis(
                                source_path, device=serial,
                                remote_name=filename or source_path.name)
                            pushed_to.append(serial or "default")
                if not dis:
                    raise ValueError("no Dis path to register")
                registry = state.config.registry
                _, text = appcatalog.read_registry(registry)
                text = appcatalog.add_app(
                    text, name, dis,
                    title=str(body.get("title") or ""),
                    mode=str(body.get("mode") or "once"),
                    snap=str(body.get("snap") or ""),
                    context=str(body.get("context") or ""),
                    force=bool(body.get("force")))
                appcatalog.write_registry(registry, text)
                web_audit(state, actor, "client-add", name,
                          f"{dis} -> {registry}")
                return {
                    "ok": True, "name": name, "dis": dis,
                    "registry": str(registry),
                    "pushed": pushed_to,
                    "apps": appcatalog.parse_apps(text),
                }
            finally:
                if temporary is not None:
                    try:
                        temporary.unlink()
                    except OSError:
                        pass

        if path == "/api/apps/remove":
            name = str(body.get("name") or "").strip()
            if not name:
                raise ValueError("name is required")
            self._require_confirm(body, name)
            registry = state.config.registry
            _, text = appcatalog.read_registry(registry)
            text, removed = appcatalog.remove_app(text, name)
            if not removed:
                raise ValueError(f"no app named {name!r}")
            appcatalog.write_registry(registry, text)
            web_audit(state, actor, "app-remove", name, str(registry))
            return {"ok": True, "name": name,
                    "registry": str(registry),
                    "apps": appcatalog.parse_apps(text)}

        if path == "/api/apply":
            name = str(body.get("name") or "")
            text = str(body.get("text") or "")
            if not text.strip():
                raise ValueError("pod text is required")
            if len(text) > 65536:
                raise ValueError("pod text is too large")
            if name and SERVICE_RE.match(name) is None:
                raise ValueError("invalid pod name")
            self._require_confirm(body, name or "apply")
            request = {"cmd": "apply", "text": text}
            if name:
                request["name"] = name
            response = self._ctl(request)
            web_audit(state, actor, "apply", name or "(parsed)", _result(response))
            return response

        return None


# ---------------------------------------------------------------------------
# Startup
# ---------------------------------------------------------------------------

def ensure_token(path: Path) -> str:
    try:
        token = path.read_text().strip()
    except FileNotFoundError:
        token = ""
    if token:
        return token
    path.parent.mkdir(parents=True, exist_ok=True)
    token = secrets.token_urlsafe(32)
    # Create the file with 0600 from the first byte rather than writing
    # a world-readable default and tightening it afterwards.
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w") as handle:
        handle.write(token + "\n")
    return token


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Admin web panel for the fleet-9p control plane")
    parser.add_argument(
        "--host", action="append", default=None,
        help="listen address; repeat for several. Default 127.0.0.1.")
    parser.add_argument(
        "--port", type=int,
        default=int(os.environ.get("FLEET_WEB_PORT", "5661")),
        help="listen port (default 5661)")
    parser.add_argument(
        "--state", type=Path,
        default=fleetclient.DEFAULT_STATE,
        help="fleetd state directory")
    parser.add_argument(
        "--socket", type=Path,
        default=fleetclient.DEFAULT_SOCKET,
        help="fleetd control socket")
    parser.add_argument(
        "--manifest", type=Path, default=REPO / "apps",
        help="manifest shown in the fleetd start command")
    parser.add_argument(
        "--content", type=Path,
        default=Path.home() / "Repo/harvey/util/fleet",
        help="static user-content fleet directory")
    parser.add_argument(
        "--content-port", type=int, default=5655,
        help="static fleet 9P port to probe")
    parser.add_argument(
        "--registry", type=Path, default=None,
        help="client app registry to edit (default: <content>/apps)")
    parser.add_argument(
        "--server-apps", type=Path, default=REPO / "apps",
        help="where uploaded VM Dis payloads are stored")
    parser.add_argument(
        "--namespace-port", type=int, default=5658,
        help="fleetd namespace port shown in the start command")
    parser.add_argument(
        "--token-file", type=Path,
        default=Path.home() / ".config/fleetd/web-token",
        help="admin token file")
    parser.add_argument(
        "--grid", type=Path,
        default=Path(os.environ.get(
            "FLEET_GRID_DIR", str(Path.home() / ".local/state/fleetd/grid"))),
        help="grid management directory (assign/, status/, vms/)")
    parser.add_argument(
        "--wait", type=float, default=30.0,
        help="seconds to wait for fleetd at startup (default 30; 0 fails now)")
    parser.add_argument(
        "--read-only", action="store_true",
        help="serve the panel but refuse every mutating action")
    return parser


def wait_for_fleetd(socket_path: Path, timeout: float) -> None:
    """Block until fleetd answers a status request, or raise FleetError.

    The panel has no useful standalone mode: every view reads fleetd.  A
    missing or dead daemon is an error, not a state to render.
    """
    deadline = time.monotonic() + max(0.0, timeout)
    last = fleetclient.FleetError(
        f"fleetd is not running (no socket at {socket_path})")
    while True:
        try:
            fleetclient.ctl({"cmd": "status"}, socket_path, timeout=2.0)
            return
        except fleetclient.FleetError as exc:
            last = exc
        if time.monotonic() >= deadline:
            raise last
        time.sleep(0.25)


def main(argv: Optional[list[str]] = None) -> int:
    args = _parser().parse_args(argv)
    hosts = args.host
    if not hosts:
        env = os.environ.get("FLEET_WEB_BIND", "")
        hosts = [item.strip() for item in env.split(",") if item.strip()]
    if not hosts:
        hosts = ["127.0.0.1"]

    token = ensure_token(args.token_file)
    try:
        os.chmod(args.token_file, stat.S_IRUSR | stat.S_IWUSR)
    except OSError:
        pass
    content = args.content.expanduser()
    registry = (args.registry.expanduser() if args.registry
                else content / "apps")
    config = WebConfig(
        state=args.state.expanduser(),
        socket=args.socket.expanduser(),
        manifest=args.manifest.expanduser(),
        content=content,
        content_port=args.content_port,
        registry=registry,
        server_apps=args.server_apps.expanduser(),
        token_file=args.token_file.expanduser(),
        hosts=hosts,
        port=args.port,
        read_only=args.read_only,
        namespace_port=args.namespace_port,
        grid=args.grid.expanduser(),
    )
    state = WebState(config=config, token=token)

    try:
        wait_for_fleetd(config.socket, args.wait)
    except fleetclient.FleetError as exc:
        print(f"fleet-web: {exc}", file=sys.stderr)
        print("fleet-web: start fleetd first; the panel has no standalone mode",
              file=sys.stderr)
        return 1

    servers: list[FleetHTTPServer] = []
    for host in hosts:
        cls = FleetHTTPServer6 if ":" in host else FleetHTTPServer
        try:
            server = cls((host, config.port), Handler, state)
        except OSError as exc:
            print(f"fleet-web: cannot bind {host}:{config.port}: {exc}",
                  file=sys.stderr)
            for started in servers:
                started.server_close()
            return 1
        servers.append(server)

    addresses = []
    for host in hosts:
        shown = f"[{host}]" if ":" in host else host
        addresses.append(f"http://{shown}:{config.port}/")
    try:
        config.state.mkdir(parents=True, exist_ok=True)
        (config.state / "fleet-web.addr").write_text("\n".join(addresses) + "\n")
    except OSError:
        pass

    print(f"fleet-web: admin panel on {', '.join(addresses)}")
    print(f"fleet-web: token file {config.token_file}")
    if config.read_only:
        print("fleet-web: read-only mode")
    print(f"fleet-web: fleetd socket {config.socket}")

    threads = []
    for server in servers:
        thread = threading.Thread(target=server.serve_forever,
                                  name=f"fleet-web-{server.server_address}",
                                  daemon=True)
        thread.start()
        threads.append(thread)
    try:
        for thread in threads:
            while thread.is_alive():
                thread.join(0.5)
    except KeyboardInterrupt:
        print("\nfleet-web: stopping")
    finally:
        for server in servers:
            server.shutdown()
            server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
