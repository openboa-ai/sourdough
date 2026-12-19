"""Sovereign Node `sourdough-server` wiring dual listeners, sandbox selection, and recovery."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import os
import pathlib
import signal
import socket
import sys
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

import uvicorn

from sourdough.api.auth import load_or_create_host_token
from sourdough.api.control_app import create_control_app
from sourdough.api.worker_app import create_worker_app
from sourdough.company.company import start_recover
from sourdough.company.events import EventBroker
from sourdough.company.runtime import CompanyRuntime
from sourdough.company.scheduler import WorkScheduler
from sourdough.domain.clock import SystemClock
from sourdough.domain.errors import ForbiddenError, InvariantError, ValidationError
from sourdough.platform.db import CompanyDatabase
from sourdough.platform.egress.llm_proxy import LlmBudgetProxy
from sourdough.platform.egress.ssrf import SsrfPolicy
from sourdough.platform.egress.web_proxy import WebEgressProxy
from sourdough.platform.harnesses.runner import HarnessWorker, build_default_registry
from sourdough.platform.sandbox.host_os import HostOsSandboxProvider
from sourdough.platform.sandbox.in_container import ContainerSandboxProvider
from sourdough.platform.sandbox.oci import DEFAULT_OCI_IMAGE, OciSandboxProvider
from sourdough.platform.secrets import LocalAesGcmSecretStore, SecretScrubber

if TYPE_CHECKING:
    from collections.abc import Generator, Sequence

    from sourdough.domain.ports import SandboxProvider

SandboxMode = Literal["auto", "oci", "host", "container"]
logger = logging.getLogger("sourdough.server")


class _ManagedUvicornServer(uvicorn.Server):
    """Uvicorn server delegating OS signal handling to `SourdoughServer`."""

    @contextlib.contextmanager
    def capture_signals(self) -> Generator[None]:
        """Leave signal handlers managed by the enclosing coordinator."""
        yield


def _bind_tcp_socket(host: str, port: int) -> tuple[socket.socket, int]:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind((host, port))
    sock.listen(128)
    sock.settimeout(0.0)
    bound_port = int(sock.getsockname()[1])
    return sock, bound_port


@dataclass(frozen=True, slots=True)
class ServerConfig:
    """Explicit runtime configuration for one `sourdough-server` Sovereign Node."""

    company_dir: pathlib.Path
    control_port: int = 4310
    worker_host: str = "127.0.0.1"
    worker_port: int = 4311
    web_proxy_port: int | None = None
    sandbox: SandboxMode = "auto"
    worker_user: str | None = None
    oci_image: str = DEFAULT_OCI_IMAGE
    oci_network: str = "none"
    oci_runtime: str | None = None
    allow_dev_loopback: bool = False
    allow_private_hosts: bool = False
    is_production: bool = False
    log_level: str = "info"
    poll_interval_seconds: float = 0.5


def build_sandbox_provider(cfg: ServerConfig, *, company_tag: str) -> SandboxProvider:
    """Select and construct fail-closed `SandboxProvider` respecting `ENV=production`."""
    if cfg.sandbox == "oci":
        return OciSandboxProvider(
            company_id=company_tag,
            company_dir=cfg.company_dir,
            image=cfg.oci_image,
            runtime=cfg.oci_runtime,
        )
    if cfg.sandbox == "host":
        return HostOsSandboxProvider(company_dir=cfg.company_dir, is_production=cfg.is_production)
    if cfg.sandbox == "container":
        if not cfg.worker_user:
            raise ValidationError(
                "missing_worker_user", "--sandbox=container requires --worker-user USER[:GROUP]."
            )
        return ContainerSandboxProvider(
            company_dir=cfg.company_dir,
            worker_user=cfg.worker_user,
            is_production=cfg.is_production,
        )
    # auto selection: production strictly requires hardened OCI/MicroVM; dev falls back to host OS
    if cfg.is_production:
        return OciSandboxProvider(
            company_id=company_tag,
            company_dir=cfg.company_dir,
            image=cfg.oci_image,
            runtime=cfg.oci_runtime,
        )
    for builder in (
        lambda: OciSandboxProvider(
            company_id=company_tag,
            company_dir=cfg.company_dir,
            image=cfg.oci_image,
            runtime=cfg.oci_runtime,
        ),
        lambda: HostOsSandboxProvider(company_dir=cfg.company_dir, is_production=False),
    ):
        try:
            return builder()
        except InvariantError:
            continue
    raise ForbiddenError("no_sandbox_available", "No usable SandboxProvider found on host.")


class SourdoughServer:
    """Runnable dual-listener Sourdough server coordinating runtime, recovery, and scheduler."""

    def __init__(self, cfg: ServerConfig) -> None:
        """Assemble database, secret store, sandbox provider, apps, and scheduler."""
        self.config = cfg
        self.company_dir = cfg.company_dir.resolve()
        self.company_dir.mkdir(parents=True, exist_ok=True)
        self.host_token = load_or_create_host_token(self.company_dir)
        self.db = CompanyDatabase(self.company_dir)
        self.scrubber = SecretScrubber()
        self.secret_store = LocalAesGcmSecretStore(self.company_dir)
        self.ssrf_policy = SsrfPolicy(
            is_production=cfg.is_production,
            allow_dev_loopback=cfg.allow_dev_loopback,
            allow_private_hosts=cfg.allow_private_hosts,
        )
        company_tag = self.company_dir.name[:32] or "sourdough"
        safe_tag = (
            "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in company_tag).lstrip("-_")
            or "sourdough"
        )
        self.sandbox = build_sandbox_provider(cfg, company_tag=safe_tag)
        self.llm_proxy = LlmBudgetProxy(ssrf_policy=self.ssrf_policy, scrubber=self.scrubber)
        self.web_proxy = WebEgressProxy(ssrf_policy=self.ssrf_policy)
        self.worker = HarnessWorker(
            sandbox=self.sandbox,
            scrubber=self.scrubber,
            registry=build_default_registry(),
            llm_proxy=self.llm_proxy,
        )
        self.events = EventBroker()
        worker_url = f"http://{cfg.worker_host}:{cfg.worker_port}"
        self.runtime = CompanyRuntime(
            company_dir=self.company_dir,
            db=self.db,
            clock=SystemClock(),
            secret_store=self.secret_store,
            scrubber=self.scrubber,
            sandbox=self.sandbox,
            worker=self.worker,
            llm_proxy=self.llm_proxy,
            web_proxy=self.web_proxy,
            ssrf_policy=self.ssrf_policy,
            events=self.events,
            worker_plane_url=worker_url,
            internal_network=cfg.oci_network,
            is_production=cfg.is_production,
        )
        self.control_app = create_control_app(self.runtime, host_token=self.host_token)
        self.worker_app = create_worker_app(self.runtime)
        self.scheduler = WorkScheduler(
            self.runtime, poll_interval_seconds=cfg.poll_interval_seconds
        )
        self.control_port = cfg.control_port
        self.worker_port = cfg.worker_port
        self.web_proxy_port = (
            (0 if cfg.worker_port == 0 else 4312)
            if cfg.web_proxy_port is None
            else cfg.web_proxy_port
        )
        self._control_srv: _ManagedUvicornServer | None = None
        self._worker_srv: _ManagedUvicornServer | None = None
        self._sockets: list[socket.socket] = []
        self._tasks: list[asyncio.Task[None]] = []

    @property
    def control_url(self) -> str:
        """Return active loopback Control Plane base URL."""
        return f"http://127.0.0.1:{self.control_port}"

    @property
    def worker_url(self) -> str:
        """Return active internal Worker Plane base URL."""
        return f"http://{self.config.worker_host}:{self.worker_port}"

    @property
    def web_proxy_url(self) -> str | None:
        """Return active internal `WebEgressProxy` base URL while listening."""
        return self.web_proxy.base_url

    async def _close_listeners(self) -> None:
        await self.web_proxy.stop()
        self.runtime.web_proxy_url = None
        if self._control_srv is not None:
            self._control_srv.should_exit = True
        if self._worker_srv is not None:
            self._worker_srv.should_exit = True
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
            self._tasks.clear()
        self._control_srv = None
        self._worker_srv = None
        for sock in self._sockets:
            with contextlib.suppress(OSError):
                sock.close()
        self._sockets.clear()

    async def start(self) -> None:
        """Verify sandbox network isolation, run `start == recover`, and launch listeners."""
        await self.sandbox.verify_network(self.config.oci_network)
        recovery = await start_recover(self.runtime)
        logger.info("start_recover completed: %s", recovery)

        try:
            ctrl_sock, ctrl_port = _bind_tcp_socket("127.0.0.1", self.config.control_port)
            self._sockets.append(ctrl_sock)
            wrk_sock, wrk_port = _bind_tcp_socket(self.config.worker_host, self.config.worker_port)
            self._sockets.append(wrk_sock)
            self.control_port = ctrl_port
            self.worker_port = wrk_port
            self.runtime.worker_plane_url = self.worker_url

            _, proxy_port = await self.web_proxy.start(
                host=self.config.worker_host, port=self.web_proxy_port
            )
            self.web_proxy_port = proxy_port
            self.web_proxy.set_blocked_loopback_ports(
                (ctrl_port, wrk_port, proxy_port),
                internal_hosts=("127.0.0.1", "::1", self.config.worker_host),
            )
            self.runtime.web_proxy_url = self.web_proxy.base_url

            ctrl_cfg = uvicorn.Config(
                self.control_app,
                host="127.0.0.1",
                port=ctrl_port,
                log_level=self.config.log_level,
                access_log=False,
            )
            wrk_cfg = uvicorn.Config(
                self.worker_app,
                host=self.config.worker_host,
                port=wrk_port,
                log_level=self.config.log_level,
                access_log=False,
            )
            self._control_srv = _ManagedUvicornServer(ctrl_cfg)
            self._worker_srv = _ManagedUvicornServer(wrk_cfg)

            self._tasks = [
                asyncio.create_task(self._control_srv.serve(sockets=[ctrl_sock])),
                asyncio.create_task(self._worker_srv.serve(sockets=[wrk_sock])),
            ]
            while not (self._control_srv.started and self._worker_srv.started):
                for t in self._tasks:
                    if t.done():
                        t.result()
                await asyncio.sleep(0.02)
            self.scheduler.start()
        except BaseException:
            await self._close_listeners()
            raise

    async def stop(self) -> None:
        """Gracefully stop scheduler, kill active runs, drain listeners, and close SQLite."""
        await self.scheduler.stop()
        await self.worker.kill_all()
        await self._close_listeners()
        self.db.close()

    async def serve_forever(self) -> None:
        """Boot server and block until SIGINT or SIGTERM arrives."""
        stop_event = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            with contextlib.suppress(NotImplementedError):
                loop.add_signal_handler(sig, stop_event.set)
        await self.start()
        try:
            await stop_event.wait()
        finally:
            await self.stop()


def build_server_parser() -> argparse.ArgumentParser:
    """Build argument parser shared by `sourdough-server` and `sourdough up`."""
    parser = argparse.ArgumentParser(prog="sourdough-server", description="Run Sourdough node.")
    parser.add_argument("--company-dir", default=".", help="Sovereign Node data directory.")
    parser.add_argument("--port", type=int, default=4310, help="Loopback Control Plane port.")
    parser.add_argument("--worker-host", default="127.0.0.1", help="Worker Plane bind host.")
    parser.add_argument("--worker-port", type=int, default=4311, help="Worker Plane bind port.")
    parser.add_argument(
        "--web-proxy-port", type=int, default=4312, help="Worker Web Egress Proxy bind port."
    )
    parser.add_argument(
        "--sandbox",
        choices=("auto", "oci", "host", "container"),
        default="auto",
        help="Sandbox provider backend.",
    )
    parser.add_argument("--worker-user", default=None, help="Unprivileged USER[:GROUP].")
    parser.add_argument("--oci-image", default=DEFAULT_OCI_IMAGE, help="OCI worker image.")
    parser.add_argument("--oci-network", default="none", help="Internal OCI network name.")
    parser.add_argument("--oci-runtime", default=None, help="Optional OCI runtime (e.g. runsc).")
    parser.add_argument("--allow-dev-loopback", action="store_true")
    parser.add_argument("--allow-private-hosts", action="store_true")
    parser.add_argument("--log-level", default="info")
    return parser


def run_server_args(ns: argparse.Namespace) -> int:
    """Run server synchronously from parsed CLI namespace."""
    is_prod = os.environ.get("ENV", "").strip().lower() == "production"
    cfg = ServerConfig(
        company_dir=pathlib.Path(str(ns.company_dir)),
        control_port=int(ns.port),
        worker_host=str(ns.worker_host),
        worker_port=int(ns.worker_port),
        web_proxy_port=int(ns.web_proxy_port),
        sandbox=ns.sandbox,
        worker_user=str(ns.worker_user) if ns.worker_user else None,
        oci_image=str(ns.oci_image),
        oci_network=str(ns.oci_network),
        oci_runtime=str(ns.oci_runtime) if ns.oci_runtime else None,
        allow_dev_loopback=bool(ns.allow_dev_loopback),
        allow_private_hosts=bool(ns.allow_private_hosts),
        is_production=is_prod,
        log_level=str(ns.log_level),
    )
    logging.basicConfig(level=getattr(logging, cfg.log_level.upper(), logging.INFO))
    server = SourdoughServer(cfg)
    asyncio.run(server.serve_forever())
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for `sourdough-server`."""
    ns = build_server_parser().parse_args(list(argv) if argv is not None else None)
    return run_server_args(ns)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
