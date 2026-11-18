"""Install Dis applications into the fleet app registry.

The tablet merges the fleet's ``apps`` document ahead of its local
``tab/apps`` registry.  Installing a simple Dis app therefore means:

1. put the ``.dis`` where the tablet's Dis namespace can see it, and
2. add one libtab entry to the registry.

``fleetctl app add`` does both.  No pod, daemon restart, or view rebuild
is needed for a launcher app.  Use a pod only when the app also needs a
backend that serves 9P data.
"""
from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
from pathlib import Path
from typing import Optional

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,31}$")
DEFAULT_REMOTE_DIR = "/data/local/tmp/inferno/dis/wada"
DEFAULT_DIS_ROOT = "/dis/wada"

# AppTile in the view stores these limits.
_LIMITS = {
    "name": 31,
    "title": 47,
    "dis": 95,
    "mode": 15,
    "snap": 47,
    "context": 127,
}


class AppError(ValueError):
    """A malformed app name, registry, or install request."""


def default_registry() -> Path:
    """Where the fleet's app registry lives.

    ``FLEET_APPS`` wins.  The Harvey static fleet is the default on this
    host; otherwise fall back to a per-user config file.
    """
    env = os.environ.get("FLEET_APPS")
    if env:
        return Path(env).expanduser()
    candidates = (
        Path.home() / "Repo/harvey/util/fleet/apps",
        Path.home() / ".config/fleetd/apps",
    )
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return candidates[-1]


def _field(name: str, value: str) -> str:
    value = str(value or "").strip()
    limit = _LIMITS[name]
    if len(value) > limit:
        raise AppError(f"{name} is longer than {limit} bytes")
    if "\n" in value or "\r" in value:
        raise AppError(f"{name} must be one line")
    return value


def parse_apps(text: str) -> list[dict[str, str]]:
    """Parse the subset of libtab the Wada registry uses."""
    records: list[dict[str, str]] = []
    current: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("# end"):
            break
        if not line or line.startswith("#"):
            if current:
                records.append(current)
                current = {}
            continue
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key in ("schema", "col"):
            continue
        if key in _LIMITS:
            current[key] = value.strip()
    if current:
        records.append(current)
    return records


def _block(fields: dict[str, str]) -> list[str]:
    order = ("name", "title", "dis", "mode", "snap", "context")
    return [f"{key}={fields[key]}" for key in order if fields.get(key)]


def _entry_range(lines: list[str], name: str) -> Optional[tuple[int, int]]:
    target = f"name={name}"
    index = next((i for i, line in enumerate(lines)
                  if line.strip() == target), None)
    if index is None:
        return None
    start = index
    while start > 0:
        previous = lines[start - 1].strip()
        if not previous or previous.startswith(("#", "schema=", "col=")):
            break
        start -= 1
    end = index
    while end + 1 < len(lines):
        following = lines[end + 1].strip()
        if not following or following.startswith("# end"):
            break
        end += 1
    if end + 1 < len(lines) and not lines[end + 1].strip():
        end += 1
    return start, end + 1


def _insert(text: str, block: list[str]) -> str:
    lines = text.splitlines()
    marker = next((i for i, line in enumerate(lines)
                   if line.strip().startswith("# end")), None)
    if marker is not None:
        head = lines[:marker]
        while head and not head[-1].strip():
            head.pop()
        tail = lines[marker:]
        lines = head + [""] + block + [""] + tail
    else:
        while lines and not lines[-1].strip():
            lines.pop()
        if not lines:
            lines = ["schema=app"]
        lines = lines + [""] + block
    return "\n".join(lines).rstrip() + "\n"


