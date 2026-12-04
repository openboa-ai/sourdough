"""Tier 2 Composition Root wiring all Tier 1 packages and DualListenerServer (sourdough-server)."""

from __future__ import annotations

import asyncio
import contextlib
import os
import pathlib
import threading
from dataclasses import dataclass

from sourdough.agent.adapters.acp import AcpAdapter
from sourdough.agent.runner import AgentShiftRunner, GitPullResult, GitPushResult, ShiftRunnerHooks
from sourdough.agent.sessions import JsonlSessionStore
from sourdough.company import (
    ActionGateway,
    AdminAuditDeps,
    AdminEventHub,
    AdminHandlerDeps,
    AdminProductionDeps,
    AgentService,
    AgentServiceHooks,
    AuditService,
    BootstrapDeps,
    CompanyAdminAuditOps,
    CompanyAdminHandler,
    CompanyAdminProductionOps,
    CompanyDispatcher,
    ConnectorService,
    ConnectorServiceHooks,
    ControlPlaneOrchestrator,
    CoreCatalogDeps,
    DispatcherHooks,
    EventRouter,
    LedgerService,
    MessengerService,
    OperationalPauseService,
    OrchestratorDeps,
    PauseHooks,
    PolicyService,
    PolicyServiceHooks,
    TimerScheduler,
    WorkBoardService,
    build_core_action_catalog,
)
from sourdough.external import discover_connector_adapters
from sourdough.foundation.config import ConfigManager, RuntimeConfig
from sourdough.foundation.contracts.events import EventTransport
from sourdough.foundation.contracts.repos import RepoStore
from sourdough.foundation.contracts.sandbox import (
    RepoMountSpec,
    SandboxHandle,
    SandboxRuntime,
)
from sourdough.foundation.contracts.secrets import SecretStore
from sourdough.foundation.storage import SqlStateStore
from sourdough.foundation.telemetry import TelemetryConfig, configure_telemetry, get_logger
from sourdough.runtime.events import create_event_transport
from sourdough.runtime.proxy import (
    AdminIngressDeps,
    AdminSecurityConfig,
    DualListenerServer,
    GitPushTracker,
    LlmProxyService,
    ProviderEndpoint,
    SandboxProxyDeps,
    ShiftTokenRegistry,
    create_admin_ingress_app,
    create_sandbox_proxy_app,
    parse_cors_origins,
)
from sourdough.runtime.repos import (
    GitSyncContext,
    LocalGitRepoStore,
    commit_and_push_safety_net,
    create_repo_store,
    sync_repo_in_sandbox,
)
from sourdough.runtime.sandbox import create_sandbox_runtime
from sourdough.runtime.secrets import create_secret_store

_DEFAULT_PROVIDER_META: dict[str, tuple[str, str, str]] = {
    "openai_codex": ("https://api.openai.com/v1", "Authorization", "Bearer "),
    "anthropic_claude": ("https://api.anthropic.com", "x-api-key", ""),
    "google_gemini": ("https://generativelanguage.googleapis.com", "x-goog-api-key", ""),
}

_CODEX_SUBSCRIPTION_BASE_URL = "https://chatgpt.com/backend-api/codex"


@dataclass
class ControlPlaneRuntime:
    """Assembled Control Plane runtime wired strictly at the Composition Root."""

    config_manager: ConfigManager
    state: SqlStateStore
    secrets: SecretStore
    repo: RepoStore
    sandbox: SandboxRuntime
    events: EventTransport
    tokens: ShiftTokenRegistry
    audit: AuditService
    pause: OperationalPauseService
    policies: PolicyService
    agents: AgentService
    messenger: MessengerService
    work_board: WorkBoardService
    connectors: ConnectorService
    ledger: LedgerService
    gateway: ActionGateway
    event_router: EventRouter
    timer_scheduler: TimerScheduler
    dispatcher: CompanyDispatcher
    orchestrator: ControlPlaneOrchestrator
    event_hub: AdminEventHub
    server: DualListenerServer


