"""L3 Sovereign Company server wiring split Control Plane & Worker Plane listeners."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import ipaddress
import os
import pathlib
import signal
import socket
import urllib.parse
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

import uvicorn

from sourdough.api.common import EventHub
from sourdough.api.control import build_control_plane_app
from sourdough.api.worker import build_worker_plane_app
from sourdough.company.company import CompanyService
from sourdough.company.connectors import ConnectorRegistry
from sourdough.company.mcp_tools import McpToolServer
from sourdough.company.merge_gate import MergeGate
from sourdough.company.outbound import OutboundExecutor
from sourdough.company.proposals import ProposalService
from sourdough.company.scheduler import Scheduler
from sourdough.domain.clock import Clock, SystemClock
from sourdough.domain.errors import ForbiddenError, ValidationError
from sourdough.domain.ids import Uuid7IdGenerator
from sourdough.platform.containment import (
    ContainerSandboxProvider,
    HostOsSandboxProvider,
    OciSandboxProvider,
)
from sourdough.platform.db import CompanyDatabase
from sourdough.platform.egress import OutboundGateway
from sourdough.platform.git_cli import GitWorkspace
from sourdough.platform.harness_cli import validate_codex_config_overrides
from sourdough.platform.host_files import ensure_host_token
from sourdough.platform.llm_codec import DEFAULT_MODEL_RATES, ProxyUsage
from sourdough.platform.llm_proxy import LlmBudgetProxy
from sourdough.platform.secrets import LocalAesGcmSecretStore, SecretScrubber
from sourdough.platform.workers import ScriptedHandler, ScriptedWorker, SubprocessHarnessWorker

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from fastapi import FastAPI

    from sourdough.domain.ports import SandboxProvider, WorkerPort
    from sourdough.domain.types import HarnessKind, WorkerSessionRequest, WorkerSessionResult

SandboxMode = Literal["auto", "oci", "host", "container"]


@dataclass(slots=True)
class SourdoughRuntime:
    """Wired single-company runtime owning SQLite, Git, sandboxes, scheduler, and split apps."""

    company_dir: pathlib.Path
    db: CompanyDatabase
    git_ws: GitWorkspace
    secret_store: LocalAesGcmSecretStore
    scrubber: SecretScrubber
    sandbox: SandboxProvider
    egress: OutboundGateway
    company: CompanyService
    connectors: ConnectorRegistry
    outbound: OutboundExecutor
    merge_gate: MergeGate
    proposals: ProposalService
    mcp_server: McpToolServer
    llm_proxy: LlmBudgetProxy
    scheduler: Scheduler
    event_hub: EventHub
    host_token: str
    control_app: FastAPI
    worker_app: FastAPI
    control_url: str
    worker_url: str

    async def shutdown(self) -> None:
        """Stop scheduler, drain active sessions and outbound egress, then close pools & DB."""
        self.event_hub.close_all()
        try:
            try:
                await self.scheduler.stop()
            finally:
                await self.outbound.cancel_and_drain_inflight_egress()
        finally:
            try:
                await self.llm_proxy.aclose()
            finally:
                try:
                    await self.egress.aclose()
                finally:
                    self.db.close()


def _is_production_env(*, explicit: bool) -> bool:
    return explicit or os.environ.get("ENV", "").strip().lower() == "production"


def _validate_port(port: int, *, label: str) -> int:
    if isinstance(port, bool) or not isinstance(port, int) or not (0 <= port <= 65535):
        raise ValidationError("invalid_port", f"{label} must be an integer in 0..65535.")
    return port


def _validate_worker_host(host: str, *, require_non_loopback: bool = False) -> str:
    raw = host.strip()
    try:
        ip = ipaddress.IPv4Address(raw)
    except ValueError as exc:
        raise ValidationError(
            "invalid_worker_host", f"worker_host must be a concrete IPv4 address: {host!r}"
        ) from exc
    if (
        ip.is_unspecified
        or ip.is_multicast
        or ip.is_reserved
        or not (ip.is_loopback or ip.is_private or ip.is_link_local)
    ):
        raise ValidationError(
            "invalid_worker_host",
            "worker_host must be a loopback, private, or link-local IPv4 address.",
        )
    if require_non_loopback and ip.is_loopback:
        raise ValidationError(
            "oci_worker_host_loopback",
            "OCI sandbox mode requires a container-reachable private/link-local --worker-host "
            "IPv4 address (e.g., Docker bridge IP on the internal network), not loopback.",
        )
    return str(ip)


def coerce_sandbox_mode(raw: str) -> SandboxMode:
    """Validate and narrow CLI sandbox mode token into `SandboxMode`."""
    if raw == "oci":
        return "oci"
    if raw == "host":
        return "host"
    if raw == "container":
        return "container"
    if raw == "auto":
        return "auto"
    raise ValidationError("invalid_sandbox_mode", f"Unsupported sandbox mode: {raw!r}")


def parse_codex_config_flags(raw_items: Sequence[str]) -> tuple[tuple[str, str], ...]:
    """Parse repeatable `--codex-config key=json_value` CLI flags and validate allowlist."""
    pairs: list[tuple[str, str]] = []
    for item in raw_items:
        key, sep, raw_val = item.partition("=")
        clean_key = key.strip()
        if not sep or not clean_key:
            raise ValidationError(
                "invalid_codex_override",
                f"--codex-config entries must use key=json_value format: {item!r}",
            )
        pairs.append((clean_key, raw_val.strip()))
    return validate_codex_config_overrides(pairs)


def _resolve_sandbox(
    *,
    company_dir: pathlib.Path,
    sandbox_mode: SandboxMode,
    is_production: bool,
    oci_image: str,
    worker_user: str | None = None,
) -> SandboxProvider:
    if worker_user is not None and sandbox_mode != "container":
        raise ValidationError(
            "invalid_worker_user",
            "--worker-user is only valid when --sandbox container is selected.",
        )
    if sandbox_mode == "container":
        return ContainerSandboxProvider(
            company_dir=company_dir,
            is_production=is_production,
            worker_user=worker_user,
        )
    if sandbox_mode == "host" and is_production:
        raise ForbiddenError(
            "production_sandbox_required",
            "ENV=production requires OciSandboxProvider; HostOsSandboxProvider is refused.",
        )
    if sandbox_mode == "oci" or (sandbox_mode == "auto" and is_production):
        cid_tag = (
            f"sd_{hashlib.sha256(str(company_dir.resolve()).encode('utf-8')).hexdigest()[:12]}"
        )
        return OciSandboxProvider(company_id=cid_tag, image=oci_image)
    return HostOsSandboxProvider(company_dir=company_dir, is_production=is_production)


async def _disabled_scripted(_req: WorkerSessionRequest) -> WorkerSessionResult:
    raise ValidationError(
        "scripted_harness_disabled",
        "The 'scripted' harness requires an injected handler (dev/test only).",
    )


def build_runtime(
    company_dir: pathlib.Path,
    *,
    control_url: str,
    worker_url: str,
    sandbox_mode: SandboxMode = "auto",
    oci_image: str = "sourdough-agent:local",
    oci_internal_network: str = "sourdough-internal",
    worker_user: str | None = None,
    production: bool = False,
    allow_dev_loopback: bool = False,
    allow_private_hosts: bool = False,
    codex_config_overrides: Sequence[tuple[str, str]] = (),
    tick_interval_seconds: float = 0.5,
    clock: Clock | None = None,
    scripted_handler: ScriptedHandler | None = None,
) -> SourdoughRuntime:
    """Construct a fully wired Sovereign Company runtime with split Control & Worker apps."""
    is_prod = _is_production_env(explicit=production)
    if allow_private_hosts and is_prod:
        raise ForbiddenError(
            "private_hosts_forbidden_in_production",
            "allow_private_hosts is forbidden when ENV=production.",
        )
    resolved_dir = company_dir.resolve()
    sandbox = _resolve_sandbox(
        company_dir=resolved_dir,
        sandbox_mode=sandbox_mode,
        is_production=is_prod,
        oci_image=oci_image,
        worker_user=worker_user,
    )
    if sandbox.is_oci:
        w_hostname = (urllib.parse.urlsplit(worker_url).hostname or "").strip().lower()
        if w_hostname in {"", "localhost", "127.0.0.1", "::1"}:
            raise ValidationError(
                "oci_worker_host_loopback",
                "OCI sandbox mode requires a container-reachable non-loopback worker_url.",
            )
    clk: Clock = clock if clock is not None else SystemClock()
    ids = Uuid7IdGenerator()
    db = CompanyDatabase(resolved_dir)
    egress: OutboundGateway | None = None
    try:
        host_token = ensure_host_token(resolved_dir)
        git_ws = GitWorkspace(resolved_dir)
        secret_store = LocalAesGcmSecretStore(resolved_dir)
        scrubber = SecretScrubber()
        event_hub = EventHub()
        egress = OutboundGateway(
            scrubber=scrubber,
            is_production=is_prod,
            allow_dev_loopback=(not is_prod and allow_dev_loopback),
            allow_private_hosts=allow_private_hosts,
        )
        company = CompanyService(
            db=db,
            git_ws=git_ws,
            secret_store=secret_store,
            scrubber=scrubber,
            clock=clk,
            ids=ids,
            on_event=event_hub.publish,
        )
        connectors = ConnectorRegistry(company=company)
        outbound = OutboundExecutor(company=company, egress=egress)
        merge_gate = MergeGate(company=company, sandbox=sandbox)
        proposals = ProposalService(company=company, merge_gate=merge_gate, outbound=outbound)
        mcp_server = McpToolServer(
            company=company, merge_gate=merge_gate, proposals=proposals, outbound=outbound
        )
        sched_box: list[Scheduler] = []

        def _on_proxy_usage(session_id: str, usage: ProxyUsage) -> None:
            if sched_box:
                sched_box[0].record_proxy_usage(session_id, usage)

        llm_proxy = LlmBudgetProxy(
            secret_store=secret_store,
            scrubber=scrubber,
            rate_cards=DEFAULT_MODEL_RATES,
            on_usage=_on_proxy_usage,
        )
        sub_worker = SubprocessHarnessWorker(
            scrubber=scrubber,
            sandbox=sandbox,
            internal_network=oci_internal_network,
            codex_config_overrides=codex_config_overrides,
        )
        script_worker = ScriptedWorker(
            scripted_handler if scripted_handler is not None else _disabled_scripted,
            scrubber=scrubber,
        )

        def _worker_factory(harness: HarnessKind) -> WorkerPort:
            return script_worker if harness == "scripted" else sub_worker

        base_worker = worker_url.rstrip("/")
        scheduler = Scheduler(
            company=company,
            merge_gate=merge_gate,
            proposals=proposals,
            sandbox=sandbox,
            worker_factory=_worker_factory,
            mcp_registry=mcp_server,
            mcp_url=f"{base_worker}/mcp",
            llm_proxy=llm_proxy,
            llm_proxy_base_url=base_worker,
            tick_interval_seconds=tick_interval_seconds,
        )
        sched_box.append(scheduler)
        control_app = build_control_plane_app(
            company=company,
            connectors=connectors,
            merge_gate=merge_gate,
            proposals=proposals,
            scheduler=scheduler,
            host_token=host_token,
            event_hub=event_hub,
        )
        worker_app = build_worker_plane_app(
            mcp_server=mcp_server, llm_proxy=llm_proxy, scrubber=scrubber
        )
        return SourdoughRuntime(
            company_dir=resolved_dir,
            db=db,
            git_ws=git_ws,
            secret_store=secret_store,
            scrubber=scrubber,
            sandbox=sandbox,
            egress=egress,
            company=company,
            connectors=connectors,
            outbound=outbound,
            merge_gate=merge_gate,
            proposals=proposals,
            mcp_server=mcp_server,
            llm_proxy=llm_proxy,
            scheduler=scheduler,
            event_hub=event_hub,
            host_token=host_token,
            control_app=control_app,
            worker_app=worker_app,
            control_url=control_url.rstrip("/"),
            worker_url=base_worker,
        )
    except BaseException:
        if egress is not None:
            egress.close()
        db.close()
        raise


class _NoSignalUvicornServer(uvicorn.Server):
    """Uvicorn server delegating signal handling to the parent dual-listener loop."""

    def install_signal_handlers(self) -> None:
        return


def _bind_tcp_socket(host: str, port: int) -> tuple[socket.socket, int]:
    """Bind a TCP socket without entering `listen()` until startup recovery succeeds."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, port))
        sock.settimeout(0.0)
        bound_port = int(sock.getsockname()[1])
    except BaseException:
        sock.close()
        raise
    return sock, bound_port