def add_app(text: str, name: str, dis: str, title: str = "",
            mode: str = "once", snap: str = "", context: str = "",
            force: bool = False) -> str:
    """Return a registry with one app entry added.

    ``force`` replaces an existing entry with the same name.  A duplicate
    is an error otherwise, because the tablet keeps the first entry.
    """
    fields = {
        "name": _field("name", name),
        "dis": _field("dis", dis),
        "title": _field("title", title),
        "mode": _field("mode", mode),
        "snap": _field("snap", snap),
        "context": _field("context", context),
    }
    if not NAME_RE.match(fields["name"]):
        raise AppError(
            "name must start with a letter or digit and contain only "
            "letters, digits, '.', '_' or '-'")
    if not fields["dis"]:
        raise AppError("dis is required")
    if not fields["mode"]:
        fields["mode"] = "once"
    if fields["mode"] not in ("once", "service"):
        raise AppError("mode must be 'once' or 'service'")

    existing = {record["name"] for record in parse_apps(text)
                if record.get("name")}
    if fields["name"] in existing:
        if not force:
            raise AppError(
                f"{fields['name']} is already registered; use --force")
        text, _ = remove_app(text, fields["name"])
    return _insert(text, _block(fields))


def remove_app(text: str, name: str) -> tuple[str, bool]:
    """Return (registry, removed).  Unknown names are a no-op."""
    lines = text.splitlines()
    span = _entry_range(lines, name)
    if span is None:
        return text, False
    start, end = span
    del lines[start:end]
    # Collapse the blank line left behind by the removal.
    while start < len(lines) and not lines[start].strip():
        del lines[start]
    return "\n".join(lines).rstrip() + "\n", True


def write_registry(path: Path, text: str) -> None:
    path = path.expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(text)
    os.replace(temporary, path)


def read_registry(path: Optional[Path] = None) -> tuple[Path, str]:
    path = (path or default_registry()).expanduser()
    try:
        text = path.read_text()
    except FileNotFoundError:
        text = "schema=app\n"
    return path, text


def push_dis(source: Path, device: Optional[str] = None,
             remote_dir: str = DEFAULT_REMOTE_DIR,
             dis_root: str = DEFAULT_DIS_ROOT,
             remote_name: Optional[str] = None) -> str:
    """Copy a local .dis to the tablet and return its Dis path.

    Raises :class:`AppError` when adb is unavailable or the copy fails.
    """
    source = source.expanduser()
    if not source.is_file():
        raise AppError(f"no .dis file at {source}")
    adb = shutil.which("adb")
    if adb is None:
        raise AppError("adb is not on PATH; use --no-push to only "
                       "write the registry entry")
    name = remote_name or source.name
    if not re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]*$", name):
        raise AppError(f"unsafe .dis filename {name!r}")
    remote = f"{remote_dir.rstrip('/')}/{name}"
    prefix = [adb] + (["-s", device] if device else [])
    result = subprocess.run(prefix + ["push", str(source), remote],
                            capture_output=True, text=True)
    if result.returncode == 0:
        subprocess.run(prefix + ["shell", "chmod", "644", remote],
                       capture_output=True, text=True)
        return f"{dis_root.rstrip('/')}/{name}"

    # The Dis directory is normally root-owned on the tablet.  Stage
    # under /data/local/tmp (shell-writable), then install through su.
    staging = f"/data/local/tmp/{name}.new"
    staged = subprocess.run(prefix + ["push", str(source), staging],
                            capture_output=True, text=True)
    if staged.returncode != 0:
        raise AppError(
            f"adb push failed: {staged.stderr.strip() or result.stderr.strip()}")
    inner = (f"mkdir -p {shlex.quote(remote_dir)}; "
             f"cp {shlex.quote(staging)} {shlex.quote(remote)}; "
             f"chmod 644 {shlex.quote(remote)}; "
             f"rm -f {shlex.quote(staging)}")
    installed = subprocess.run(
        prefix + ["shell", f'su -c "{inner}"'],
        capture_output=True, text=True)
    if installed.returncode != 0:
        raise AppError(
            "adb push failed and the root install failed: "
            f"{installed.stderr.strip() or result.stderr.strip()}")
    return f"{dis_root.rstrip('/')}/{name}"
