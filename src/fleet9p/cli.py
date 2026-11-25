"""Command line entry points for fleetd and fleetctl."""

from __future__ import annotations

import argparse
import json
import socket
import sys
from pathlib import Path
from typing import Any, Optional

from . import apps as appcatalog
from . import tilefile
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
    parser.add_argument("--namespace-host", default="127.0.0.1",
                        help="fleet 9P namespace address (tablet fleet.addr)")
    parser.add_argument("--namespace-port", type=int, default=5655,
                        help="fleet 9P namespace port (0 disables it)")
    parser.add_argument("--registry", default=None,
                        help="registry(4) to post services to (tcp!host!port)")
    parser.add_argument("--advertise", default=None,
                        help="host to post for routers on a wildcard address "
                             "(default: this host's name)")
    args = parser.parse_args(argv)

    if not args.manifest.exists():
        print(f"fleetd: missing manifest {args.manifest}", file=sys.stderr)
        print("Point --manifest at a pod file or a directory of pods,",
              file=sys.stderr)
        print("for example pods/payload.pod. A JSON manifest also works.\n",
              file=sys.stderr)
        print(SAMPLE, file=sys.stderr)
        return 1
    run_agent(args.manifest, args.socket, args.state, interval=args.interval,
              namespace_host=args.namespace_host,
              namespace_port=args.namespace_port,
              registry=args.registry, advertise=args.advertise)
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


def _app_add(args) -> int:
    source = Path(args.source).expanduser()
    pushed = None
    if source.is_file():
        dis = f"{args.dis_root.rstrip('/')}/{source.name}"
        if not args.no_push:
            pushed = appcatalog.push_dis(
                source, args.device, args.remote_dir, args.dis_root)
            dis = pushed
    else:
        # An installed Dis path or a native name such as ``files``.
        dis = args.source

    registry, text = appcatalog.read_registry(args.registry)
    try:
        text = appcatalog.add_app(
            text, args.name, dis, title=args.title or "",
            mode=args.mode, snap=args.snap or "",
            context=args.context or "", force=args.force)
    except appcatalog.AppError as exc:
        print(f"fleetctl app add: {exc}", file=sys.stderr)
        return 1
    appcatalog.write_registry(registry, text)
    print(f"app: {args.name} -> {dis}")
    print(f"registry: {registry}")
    if pushed:
        print(f"pushed: {pushed}")
    elif args.no_push and source.is_file():
        print("pushed: no (--no-push)")
    return 0


def _app_list(args) -> int:
    registry, text = appcatalog.read_registry(args.registry)
    records = appcatalog.parse_apps(text)
    if args.json:
        print(json.dumps({"registry": str(registry), "apps": records},
                         indent=2, sort_keys=True))
        return 0
    print(f"registry: {registry}")
    if not records:
        return 0
    print(f"{'NAME':20} {'MODE':8} {'DIS':34} TITLE")
    for record in records:
        print(f"{record.get('name', ''):20} "
              f"{record.get('mode', ''):8} "
              f"{record.get('dis', ''):34} "
              f"{record.get('title', '')}")
    return 0


def _app_remove(args) -> int:
    registry, text = appcatalog.read_registry(args.registry)
    text, removed = appcatalog.remove_app(text, args.name)
    if not removed:
        print(f"fleetctl app remove: no app named {args.name!r}",
              file=sys.stderr)
        return 1
    appcatalog.write_registry(registry, text)
    print(f"removed: {args.name}")
    print(f"registry: {registry}")
    return 0


