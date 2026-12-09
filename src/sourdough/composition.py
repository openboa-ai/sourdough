"""Tier 2 Composition Root staged immutable builders for sourdough.server."""

from __future__ import annotations

import os
import pathlib
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from sourdough.agent.runner import GitPullResult, GitPushResult
from sourdough.company import (
    AdminAuditDeps,
    AdminEventHub,
    AdminHandlerDeps,
    AdminProductionDeps,
    AgentService,
    ApprovalService,
    ArtifactService,
    AuditService,
    BootstrapDeps,
    BudgetGuardDeps,
    CompanyAdminAuditOps,
    CompanyAdminHandler,
    CompanyAdminProductionOps,
    CompanyBudgetGuard,
    ConnectorService,
    HealthWatchdog,
    LedgerService,
    OperationalPauseService,
    PolicyService,
    PublishCoordinator,
    ReadinessService,
    ReadinessServiceHooks,
    ShiftProgressUpdate,
    SignalService,
    SignalServiceHooks,
    TimerScheduler,
    WorkBoardService,
    WorkValidationService,
)
from sourdough.foundation.config import ConfigManager, RuntimeConfig
from sourdough.foundation.contracts.admin import BackendPortHealthDto
from sourdough.foundation.contracts.events import EventTransport
from sourdough.foundation.contracts.execution import SessionStore, ShiftActionTrace
from sourdough.foundation.contracts.proxy import BudgetGuard
from sourdough.foundation.contracts.repos import BranchVerifier, RepoStore
from sourdough.foundation.contracts.sandbox import RepoMountSpec, SandboxHandle, SandboxRuntime
from sourdough.foundation.contracts.secrets import SecretStore
from sourdough.foundation.contracts.state_models import ConnectorRecord
from sourdough.foundation.deadline import Deadline
from sourdough.foundation.errors import NotFoundError
from sourdough.foundation.storage import SqlStateStore
from sourdough.foundation.telemetry import TelemetryConfig, configure_telemetry
from sourdough.runtime.events import create_event_transport
from sourdough.runtime.proxy import (
    AdminSecurityConfig,
    LlmCredentialManager,
    LlmProxyOptions,
    LlmProxyService,
    ProviderEndpoint,
    ShiftTokenRegistry,
    ShiftUsageTracker,
    parse_cors_origins,
)
from sourdough.runtime.repos import (
    BranchVerifierDeps,
    GitSyncContext,
    SandboxBranchVerifier,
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


def generate_run_token() -> str:
    """Generate a unique per-process run token stamped onto acquired sandboxes."""
    return f"run_{uuid.uuid4().hex[:16]}"


@dataclass(frozen=True, slots=True)
class LlmProxyBuildInput:
    """Immutable staged inputs for constructing Plane 1 LlmProxyService."""

    secrets: SecretStore
    events: EventTransport
    ledger: LedgerService
    cfg_provider: Callable[[], RuntimeConfig]
    usage_tracker: ShiftUsageTracker | None = None
    budget_guard: BudgetGuard | None = None


def build_llm_proxy(
    inp: LlmProxyBuildInput,
) -> tuple[LlmProxyService, LlmCredentialManager]:
    """Assemble Plane 1 LlmProxyService + single-flight LlmCredentialManager cleanly."""
    creds = LlmCredentialManager(inp.secrets, transport=inp.events)
    proxy = LlmProxyService(
        endpoints={},
        secret_store=inp.secrets,
        usage_sink=inp.ledger,
        oauth_refresher=creds,
        endpoint_resolver=lambda prov, profile_ref="": resolve_llm_endpoint(
            inp.cfg_provider(), prov, profile_ref=profile_ref
        ),
        options=LlmProxyOptions(
            max_requests_per_shift=(
                lambda: inp.cfg_provider().sandbox.policy.max_llm_requests_per_shift
            ),
            budget_guard=inp.budget_guard,
            usage_tracker=inp.usage_tracker,
        ),
    )
    return proxy, creds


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


type _GitSyncArgs = tuple[SandboxRuntime, SandboxHandle, RepoMountSpec, str, str, str]


def git_pull_adapter(*args: *_GitSyncArgs) -> GitPullResult:
    rt, handle, mount, token, agent_id, shift_id = args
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
    *args: *_GitSyncArgs,
    deadline: Deadline | None = None,
) -> GitPushResult:
    rt, handle, mount, token, agent_id, shift_id = args
    res = commit_and_push_safety_net(
        rt,
        handle,
        mount,
        shift_token=token,
        agent_id=agent_id,
        shift_id=shift_id,
        deadline=deadline,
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
    cfg: RuntimeConfig = config_mgr.current_config()
    configure_telemetry(
        TelemetryConfig(
            service_name="sourdough-server",
            instance_id=cfg.instance_id,
            otlp_endpoint=os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT") or None,
        )
    )
    db_url = os.environ.get("DATABASE_URL")
    state = SqlStateStore(db_url) if db_url else SqlStateStore.from_data_dir(data_dir)
    with state.begin_read() as ro:
        has_legacy_live = ro.board.get_board_ack("mig0012:legacy_live_connectors") is not None
    if has_legacy_live and config_mgr.materialize_legacy_live_connector_guard():
        cfg = config_mgr.current_config()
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


def make_shift_action_observer(
    event_hub: AdminEventHub,
) -> Callable[[str, str, ShiftActionTrace], None]:
    """Create a pure callback forwarding recorded shift actions to shift.progress SSE."""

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

    return _on_action


def make_turn_usage_observer(
    event_hub: AdminEventHub,
) -> Callable[[str, str, str, int, int], None]:
    """Create a pure callback forwarding LLM turn usage increments to shift.progress SSE."""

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

    return _on_turn


@dataclass(frozen=True, slots=True)
class RuntimeGuardsInput:
    """Bundled Composition-Root inputs for constructing budget & branch verification guards."""

    state: SqlStateStore
    config_mgr: ConfigManager
    pause: OperationalPauseService
    events: EventTransport
    audit: AuditService
    sandbox: SandboxRuntime
    tokens: ShiftTokenRegistry
    usage_tracker: ShiftUsageTracker


def build_runtime_guards(
    inp: RuntimeGuardsInput,
) -> tuple[CompanyBudgetGuard, BranchVerifier]:
    """Construct immutable CompanyBudgetGuard and Plane 1 SandboxBranchVerifier."""
    budget_guard = CompanyBudgetGuard(
        BudgetGuardDeps(
            state=inp.state,
            config_mgr=inp.config_mgr,
            pause=inp.pause,
            transport=inp.events,
            audit=inp.audit,
            inflight_provider=inp.usage_tracker.snapshot_all,
        )
    )
    budget_guard.import_legacy_overrides()
    branch_verifier = SandboxBranchVerifier(
        BranchVerifierDeps(
            sandbox=inp.sandbox,
            tokens=inp.tokens,
            config_provider=inp.config_mgr.current_config,
        )
    )
    return budget_guard, branch_verifier


@dataclass(frozen=True, slots=True)
class IntelligenceBuildInput:
    """Composition-Root inputs for constructing Layer 5 ReadinessService & SignalService."""

    state: SqlStateStore
    config_provider: Callable[[], RuntimeConfig]
    repo: RepoStore
    work_board: WorkBoardService
    artifacts: ArtifactService
    audit: AuditService
    pause: OperationalPauseService
    sandbox: SandboxRuntime
    transport: EventTransport | None = None
    connector_requires_explicit_read_only_fn: Callable[[ConnectorRecord], bool] | None = None


def build_intelligence_services(
    inp: IntelligenceBuildInput,
) -> tuple[ReadinessService, SignalService]:
    """Construct ReadinessService (8 pillars, L1-L5) and SignalService (7d RSI clustering)."""
    readiness = ReadinessService(
        state=inp.state,
        config_provider=inp.config_provider,
        repo=inp.repo,
        hooks=ReadinessServiceHooks(
            work_board=inp.work_board,
            artifacts=inp.artifacts,
            audit=inp.audit,
            sandbox_health_fn=inp.sandbox.is_available,
            active_pauses_fn=lambda: tuple(sorted(inp.pause.list_active().keys())),
            connector_requires_explicit_read_only_fn=inp.connector_requires_explicit_read_only_fn,
        ),
    )
    signals = SignalService(
        state=inp.state,
        hooks=SignalServiceHooks(
            work_board=inp.work_board,
            config_provider=inp.config_provider,
            audit=inp.audit,
            transport=inp.transport,
        ),
    )
    return readiness, signals


@dataclass(frozen=True, slots=True)
class AdminStackInput:
    """Bounded Composition-Root inputs for assembling :8080 admin handlers."""

    cfg: RuntimeConfig
    config_mgr: ConfigManager
    state: SqlStateStore
    repo: RepoStore
    sandbox: SandboxRuntime
    events: EventTransport
    event_hub: AdminEventHub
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
    plugin_health: BackendPortHealthDto | None = None
    on_secret_mutated: Callable[[str], None] | None = None
    has_secret_fn: Callable[[str], bool] | None = None
    alerts_provider: Callable[[], Sequence[Mapping[str, Any]]] | None = None
    budget_status_provider: Callable[[], Mapping[str, Any] | None] | None = None
    approvals: ApprovalService | None = None
    validation: WorkValidationService | None = None
    readiness: ReadinessService | None = None
    signals: SignalService | None = None


def build_active_alerts_provider(
    *,
    watchdog: HealthWatchdog,
    llm_credentials: LlmCredentialManager,
    plugin_health: BackendPortHealthDto | None,
) -> Callable[[], list[dict[str, Any]]]:
    """Compose active operational alerts across Watchdog, LLM OAuth breaker & connector plugins."""

    def _collect() -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = [
            {
                "kind": a.kind,
                "severity": "warning",
                "resource_ref": a.resource_ref,
                "summary": a.summary,
                "details": dict(a.details),
            }
            for a in watchdog.active_alerts()
        ]
        out.extend(
            {
                "kind": "llm_auth_relogin_required",
                "severity": "danger",
                "resource_ref": f"secret:{auth_a.secret_key}",
                "summary": auth_a.message,
                "details": {
                    "secret_key": auth_a.secret_key,
                    "provider": auth_a.provider,
                    "reason_code": auth_a.reason_code,
                },
            }
            for auth_a in llm_credentials.active_alerts()
        )
        if plugin_health is not None and not plugin_health.ok:
            out.append(
                {
                    "kind": "connector_plugin_error",
                    "severity": "warning",
                    "resource_ref": "system:connector_plugins",
                    "summary": plugin_health.detail
                    or "One or more connector plugins failed to load.",
                    "details": {"backend": plugin_health.backend},
                }
            )
        return out

    return _collect


def build_admin_stack(
    inp: AdminStackInput,
) -> tuple[CompanyAdminHandler, CompanyAdminAuditOps, CompanyAdminProductionOps]:
    """Assemble the 3 cohesive :8080 Admin handler stacks over the pre-built AdminEventHub."""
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
                config_provider=inp.config_mgr.current_config,
            ),
            event_hub=inp.event_hub,
            transport=inp.events,
            sandbox_health_fn=inp.sandbox.is_available,
            events_backend_name=inp.cfg.events.transport,
            sandbox_backend_name=inp.cfg.sandbox.runtime,
            plugin_health=inp.plugin_health,
            on_secret_mutated=inp.on_secret_mutated,
            has_secret_fn=inp.has_secret_fn,
            audit=inp.audit,
            autonomous_effect_policy_gate=(
                inp.readiness.enforce_autonomous_effect_policy_gate
                if inp.readiness is not None
                else None
            ),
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
            config_provider=inp.config_mgr.current_config,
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
            alerts_provider=inp.alerts_provider,
            budget_status_provider=inp.budget_status_provider,
            approvals=inp.approvals,
            validation=inp.validation,
            readiness=inp.readiness,
            signals=inp.signals,
        )
    )
    return admin_handler, admin_audit, admin_prod
