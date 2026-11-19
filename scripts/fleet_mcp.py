#!/usr/bin/env python3
"""MCP tools for the Wada 9P fleet.

This is the LLM-facing edge of fleet-9p.  An LLM should not have to write
a libtab pod or speak 9P: it calls ``fleet_create_tile`` with a title and
some content, and the fleet writes the data tree, applies the pod, and
publishes the tile in the tablet's registry.

The server talks to the running fleetd over its Unix control socket.
Configure it in an MCP client as a local stdio server:

    {
      "mcp": {
        "fleet": {
          "type": "local",
          "command": ["/usr/bin/python3",
                      "/home/scott/Repo/fleet-9p/scripts/fleet_mcp.py"],
          "environment": {"FLEET_SOCKET": "/home/scott/.local/state/fleetd/fleetd.sock"}
        }
      }
    }
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Optional

from mcp.server.fastmcp import FastMCP

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fleetclient  # noqa: E402

mcp = FastMCP("fleet-9p")

SOCKET = fleetclient.DEFAULT_SOCKET
STATE = fleetclient.DEFAULT_STATE
NINE = (os.environ.get("NINE_P") or shutil.which("9p")
        or "/usr/local/plan9/bin/9p")
SERVICE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,62}$")


def _ctl(request: dict, timeout: float = 60.0) -> dict:
    try:
        return fleetclient.ctl(request, SOCKET, timeout=timeout)
    except fleetclient.FleetError as exc:
        return {"ok": False, "error": str(exc)}


def _namespace() -> Optional[str]:
    response = _ctl({"cmd": "apps"})
    address = response.get("namespace") or ""
    if not address:
        return None
    host, _, port = address.rpartition(":")
    if not host or not port:
        return None
    return f"tcp!{host}!{port}"


@mcp.tool()
def fleet_status() -> dict:
    """Show the fleet's services, replicas, health, and restarts.

    Use this to check whether a tile's backend is actually running before
    telling the user it is ready.
    """
    return _ctl({"cmd": "status"})


@mcp.tool()
def fleet_list_tiles() -> dict:
    """List the tiles currently on the tablet home screen.

    Each tile has a name, title, mode, snapshot path, desired replica
    count, healthy replica count, and optional expiry.  Infrastructure
    pods without app metadata are not listed.
    """
    return _ctl({"cmd": "tiles"})


@mcp.tool()
def fleet_apps() -> dict:
    """Return the raw libtab app registry the tablet mounts as fleet/apps."""
    return _ctl({"cmd": "apps"})


@mcp.tool()
def fleet_autonomy(mode: Optional[str] = None) -> dict:
    """Read or set the fleet's approval mode.

    Modes:
      observe  record the request in the audit log, change nothing
      suggest  queue the change; the user approves it on the tablet Watch
      execute  apply immediately
      suggest is the default, so an unapproved change queues

    Call with no mode to read the current setting.
    """
    return _ctl({"cmd": "autonomy", "mode": mode})


@mcp.tool()
def fleet_pending() -> dict:
    """Show the approval queue and the recent audit log.

    When autonomy is "suggest", a create/delete returns a pending record
    here instead of changing the home screen.  The tablet's Watch view
    shows the same record and can approve or abort it.
    """
    return _ctl({"cmd": "pending"})


@mcp.tool()
def fleet_approve(id: Optional[str] = None) -> dict:
    """Apply the next pending tile change, or the one with this id."""
    return _ctl({"cmd": "approve", "id": id})


@mcp.tool()
def fleet_abort(id: Optional[str] = None) -> dict:
    """Discard the next pending tile change, or the one with this id."""
    return _ctl({"cmd": "abort", "id": id})


@mcp.tool()
def fleet_create_tile(
    name: str,
    title: Optional[str] = None,
    content: str = "",
    files: Optional[dict[str, str]] = None,
    context: str = "",
    mode: str = "service",
    dis: str = "",
    replicas: int = 1,
    ttl_seconds: int = 0,
) -> dict:
    """Create a tile on the user's tablet home screen, on demand.

    Use this when the user asks to add, show, pin, or make a tile/app.
    The fleet creates a small read-only 9P app, applies it, and publishes
    it in the live registry; no manifest edit or restart is needed.

    Args:
      name: Short slug, letters/digits/._- only, e.g. "weather".
      title: Home-screen label, e.g. "Weather". Defaults to the name.
      content: Text shown on the tile and at fleet/<name>/index. The
        first line becomes fleet/<name>/status.
      files: Extra files under the tile, e.g. {"today": "18 C"} becomes
        fleet/<name>/today. Values are plain text.
      context: Optional tablet context, e.g. "calendar:" to open the
        native calendar portal.
      mode: "service" for a data app (default), or "once" for a launcher.
      dis: For mode="once", the Dis program the tile launches, e.g.
        "/dis/wada/weather.dis".
      replicas: Replica count for a data app. 1 is the normal value.
      ttl_seconds: If positive, the tile deletes itself after this many
        seconds. Use for temporary/experimental tiles.

    If the fleet is in "suggest" autonomy, returns a pending record
    instead of changing the home screen; the user approves it in Watch.
    In "observe" it records the request and changes nothing.

    Returns the applied service status, or the pending/observed record,
    and the updated tile list.
    """
    return _ctl({
        "cmd": "tile",
        "name": name,
        "title": title,
        "content": content,
        "files": files or {},
        "context": context,
        "mode": mode,
        "dis": dis,
        "replicas": replicas,
        "ttl_seconds": ttl_seconds,
    })


@mcp.tool()
def fleet_delete_tile(name: str) -> dict:
    """Remove a tile and stop its replicas.

    Only tiles created through this interface (agent-created pods) can be
    removed here.  A pod declared in the base manifest must be deleted by
    editing that manifest.
    """
    return _ctl({"cmd": "delete", "service": name})


@mcp.tool()
def fleet_read_tile(name: str, path: str = "status") -> dict:
    """Read a file from a tile through the merged fleet namespace.

    For example path="status" or path="today".  The tile must already be
    healthy; use fleet_list_tiles or fleet_status first.
    """
    relative = path.lstrip("/")
    if not relative or ".." in Path(relative).parts:
        return {"ok": False, "error": f"invalid path {path!r}"}
    address = _namespace()
    if address is None:
        return {"ok": False,
                "error": "the fleet namespace is not enabled; "
                         "run fleetd with --namespace-port"}
    try:
        result = subprocess.run(
            [NINE, "-a", address, "read", f"/{name}/{relative}"],
            capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"ok": False, "error": str(exc)}
    if result.returncode != 0:
        return {"ok": False, "error": result.stderr.strip()}
    return {"ok": True, "name": name, "path": relative,
            "content": result.stdout}


@mcp.tool()
def fleet_restart(name: str) -> dict:
    """Restart every replica of a service.

    The router closes attached clients; they reconnect and land on a
    healthy replica. Use this after a configuration or data refresh when
    a full pod reload is unnecessary.
    """
    if SERVICE_RE.match(name) is None:
        return {"ok": False, "error": f"invalid service name {name!r}"}
    return _ctl({"cmd": "restart", "service": name})


@mcp.tool()
def fleet_logs(name: str, index: int = 0, tail: int = 200) -> dict:
    """Read the tail of one replica log written by fleetd.

    Use this to diagnose a tile that is unhealthy but still has a
    process.  The log path is `<state>/<name>-<index>.log`.
    """
    if SERVICE_RE.match(name) is None:
        return {"ok": False, "error": f"invalid service name {name!r}"}
    if index < 0 or index > 9999:
        return {"ok": False, "error": "invalid replica index"}
    try:
        lines = max(1, min(int(tail), 2000))
    except (TypeError, ValueError):
        return {"ok": False, "error": "tail must be an integer"}
    path = (STATE / f"{name}-{index}.log").resolve()
    if path.parent != STATE.resolve() or not path.is_file():
        return {"ok": False,
                "error": f"no log for {name}[{index}] at {path}"}
    try:
        size = path.stat().st_size
        with open(path, "rb") as handle:
            if size > 512 * 1024:
                handle.seek(size - 512 * 1024)
                data = handle.read()
                if b"\n" in data:
                    data = data.split(b"\n", 1)[1]
            else:
                data = handle.read()
    except OSError as exc:
        return {"ok": False, "error": str(exc)}
    rows = data.decode("utf-8", "replace").splitlines()[-lines:]
    return {"ok": True, "name": name, "index": index, "path": str(path),
            "text": "\n".join(rows) + ("\n" if rows else "")}


@mcp.tool()
def fleet_scale(name: str, replicas: int) -> dict:
    """Set the desired replica count for a tile's backend."""
    return _ctl({"cmd": "scale", "service": name, "replicas": replicas})


if __name__ == "__main__":
    mcp.run()
