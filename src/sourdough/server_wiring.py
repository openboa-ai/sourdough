"""Tier 2 Composition Root wiring helpers for sourdough.server (LLM, Git, ports, security)."""

from __future__ import annotations

import os
import pathlib
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass

from sourdough.agent.runner import GitPullResult, GitPushResult
from sourdough.company import (
    ActionGateway,
    AdminAuditDeps,
    AdminEventHub,
    AdminHandlerDeps,
    AdminProductionDeps,
    AgentService,
    AuditService,
    BootstrapDeps,
    CompanyAdminAuditOps,
    CompanyAdminHandler,
    CompanyAdminProductionOps,
    ConnectorService,
    OperationalPauseService,
    PolicyService,
    PublishCoordinator,
    TimerScheduler,
    WorkBoardService,
)
from sourdough.company.admin.events import ShiftProgressUpdate
from sourdough.foundation.config import ConfigManager, RuntimeConfig
from sourdough.foundation.contracts.admin import BackendPortHealthDto
from sourdough.foundation.contracts.events import EventTransport
from sourdough.foundation.contracts.execution import SessionStore, ShiftActionTrace
from sourdough.foundation.contracts.repos import RepoStore
from sourdough.foundation.contracts.sandbox import RepoMountSpec, SandboxHandle, SandboxRuntime
from sourdough.foundation.contracts.secrets import SecretStore
from sourdough.foundation.errors import NotFoundError
from sourdough.foundation.storage import SqlStateStore
from sourdough.foundation.telemetry import TelemetryConfig, configure_telemetry
from sourdough.runtime.events import create_event_transport
from sourdough.runtime.proxy import (
    AdminSecurityConfig,
    LlmProxyService,
    ProviderEndpoint,
    ShiftTokenRegistry,
    parse_cors_origins,
)
from sourdough.runtime.repos import (
    GitSyncContext,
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


def resolve_llm_endpoint(
    cfg: RuntimeConfig, provider: str, *, profile_ref: str = ""
) -> ProviderEndpoint | None:
    """Resolve upstream ProviderEndpoint from explicit llm.providers or shift execution_profile."""
    configured = cfg.llm.providers.get(provider)
    if configured is not None:
        return ProviderEndpoint(
            provider=provider,
            upstream_base_url=configured.upstream_base_url,
            secret_ref=configured.secret_ref,
            auth_header=configured.auth_header,
            auth_prefix=configured.auth_prefix,
            billing_mode=configured.billing_mode,
            oauth=configured.oauth,
        )
    defaults = _DEFAULT_PROVIDER_META.get(provider)
    if defaults is None:
        return None
    candidates = []
    if profile_ref and profile_ref in cfg.execution_profiles:
        candidates.append(cfg.execution_profiles[profile_ref])
    candidates.extend(cfg.execution_profiles.values())
    for profile in candidates:
        if profile.provider == provider:
            is_oauth = profile.auth_mode == "subscription_oauth"
            base_url = (
                _CODEX_SUBSCRIPTION_BASE_URL
                if provider == "openai_codex" and is_oauth
                else defaults[0]
            )
            auth_header = "Authorization" if is_oauth else defaults[1]
            auth_prefix = "Bearer " if is_oauth else defaults[2]
            return ProviderEndpoint(
                provider=provider,
                upstream_base_url=base_url,
                secret_ref=profile.secret_ref,
                auth_header=auth_header,
                auth_prefix=auth_prefix,
                billing_mode=profile.billing_mode,
            )
    return None


def git_pull_adapter(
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


def git_push_adapter(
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


def init_ports(
    data_dir: pathlib.Path,
    *,
    sandbox_override: SandboxRuntime | None,
    require_sandbox_available: bool,
) -> tuple[ConfigManager, SqlStateStore, SecretStore, RepoStore, SandboxRuntime, EventTransport]:
    """Instantiate all 5 Pluggable Ports inside data_dir."""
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
    secrets = create_secret_store(cfg.secrets, data_dir=data_dir)
    repo = create_repo_store(cfg.repo, data_dir=data_dir, secret_store=secrets)
    sandbox = sandbox_override or create_sandbox_runtime(
        cfg.sandbox, require_available=require_sandbox_available
    )
    events = create_event_transport(cfg.events, data_dir=data_dir, database_url=db_url)
    return config_mgr, state, secrets, repo, sandbox, events


def resolve_admin_security(
    cfg: RuntimeConfig,
    secrets: SecretStore,
    *,
    admin_ids_provider: Callable[[], Sequence[str]] | None = None,
) -> AdminSecurityConfig:
    """Resolve optional admin bearer token (fail-closed on backend error), CORS, and actors."""
    token = (os.environ.get("SOURDOUGH_ADMIN_TOKEN") or "").strip() or None
    if token is None:
        prefix = "envref" if cfg.secrets.backend == "env" else cfg.secrets.backend
        try:
            resolved = secrets.resolve_secret(f"{prefix}:admin_token").reveal().strip()
            token = resolved or None
        except NotFoundError:
            token = None
    dist_raw = (os.environ.get("SOURDOUGH_CLIENT_DIST") or "").strip()
    dist_dir = pathlib.Path(dist_raw) if dist_raw else None
    admin_ids = tuple(cfg.company.admin_ids)
    return AdminSecurityConfig(
        admin_token=token,
        cors_origins=parse_cors_origins(os.environ.get("SOURDOUGH_CORS_ORIGINS")),
        client_dist_dir=dist_dir,
        allowed_admin_actors=admin_ids,
        default_actor_id=admin_ids[0] if admin_ids else "board:owner",
        admin_ids_provider=admin_ids_provider,
    )


@dataclass(frozen=True, slots=True)
class AdminStackInput:
    """Bounded Composition-Root inputs for assembling :8080 admin handlers (REQ-REF-16)."""

    cfg: RuntimeConfig
    config_mgr: ConfigManager
    state: SqlStateStore
    repo: RepoStore
    sandbox: SandboxRuntime
    events: EventTransport
    tokens: ShiftTokenRegistry
    audit: AuditService
    pause: OperationalPauseService
    policies: PolicyService
    agents: AgentService
    work_board: WorkBoardService
    publish_coordinator: PublishCoordinator
    timers: TimerScheduler
    connectors: ConnectorService
    sessions: SessionStore
    interrupt_shift: Callable[[str, str], Awaitable[bool]]
    gateway: ActionGateway | None = None
    llm_proxy: LlmProxyService | None = None
    plugin_health: BackendPortHealthDto | None = None
    on_secret_mutated: Callable[[str], None] | None = None


def build_admin_stack(
    inp: AdminStackInput,
) -> tuple[AdminEventHub, CompanyAdminHandler, CompanyAdminAuditOps, CompanyAdminProductionOps]:
    """Assemble the :8080 AdminEventHub and all 3 cohesive Admin handler stacks."""
    event_hub = AdminEventHub(inp.events)
    if inp.gateway is not None and inp.llm_proxy is not None:
        wire_shift_progress_stream(event_hub, inp.gateway, inp.llm_proxy)
    admin_handler = CompanyAdminHandler(
        AdminHandlerDeps(
            config_mgr=inp.config_mgr,
            state=inp.state,
            repo=inp.repo,
            pause=inp.pause,
            connectors=inp.connectors,
            bootstrap_deps=BootstrapDeps(
                state=inp.state,
                repo=inp.repo,
                policies=inp.policies,
                agents=inp.agents,
                work_board=inp.work_board,
                timers=inp.timers,
                audit=inp.audit,
                config_provider=lambda: inp.config_mgr.get().config,
            ),
            event_hub=event_hub,
            transport=inp.events,
            sandbox_health_fn=inp.sandbox.is_available,
            events_backend_name=inp.cfg.events.transport,
            sandbox_backend_name=inp.cfg.sandbox.runtime,
            plugin_health=inp.plugin_health,
            on_secret_mutated=inp.on_secret_mutated,
            audit=inp.audit,
        )
    )
    admin_audit = CompanyAdminAuditOps(
        AdminAuditDeps(
            state=inp.state,
            repo=inp.repo,
            transport=inp.events,
            sessions=inp.sessions,
            audit=inp.audit,
            pause_guard=inp.pause,
            revoke_shift_token=inp.tokens.revoke_shift,
            interrupt_shift=inp.interrupt_shift,
            config_provider=lambda: inp.config_mgr.get().config,
        )
    )
    admin_prod = CompanyAdminProductionOps(
        AdminProductionDeps(
            state=inp.state,
            repo=inp.repo,
            config_mgr=inp.config_mgr,
            pause=inp.pause,
            work_board=inp.work_board,
            connectors=inp.connectors,
            publish_coordinator=inp.publish_coordinator,
            transport=inp.events,
            audit=inp.audit,
        )
    )
    return event_hub, admin_handler, admin_audit, admin_prod


def wire_shift_progress_stream(
    event_hub: AdminEventHub,
    gateway: ActionGateway,
    llm_proxy: LlmProxyService,
) -> None:
    """Connect ActionGateway and LlmProxyService live observers to ephemeral shift.progress SSE."""

    def _on_action(aid: str, sid: str, trace: ShiftActionTrace) -> None:
        event_hub.publish_shift_progress(
            ShiftProgressUpdate(
                shift_id=sid,
                agent_id=aid,
                action=trace.action,
                outcome=trace.outcome,
                resource=trace.resource,
            )
        )

    def _on_turn(aid: str, sid: str, model: str, turn: int, delta_tok: int) -> None:
        event_hub.publish_shift_progress(
            ShiftProgressUpdate(
                shift_id=sid,
                agent_id=aid,
                action="llm.turn",
                outcome="allowed",
                resource=model,
                turn=turn,
                delta_tokens=delta_tok,
                model=model,
            )
        )

    gateway.set_on_shift_action(_on_action)
    llm_proxy.set_on_turn_usage(_on_turn)