def _resolve_llm_endpoint(cfg: RuntimeConfig, provider: str) -> ProviderEndpoint | None:
    configured = cfg.llm.providers.get(provider)
    if configured is not None:
        return ProviderEndpoint(
            provider=provider,
            upstream_base_url=configured.upstream_base_url,
            secret_ref=configured.secret_ref,
            auth_header=configured.auth_header,
            auth_prefix=configured.auth_prefix,
            billing_mode=configured.billing_mode,
        )
    defaults = _DEFAULT_PROVIDER_META.get(provider)
    if defaults is None:
        return None
    for profile in cfg.execution_profiles.values():
        if profile.provider == provider:
            base_url = (
                _CODEX_SUBSCRIPTION_BASE_URL
                if provider == "openai_codex" and profile.auth_mode == "subscription_oauth"
                else defaults[0]
            )
            return ProviderEndpoint(
                provider=provider,
                upstream_base_url=base_url,
                secret_ref=profile.secret_ref,
                auth_header=defaults[1],
                auth_prefix=defaults[2],
                billing_mode=profile.billing_mode,
            )
    return None


def _git_pull_adapter(
    rt: SandboxRuntime,
    handle: SandboxHandle,
    mount: RepoMountSpec,
    token: str,
    agent_id: str,
    shift_id: str,
) -> GitPullResult:
    conflicts: list[str] = []
    sha = sync_repo_in_sandbox(
        rt,
        handle,
        mount,
        shift_token=token,
        ctx=GitSyncContext(agent_id=agent_id, shift_id=shift_id, on_conflict=conflicts.append),
    )
    return GitPullResult(commit_sha=sha, conflict_branch=conflicts[0] if conflicts else None)


def _git_push_adapter(
    rt: SandboxRuntime,
    handle: SandboxHandle,
    mount: RepoMountSpec,
    token: str,
    agent_id: str,
    shift_id: str,
) -> GitPushResult:
    res = commit_and_push_safety_net(
        rt, handle, mount, shift_token=token, agent_id=agent_id, shift_id=shift_id
    )
    return GitPushResult(
        status=res.status,
        commit_sha=res.commit_sha,
        conflict_branch=res.conflict_branch,
        detail=res.detail,
        changed_files=res.changed_files,
    )


def _init_ports(
    data_dir: pathlib.Path,
    *,
    sandbox_override: SandboxRuntime | None,
    require_sandbox_available: bool,
) -> tuple[ConfigManager, SqlStateStore, SecretStore, RepoStore, SandboxRuntime, EventTransport]:
    config_mgr = ConfigManager(data_dir / "config.json")
    cfg: RuntimeConfig = config_mgr.get().config
    configure_telemetry(
        TelemetryConfig(
            service_name="sourdough-server",
            instance_id=cfg.instance_id,
            otlp_endpoint=os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT") or None,
        )
    )
    db_url = os.environ.get("DATABASE_URL")
    state = SqlStateStore(db_url) if db_url else SqlStateStore.from_data_dir(data_dir)
    secrets = create_secret_store(cfg.secrets)
    repo = create_repo_store(cfg.repo, data_dir=data_dir, secret_store=secrets)
    sandbox = sandbox_override or create_sandbox_runtime(
        cfg.sandbox, require_available=require_sandbox_available
    )
    events = create_event_transport(cfg.events, data_dir=data_dir, database_url=db_url)
    return config_mgr, state, secrets, repo, sandbox, events


def _resolve_admin_security(cfg: RuntimeConfig, secrets: SecretStore) -> AdminSecurityConfig:
    token = (os.environ.get("SOURDOUGH_ADMIN_TOKEN") or "").strip() or None
    if token is None:
        with contextlib.suppress(Exception):
            resolved = secrets.resolve_secret(f"{cfg.secrets.backend}:admin_token").reveal().strip()
            token = resolved or None
    dist_raw = (os.environ.get("SOURDOUGH_CLIENT_DIST") or "").strip()
    dist_dir = pathlib.Path(dist_raw) if dist_raw else None
    return AdminSecurityConfig(
        admin_token=token,
        cors_origins=parse_cors_origins(os.environ.get("SOURDOUGH_CORS_ORIGINS")),
        client_dist_dir=dist_dir,
    )


