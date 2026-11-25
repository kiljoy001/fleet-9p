"""Text pod files for fleet-9p.

A pod is one libtab-style record:

    schema=fleet
    kind=pod
    name=payload
    replicas=2
    runtime=9vm
    ...

A file normally holds one pod; blank lines are ignored and ``#`` starts a
comment.  Separate multiple pods in one file with a ``---`` line.  Keys with
a dot select a section (``vm.bin``, ``network.bridge``, ``health.path``).
A directory of ``*.pod``/``*.tab``/``*.txt`` files is the pod set.
"""
from __future__ import annotations

import json
import os
import shlex
from pathlib import Path
from typing import Any, Optional

SUFFIXES = (".pod", ".tab", ".txt")

DEFAULTS = {
    "runtime": "process",
    "replicas": 1,
    "policy": "round-robin",
    "listen_host": "127.0.0.1",
    "listen_port": 0,
    "backend_host": "127.0.0.1",
    "msize": 8192,
    "emu_root": "/home/scott/Repo/purgatorio",
    "dis": "/dis/payload.dis",
    "shell": "/dis/sh.dis",
    "listen": "tcp!*!{port}",
    "vm_bin": "/home/scott/Repo/9vm/9vm",
    "vm_kernel": "/tmp/9vm-inferno/ipc.elf",
    "vm_image": "/tmp/9vm-inferno/root.img",
    "vm_cmd": "bootargs=local!#9/0 nobootprompt=local console=0",
    "vm_ram": 1024,
    "vm_smp": 1,
    "guest_dis": "/n/host/payload.dis",
    "network.bridge": "fleetbr0",
    "network.host_ip": "10.0.0.1/24",
    "network.guest_prefix": "10.0.0.",
    "network.guest_start": 2,
    "network.tap_prefix": "ft",
    "health.timeout": 2.0,
}

KNOWN = {
    "schema", "kind", "name", "replicas", "runtime", "base_port",
    "listen_host", "listen_port", "policy", "command", "workdir",
    "backend_host", "msize", "env", "emu_root", "emu_bin", "dis",
    "shell", "listen", "listen.addr", "payload", "payload.args",
    "guest_cmd", "data", "persistent", "registry",
    "app.title", "app.dis", "app.mode", "app.context", "app.snap",
    "app.expires", "app.managed",
    "payload.guest", "dis_args", "guest_dis", "vm_bin", "vm.bin",
    "vm_kernel", "vm.kernel", "vm_image", "vm.image", "vm_cmd",
    "vm.cmd", "vm_ram", "vm.ram", "vm_smp", "vm.smp",
    "emu_root", "emu.root", "emu_bin",
    "emu.bin", "port.base", "health.path", "health.uname",
    "health.failures",
    "health.aname", "health.timeout", "network.bridge",
    "network.host_ip", "network.guest_prefix", "network.guest_start",
    "network.tap_prefix",
}


def _value(rec: dict[str, str], key: str, default: Any = None) -> Any:
    return rec.get(key, default)


def _int(rec: dict[str, str], key: str, default: int) -> int:
    return int(rec.get(key, default))


def _args(value: Optional[str]) -> list[str]:
    return shlex.split(value) if value else []


def _pick(rec: dict[str, str], *keys: str, default: Any = None) -> Any:
    for key in keys:
        if key in rec:
            return rec[key]
    return default


def _service(rec: dict[str, str], source: str) -> dict[str, Any]:
    name = rec.get("name")
    if not name:
        raise ValueError(f"{source}: pod has no name")
    base_port = _pick(rec, "base_port", "port.base")
    if base_port is None:
        raise ValueError(f"{source}: {name}: missing base_port")
    return {
        "replicas": int(rec.get("replicas", DEFAULTS["replicas"])),
        "base_port": int(base_port),
        "runtime": rec.get("runtime", DEFAULTS["runtime"]),
        "listen_host": rec.get("listen_host", DEFAULTS["listen_host"]),
        "listen_port": int(rec.get("listen_port", DEFAULTS["listen_port"])),
        "policy": rec.get("policy", DEFAULTS["policy"]),
        "backend_host": rec.get("backend_host", DEFAULTS["backend_host"]),
        "msize": int(rec.get("msize", DEFAULTS["msize"])),
        "command": _args(rec.get("command")),
        "workdir": rec.get("workdir") or None,
        "env": {k[4:]: v for k, v in rec.items() if k.startswith("env.")},
        "emu_root": _pick(rec, "emu_root", "emu.root",
                          default=DEFAULTS["emu_root"]),
        "emu_bin": _pick(rec, "emu_bin", "emu.bin") or None,
        "dis": rec.get("dis", DEFAULTS["dis"]),
        "shell": rec.get("shell", DEFAULTS["shell"]),
        "listen": _pick(rec, "listen", "listen.addr",
                        default=DEFAULTS["listen"]),
        "payload": rec.get("payload") or None,
        "guest_dis": _pick(rec, "guest_dis", "payload.guest",
                           default=DEFAULTS["guest_dis"]),
        "guest_cmd": rec.get("guest_cmd") or None,
        "data": rec.get("data") or None,
        "persistent": rec.get("persistent", "").lower() in ("1", "true", "yes"),
        "registry": rec.get("registry", "on").lower() not in (
            "0", "false", "no", "off"),
        "registry_attrs": {k[9:]: v for k, v in rec.items()
                           if k.startswith("registry.")},
        "app": {
            "title": rec.get("app.title") or None,
            "dis": rec.get("app.dis") or None,
            "mode": rec.get("app.mode", "service"),
            "context": rec.get("app.context") or "",
            "snap": rec.get("app.snap") or "",
            "expires": rec.get("app.expires") or None,
            "managed": rec.get("app.managed") or None,
        },
        "vm_bin": _pick(rec, "vm_bin", "vm.bin"),
        "vm_smp": int(_pick(rec, "vm_smp", "vm.smp",
                            default=DEFAULTS["vm_smp"])),
        "vm_kernel": _pick(rec, "vm_kernel", "vm.kernel",
                           default=DEFAULTS["vm_kernel"]),
        "vm_image": _pick(rec, "vm_image", "vm.image",
                          default=DEFAULTS["vm_image"]),
        "vm_cmd": _pick(rec, "vm_cmd", "vm.cmd",
                        default=DEFAULTS["vm_cmd"]),
        "vm_ram": int(_pick(rec, "vm_ram", "vm.ram",
                            default=DEFAULTS["vm_ram"])),
        "dis_args": _args(_pick(rec, "dis_args", "payload.args") or ""),
        "network_auto": not any(k.startswith("network.") for k in rec),
        "network": {
            "bridge": rec.get("network.bridge", DEFAULTS["network.bridge"]),
            "host_ip": rec.get("network.host_ip", DEFAULTS["network.host_ip"]),
            "guest_prefix": rec.get("network.guest_prefix",
                                   DEFAULTS["network.guest_prefix"]),
            "guest_start": int(rec.get("network.guest_start",
                                       DEFAULTS["network.guest_start"])),
            "tap_prefix": rec.get("network.tap_prefix",
                                  DEFAULTS["network.tap_prefix"]),
        },
        "health": {
            "path": rec.get("health.path") or None,
            "uname": rec.get("health.uname", ""),
            "aname": rec.get("health.aname", ""),
            "timeout": float(rec.get("health.timeout",
                                     DEFAULTS["health.timeout"])),
            "failures": int(rec.get("health.failures", 3)),
        },
    }


