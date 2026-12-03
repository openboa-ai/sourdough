"""Tier 2 Composition Root wiring all Tier 1 packages and DualListenerServer (sourdough-server)."""

from __future__ import annotations

import asyncio
import os
import pathlib
import threading
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from sourdough.agent.adapters.acp import AcpAdapter
from sourdough.agent.runner import AgentShiftRunner, GitPushResult
from sourdough.agent.sessions import JsonlSessionStore
from sourdough.company import (
    ActionGateway,
    AgentService,
    AgentServiceHooks,
    AuditService,
    CompanyDispatcher,
    CoreCatalogDeps,
    DispatcherHooks,
    EventRouter,
    MessengerService,
    OperationalPauseService,
    PauseHooks,
    PolicyService,
    PolicyServiceHooks,
    TimerScheduler,
    WorkBoardService,
    build_core_action_catalog,
)
from sourdough.foundation.config import ConfigManager, RuntimeConfig
from sourdough.foundation.contracts.events import EventTransport
from sourdough.foundation.contracts.proxy import AdminSseEvent
from sourdough.foundation.contracts.repos import RepoStore
from sourdough.foundation.contracts.sandbox import (
    RepoMountSpec,
    SandboxHandle,
    SandboxRuntime,
)
from sourdough.foundation.contracts.secrets import SecretStore
from sourdough.foundation.errors import NotFoundError
from sourdough.foundation.storage import SqlStateStore
from sourdough.foundation.telemetry import TelemetryConfig, configure_telemetry, get_logger
from sourdough.runtime.events import create_event_transport
from sourdough.runtime.proxy import (
    AdminIngressDeps,
    DualListenerServer,
    LlmProxyService,
    SandboxProxyDeps,
    ShiftTokenRegistry,
    create_admin_ingress_app,
    create_sandbox_proxy_app,
)
from sourdough.runtime.repos import (
    LocalGitRepoStore,
    commit_and_push_safety_net,
    create_repo_store,
    sync_repo_in_sandbox,
)
from sourdough.runtime.sandbox import create_sandbox_runtime
from sourdough.runtime.secrets import create_secret_store


class _BasicAdminHandler:
    """Phase 1A AdminHandler exposing health, status, and CAS config endpoints."""

    def __init__(self, config_mgr: ConfigManager, state: SqlStateStore, repo: RepoStore) -> None:
        self._cfg = config_mgr
        self._state = state
        self._repo = repo

    async def health(self) -> Mapping[str, Any]:
        return {"ok": True, "service": "sourdough-server"}

    async def status(self) -> Mapping[str, Any]:
        snap = self._cfg.get()
        with self._state.begin_read() as ro:
            agents = ro.agents.list()
        repo_ok, repo_err = self._repo.is_available()
        return {
            "instance_id": snap.config.instance_id,
            "agent_count": len(agents),
            "repo_backend": self._repo.backend_name,
            "repo_available": repo_ok,
            "repo_error": repo_err,
        }

    async def get_config(self) -> Mapping[str, Any]:
        snap = self._cfg.get()
        return {
            "config": snap.config.model_dump(mode="json"),
            "base_hash": snap.base_hash,
            "json_schema": snap.json_schema,
            "env_overrides": snap.env_overrides,
            "backend_health": snap.backend_health,
        }

    async def patch_config(
        self,
        patch: Mapping[str, Any],
        *,
        base_hash: str,
        replace_paths: Sequence[str] = (),
        actor_id: str = "board:owner",
    ) -> Mapping[str, Any]:
        snap = self._cfg.patch(patch, base_hash=base_hash, replace_paths=replace_paths)
        return {
            "config": snap.config.model_dump(mode="json"),
            "base_hash": snap.base_hash,
            "env_overrides": snap.env_overrides,
        }

    async def fetch_connector_view(
        self,
        connector_name: str,
        view_id: str,
        *,
        params: Mapping[str, Any],
        refresh: bool = False,
    ) -> Mapping[str, Any]:
        raise NotFoundError(f"Connector view '{connector_name}/{view_id}' is not registered.")

    async def stream_events(
        self, *, last_event_id: str | None = None
    ) -> AsyncIterator[AdminSseEvent]:
        del last_event_id
        empty: tuple[AdminSseEvent, ...] = ()
        for ev in empty:
            yield ev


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
    gateway: ActionGateway
    event_router: EventRouter
    timer_scheduler: TimerScheduler
    dispatcher: CompanyDispatcher
    server: DualListenerServer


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
    )