async def _serve_listener(
    srv: _NoSignalUvicornServer, sock: socket.socket, *, on_exit: Callable[[], None]
) -> None:
    try:
        await srv.serve(sockets=[sock])
    finally:
        on_exit()


async def serve_company(
    company_dir: pathlib.Path,
    *,
    control_port: int = 4310,
    worker_host: str = "127.0.0.1",
    worker_port: int = 4311,
    sandbox_mode: SandboxMode = "auto",
    oci_image: str = "sourdough-agent:local",
    oci_internal_network: str = "sourdough-internal",
    worker_user: str | None = None,
    production: bool = False,
    allow_dev_loopback: bool = False,
    allow_private_hosts: bool = False,
    codex_config_overrides: Sequence[tuple[str, str]] = (),
    log_level: str = "warning",
) -> None:
    """Bind Control (`127.0.0.1`) & Worker sockets, run `start == recover`, and serve until stop."""
    is_prod = _is_production_env(explicit=production)
    uses_oci = sandbox_mode == "oci" or (sandbox_mode == "auto" and is_prod)
    c_req = _validate_port(control_port, label="control_port")
    w_req = _validate_port(worker_port, label="worker_port")
    w_host = _validate_worker_host(worker_host, require_non_loopback=uses_oci)
    ctrl_sock, c_port = _bind_tcp_socket("127.0.0.1", c_req)
    try:
        work_sock, w_port = _bind_tcp_socket(w_host, w_req)
    except BaseException:
        ctrl_sock.close()
        raise
    runtime: SourdoughRuntime | None = None
    loop = asyncio.get_running_loop()
    registered_sigs: list[signal.Signals] = []
    try:
        runtime = build_runtime(
            company_dir,
            control_url=f"http://127.0.0.1:{c_port}",
            worker_url=f"http://{w_host}:{w_port}",
            sandbox_mode=sandbox_mode,
            oci_image=oci_image,
            oci_internal_network=oci_internal_network,
            worker_user=worker_user,
            production=production,
            allow_dev_loopback=allow_dev_loopback,
            allow_private_hosts=allow_private_hosts,
            codex_config_overrides=codex_config_overrides,
        )
        await runtime.scheduler.recover_on_startup()
        ctrl_sock.listen(128)
        work_sock.listen(128)
        runtime.scheduler.start()
        ctrl_srv = _NoSignalUvicornServer(
            uvicorn.Config(
                runtime.control_app,
                host="127.0.0.1",
                port=c_port,
                log_level=log_level,
                lifespan="off",
                proxy_headers=False,
                server_header=False,
                timeout_graceful_shutdown=3,
            )
        )
        work_srv = _NoSignalUvicornServer(
            uvicorn.Config(
                runtime.worker_app,
                host=w_host,
                port=w_port,
                log_level=log_level,
                lifespan="off",
                proxy_headers=False,
                server_header=False,
                timeout_graceful_shutdown=3,
            )
        )

        def _request_stop() -> None:
            runtime.event_hub.close_all()
            ctrl_srv.should_exit = True
            work_srv.should_exit = True

        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, _request_stop)
                registered_sigs.append(sig)
            except NotImplementedError:
                pass
        await asyncio.gather(
            _serve_listener(ctrl_srv, ctrl_sock, on_exit=_request_stop),
            _serve_listener(work_srv, work_sock, on_exit=_request_stop),
        )
    finally:
        for sig in registered_sigs:
            with contextlib.suppress(NotImplementedError):
                loop.remove_signal_handler(sig)
        if runtime is not None:
            await runtime.shutdown()
        ctrl_sock.close()
        work_sock.close()