def build_control_plane(
    data_dir: pathlib.Path,
    *,
    sandbox_override: SandboxRuntime | None = None,
    require_sandbox_available: bool = True,
) -> ControlPlaneRuntime:
    """Assemble the complete Sourdough Control Plane strictly inside data_dir."""
    config_mgr, state, secrets, repo, sandbox, events = _init_ports(
        data_dir,
        sandbox_override=sandbox_override,
        require_sandbox_available=require_sandbox_available,
    )
    cfg = config_mgr.get().config
    tokens = ShiftTokenRegistry()
    audit = AuditService(state)
    pause = OperationalPauseService(
        state_path=data_dir / "state" / "pause_state.json",
        hooks=PauseHooks(
            revoke_all_tokens=tokens.revoke_all,
            revoke_agent_tokens=tokens.revoke_agent,
            audit=audit,
        ),
    )

    def _cfg_provider() -> RuntimeConfig:
        return config_mgr.get().config

    policies = PolicyService(
        state=state, config_provider=_cfg_provider, hooks=PolicyServiceHooks(audit=audit)
    )
    agents = AgentService(
        state=state,
        config_provider=_cfg_provider,
        hooks=AgentServiceHooks(repo=repo, revoke_agent_tokens=tokens.revoke_agent, audit=audit),
    )
    event_router = EventRouter(state=state)
    timer_scheduler = TimerScheduler(state=state, transport=events, pause_guard=pause)
    messenger = MessengerService(state=state, transport=events)
    work_board = WorkBoardService(state=state, transport=events)
    ledger = LedgerService(state=state, config_provider=_cfg_provider)
    connectors = ConnectorService(
        state=state,
        secrets=secrets,
        transport=events,
        adapters=discover_connector_adapters(),
        hooks=ConnectorServiceHooks(audit=audit),
    )
    catalog = build_core_action_catalog(
        CoreCatalogDeps(
            state=state,
            config_provider=_cfg_provider,
            repo=repo,
            pause=pause,
            policies=policies,
            agents=agents,
            messenger=messenger,
            work_board=work_board,
            timers=timer_scheduler,
            transport=events,
        )
    )
    gateway = ActionGateway(
        catalog=catalog, policies=policies, pause=pause, connector_bridge=connectors
    )
    sessions = JsonlSessionStore(data_dir)
    git_push_tracker = GitPushTracker()
    llm_proxy = LlmProxyService(
        endpoints={},
        secret_store=secrets,
        usage_sink=ledger,
        endpoint_resolver=lambda prov: _resolve_llm_endpoint(_cfg_provider(), prov),
    )
    llm_proxy.set_max_requests_per_shift(
        lambda: _cfg_provider().sandbox.policy.max_llm_requests_per_shift
    )
    runner = AgentShiftRunner(
        sandbox=sandbox,
        adapter=AcpAdapter(),
        sessions=sessions,
        git_pull=_git_pull_adapter,
        git_push=_git_push_adapter,
        hooks=ShiftRunnerHooks(
            get_shift_actions=gateway.get_shift_actions,
            get_shift_usage=llm_proxy.snapshot_shift_usage,
            get_shift_pushed_branches=git_push_tracker.get_shift_branches,
        ),
    )

    def _on_shift_settled(shift_id: str) -> None:
        llm_proxy.flush_shift_usage(shift_id)
        gateway.clear_shift(shift_id)
        git_push_tracker.clear_shift(shift_id)

    sandbox_ok, _ = sandbox.is_available()
    company_dispatcher = CompanyDispatcher(
        state=state,
        config_provider=_cfg_provider,
        runner=runner,
        tokens=tokens,
        hooks=DispatcherHooks(
            pause_guard=pause,
            transport=events,
            sessions=sessions,
            on_shift_settled=_on_shift_settled,
            reconcile_sandboxes=sandbox.reconcile_instance if sandbox_ok else None,
        ),
    )
    orchestrator = ControlPlaneOrchestrator(
        OrchestratorDeps(
            state=state,
            config_provider=_cfg_provider,
            events=events,
            event_router=event_router,
            timers=timer_scheduler,
            dispatcher=company_dispatcher,
            gateway=gateway,
        )
    )
    write_lock = repo.repo_write_lock if isinstance(repo, LocalGitRepoStore) else threading.Lock()
    event_hub = AdminEventHub(events)
    admin_handler = CompanyAdminHandler(
        AdminHandlerDeps(
            config_mgr=config_mgr,
            state=state,
            repo=repo,
            pause=pause,
            connectors=connectors,
            bootstrap_deps=BootstrapDeps(
                state=state,
                repo=repo,
                policies=policies,
                agents=agents,
                messenger=messenger,
                timers=timer_scheduler,
                audit=audit,
            ),
            event_hub=event_hub,
            transport=events,
            sandbox_health_fn=sandbox.is_available,
            events_backend_name=cfg.events.transport,
            sandbox_backend_name=cfg.sandbox.runtime,
        )
    )
    admin_audit = CompanyAdminAuditOps(
        AdminAuditDeps(
            state=state,
            repo=repo,
            transport=events,
            sessions=sessions,
            audit=audit,
            pause_guard=pause,
            revoke_shift_token=tokens.revoke_shift,
            interrupt_shift=runner.interrupt_shift,
        )
    )
    admin_prod = CompanyAdminProductionOps(
        AdminProductionDeps(
            state=state,
            repo=repo,
            config_mgr=config_mgr,
            pause=pause,
            work_board=work_board,
            connectors=connectors,
            data_dir=data_dir,
            transport=events,
            audit=audit,
        )
    )
    sandbox_app = create_sandbox_proxy_app(
        SandboxProxyDeps(
            tokens=tokens,
            dispatcher=gateway,
            bare_repo_path=data_dir / "repo.git",
            repo_write_lock=write_lock,
            pause_guard=pause,
            llm_proxy=llm_proxy,
            default_branch=cfg.repo.default_branch,
            git_push_tracker=git_push_tracker,
        )
    )
    admin_app = create_admin_ingress_app(
        AdminIngressDeps(
            admin=admin_handler,
            admin_ops=admin_handler,
            admin_audit=admin_audit,
            admin_prod=admin_prod,
            connector_admin=admin_handler,
            dispatcher=gateway,
            webhook_ingress=connectors,
            security=_resolve_admin_security(cfg, secrets),
        )
    )
    server = DualListenerServer(
        sandbox_app=sandbox_app,
        admin_app=admin_app,
        sandbox_bind=(cfg.sandbox_proxy.bind_host, cfg.sandbox_proxy.bind_port),
        admin_bind=(cfg.admin_ingress.bind_host, cfg.admin_ingress.bind_port),
    )
    return ControlPlaneRuntime(
        config_manager=config_mgr,
        state=state,
        secrets=secrets,
        repo=repo,
        sandbox=sandbox,
        events=events,
        tokens=tokens,
        audit=audit,
        pause=pause,
        policies=policies,
        agents=agents,
        messenger=messenger,
        work_board=work_board,
        connectors=connectors,
        ledger=ledger,
        gateway=gateway,
        event_router=event_router,
        timer_scheduler=timer_scheduler,
        dispatcher=company_dispatcher,
        orchestrator=orchestrator,
        event_hub=event_hub,
        server=server,
    )