def _app_command(args) -> int:
    if args.app_command == "add":
        return _app_add(args)
    if args.app_command == "list":
        return _app_list(args)
    if args.app_command == "remove":
        return _app_remove(args)
    print("fleetctl app: unknown command", file=sys.stderr)
    return 1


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
    apply = sub.add_parser("apply", help="apply a pod file and publish a tile")
    apply.add_argument("pod", type=Path)
    delete = sub.add_parser("delete", help="delete an agent-created pod")
    delete.add_argument("service")
    sub.add_parser("apps", help="print the fleet app registry")
    tile = sub.add_parser("tile", help="create, list or delete app tiles")
    tile_sub = tile.add_subparsers(dest="tile_command", required=True)
    create = tile_sub.add_parser("create", help="create a tile from content")
    create.add_argument("name")
    create.add_argument("--title")
    create.add_argument("--content", default="")
    create.add_argument("--file", action="append", default=[],
                        metavar="PATH=TEXT")
    create.add_argument("--context", default="")
    create.add_argument("--mode", default="service")
    create.add_argument("--dis", default="")
    create.add_argument("--replicas", type=int, default=1)
    create.add_argument("--ttl", type=int, default=0,
                        help="seconds before the tile removes itself")
    tile_apply = tile_sub.add_parser(
        "apply", help="apply a .tile file or directory")
    tile_apply.add_argument("path", type=Path)
    tile_new = tile_sub.add_parser(
        "new", help="write a starter .tile file")
    tile_new.add_argument("name")
    tile_new.add_argument("path", nargs="?", type=Path)
    tile_sub.add_parser("list", help="list tiles and their health")
    remove = tile_sub.add_parser("delete", help="delete a tile")
    remove.add_argument("name")

    app = sub.add_parser("app",
                         help="install/list/remove Dis app tiles")
    app_sub = app.add_subparsers(dest="app_command", required=True)
    app_add = app_sub.add_parser(
        "add", help="push a .dis and add its registry entry")
    app_add.add_argument("name")
    app_add.add_argument(
        "source",
        help="local .dis file, or an already-installed Dis path/name")
    app_add.add_argument("--title")
    app_add.add_argument("--mode", choices=("once", "service"),
                         default="once")
    app_add.add_argument("--snap")
    app_add.add_argument("--context")
    app_add.add_argument("--registry", type=Path, default=None,
                         help="app registry (default: FLEET_APPS or "
                              "~/Repo/harvey/util/fleet/apps)")
    app_add.add_argument("--device", help="adb serial")
    app_add.add_argument("--remote-dir", default="/data/local/tmp/inferno/dis/wada",
                         help="tablet host path for pushed .dis files")
    app_add.add_argument("--dis-root", default="/dis/wada",
                         help="Dis-visible directory for .dis files")
    app_add.add_argument("--no-push", action="store_true",
                         help="only write the registry entry")
    app_add.add_argument("--force", action="store_true",
                         help="replace an existing entry with this name")
    app_list = app_sub.add_parser("list", help="list installed app entries")
    app_list.add_argument("--registry", type=Path, default=None)
    app_list.add_argument("--json", action="store_true")
    app_remove = app_sub.add_parser("remove", help="remove an app entry")
    app_remove.add_argument("name")
    app_remove.add_argument("--registry", type=Path, default=None)

    autonomy = sub.add_parser("autonomy",
                              help="observe, suggest (gate), or execute")
    autonomy.add_argument("mode", nargs="?", default=None)
    sub.add_parser("pending", help="show the approval queue and audit log")
    approve = sub.add_parser("approve", help="apply the next pending change")
    approve.add_argument("id", nargs="?", default=None)
    abort = sub.add_parser("abort", help="discard the next pending change")
    abort.add_argument("id", nargs="?", default=None)
    sub.add_parser("stop", help="stop the daemon")

    args = parser.parse_args(argv)

    if args.command == "app":
        return _app_command(args)

    if args.command == "status":
        request = {"cmd": "status"}
    elif args.command == "scale":
        request = {"cmd": "scale", "service": args.service,
                   "replicas": args.replicas}
    elif args.command == "reload":
        request = {"cmd": "reload"}
    elif args.command == "restart":
        request = {"cmd": "restart", "service": args.service}
    elif args.command == "apply":
        if not args.pod.is_file():
            raise SystemExit(f"fleetctl: no pod file at {args.pod}")
        request = {"cmd": "apply", "name": args.pod.stem,
                   "text": args.pod.read_text()}
    elif args.command == "delete":
        request = {"cmd": "delete", "service": args.service}
    elif args.command == "apps":
        request = {"cmd": "apps"}
    elif args.command == "autonomy":
        request = {"cmd": "autonomy", "mode": args.mode}
    elif args.command == "pending":
        request = {"cmd": "pending"}
    elif args.command == "approve":
        request = {"cmd": "approve", "id": args.id}
    elif args.command == "abort":
        request = {"cmd": "abort", "id": args.id}
    elif args.command == "tile":
        if args.tile_command == "list":
            request = {"cmd": "tiles"}
        elif args.tile_command == "delete":
            request = {"cmd": "delete", "service": args.name}
        elif args.tile_command == "apply":
            try:
                tile = tilefile.parse_path(args.path)
            except tilefile.TileError as exc:
                raise SystemExit(f"fleetctl: {exc}") from exc
            request = tile.request()
        elif args.tile_command == "new":
            target = args.path
            if target is None:
                target = Path(args.name + ".tile")
            elif target.is_dir() or str(target).endswith("/"):
                target = target / (args.name + ".tile")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(tilefile.template(args.name))
            print(target)
            return 0
        else:
            files = {}
            for item in args.file:
                if "=" not in item:
                    raise SystemExit("fleetctl: --file needs PATH=TEXT")
                path, text = item.split("=", 1)
                files[path] = text
            request = {
                "cmd": "tile", "name": args.name, "title": args.title,
                "content": args.content, "files": files,
                "context": args.context, "mode": args.mode,
                "dis": args.dis, "replicas": args.replicas,
                "ttl_seconds": args.ttl,
            }
    else:
        request = {"cmd": "stop"}

    response = _request(args.socket, request)
    print(json.dumps(response, indent=2, sort_keys=True))
    return 0 if response.get("ok") else 1
