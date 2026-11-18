"""Shared client for the fleetd Unix control socket.

Both the MCP edge (``fleet_mcp.py``) and the admin web edge
(``fleet_web.py``) talk to the same daemon with the same one-line JSON
protocol.  Keeping that in one place stops the two edges from drifting.
"""
from __future__ import annotations

import json
import os
import socket
from pathlib import Path
from typing import Any, Optional

DEFAULT_STATE = Path(os.environ.get(
    "FLEET_STATE", Path.home() / ".local/state/fleetd"))
DEFAULT_SOCKET = Path(os.environ.get(
    "FLEET_SOCKET", DEFAULT_STATE / "fleetd.sock"))
DEFAULT_REPO = Path(__file__).resolve().parent.parent


class FleetError(RuntimeError):
    """fleetd is down, unreachable, or answered with an error."""


def ctl(request: dict[str, Any], socket_path: Optional[Path] = None,
        timeout: float = 15.0) -> dict[str, Any]:
    """Send one request to fleetd and return its JSON response.

    Raises :class:`FleetError` when the daemon is not running or the
    response is not JSON.  A protocol-level ``{"ok": false}`` response is
    returned to the caller unchanged.
    """
    path = Path(socket_path) if socket_path is not None else DEFAULT_SOCKET
    if not path.exists():
        raise FleetError(f"fleetd is not running (no socket at {path})")
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout)
            sock.connect(str(path))
            sock.sendall((json.dumps(request) + "\n").encode())
            data = b""
            while not data.endswith(b"\n"):
                chunk = sock.recv(65536)
                if not chunk:
                    break
                data += chunk
    except (OSError, socket.timeout) as exc:
        raise FleetError(f"fleetd request failed: {exc}") from exc
    if not data:
        raise FleetError("empty response from fleetd")
    try:
        response = json.loads(data)
    except ValueError as exc:
        raise FleetError(f"invalid response from fleetd: {exc}") from exc
    if not isinstance(response, dict):
        raise FleetError("invalid response from fleetd: not an object")
    return response


def namespace(socket_path: Optional[Path] = None) -> Optional[str]:
    """Return the fleet namespace as ``tcp!host!port``, or None."""
    try:
        response = ctl({"cmd": "apps"}, socket_path)
    except FleetError:
        return None
    address = str(response.get("namespace") or "")
    host, _, port = address.rpartition(":")
    if not host or not port:
        return None
    return f"tcp!{host}!{port}"