def parse_text(text: str, source: str = "<pod>") -> dict[str, Any]:
    records: list[dict[str, str]] = []
    current: dict[str, str] = {}

    def flush() -> None:
        if current:
            records.append(dict(current))
            current.clear()

    for line in text.splitlines():
        stripped = line.strip()
        if stripped == "---":
            flush()
            continue
        if not stripped or stripped.startswith("#"):
            continue
        if "=" not in stripped:
            raise ValueError(f"{source}: expected key=value: {line!r}")
        key, value = stripped.split("=", 1)
        key = key.strip()
        if key not in KNOWN and not key.startswith(
                ("env.", "x-", "registry.")):
            raise ValueError(f"{source}: unknown pod key {key!r}")
        current[key] = value.strip()
    flush()

    services: dict[str, Any] = {}
    for record in records:
        schema = record.get("schema")
        if schema not in (None, "fleet", "pod"):
            raise ValueError(f"{source}: unsupported schema {schema!r}")
        kind = record.get("kind", "pod")
        if kind not in ("pod", "deployment", "service"):
            raise ValueError(f"{source}: unsupported kind {kind!r}")
        name = record.get("name")
        if not name:
            raise ValueError(f"{source}: pod has no name")
        if name in services:
            raise ValueError(f"{source}: duplicate pod {name!r}")
        services[name] = _service(record, source)
    return {"services": services}


def load_pods(path: Path,
              allow_empty: bool = False
              ) -> tuple[dict[str, Any], dict[str, Path]]:
    """Return (manifest dict, {service: source file})."""
    if path.is_dir():
        merged: dict[str, Any] = {"services": {}}
        sources: dict[str, Path] = {}
        files = [p for p in sorted(path.iterdir())
                 if p.is_file() and (p.suffix in SUFFIXES or
                                     p.suffix == ".json")]
        if not files:
            if allow_empty:
                return merged, sources
            raise ValueError(f"{path}: no pod files")
        for file in files:
            if file.suffix == ".json":
                data = json.loads(file.read_text())
            else:
                data = parse_text(file.read_text(), str(file))
            for name, cfg in data.get("services", {}).items():
                if name in merged["services"]:
                    raise ValueError(f"{path}: duplicate pod {name!r}")
                merged["services"][name] = cfg
                sources[name] = file
        return merged, sources

    if path.suffix == ".json":
        data = json.loads(path.read_text())
        return data, {name: path for name in data.get("services", {})}
    data = parse_text(path.read_text(), str(path))
    return data, {name: path for name in data["services"]}


def set_replicas(text: str, service: str, count: int) -> str:
    """Rewrite replicas= for one pod, preserving comments and layout."""
    lines = text.splitlines()
    name_idx = None
    for i, line in enumerate(lines):
        if line.strip() == f"name={service}":
            name_idx = i
            break
    if name_idx is None:
        raise ValueError(f"no pod named {service!r}")
    start = name_idx
    while start > 0 and lines[start - 1].strip() != "---":
        start -= 1
    end = name_idx
    while end + 1 < len(lines) and lines[end + 1].strip() != "---":
        end += 1
    for j in range(start, end + 1):
        if lines[j].strip().startswith("replicas="):
            lines[j] = f"replicas={count}"
            break
    else:
        lines.insert(name_idx + 1, f"replicas={count}")
    result = "\n".join(lines)
    if text.endswith("\n"):
        result += "\n"
    return result


def write_atomic(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text)
    os.replace(tmp, path)