def build_control_plane(
    data_dir: pathlib.Path,
    *,
    sandbox_override: SandboxRuntime | None = None,
    require_sandbox_available: bool = True,
) -> ControlPlaneRuntime:
    """Assemble the complete Sourdough Control Plane strictly inside data_dir."""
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
    cfg_provider = lambda: config_mgr.get().config  # noqa: E731
    policies = PolicyService(
        state=state, config_provider=cfg_provider, hooks=PolicyServiceHooks(audit=audit)
    )
    agents = AgentService(
        state=state,
        config_provider=cfg_provider,
        hooks=AgentServiceHooks(repo=repo, revoke_agent_tokens=tokens.revoke_agent, audit=audit),
    )
    event_router = EventRouter(state=state)
    timer_scheduler = TimerScheduler(state=state, transport=events, pause_guard=pause)
    messenger = MessengerService(state=state, transport=events)
    work_board = WorkBoardService(state=state, transport=events)
    catalog = build_core_action_catalog(
        CoreCatalogDeps(
            state=state,
            config_provider=cfg_provider,
            repo=repo,
            pause=pause,
            policies=policies,
            agents=agents,
            messenger=messenger,
            work_board=work_board,
            timers=timer_scheduler,
        )
    )
    gateway = ActionGateway(catalog=catalog, policies=policies, pause=pause)

    sessions = JsonlSessionStore(data_dir)
    runner = AgentShiftRunner(
        sandbox=sandbox,
        adapter=AcpAdapter(),
        sessions=sessions,
        git_pull=lambda rt, h, m, tok: sync_repo_in_sandbox(rt, h, m, shift_token=tok),
        git_push=_git_push_adapter,
    )
    llm_proxy = LlmProxyService(endpoints={}, secret_store=secrets)

    def _on_shift_settled(shift_id: str) -> None:
        llm_proxy.flush_shift_usage(shift_id)
        gateway.clear_shift(shift_id)

    company_dispatcher = CompanyDispatcher(
        state=state,
        config_provider=cfg_provider,
        runner=runner,
        tokens=tokens,
        hooks=DispatcherHooks(
            pause_guard=pause,
            on_shift_settled=_on_shift_settled,
            reconcile_sandboxes=sandbox.reconcile_instance,
        ),
    )

    bare_path = data_dir / "repo.git"
    write_lock = repo.repo_write_lock if isinstance(repo, LocalGitRepoStore) else threading.Lock()
    admin_handler = _BasicAdminHandler(config_mgr, state, repo)

    sandbox_app = create_sandbox_proxy_app(
        SandboxProxyDeps(
            tokens=tokens,
            dispatcher=gateway,
            bare_repo_path=bare_path,
            repo_write_lock=write_lock,
            pause_guard=pause,
            llm_proxy=llm_proxy,
            default_branch=cfg.repo.default_branch,
        )
    )
    admin_app = create_admin_ingress_app(AdminIngressDeps(admin=admin_handler, dispatcher=gateway))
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
        gateway=gateway,
        event_router=event_router,
        timer_scheduler=timer_scheduler,
        dispatcher=company_dispatcher,
        server=server,
    )


def main() -> int:
    """Entry point for `sourdough-server` / `python -m sourdough.server`."""
    data_dir = pathlib.Path(os.environ.get("SOURDOUGH_DATA_DIR", "/data"))
    runtime = build_control_plane(data_dir)
    logger = get_logger("sourdough.server")
    reclaimed, report = runtime.dispatcher.startup_reconcile()
    logger.info(
        "control_plane_ready",
        reclaimed_shifts=len(reclaimed),
        destroyed_sandboxes=report.destroyed_sandboxes if report else 0,
    )
    try:
        asyncio.run(runtime.server.serve())
    finally:
        runtime.state.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
