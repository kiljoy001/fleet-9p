"""Command line entry points for fleetd and fleetctl."""

from __future__ import annotations

import argparse
import json
import socket
import sys
from pathlib import Path
from typing import Any, Optional

from .agent import run as run_agent

DEFAULT_MANIFEST = Path.home() / ".config/fleetd/manifest.json"
DEFAULT_STATE = Path.home() / ".local/state/fleetd"
DEFAULT_SOCKET = DEFAULT_STATE / "fleetd.sock"

SAMPLE = """{
  "services": {
    "calendar": {
      "replicas": 3,
      "base_port": 5700,
      "listen_host": "127.0.0.1",
      "listen_port": 5657,
      "policy": "round-robin",
      "command": [
        "/home/scott/Repo/radicale-9p/.venv/bin/radicale-9p",
        "--config", "/path/to/radicale/config",
        "--user", "scott",
        "--default-user", "scott",
        "--host", "127.0.0.1",
        "--port", "{port}",
        "--tz", "America/Los_Angeles"
      ],
      "health": {
        "path": "calendar.status",
        "uname": "scott"
      }
    }
  }
}
"""


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="fleetd replica supervisor")
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    parser.add_argument("--socket", type=Path, default=DEFAULT_SOCKET)
    parser.add_argument("--state", type=Path, default=DEFAULT_STATE)
    parser.add_argument("--interval", type=float, default=2.0)
    args = parser.parse_args(argv)

    if not args.manifest.exists():
        print(f"fleetd: missing manifest {args.manifest}", file=sys.stderr)
        print("Point --manifest at a pod file or a directory of pods,",
              file=sys.stderr)
        print("for example pods/payload.pod. A JSON manifest also works.\n",
              file=sys.stderr)
        print(SAMPLE, file=sys.stderr)
        return 1
    run_agent(args.manifest, args.socket, args.state, interval=args.interval)
    return 0


def _request(socket_path: Path, request: dict[str, Any]) -> dict[str, Any]:
    if not socket_path.exists():
        raise SystemExit(f"fleetctl: no daemon socket at {socket_path}")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.connect(str(socket_path))
        sock.sendall((json.dumps(request) + "\n").encode())
        data = b""
        while not data.endswith(b"\n"):
            chunk = sock.recv(65536)
            if not chunk:
                break
            data += chunk
    if not data:
        raise SystemExit("fleetctl: empty response")
    return json.loads(data)


def ctl(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="fleetctl")
    parser.add_argument("--socket", type=Path, default=DEFAULT_SOCKET)
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("status", help="show services and replicas")
    scale = sub.add_parser("scale", help="set a service replica count")
    scale.add_argument("service")
    scale.add_argument("replicas", type=int)
    sub.add_parser("reload", help="re-read the pod files")
    restart = sub.add_parser("restart", help="restart every replica of a service")
    restart.add_argument("service")
    sub.add_parser("stop", help="stop the daemon")

    args = parser.parse_args(argv)

    if args.command == "status":
        request = {"cmd": "status"}
    elif args.command == "scale":
        request = {"cmd": "scale", "service": args.service,
                   "replicas": args.replicas}
    elif args.command == "reload":
        request = {"cmd": "reload"}
    elif args.command == "restart":
        request = {"cmd": "restart", "service": args.service}
    else:
        request = {"cmd": "stop"}

    response = _request(args.socket, request)
    print(json.dumps(response, indent=2, sort_keys=True))
    return 0 if response.get("ok") else 1
