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
import signal
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from py9p import Client, OREAD
from py9p import RemoteError

from .router import Backend, Router, RouterConfig

log = logging.getLogger("fleet9p.agent")


@dataclass
class HealthConfig:
    path: Optional[str] = None
    uname: str = ""
    aname: str = ""
    timeout: float = 2.0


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
    process: Optional[subprocess.Popen] = None
    healthy: bool = False
    restarts: int = 0
    started: float = 0.0
    log_path: Optional[Path] = None
    log_file: Any = None


@dataclass
class Service:
    config: ServiceConfig
    replicas: dict[int, Replica] = field(default_factory=dict)
    router: Optional[Router] = None


def _parse_manifest(path: Path) -> tuple[dict[str, Any], dict[str, ServiceConfig]]:
    raw = json.loads(path.read_text())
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
            ),
        )
    return raw, services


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


class Agent:
    def __init__(self, manifest: Path, socket_path: Path, state_dir: Path,
                 interval: float = 2.0, restart_delay: float = 1.0) -> None:
        self.manifest_path = manifest
        self.socket_path = socket_path
        self.state_dir = state_dir
        self.interval = interval
        self.restart_delay = restart_delay
        self.raw: dict[str, Any] = {}
        self.services: dict[str, Service] = {}
        self._stop = asyncio.Event()
        self._health_task: Optional[asyncio.Task] = None
        self._control: Optional[asyncio.AbstractServer] = None
        self._lock = asyncio.Lock()

    async def start(self) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.raw, configs = _parse_manifest(self.manifest_path)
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

        for service in self.services.values():
            await self.reconcile(service)

        self._health_task = asyncio.create_task(self._health_loop())
        await self._start_control()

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
        if self._control is not None:
            self._control.close()
            await self._control.wait_closed()
            self._control = None
        if self._health_task is not None:
            self._health_task.cancel()
            try:
                await self._health_task
            except asyncio.CancelledError:
                pass
            self._health_task = None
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
                    host=service.config.backend_host,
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

    def _start_replica(self, service: Service, index: int) -> None:
        config = service.config
        port = config.base_port + index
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
                        _probe, service.config.backend_host,
                        replica.port, service.config.health)
                    replica.healthy = healthy
                    if healthy != was:
                        log.info("%s[%d]: %s", service.config.name, index,
                                 "healthy" if healthy else "unhealthy")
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
        if command == "stop":
            self._stop.set()
            return {"ok": True}
        return {"ok": False, "error": f"unknown command {command!r}"}

    def status(self) -> dict[str, Any]:
        return {name: self._service_status(service)
                for name, service in self.services.items()}

    def _service_status(self, service: Service) -> dict[str, Any]:
        return {
            "desired": service.config.replicas,
            "listen": f"{service.config.listen_host}:"
                      f"{service.router.port if service.router else 0}",
            "policy": service.config.policy,
            "replicas": [
                {
                    "index": index,
                    "port": replica.port,
                    "pid": replica.process.pid if replica.process else None,
                    "healthy": replica.healthy,
                    "restarts": replica.restarts,
                }
                for index, replica in sorted(service.replicas.items())
            ],
        }

    def _save_manifest(self) -> None:
        for name, service in self.services.items():
            self.raw.setdefault("services", {}).setdefault(name, {})[
                "replicas"] = service.config.replicas
        tmp = self.manifest_path.with_name(self.manifest_path.name + ".tmp")
        tmp.write_text(json.dumps(self.raw, indent=2) + "\n")
        os.replace(tmp, self.manifest_path)


def run(manifest: Path, socket_path: Path, state_dir: Path,
        interval: float = 2.0) -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    agent = Agent(manifest, socket_path, state_dir, interval=interval)
    try:
        asyncio.run(agent.start())
    except KeyboardInterrupt:
        pass
