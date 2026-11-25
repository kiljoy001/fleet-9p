"""Declarative replica supervisor for the 9P fleet.

The daemon reconciles a small manifest: for each service it keeps N
replicas running, health-checks them, restarts failures, and exposes a
stable 9P endpoint through :mod:`fleet9p.router`.  ``fleetctl`` talks to
the daemon over a Unix socket.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import platform
import pwd
import shutil
import signal
import socket
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from py9p import Client, OREAD, OTRUNC, OWRITE
from py9p import RemoteError
from py9p.native import decode_dir

from . import podfile
from .namespace import FleetNamespace
from .registry import Poster, parse_dial
from .router import Backend, Router, RouterConfig

log = logging.getLogger("fleet9p.agent")


@dataclass
class HealthConfig:
    path: Optional[str] = None
    uname: str = ""
    aname: str = ""
    timeout: float = 2.0
    failures: int = 3


@dataclass
class NetworkConfig:
    bridge: str = "fleetbr0"
    host_ip: str = "10.0.0.1/24"
    guest_prefix: str = "10.0.0."
    guest_start: int = 2
    tap_prefix: str = "ft"


@dataclass
class ServiceConfig:
    name: str
    replicas: int
    base_port: int
    command: list[str] = field(default_factory=list)
    runtime: str = "process"
    emu_root: str = "/home/scott/Repo/purgatorio"
    emu_bin: Optional[str] = None
    dis: str = "/dis/payload.dis"
    dis_args: list[str] = field(default_factory=list)
    listen: str = "tcp!*!{port}"
    shell: str = "/dis/sh.dis"
    vm_bin: Optional[str] = None
    vm_smp: int = 1
    vm_kernel: str = "/tmp/9vm-inferno/ipc.elf"
    vm_image: str = "/tmp/9vm-inferno/root.img"
    vm_cmd: str = "bootargs=local!#9/0 nobootprompt=local console=0"
    vm_ram: int = 1024
    payload: Optional[str] = None
    guest_dis: str = "/n/host/payload.dis"
    guest_cmd: Optional[str] = None
    data: Optional[str] = None
    network: NetworkConfig = field(default_factory=NetworkConfig)
    network_auto: bool = True
    persistent: bool = False
    registry: bool = True
    registry_attrs: dict[str, str] = field(default_factory=dict)
    app: dict[str, Any] = field(default_factory=dict)
    listen_host: str = "127.0.0.1"
    listen_port: int = 0
    backend_host: str = "127.0.0.1"
    policy: str = "round-robin"
    msize: int = 8192
    workdir: Optional[str] = None
    env: dict[str, str] = field(default_factory=dict)
    health: HealthConfig = field(default_factory=HealthConfig)


@dataclass
class Replica:
    index: int
    port: int
    host: str = "127.0.0.1"
    tap: Optional[str] = None
    vm_root: Optional[Path] = None
    process: Optional[subprocess.Popen] = None
    healthy: bool = False
    failures: int = 0
    restarts: int = 0
    started: float = 0.0
    log_path: Optional[Path] = None
    log_file: Any = None


@dataclass
class Service:
    config: ServiceConfig
    replicas: dict[int, Replica] = field(default_factory=dict)
    router: Optional[Router] = None
    network_ready: bool = False


def _parse_manifest(path: Path, overlay: Optional[Path] = None
                    ) -> tuple[dict[str, Any], dict[str, ServiceConfig],
                               dict[str, Path]]:
    raw, sources = podfile.load_pods(path, allow_empty=path.is_dir())
    if overlay is not None and overlay != path and overlay.is_dir():
        extra, extra_sources = podfile.load_pods(overlay, allow_empty=True)
        for name, cfg in extra.get("services", {}).items():
            raw.setdefault("services", {})[name] = cfg
            sources[name] = extra_sources[name]
    services: dict[str, ServiceConfig] = {}
    for name, item in raw.get("services", {}).items():
        health = item.get("health", {})
        services[name] = ServiceConfig(
            name=name,
            replicas=int(item.get("replicas", 1)),
            base_port=int(item["base_port"]),
            command=[str(x) for x in item.get("command", [])],
            runtime=item.get("runtime", "process"),
            emu_root=item.get("emu_root", "/home/scott/Repo/purgatorio"),
            emu_bin=item.get("emu_bin"),
            dis=item.get("dis", "/dis/payload.dis"),
            dis_args=[str(x) for x in item.get("dis_args", [])],
            listen=item.get("listen", "tcp!*!{port}"),
            shell=item.get("shell", "/dis/sh.dis"),
            vm_bin=item.get("vm_bin"),
            vm_smp=int(item.get("vm_smp", 1)),
            vm_kernel=item.get("vm_kernel", "/tmp/9vm-inferno/ipc.elf"),
            vm_image=item.get("vm_image", "/tmp/9vm-inferno/root.img"),
            vm_cmd=item.get("vm_cmd",
                            "bootargs=local!#9/0 nobootprompt=local console=0"),
            vm_ram=int(item.get("vm_ram", 1024)),
            payload=item.get("payload"),
            guest_dis=item.get("guest_dis", "/n/host/payload.dis"),
            guest_cmd=item.get("guest_cmd"),
            data=item.get("data"),
            network_auto=bool(item["network_auto"])
            if "network_auto" in item else "network" not in item,
            persistent=bool(item.get("persistent", False)),
            registry=bool(item.get("registry", True)),
            registry_attrs={str(k): str(v) for k, v in
                            item.get("registry_attrs", {}).items()},
            app=dict(item.get("app", {})),
            network=NetworkConfig(
                bridge=item.get("network", {}).get("bridge", "fleetbr0"),
                host_ip=item.get("network", {}).get("host_ip", "10.0.0.1/24"),
                guest_prefix=item.get("network", {}).get(
                    "guest_prefix", "10.0.0."),
                guest_start=int(item.get("network", {}).get("guest_start", 2)),
                tap_prefix=item.get("network", {}).get("tap_prefix", "ft"),
            ),
            listen_host=item.get("listen_host", "127.0.0.1"),
            listen_port=int(item.get("listen_port", 0)),
            backend_host=item.get("backend_host", "127.0.0.1"),
            policy=item.get("policy", "round-robin"),
            msize=int(item.get("msize", 8192)),
            workdir=item.get("workdir"),
            env={str(k): str(v) for k, v in item.get("env", {}).items()},
            health=HealthConfig(
                path=health.get("path"),
                uname=health.get("uname", ""),
                aname=health.get("aname", ""),
                timeout=float(health.get("timeout", 2.0)),
                failures=int(health.get("failures", 3)),
            ),
        )
    return raw, services, sources


def _split_dirs(data: bytes) -> list:
    """Split a 9P directory read into whole stat entries."""
    entries = []
    pos = 0
    while pos + 2 <= len(data):
        size = int.from_bytes(data[pos:pos + 2], "little") + 2
        if size <= 2 or pos + size > len(data):
            break
        entries.append(decode_dir(data[pos:pos + size]))
        pos += size
    return entries


def _probe(backend_host: str, port: int, health: HealthConfig) -> bool:
    try:
        with Client.connect_tcp(backend_host, port,
                                timeout=health.timeout) as client:
            client.negotiate()
            client.attach(fid=0, uname=health.uname, aname=health.aname)
            if health.path:
                qids = client.walk(0, 1, health.path)
                if not qids:
                    return False
                client.open(1, int(OREAD))
                data = client.read(1, 4096)
                client.clunk(1)
                return bool(data)
            return True
    except Exception:
        return False



# ---- the 9vm runtime is host-architecture specific ---------------------

DEFAULT_VM_BIN = {
    "x86": "/home/scott/Repo/9vm/9vm",
    "arm64": "/home/scott/Repo/9vm/9vm-arm64",
}


def normalized_arch(machine: str | None = None) -> str:
    """Fold platform.machine() into the two runtimes we ship."""
    m = (machine or platform.machine()).lower()
    if m in ("aarch64", "arm64"):
        return "arm64"
    return "x86"


def image_arch(path: str) -> str:
    """Best-effort guest architecture of a boot image.

    Returns "arm64", "x86" or "unknown" (missing file, unrecognised
    bytes); callers only reject a *known* mismatch so an unusual image
    can still be tried.
    """
    try:
        with open(path, "rb") as f:
            head = f.read(64)
    except OSError:
        return "unknown"
    # ARM64 Linux-style Image: the magic sits at offset 0x38.
    if len(head) >= 60 and head[56:60] == b"ARM\x64":
        return "arm64"
    if head[:4] == b"\x7fELF" and len(head) >= 20:
        machine = int.from_bytes(head[18:20], "little")
        return {62: "x86", 3: "x86", 183: "arm64"}.get(machine, "unknown")
    return "unknown"


def vm_launch(config: ServiceConfig, arch: str, vm_root, port: int,
              tap: str | None = None, image=None) -> list[str]:
    """Command line for one replica of a runtime=9vm pod.

    The x86 runner boots the Inferno guest and gives it a tap device and
    a disk image.  The ARM64 runner boots the Harvey Image, exports the
    pod directory over virtio-9P and has no virtio-net yet, so the tap
    and the image are not part of its command line.
    """
    binary = config.vm_bin or DEFAULT_VM_BIN[arch]
    guest = image_arch(config.vm_kernel)
    if guest != "unknown" and guest != arch:
        raise ValueError(
            f"pod {config.name}: runtime=9vm on {arch} needs an {arch} "
            f"guest image, but {config.vm_kernel} looks like {guest}; "
            f"set vm.kernel to an image for this host")
    if arch == "arm64":
        return [
            binary, "-m", str(config.vm_ram),
            "-smp", str(config.vm_smp),
            "-r", str(vm_root),
            "-tag", "host9p",
            "-net-tap", tap,
            config.vm_kernel,
        ]
    return [
        binary, "-m", str(config.vm_ram), "-c", config.vm_cmd,
        "-disk", str(image),
        "-net-tap", tap,
        "-r", str(vm_root),
        config.vm_kernel,
    ]

class Agent:
    def __init__(self, manifest: Path, socket_path: Path, state_dir: Path,
                 interval: float = 2.0, restart_delay: float = 1.0,
                 namespace_host: str = "127.0.0.1",
                 namespace_port: int = 0,
                 registry: Optional[str] = None,
                 advertise: Optional[str] = None) -> None:
        self.manifest_path = manifest
        self.socket_path = socket_path
        self.state_dir = state_dir
        self.interval = interval
        self.restart_delay = restart_delay
        self.namespace_host = namespace_host
        self.namespace_port = namespace_port
        self.raw: dict[str, Any] = {}
        self.sources: dict[str, Path] = {}
        self.services: dict[str, Service] = {}
        self._slots: dict[str, int] = {}
        self._stop = asyncio.Event()
        self._health_task: Optional[asyncio.Task] = None
        self._expire_task: Optional[asyncio.Task] = None
        self._registry_task: Optional[asyncio.Task] = None
        if registry:
            parse_dial(registry)
        self.poster = Poster(registry) if registry else None
        self.advertise = advertise
        self._control: Optional[asyncio.AbstractServer] = None
        self._namespace: Optional[FleetNamespace] = None
        self._lock = asyncio.Lock()
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        # Fail closed: a fresh state directory must not let an agent
        # change tiles without approval.  state/autonomy overrides this.
        self.autonomy = "suggest"
        self.pending: dict[str, dict[str, Any]] = {}
        self._audit_lock = threading.Lock()

    def _reap_stale(self) -> None:
        """Kill 9vm children left behind by an interrupted daemon."""
        root = str(self.state_dir.resolve())
        for entry in Path("/proc").iterdir():
            if not entry.name.isdigit():
                continue
            try:
                raw = (entry / "cmdline").read_bytes()
            except OSError:
                continue
            args = [a.decode(errors="ignore") for a in raw.split(b"\0") if a]
            if not args or Path(args[0]).name != "9vm":
                continue
            if not any(a == root or a.startswith(root + os.sep)
                       for a in args):
                continue
            try:
                os.kill(int(entry.name), signal.SIGTERM)
                log.warning("reaped stale 9vm pid %s", entry.name)
            except OSError:
                pass

    async def start(self) -> None:
        self.loop = asyncio.get_running_loop()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self._load_control_state()
        self._reap_stale()
        self.raw, configs, self.sources = _parse_manifest(
            self.manifest_path, self._overlay())
        for name, config in configs.items():
            service = Service(config=config)
            service.router = Router(
                RouterConfig(
                    name=name,
                    host=config.listen_host,
                    port=config.listen_port,
                    policy=config.policy,
                    msize=config.msize,
                ),
                lambda s=service: self.backends(s),
            )
            await service.router.start()
            self.services[name] = service

        self._assign_slots()
        for service in self.services.values():
            await self.reconcile(service)

        self._health_task = asyncio.create_task(self._health_loop())
        self._expire_task = asyncio.create_task(self._expire_loop())
        if self.poster is not None:
            self._registry_task = asyncio.create_task(self._registry_loop())
        await self._start_control()
        self._start_namespace()

        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, self._stop.set)
            except (NotImplementedError, RuntimeError):
                pass
        log.info("ready: %s", self.socket_path)
        await self._stop.wait()
        await self.shutdown()

    async def shutdown(self) -> None:
        if self._namespace is not None:
            self._namespace.stop()
            self._namespace = None
        try:
            (self.state_dir / "fleet.addr").unlink()
        except FileNotFoundError:
            pass
        if self._control is not None:
            self._control.close()
            await self._control.wait_closed()
            self._control = None
        for task_name in ("_health_task", "_expire_task", "_registry_task"):
            task = getattr(self, task_name)
            if task is not None:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                setattr(self, task_name, None)
        if self.poster is not None:
            await asyncio.to_thread(self.poster.close)
        for service in self.services.values():
            for index in sorted(service.replicas):
                self._stop_replica(service, index)
            if service.router is not None:
                await service.router.stop()
        try:
            self.socket_path.unlink()
        except FileNotFoundError:
            pass

    def backends(self, service: Service) -> list[Backend]:
        out = []
        for index in sorted(service.replicas):
            replica = service.replicas[index]
            if replica.healthy:
                out.append(Backend(
                    host=replica.host,
                    port=replica.port,
                    index=index,
                    healthy=True,
                    restarts=replica.restarts,
                    pid=replica.process.pid if replica.process else None,
                    name=service.config.name,
                ))
        return out

    async def reconcile(self, service: Service) -> None:
        desired = max(0, service.config.replicas)
        # Start missing indices.
        for index in range(desired):
            if index not in service.replicas:
                self._start_replica(service, index)
        # Stop extras, highest first.
        for index in sorted(service.replicas, reverse=True):
            if index >= desired:
                self._stop_replica(service, index)
        log.info("%s: desired %d, running %d",
                 service.config.name, desired, len(service.replicas))

    def _command(self, service: Service, port: int, index: int) -> list[str]:
        config = service.config
        if config.runtime == "emu":
            root = config.emu_root
            emu = config.emu_bin or f"{root}/Linux/386/bin/emu-g"
            args = [a.replace("{index}", str(index))
                    for a in config.dis_args]
            block = config.dis + (" " + " ".join(args) if args else "")
            addr = config.listen.replace(
                "{port}", str(port)).replace("{index}", str(index))
            script = f"listen -A {addr} {{{block}}}"
            return [emu, "-r", root, config.shell, "-c", script]
        return [
            arg.replace("{port}", str(port)).replace("{index}", str(index))
            for arg in config.command
        ]

    def _assign_slots(self) -> None:
        for name in list(self._slots):
            if name not in self.services:
                del self._slots[name]
        for name in self.services:
            if name not in self._slots:
                used = set(self._slots.values())
                slot = 0
                while slot in used:
                    slot += 1
                self._slots[name] = slot

    def _ensure_network(self, service: Service) -> None:
        config = service.config.network
        if service.network_ready:
            return
        subprocess.run(["ip", "link", "set", "lo", "up"], check=False)
        result = subprocess.run(
            ["ip", "link", "show", config.bridge],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if result.returncode != 0:
            subprocess.run(
                ["ip", "link", "add", config.bridge, "type", "bridge"],
                check=True)
            subprocess.run(
                ["ip", "addr", "add", config.host_ip, "dev", config.bridge],
                check=True)
            subprocess.run(
                ["ip", "link", "set", config.bridge, "up"], check=True)
        service.network_ready = True

    def _start_vm(self, service: Service, index: int, port: int) -> None:
        config = service.config
        net = config.network
        arch = normalized_arch()
        arm = arch == "arm64"
        tap = None
        guest_ip = None
        image = None

        self._ensure_network(service)
        if config.network_auto:
            slot = self._slots.get(config.name, 0)
            tap = f"f{slot}x{index}"
            guest_ip = (f"{net.guest_prefix}"
                        f"{net.guest_start + slot * 32 + index}")
        else:
            tap = f"{net.tap_prefix}{index}"
            guest_ip = f"{net.guest_prefix}{net.guest_start + index}"
        subprocess.run(["ip", "link", "del", tap],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        subprocess.run(
            ["ip", "tuntap", "add", "dev", tap, "mode", "tap"], check=True)
        subprocess.run(
            ["ip", "link", "set", tap, "master", net.bridge], check=True)
        subprocess.run(["ip", "link", "set", tap, "up"], check=True)

        vm_root = self.state_dir / f"{config.name}-{index}-vm"
        vm_root.mkdir(parents=True, exist_ok=True)
        payload = Path(config.payload) if config.payload else None
        if payload is not None:
            (vm_root / "payload.dis").write_bytes(payload.read_bytes())
        if config.data:
            shutil.copytree(config.data, vm_root / "data",
                            dirs_exist_ok=True)

        if arm:
            # The ARM64 guest runs netexport: ip/mask configure the
            # interface, port and root are the 9P service it starts.
            root = "/mnt/host/data" if config.data else "/mnt/host"
            (vm_root / "net.conf").write_text(
                f"ip={guest_ip}\nmask=255.255.255.0\n"
                f"port={port}\nroot={root}\n")
        else:
            if config.guest_cmd:
                cmd = (config.guest_cmd.replace("{port}", str(port))
                       .replace("{index}", str(index)))
            else:
                cmd = (f"listen -A tcp!*!{port} "
                       f"{{{config.guest_dis} {index}}}")
            (vm_root / "net.conf").write_text(
                f"ip={guest_ip}\nmask=255.255.255.0\ncmd={cmd}\n")

        if not arm:
            if config.persistent:
                if config.replicas > 1:
                    log.warning("%s: persistent image with replicas > 1 is unsafe",
                                config.name)
                image = self.state_dir / f"{config.name}.img"
                if not image.exists():
                    shutil.copyfile(config.vm_image, image)
            else:
                image = vm_root / "root.img"
                shutil.copyfile(config.vm_image, image)

        command = vm_launch(config, arch, vm_root, port, tap, image)
        log_path = self.state_dir / f"{config.name}-{index}.log"
        log_file = open(log_path, "ab", buffering=0)
        process = subprocess.Popen(
            command, stdout=log_file, stderr=subprocess.STDOUT,
            start_new_session=True)
        old = service.replicas.get(index)
        restarts = old.restarts + 1 if old is not None else 0
        service.replicas[index] = Replica(
            index=index, port=port, host=guest_ip or "127.0.0.1", tap=tap,
            vm_root=vm_root, process=process, healthy=False,
            restarts=restarts, started=time.monotonic(),
            log_path=log_path, log_file=log_file)
        log.info("%s[%d]: 9vm/%s pid %d%s guest %s:%d",
                 config.name, index, arch, process.pid,
                 f" tap {tap}" if tap else "", guest_ip or "-", port)

    def _restart_replica(self, service: Service, index: int) -> None:
        old = service.replicas.get(index)
        restarts = old.restarts if old is not None else 0
        self._stop_replica(service, index)
        if index < service.config.replicas:
            self._start_replica(service, index)
            replica = service.replicas.get(index)
            if replica is not None:
                replica.restarts = restarts + 1

    def _start_replica(self, service: Service, index: int) -> None:
        config = service.config
        port = config.base_port + index
        if config.runtime == "9vm":
            self._start_vm(service, index, port)
            return
        command = self._command(service, port, index)
        env = os.environ.copy()
        env.update(config.env)
        log_path = self.state_dir / f"{config.name}-{index}.log"
        log_file = open(log_path, "ab", buffering=0)
        try:
            process = subprocess.Popen(
                command,
                cwd=config.workdir or None,
                env=env,
                stdout=log_file,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        except OSError:
            log_file.close()
            raise
        old = service.replicas.get(index)
        restarts = old.restarts + 1 if old is not None else 0
        service.replicas[index] = Replica(
            index=index,
            port=port,
            host=config.backend_host,
            process=process,
            healthy=False,
            restarts=restarts,
            started=time.monotonic(),
            log_path=log_path,
            log_file=log_file,
        )
        log.info("%s[%d]: pid %d on :%d",
                 config.name, index, process.pid, port)

    def _stop_replica(self, service: Service, index: int) -> None:
        replica = service.replicas.pop(index, None)
        if replica is None:
            return
        process = replica.process
        if process is not None and process.poll() is None:
            try:
                os.killpg(os.getpgid(process.pid), signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(os.getpgid(process.pid), signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait(timeout=3)
        if replica.tap is not None:
            subprocess.run(["ip", "link", "del", replica.tap],
                           stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL)
        if replica.log_file is not None:
            try:
                replica.log_file.close()
            except OSError:
                pass
        log.info("%s[%d]: stopped", service.config.name, index)

    async def _health_loop(self) -> None:
        while True:
            for service in list(self.services.values()):
                for index in sorted(list(service.replicas)):
                    replica = service.replicas.get(index)
                    if replica is None:
                        continue
                    process = replica.process
                    if process is None or process.poll() is not None:
                        code = process.returncode if process else None
                        replica.healthy = False
                        if (index < service.config.replicas and
                                time.monotonic() - replica.started >
                                self.restart_delay):
                            log.warning("%s[%d]: exited %s, restarting",
                                        service.config.name, index, code)
                            if replica.log_file is not None:
                                replica.log_file.close()
                            self._start_replica(service, index)
                        continue
                    was = replica.healthy
                    healthy = await asyncio.to_thread(
                        _probe, replica.host,
                        replica.port, service.config.health)
                    replica.healthy = healthy
                    if healthy:
                        replica.failures = 0
                    else:
                        replica.failures += 1
                        if (replica.failures >= service.config.health.failures
                                and index < service.config.replicas):
                            if (time.monotonic() - replica.started <
                                    self.restart_delay):
                                continue
                            log.warning(
                                "%s[%d]: %d failed health checks, restarting",
                                service.config.name, index, replica.failures)
                            self._restart_replica(service, index)
                            continue
                    if healthy != was:
                        log.info("%s[%d]: %s", service.config.name, index,
                                 "healthy" if healthy else "unhealthy")
            await asyncio.sleep(self.interval)

    async def _expire_loop(self) -> None:
        """Remove ephemeral tiles whose app.expires has passed."""
        while True:
            now = time.time()
            for service in list(self.services.values()):
                expires = service.config.app.get("expires")
                if not expires:
                    continue
                try:
                    deadline = int(expires)
                except (TypeError, ValueError):
                    continue
                if now < deadline:
                    continue
                name = service.config.name
                log.info("%s: tile expired", name)
                try:
                    await self.delete_pod(name)
                except (OSError, ValueError) as exc:
                    log.warning("%s: expire: %s", name, exc)
            await asyncio.sleep(max(1.0, self.interval))

    def registry_entries(self) -> dict[str, tuple[str, dict[str, str]]]:
        """The services the registry should list now: name -> (dial, attrs).

        A service is listed while its router has a healthy replica behind
        it.  The dial string names the router, the one stable endpoint;
        a router on a wildcard address is posted under --advertise.
        """
        out: dict[str, tuple[str, dict[str, str]]] = {}
        for name, service in self.services.items():
            config = service.config
            if not config.registry or service.router is None:
                continue
            if not self.backends(service):
                continue
            host = config.listen_host
            if host in ("", "0.0.0.0", "::", "*"):
                host = self.advertise or socket.gethostname()
            attrs = {"name": name, "type": "fileserver", "source": "local",
                     "runtime": config.runtime}
            attrs.update(config.registry_attrs)
            out[name] = (f"tcp!{host}!{service.router.port}", attrs)
        return out

    async def _registry_loop(self) -> None:
        """Keep the registry in step with the healthy services."""
        assert self.poster is not None
        while True:
            await asyncio.to_thread(self.poster.sync, self.registry_entries())
            await asyncio.sleep(self.interval)

    async def _start_control(self) -> None:
        try:
            self.socket_path.unlink()
        except FileNotFoundError:
            pass
        self.socket_path.parent.mkdir(parents=True, exist_ok=True)
        self._control = await asyncio.start_unix_server(
            self._handle_control, str(self.socket_path))
        os.chmod(self.socket_path, 0o600)

    async def _handle_control(self, reader: asyncio.StreamReader,
                              writer: asyncio.StreamWriter) -> None:
        try:
            line = await reader.readline()
            if not line:
                return
            request = json.loads(line)
            response = await self._dispatch(request)
            writer.write((json.dumps(response) + "\n").encode())
            await writer.drain()
        except Exception as exc:
            try:
                writer.write((json.dumps({"ok": False, "error": str(exc)})
                              + "\n").encode())
                await writer.drain()
            except Exception:
                pass
        finally:
            writer.close()

    async def _dispatch(self, request: dict[str, Any]) -> dict[str, Any]:
        command = request.get("cmd")
        if command == "status":
            return {"ok": True, "services": self.status()}
        if command == "scale":
            name = request["service"]
            replicas = int(request["replicas"])
            service = self.services.get(name)
            if service is None:
                return {"ok": False, "error": f"unknown service {name}"}
            async with self._lock:
                service.config.replicas = max(0, replicas)
                self._save_manifest()
                await self.reconcile(service)
            return {"ok": True, "service": self._service_status(service)}
        if command == "reload":
            async with self._lock:
                await self._reload()
            return {"ok": True, "services": self.status()}
        if command == "restart":
            name = request["service"]
            service = self.services.get(name)
            if service is None:
                return {"ok": False, "error": f"unknown service {name}"}
            async with self._lock:
                for index in sorted(list(service.replicas)):
                    self._restart_replica(service, index)
            return {"ok": True, "service": self._service_status(service)}
        if command == "apply":
            name = request.get("name") or ""
            text = request.get("text") or ""
            if not name:
                try:
                    parsed = podfile.parse_text(text)
                except ValueError as exc:
                    return {"ok": False, "error": str(exc)}
                if len(parsed.get("services", {})) != 1:
                    return {"ok": False,
                            "error": "apply needs exactly one pod"}
                name = next(iter(parsed["services"]))
            try:
                service = await self.apply_pod(name, text)
            except (OSError, ValueError) as exc:
                return {"ok": False, "error": str(exc)}
            return {"ok": True, "service": self._service_status(service)}
        if command in ("delete", "tile"):
            try:
                return await self._route_change(request)
            except (OSError, ValueError) as exc:
                return {"ok": False, "error": str(exc)}
        if command == "autonomy":
            if request.get("mode") is None:
                return {"ok": True, "autonomy": self.autonomy}
            try:
                mode = self.set_autonomy(str(request["mode"]))
            except ValueError as exc:
                return {"ok": False, "error": str(exc)}
            return {"ok": True, "autonomy": mode}
        if command == "pending":
            return {"ok": True, "pending": self.pending_list(),
                    "text": self.pending_text(),
                    "audit": self.audit_text()}
        if command == "approve":
            try:
                return await self.approve(request.get("id"))
            except (OSError, ValueError) as exc:
                return {"ok": False, "error": str(exc)}
        if command == "abort":
            try:
                return await self.abort(request.get("id"))
            except (OSError, ValueError) as exc:
                return {"ok": False, "error": str(exc)}
        if command == "apps":
            return {"ok": True, "apps": self.apps_document(),
                    "namespace": self.namespace_endpoint()}
        if command == "tiles":
            return {"ok": True, "tiles": self.tiles()}
        if command == "pod":
            name = str(request.get("name") or "")
            try:
                return {"ok": True, "name": name,
                        "text": self.pod_text(name).decode(errors="replace")}
            except (OSError, ValueError) as exc:
                return {"ok": False, "error": str(exc)}
        if command == "stop":
            self._stop.set()
            return {"ok": True}
        return {"ok": False, "error": f"unknown command {command!r}"}

    def status(self) -> dict[str, Any]:
        return {name: self._service_status(service)
                for name, service in self.services.items()}

    def _service_status(self, service: Service) -> dict[str, Any]:
        out = {
            "desired": service.config.replicas,
            "runtime": service.config.runtime,
            "base_port": service.config.base_port,
            "listen": f"{service.config.listen_host}:"
                      f"{service.router.port if service.router else 0}",
            "policy": service.config.policy,
            "replicas": [
                {
                    "index": index,
                    "port": replica.port,
                    "host": replica.host,
                    "pid": replica.process.pid if replica.process else None,
                    "healthy": replica.healthy,
                    "failures": replica.failures,
                    "restarts": replica.restarts,
                }
                for index, replica in sorted(service.replicas.items())
            ],
        }
        if service.config.app:
            out["app"] = dict(service.config.app)
        if self.poster is not None:
            posted = self.poster.posted.get(service.config.name)
            out["registered"] = posted.dial if posted else None
        return out

    def _overlay(self) -> Path:
        """Where agent-created pods live.

        A directory manifest is itself the overlay, so a created pod is
        an ordinary ``<name>.pod`` next to the declared ones.  A single
        JSON or pod file uses ``state/pods`` so the base file stays
        declarative.
        """
        if self.manifest_path.is_dir():
            return self.manifest_path
        return self.state_dir / "pods"

    # ---- approval gate ----

    AUTONOMY_MODES = ("observe", "suggest", "execute")

    def _load_control_state(self) -> None:
        try:
            value = (self.state_dir / "autonomy").read_text().strip()
        except OSError:
            value = ""
        if value in self.AUTONOMY_MODES:
            self.autonomy = value
        pending = self.state_dir / "pending"
        if not pending.is_dir():
            return
        for file in sorted(pending.glob("*.json")):
            try:
                record = json.loads(file.read_text())
            except (OSError, ValueError):
                continue
            if (isinstance(record, dict) and record.get("id") and
                    record.get("request")):
                self.pending[str(record["id"])] = record

    def set_autonomy(self, value: str) -> str:
        mode = value.strip().splitlines()[0].strip() if value.strip() else ""
        if mode not in self.AUTONOMY_MODES:
            raise ValueError(
                f"autonomy must be one of {', '.join(self.AUTONOMY_MODES)}")
        self.autonomy = mode
        podfile.write_atomic(self.state_dir / "autonomy", mode + "\n")
        self._audit("autonomy", None, mode)
        return mode

    def _audit(self, decision: str, record: Optional[dict] = None,
               summary: Optional[str] = None) -> None:
        if summary is None:
            summary = (record or {}).get("summary", "")
        line = f"{int(time.time())} {decision} {summary}\n"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        with self._audit_lock:
            with open(self.state_dir / "audit.log", "a") as out:
                out.write(line)

    def audit_text(self, limit: int = 50) -> str:
        try:
            lines = (self.state_dir / "audit.log").read_text().splitlines()
        except OSError:
            return ""
        lines = lines[-limit:]
        return "\n".join(lines) + ("\n" if lines else "")

    def _pending_file(self, pid: str) -> Path:
        return self.state_dir / "pending" / f"{pid}.json"

    def _summary(self, request: dict[str, Any]) -> str:
        if request.get("cmd") == "delete":
            return f"delete tile {request.get('service', '?')}"
        name = request.get("name", "?")
        title = request.get("title") or name
        return f"create tile {name}: {title}"

    def _store_pending(self, request: dict[str, Any]) -> dict[str, Any]:
        pid = uuid.uuid4().hex[:12]
        record = {
            "id": pid,
            "created": time.time(),
            "kind": request.get("cmd", ""),
            "summary": self._summary(request),
            "request": request,
        }
        directory = self.state_dir / "pending"
        directory.mkdir(parents=True, exist_ok=True)
        podfile.write_atomic(self._pending_file(pid),
                             json.dumps(record, indent=2) + "\n")
        self.pending[pid] = record
        return record

    def _oldest_pending(self) -> Optional[dict[str, Any]]:
        if not self.pending:
            return None
        return min(self.pending.values(),
                   key=lambda r: (r.get("created", 0.0), r.get("id", "")))

    def _find_pending(self, pid: Optional[str] = None) -> dict[str, Any]:
        if pid:
            record = self.pending.get(pid)
            if record is None:
                raise ValueError(f"unknown pending change {pid}")
            return record
        record = self._oldest_pending()
        if record is None:
            raise ValueError("no pending change")
        return record

    def _drop_pending(self, pid: str) -> None:
        self.pending.pop(pid, None)
        try:
            self._pending_file(pid).unlink()
        except FileNotFoundError:
            pass

    def pending_list(self) -> list[dict[str, Any]]:
        return [dict(record) for record in
                sorted(self.pending.values(),
                       key=lambda r: (r.get("created", 0.0), r.get("id", "")))]

    def pending_text(self) -> str:
        record = self._oldest_pending()
        lines = ["schema=pending", ""]
        if record is not None:
            request = record.get("request", {})
            lines += [
                f"id={record['id']}",
                f"kind={record.get('kind', '')}",
                f"summary={record.get('summary', '')}",
            ]
            if request.get("cmd") == "delete":
                lines += ["action=delete",
                          f"name={request.get('service', '')}"]
            else:
                lines += ["action=create",
                          f"name={request.get('name', '')}",
                          f"title={request.get('title') or request.get('name', '')}"]
                content = (request.get("content") or "").strip()
                if content:
                    lines.append(f"detail={content.splitlines()[0][:120]}")
        lines.append("")
        return "\n".join(lines) + "\n"

    async def _apply_request(self, request: dict[str, Any]) -> dict[str, Any]:
        command = request.get("cmd")
        if command == "delete":
            name = request["service"]
            await self.delete_pod(name)
            return {"deleted": name}
        if command == "tile":
            service = await self.create_tile(
                name=request.get("name") or "",
                title=request.get("title"),
                content=request.get("content") or "",
                files=request.get("files") or {},
                context=request.get("context") or "",
                mode=request.get("mode") or "service",
                dis=request.get("dis") or "",
                replicas=int(request.get("replicas", 1)),
                ttl_seconds=int(request.get("ttl_seconds", 0)))
            return {"service": self._service_status(service)}
        raise ValueError(f"unknown change {command!r}")

    async def _route_change(self, request: dict[str, Any]) -> dict[str, Any]:
        summary = self._summary(request)
        if self.autonomy == "execute":
            result = await self._apply_request(request)
            self._audit("executed", None, summary)
            return {"ok": True, "applied": True, **result,
                    "tiles": self.tiles()}
        if self.autonomy == "observe":
            self._audit("observed", None, summary)
            return {"ok": True, "observed": True, "summary": summary,
                    "tiles": self.tiles()}
        record = self._store_pending(request)
        self._audit("proposed", record)
        return {"ok": True, "pending": record, "tiles": self.tiles()}

    async def approve(self, pid: Optional[str] = None) -> dict[str, Any]:
        record = self._find_pending(pid)
        result = await self._apply_request(record["request"])
        self._drop_pending(record["id"])
        self._audit("approved", record)
        return {"ok": True, "approved": record["id"], **result,
                "tiles": self.tiles()}

    async def abort(self, pid: Optional[str] = None) -> dict[str, Any]:
        record = self._find_pending(pid)
        self._drop_pending(record["id"])
        self._audit("aborted", record)
        return {"ok": True, "aborted": record["id"], "tiles": self.tiles()}

    def namespace_endpoint(self) -> str:
        if self._namespace is None:
            return ""
        return f"{self.namespace_host}:{self._namespace.port}"

    def _start_namespace(self) -> None:
        if self.namespace_port <= 0:
            return
        self._namespace = FleetNamespace(
            self, host=self.namespace_host, port=self.namespace_port)
        self._namespace.start()
        (self.state_dir / "fleet.addr").write_text(
            f"tcp!{self.namespace_host}!{self._namespace.port}\n")
        log.info("namespace: tcp!%s!%d", self.namespace_host,
                 self._namespace.port)

    def _submit(self, coro, timeout: float = 60.0):
        if self.loop is None:
            raise RuntimeError("agent is not running")
        future = asyncio.run_coroutine_threadsafe(coro, self.loop)
        return future.result(timeout)

    # ---- namespace API (called from the 9P server thread) ----

    def service_names(self) -> list[str]:
        return sorted(self.services)

    def service_ready(self, name: str) -> bool:
        service = self.services.get(name)
        return (service is not None and
                any(replica.healthy for replica in service.replicas.values()))

    def pod_names(self) -> list[str]:
        return sorted(self.services)

    def pod_text(self, name: str) -> bytes:
        source = self.sources.get(name)
        if source is None or not source.is_file():
            service = self.services.get(name)
            if service is None:
                raise ValueError(f"unknown pod {name}")
            return self._pod_from_config(service.config).encode()
        return source.read_text().encode()

    def app_names(self) -> list[str]:
        return [name for name, service in sorted(self.services.items())
                if self._tile(service)]

    def apps_document(self) -> str:
        lines = ["schema=app", ""]
        for name, service in sorted(self.services.items()):
            tile = self._tile(service)
            if tile is None:
                continue
            lines.append(f"name={name}")
            lines.append(f"title={tile['title']}")
            lines.append(f"dis={tile['dis']}")
            lines.append(f"mode={tile['mode']}")
            if tile["snap"]:
                lines.append(f"snap={tile['snap']}")
            if tile["context"]:
                lines.append(f"context={tile['context']}")
            lines.append("")
        return "\n".join(lines) + "\n"

    def _tile(self, service: Service) -> Optional[dict[str, str]]:
        app = service.config.app or {}
        if not (app.get("title") or app.get("dis")):
            return None
        name = service.config.name
        return {
            "title": app.get("title") or name.capitalize(),
            "dis": app.get("dis") or name,
            "mode": app.get("mode") or "service",
            "snap": app.get("snap") or f"fleet/{name}.status",
            "context": app.get("context") or "",
        }

    def status_text(self) -> str:
        apps = self.app_names()
        replicas = sum(len(s.replicas) for s in self.services.values())
        healthy = sum(1 for s in self.services.values()
                      for r in s.replicas.values() if r.healthy)
        head = (f"fleet up · {len(apps)} apps · "
                f"{healthy}/{replicas} replicas")
        out = [head, ""]
        for name, service in sorted(self.services.items()):
            tile = self._tile(service)
            label = tile["title"] if tile else name
            out.append(f"{name}\t{label}\t"
                       f"{service.config.replicas} desired\t"
                       f"{sum(1 for r in service.replicas.values() if r.healthy)}"
                       f" healthy")
        return "\n".join(out) + "\n"

    def control_text(self, text: str) -> str:
        results: list[str] = []
        for line in text.splitlines():
            parts = line.split()
            if not parts or parts[0].startswith("#"):
                continue
            command = parts[0]
            try:
                if command == "scale" and len(parts) >= 3:
                    request = {"cmd": "scale", "service": parts[1],
                               "replicas": int(parts[2])}
                elif command == "restart" and len(parts) >= 2:
                    request = {"cmd": "restart", "service": parts[1]}
                elif command == "delete" and len(parts) >= 2:
                    request = {"cmd": "delete", "service": parts[1]}
                elif command == "reload":
                    request = {"cmd": "reload"}
                else:
                    results.append(f"error: {line}: unknown command")
                    continue
            except ValueError:
                results.append(f"error: {line}: bad number")
                continue
            response = self._submit(self._dispatch(request))
            results.append(f"{line}: " +
                           ("ok" if response.get("ok") else
                            f"error: {response.get('error')}"))
        return "\n".join(results) + ("\n" if results else "")

    def _pod_from_config(self, config: ServiceConfig) -> str:
        lines = [
            "schema=fleet", "kind=pod", f"name={config.name}",
            f"replicas={config.replicas}", f"runtime={config.runtime}",
            f"base_port={config.base_port}",
            f"listen_host={config.listen_host}",
            f"listen_port={config.listen_port}",
            f"policy={config.policy}",
        ]
        if config.payload:
            lines.append(f"payload={config.payload}")
        if config.guest_cmd:
            lines.append(f"guest_cmd={config.guest_cmd}")
        if config.data:
            lines.append(f"data={config.data}")
        if config.persistent:
            lines.append("persistent=true")
        if not config.registry:
            lines.append("registry=off")
        for key, value in sorted(config.registry_attrs.items()):
            lines.append(f"registry.{key}={value}")
        for key, value in sorted((config.app or {}).items()):
            if value:
                lines.append(f"app.{key}={value}")
        return "\n".join(lines) + "\n"

    def _safe_name(self, name: str) -> str:
        if not name or any(c not in
                           "abcdefghijklmnopqrstuvwxyz"
                           "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-"
                           for c in name):
            raise ValueError(f"invalid pod name {name!r}")
        return name

    def _free_base(self) -> int:
        used: set[int] = set()
        for service in self.services.values():
            for index in range(max(1, service.config.replicas)):
                used.add(service.config.base_port + index)
        for base in range(5800, 6800, 10):
            if all(base + index not in used for index in range(16)):
                return base
        raise ValueError("no free base port")

    def _prepare_pod(self, name: str, text: str) -> str:
        self._safe_name(name)
        keys = set()
        for line in text.splitlines():
            stripped = line.strip()
            if stripped and not stripped.startswith("#") and "=" in stripped:
                keys.add(stripped.split("=", 1)[0].strip())
        if "name" not in keys:
            text = f"name={name}\n" + text
        if "base_port" not in keys and "port.base" not in keys:
            text = text.rstrip() + f"\nbase_port={self._free_base()}\n"
        parsed = podfile.parse_text(text)
        names = set(parsed.get("services", {}))
        if names != {name}:
            raise ValueError(
                f"pod declares {sorted(names)}, expected {name!r}")
        return text if text.endswith("\n") else text + "\n"

    async def apply_pod(self, name: str, text: str) -> Service:
        prepared = self._prepare_pod(name, text)
        overlay = self._overlay()
        overlay.mkdir(parents=True, exist_ok=True)
        target = overlay / f"{name}.pod"
        podfile.write_atomic(target, prepared)
        async with self._lock:
            await self._reload()
        service = self.services.get(name)
        if service is None:
            raise ValueError(f"{name} did not load")
        log.info("%s: applied from %s", name, target)
        return service

    async def delete_pod(self, name: str) -> None:
        service = self.services.get(name)
        if service is None:
            raise ValueError(f"unknown pod {name}")
        source = self.sources.get(name)
        overlay = self._overlay()
        if (source is None or
                source.resolve().parent != overlay.resolve()):
            where = source if source is not None else "the base manifest"
            raise ValueError(
                f"{name} is declared in {where}, not created by an agent")
        managed = service.config.app.get("managed") == "tile"
        data = service.config.data
        source.unlink(missing_ok=True)
        async with self._lock:
            await self._reload()
        if managed and data:
            expected = (self.state_dir / "tiles" / name / "data").resolve()
            try:
                actual = Path(data).resolve()
            except OSError:
                actual = None
            if actual == expected:
                shutil.rmtree(expected.parent, ignore_errors=True)
        log.info("%s: deleted (%s)", name, source)

    def _safe_relpath(self, path: str) -> Path:
        rel = Path(path)
        if rel.is_absolute() or not rel.parts or ".." in rel.parts:
            raise ValueError(f"invalid tile path {path!r}")
        return rel

    async def create_tile(self, name: str, title: Optional[str] = None,
                          content: str = "",
                          files: Optional[dict[str, str]] = None,
                          context: str = "", mode: str = "service",
                          dis: str = "", replicas: int = 1,
                          ttl_seconds: int = 0) -> Service:
        """Create a complete app tile from content, not from pod syntax.

        This is the LLM-facing operation: give it a name, a title, and
        either text/files (a read-only data app) or a Dis path (a
        launcher).  It writes the tree and the pod, then reconciles.
        """
        self._safe_name(name)
        clean_title = (title or name.replace("-", " ").replace("_", " "))
        clean_title = clean_title.replace("\n", " ").strip()[:48]
        clean_title = clean_title[:1].upper() + clean_title[1:]
        content = content or ""
        files = {str(k): str(v) for k, v in (files or {}).items()}
        for rel in files:
            self._safe_relpath(rel)
        if len(content) + sum(len(value) for value in files.values()) > (1 << 20):
            raise ValueError("tile content is larger than 1 MiB")

        try:
            ttl = max(0, int(ttl_seconds or 0))
        except (TypeError, ValueError):
            raise ValueError("ttl_seconds must be an integer")
        expires = str(int(time.time()) + ttl) if ttl else None

        replicas = max(0, int(replicas))
        launcher = mode in ("once", "launcher") or replicas == 0
        if launcher:
            lines = [
                "schema=fleet", "kind=pod", f"name={name}", "replicas=0",
                f"app.title={clean_title}",
                f"app.dis={dis or name}",
                "app.mode=once",
                "app.managed=tile",
            ]
            if context:
                lines.append(f"app.context={context}")
            if expires:
                lines.append(f"app.expires={expires}")
            return await self.apply_pod(name, "\n".join(lines) + "\n")

        root = self.state_dir / "tiles" / name / "data"
        shutil.rmtree(root.parent, ignore_errors=True)
        appdir = root / name
        appdir.mkdir(parents=True, exist_ok=True)
        status = "ready"
        for line in content.splitlines():
            if line.strip():
                status = line.strip()[:80]
                break
        (appdir / "status").write_text(status + "\n")
        (appdir / "index").write_text(
            content if content.endswith("\n") or not content else content + "\n")
        for rel, text in files.items():
            target = appdir / self._safe_relpath(rel)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text)

        # A data tile is a host 9P server over a loopback socket, not
        # a TAP-backed 9vm.  That keeps tile creation rootless: no
        # CAP_NET_ADMIN, no bridge, and the tablet still mounts the same
        # router endpoint.
        u9fs = shutil.which("u9fs") or "/usr/local/bin/u9fs"
        socat = shutil.which("socat") or "/usr/bin/socat"
        user = pwd.getpwuid(os.getuid()).pw_name
        command = (f"{socat} TCP4-LISTEN:{{port}},bind=127.0.0.1,"
                   f"reuseaddr,fork \"EXEC:{u9fs} -a none -m 65536 "
                   f"-u {user} {root}\"")
        lines = [
            "schema=fleet",
            "kind=pod",
            f"name={name}",
            f"replicas={replicas}",
            "runtime=process",
            "listen_host=0.0.0.0",
            f"command={command}",
            f"app.title={clean_title}",
            f"app.snap=fleet/{name}/status",
            "app.managed=tile",
        ]
        if context:
            lines.append(f"app.context={context}")
        if expires:
            lines.append(f"app.expires={expires}")
        lines += [
            f"health.path={name}/status",
            "health.timeout=8",
            "health.failures=3",
        ]
        return await self.apply_pod(name, "\n".join(lines) + "\n")

    def tiles(self) -> list[dict[str, Any]]:
        out = []
        for name, service in sorted(self.services.items()):
            tile = self._tile(service)
            if tile is None:
                continue
            replicas = list(service.replicas.values())
            out.append({
                "name": name,
                "title": tile["title"],
                "mode": tile["mode"],
                "context": tile["context"],
                "snap": tile["snap"],
                "desired": service.config.replicas,
                "healthy": sum(1 for replica in replicas if replica.healthy),
                "expires": service.config.app.get("expires"),
                "managed": service.config.app.get("managed") or "",
            })
        return out

    # ---- read/write proxies for the merged namespace ----

    def _endpoint(self, name: str) -> tuple[str, int]:
        service = self.services.get(name)
        if service is None or service.router is None:
            raise ValueError(f"unknown service {name}")
        return service.config.backend_host, service.router.port

    def _connect(self, name: str) -> Client:
        host, port = self._endpoint(name)
        client = Client.connect_tcp(host, port, timeout=5)
        client.negotiate()
        client.attach(fid=0)
        return client

    def proxy_list(self, name: str, path: str) -> list:
        client = self._connect(name)
        try:
            target = 0
            if path:
                client.walk(0, 1, path)
                target = 1
            client.open(target, int(OREAD))
            data = b""
            offset = 0
            while True:
                chunk = client.read(target, None, offset)
                if not chunk:
                    break
                data += chunk
                offset += len(chunk)
            client.clunk(target)
        finally:
            client.close()
        return _split_dirs(data)

    def proxy_read(self, name: str, path: str) -> bytes:
        client = self._connect(name)
        try:
            target = 0
            if path:
                client.walk(0, 1, path)
                target = 1
            client.open(target, int(OREAD))
            data = b""
            offset = 0
            while True:
                chunk = client.read(target, None, offset)
                if not chunk:
                    break
                data += chunk
                offset += len(chunk)
            client.clunk(target)
            return data
        finally:
            client.close()

    def proxy_write(self, name: str, path: str, data: bytes) -> None:
        client = self._connect(name)
        try:
            client.walk(0, 1, path)
            client.open(1, int(OWRITE) | int(OTRUNC))
            limit = max(1, client.msize - 24)
            offset = 0
            while offset < len(data):
                offset += client.write(
                    1, data[offset:offset + limit], offset)
            client.clunk(1)
        finally:
            client.close()

    def proxy_create(self, name: str, directory: str, leaf: str,
                     perm: int, mode: int) -> None:
        client = self._connect(name)
        try:
            target = 0
            if directory:
                client.walk(0, 1, directory)
                target = 1
            client.create(target, leaf, perm, mode | int(OWRITE))
            client.clunk(target)
        finally:
            client.close()

    def proxy_remove(self, name: str, path: str) -> None:
        client = self._connect(name)
        try:
            client.walk(0, 1, path)
            client.remove(1)
        finally:
            client.close()

    def _save_manifest(self) -> None:
        if self.manifest_path.suffix != ".json":
            texts: dict[Path, str] = {}
            for name, service in self.services.items():
                source = self.sources.get(name)
                if source is None or source.suffix == ".json":
                    continue
                text = texts.get(source, source.read_text())
                texts[source] = podfile.set_replicas(
                    text, name, service.config.replicas)
            for source, text in texts.items():
                podfile.write_atomic(source, text)
            return

        for name, service in self.services.items():
            self.raw.setdefault("services", {}).setdefault(name, {})[
                "replicas"] = service.config.replicas
        tmp = self.manifest_path.with_name(self.manifest_path.name + ".tmp")
        tmp.write_text(json.dumps(self.raw, indent=2) + "\n")
        os.replace(tmp, self.manifest_path)

    async def _reload(self) -> None:
        raw, configs, sources = _parse_manifest(
            self.manifest_path, self._overlay())
        for name in list(self.services):
            if name in configs:
                continue
            service = self.services.pop(name)
            for index in sorted(service.replicas):
                self._stop_replica(service, index)
            if service.router is not None:
                await service.router.stop()
            log.info("%s: removed", name)

        changed: list[Service] = []
        for name, cfg in configs.items():
            service = self.services.get(name)
            if service is None:
                service = Service(config=cfg)
                service.router = Router(
                    RouterConfig(
                        name=name,
                        host=cfg.listen_host,
                        port=cfg.listen_port,
                        policy=cfg.policy,
                        msize=cfg.msize,
                    ),
                    lambda s=service: self.backends(s),
                )
                await service.router.start()
                self.services[name] = service
            else:
                old = service.config
                if (old.listen_host, old.listen_port, old.policy, old.msize) != (
                        cfg.listen_host, cfg.listen_port, cfg.policy, cfg.msize):
                    if service.router is not None:
                        await service.router.stop()
                    service.router = Router(
                        RouterConfig(
                            name=name,
                            host=cfg.listen_host,
                            port=cfg.listen_port,
                            policy=cfg.policy,
                            msize=cfg.msize,
                        ),
                        lambda s=service: self.backends(s),
                    )
                    await service.router.start()
                service.config = cfg
                service.network_ready = False
            changed.append(service)
        # Assign network slots before starting anything: a pod created at
        # runtime must not inherit slot 0 (and its tap/address) from the
        # first service just because it was not in self._slots yet.
        self._assign_slots()
        # Publish the loaded pod sources before reconciling.  A replica
        # that fails to start must not leave the daemon believing the
        # pod came from the base manifest; otherwise a failed create
        # cannot be deleted through the API.
        self.raw = raw
        self.sources = sources
        if self._namespace is not None:
            self._namespace.invalidate()
        for service in changed:
            await self.reconcile(service)


def run(manifest: Path, socket_path: Path, state_dir: Path,
        interval: float = 2.0, namespace_host: str = "127.0.0.1",
        namespace_port: int = 0, registry: Optional[str] = None,
        advertise: Optional[str] = None) -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    agent = Agent(manifest, socket_path, state_dir, interval=interval,
                  namespace_host=namespace_host,
                  namespace_port=namespace_port,
                  registry=registry, advertise=advertise)
    try:
        asyncio.run(agent.start())
    except KeyboardInterrupt:
        pass