def add_server_run_args(parser: argparse.ArgumentParser) -> None:
    """Attach shared runtime listener & sandbox flags for `sourdough-server` and `sourdough up`."""
    parser.add_argument("--worker-host", default="127.0.0.1")
    parser.add_argument("--worker-port", type=int, default=4311)
    parser.add_argument("--sandbox", choices=("auto", "oci", "host", "container"), default="auto")
    parser.add_argument("--worker-user", default=None)
    parser.add_argument("--oci-image", default="sourdough-agent:local")
    parser.add_argument("--oci-network", default="sourdough-internal")
    parser.add_argument("--allow-dev-loopback", action="store_true")
    parser.add_argument("--allow-private-hosts", action="store_true")
    parser.add_argument("--codex-config", action="append", default=[])
    parser.add_argument("--log-level", default="warning")


def _parse_server_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="sourdough-server", description="Run one Sourdough Sovereign Company OS node."
    )
    parser.add_argument("--company-dir", type=pathlib.Path, default=pathlib.Path(".sourdough-node"))
    parser.add_argument("--port", type=int, default=4310)
    add_server_run_args(parser)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    """CLI entrypoint for `sourdough-server`."""
    ns = _parse_server_args(argv)
    mode = coerce_sandbox_mode(str(ns.sandbox))
    overrides = parse_codex_config_flags(list(ns.codex_config))
    asyncio.run(
        serve_company(
            ns.company_dir,
            control_port=ns.port,
            worker_host=ns.worker_host,
            worker_port=ns.worker_port,
            sandbox_mode=mode,
            oci_image=ns.oci_image,
            oci_internal_network=ns.oci_network,
            worker_user=ns.worker_user,
            allow_dev_loopback=bool(ns.allow_dev_loopback),
            allow_private_hosts=bool(ns.allow_private_hosts),
            codex_config_overrides=overrides,
            log_level=str(ns.log_level),
        )
    )


__all__ = (
    "SandboxMode",
    "SourdoughRuntime",
    "add_server_run_args",
    "build_runtime",
    "coerce_sandbox_mode",
    "main",
    "parse_codex_config_flags",
    "serve_company",
)

if __name__ == "__main__":
    main()