async def _serve_with_orchestrator(runtime: ControlPlaneRuntime, *, run_loop: bool) -> None:
    await runtime.event_hub.start()
    if not run_loop:
        try:
            await runtime.server.serve()
        finally:
            await runtime.event_hub.stop()
        return
    stop_event = asyncio.Event()
    loop_task = asyncio.create_task(runtime.orchestrator.run(stop_event), name="sourdough-loop")
    try:
        await runtime.server.serve()
    finally:
        stop_event.set()
        with contextlib.suppress(Exception):
            await loop_task
        with contextlib.suppress(Exception):
            await runtime.event_hub.stop()


def main() -> int:
    """Entry point for `sourdough-server` / `python -m sourdough.server`."""
    data_dir = pathlib.Path(os.environ.get("SOURDOUGH_DATA_DIR", "/data"))
    require_sbx = os.environ.get("SOURDOUGH_ALLOW_UNAVAILABLE_SANDBOX", "0") != "1"
    run_loop = os.environ.get("SOURDOUGH_DISABLE_ORCHESTRATOR", "0") != "1"
    runtime = build_control_plane(data_dir, require_sandbox_available=require_sbx)
    logger = get_logger("sourdough.server")
    reclaimed, report = runtime.dispatcher.startup_reconcile()
    logger.info(
        "control_plane_ready",
        reclaimed_shifts=len(reclaimed),
        destroyed_sandboxes=report.destroyed_sandboxes if report else 0,
        orchestrator_enabled=run_loop,
    )
    try:
        asyncio.run(_serve_with_orchestrator(runtime, run_loop=run_loop))
    finally:
        runtime.state.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
