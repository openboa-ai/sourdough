"""Pure shift-input builder & exception classifier for CompanyDispatcher (ADR-35, ADR-37)."""

from __future__ import annotations

import pathlib
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Literal, Protocol
from urllib.parse import urlparse

from sourdough.company.context_vm import SessionDecision
from sourdough.company.executive import DEFAULT_EXECUTIVE_AGENT_ID
from sourdough.company.scheduler.inbox import InboxCoordinator
from sourdough.company.wake_context import WakeContextOptions
from sourdough.foundation.config import ExecutionProfileConfig, RuntimeConfig
from sourdough.foundation.contracts.events import EventTransport
from sourdough.foundation.contracts.execution import (
    ConsolidationPlannerPort,
    SessionStore,
    ShiftExecutionInput,
    ShiftExecutionResult,
    ShiftTriggerEvent,
)
from sourdough.foundation.contracts.proxy import PauseGuard, ShiftPrincipal
from sourdough.foundation.contracts.repos import RepoStore
from sourdough.foundation.contracts.sandbox import (
    NetworkEndpointRule,
    ReconcileReport,
    RepoMountSpec,
    SandboxPolicy,
    SandboxResourceLimits,
)
from sourdough.foundation.contracts.state_models import AgentRecord, InboxItemRecord, ShiftStatus
from sourdough.foundation.contracts.types import Clock, IdGenerator
from sourdough.foundation.errors import (
    DomainRefused,
    PolicyDeniedError,
    UnauthorizedError,
    ValidationFailedError,
)
from sourdough.foundation.inbox_payload import decode_inbox_payload

TRANSIENT_BACKOFF_SCHEDULE_SECONDS: tuple[int, ...] = (15, 60, 300, 900, 1800)
MAX_BACKOFF_SECONDS = TRANSIENT_BACKOFF_SCHEDULE_SECONDS[-1]
PERMANENT_SHIFT_ERROR_CODES = frozenset(
    {
        "thrashing_detected",
        "policy_denied",
        "validation_failed",
        "llm_auth_permanent",
    }
)


class ShiftTokenMinter(Protocol):
    """Narrow DIP callback minting/revoking ShiftTokens without importing runtime/proxy/."""

    def mint(self, principal: ShiftPrincipal) -> str: ...
    def revoke_shift(self, shift_id: str) -> bool: ...


@dataclass(frozen=True, slots=True)
class DispatchOutcome:
    """Result returned by CompanyDispatcher.dispatch_agent()."""

    dispatched: bool
    shift_id: str | None = None
    result: ShiftExecutionResult | None = None
    reason: str = ""


@dataclass(frozen=True, slots=True)
class LifecycleEventSpec:
    """Parameters for publishing one lifecycle EventEnvelope from CompanyDispatcher."""

    topic: str
    agent_id: str
    shift_id: str
    occurred_at_ns: int
    payload: dict[str, object]
    actor_id: str | None = None
    resource_ref: str | None = None
    target_ids: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class DispatcherHooks:
    """Optional lifecycle hooks & clocks for CompanyDispatcher."""

    pause_guard: PauseGuard | None = None
    transport: EventTransport | None = None
    sessions: SessionStore | None = None
    repo: RepoStore | None = None
    consolidation: ConsolidationPlannerPort | None = None
    inbox: InboxCoordinator | None = None
    on_shift_settled: Callable[[str], None] | None = None
    reconcile_sandboxes: Callable[[str], ReconcileReport] | None = None
    destroy_agent_sandbox: Callable[[str, str], int] | None = None
    data_dir: pathlib.Path | None = None
    clock: Clock | None = None
    ids: IdGenerator | None = None


def is_permanent_shift_error(error_code: str | None) -> bool:
    """Return True when retrying cannot succeed without operator or policy intervention."""
    return bool(error_code and error_code in PERMANENT_SHIFT_ERROR_CODES)


def retry_backoff_seconds(attempt: int) -> int:
    """Return multi-minute backoff for transient failures (15s, 60s, 300s, 900s, 1800s)."""
    idx = max(0, attempt - 1)
    if idx < len(TRANSIENT_BACKOFF_SCHEDULE_SECONDS):
        return TRANSIENT_BACKOFF_SCHEDULE_SECONDS[idx]
    return MAX_BACKOFF_SECONDS


def classify_shift_exception(exc: Exception) -> str:
    """Map unexpected provisioning/sync/runner exceptions to stable error codes (ADR-35)."""
    if isinstance(exc, PolicyDeniedError):
        return "policy_denied"
    if isinstance(exc, ValidationFailedError):
        return "validation_failed"
    if isinstance(exc, UnauthorizedError):
        msg_lower = str(exc).lower()
        if any(tok in msg_lower for tok in ("relogin", "permanent", "invalid_grant", "reused")):
            return "llm_auth_permanent"
        return "llm_auth_transient"
    msg = str(exc).lower()
    if any(tok in msg for tok in ("git", "clone", "fetch", "reconcile", "conflict")):
        return "git_sync_error"
    if any(tok in msg for tok in ("sandbox", "acquire", "provision", "container", "layer1")):
        return "provisioning_error"
    return "runner_error"


def build_sandbox_policy(config: RuntimeConfig) -> SandboxPolicy:
    parsed = urlparse(config.sandbox_proxy.advertised_url)
    host = parsed.hostname or "control-plane"
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    proto: Literal["http", "https"] = "https" if parsed.scheme == "https" else "http"
    proxy_rule = NetworkEndpointRule(name="sandbox_proxy", host=host, port=port, protocol=proto)
    p = config.sandbox.policy
    return SandboxPolicy(
        read_only_root=p.read_only_root,
        allow_network=p.allow_network,
        allowed_endpoints=(proxy_rule,),
        limits=SandboxResourceLimits(
            memory_mb=p.memory_mb,
            cpu_cores=p.cpu_cores,
            pids_limit=p.pids_limit,
            disk_mb=p.disk_mb,
            idle_timeout_seconds=p.idle_timeout_seconds,
        ),
        frozen=p.frozen,
    )


def resolve_execution_profile_ref(
    agent: AgentRecord, config: RuntimeConfig, *, is_consolidation: bool = False
) -> str:
    """Resolve the exact ExecutionProfileConfig key used for one shift."""
    return (
        config.company.dreaming_profile_ref
        if (is_consolidation and config.company.dreaming_profile_ref)
        else agent.execution_profile_ref
    )


def resolve_execution_profile(
    agent: AgentRecord, config: RuntimeConfig, *, is_consolidation: bool = False
) -> ExecutionProfileConfig:
    ref = resolve_execution_profile_ref(agent, config, is_consolidation=is_consolidation)
    profile = config.execution_profiles.get(ref)
    if profile is None:
        raise DomainRefused(f"ExecutionProfile '{ref}' missing for '{agent.agent_id}'.")
    if profile.adapter != agent.adapter or profile.provider != agent.provider:
        raise DomainRefused(
            f"ExecutionProfile '{ref}' provider mismatch for "
            f"agent '{agent.agent_id}' (immutable {agent.adapter}/{agent.provider}, REQ-AGT-03)."
        )
    return profile


def resolve_shift_max_turns(batch: Sequence[InboxItemRecord], config: RuntimeConfig) -> int:
    """Resolve event-class adaptive turn ceiling capped by max_llm_requests_per_shift (ADR-49)."""
    limits = config.sandbox.policy.event_turn_limits
    topics = [item.topic for item in batch]
    if "memory.consolidation_due" in topics:
        chosen = int(limits.get("memory.consolidation_due", 14))
    else:
        matched = [int(limits[t]) for t in topics if t in limits]
        chosen = max(matched) if matched else int(limits.get("default", 20))
    chosen = max(0, chosen)
    hard_cap = int(config.sandbox.policy.max_llm_requests_per_shift)
    if hard_cap > 0 and chosen > 0:
        return min(chosen, hard_cap)
    return chosen or hard_cap


def to_shift_triggers(items: Sequence[InboxItemRecord]) -> tuple[ShiftTriggerEvent, ...]:
    triggers: list[ShiftTriggerEvent] = []
    for item in items:
        env = decode_inbox_payload(item.event_payload_json)
        is_ext = item.topic.startswith("connector.")
        triggers.append(
            ShiftTriggerEvent(
                event_id=item.event_id,
                topic=item.topic,
                payload=env.to_dict(),
                trust="untrusted_external" if is_ext else "internal",
                source=item.topic.split(".", 1)[0],
            )
        )
    return tuple(triggers)


@dataclass(frozen=True, slots=True)
class ShiftBuildParams:
    """Bundled inputs for constructing one ShiftExecutionInput."""

    cfg: RuntimeConfig
    agent: AgentRecord
    profile: ExecutionProfileConfig
    shift_id: str
    fencing: int
    token: str
    batch: Sequence[InboxItemRecord]
    decision: SessionDecision
    is_cons: bool
    repo_proxy_url: str | None
    authorized_actions: Sequence[str]
    wake_context_md: str = ""
    cold_start_hydration_md: str = ""
    consolidation_digest: bytes | None = None
    consolidation_outcomes_digest: bytes | None = None
    consolidation_feedback_digest: bytes | None = None
    max_turns: int = 0


def build_wake_context_options(
    agent: AgentRecord,
    decision: SessionDecision,
    *,
    is_cons: bool,
    authorized_actions: Sequence[str],
    executive_agent_id: str = DEFAULT_EXECUTIVE_AGENT_ID,
    clock: Clock | None = None,
) -> WakeContextOptions:
    """Build WakeContextOptions for employee radar, Institutional Pulse & MEMORY.md hydration."""
    return WakeContextOptions(
        agent_id=agent.agent_id,
        agent_dir=agent.agent_dir,
        hydrate_memory=not is_cons and (decision.reset_session or decision.is_fresh_scope),
        include_org_radar=(
            agent.agent_id == executive_agent_id or "agent.hire" in authorized_actions
        ),
        include_institutional_pulse=decision.session_scope in {"ops", "consolidation"},
        clock=clock,
    )


def build_shift_input(params: ShiftBuildParams) -> ShiftExecutionInput:
    """Assemble immutable ShiftExecutionInput from claimed state and Context VM decision."""
    cfg, agent, profile = params.cfg, params.agent, params.profile
    proxy_url = params.repo_proxy_url or f"{cfg.sandbox_proxy.advertised_url}/v1/git/repo.git"
    return ShiftExecutionInput(
        instance_id=cfg.instance_id,
        shift_id=params.shift_id,
        agent_id=agent.agent_id,
        name=agent.name,
        role=agent.role,
        fencing_token=params.fencing,
        adapter=agent.adapter,
        provider=agent.provider,
        model=profile.model,
        reasoning_effort=profile.reasoning_effort,
        mission=agent.mission,
        sandbox_image=profile.sandbox_image or cfg.sandbox.image,
        sandbox_policy=build_sandbox_policy(cfg),
        repo_mount=RepoMountSpec(
            mount_path="/repo",
            agent_dir=agent.agent_dir,
            proxy_url=proxy_url,
            branch=cfg.repo.default_branch,
            git_author_name=agent.name,
            git_author_email=f"{agent.agent_id}@{cfg.instance_id}.sourdough",
        ),
        gateway_url=cfg.sandbox_proxy.advertised_url,
        shift_token=params.token,
        triggers=to_shift_triggers(params.batch),
        authorized_actions=tuple(params.authorized_actions),
        is_consolidation=params.is_cons,
        reset_session=params.decision.reset_session,
        shift_timeout_seconds=float(cfg.sandbox.policy.shift_timeout_seconds),
        session_scope=params.decision.session_scope,
        shift_kind="consolidation" if params.is_cons else "standard",
        wake_context_md=params.wake_context_md,
        cold_start_hydration_md=params.cold_start_hydration_md,
        consolidation_digest=params.consolidation_digest,
        consolidation_outcomes_digest=params.consolidation_outcomes_digest,
        consolidation_feedback_digest=params.consolidation_feedback_digest,
        max_turns=params.max_turns,
    )


@dataclass(frozen=True, slots=True)
class SettlementDisposition:
    """Pure inbox settlement decision computed from shift status and attempt counts."""

    final_inbox_state: Literal["done", "queued", "dead_letter"]
    next_attempt_at_ns: int
    max_attempts: int | None


def compute_settlement_disposition(
    batch: Sequence[InboxItemRecord],
    *,
    shift_status: ShiftStatus,
    finished_ns: int,
    max_inbox_attempts: int,
    error_code: str | None = None,
) -> SettlementDisposition:
    """Pure disposition mapping shift outcome, error class & attempt counts to inbox state."""
    if shift_status == "succeeded":
        return SettlementDisposition("done", finished_ns, None)
    if is_permanent_shift_error(error_code):
        return SettlementDisposition("dead_letter", finished_ns, None)
    max_attempt = max((it.attempt_count for it in batch), default=1)
    all_exhausted = bool(batch) and all(it.attempt_count >= max_inbox_attempts for it in batch)
    if all_exhausted:
        return SettlementDisposition("dead_letter", finished_ns, None)
    next_ns = finished_ns + retry_backoff_seconds(max_attempt) * 1_000_000_000
    return SettlementDisposition("queued", next_ns, max_inbox_attempts)


@dataclass(frozen=True, slots=True)
class ClaimedShift:
    """In-memory snapshot of one claimed Shift lease and its session decision."""

    agent: AgentRecord
    profile: ExecutionProfileConfig
    shift_id: str
    fencing: int
    now_ns: int
    batch: Sequence[InboxItemRecord]
    is_cons: bool
    decision: SessionDecision
    work_id: str | None = None
    profile_ref: str = ""


def build_shift_started_spec(claimed: ClaimedShift) -> LifecycleEventSpec:
    """Build canonical shift.started lifecycle event payload."""
    return LifecycleEventSpec(
        topic="shift.started",
        agent_id=claimed.agent.agent_id,
        shift_id=claimed.shift_id,
        occurred_at_ns=claimed.now_ns,
        payload={
            "shift_id": claimed.shift_id,
            "agent_id": claimed.agent.agent_id,
            "work_id": claimed.work_id,
            "fencing_token": claimed.fencing,
            "trigger_count": len(claimed.batch),
            "is_consolidation": claimed.is_cons,
            "session_scope": claimed.decision.session_scope,
            "reset_session": claimed.decision.reset_session,
        },
    )


def build_shift_finished_spec(
    claimed: ClaimedShift,
    result: ShiftExecutionResult,
    *,
    finished_ns: int,
    final_inbox: str,
    next_attempt_ns: int,
) -> LifecycleEventSpec:
    """Build canonical shift.finished lifecycle event payload."""
    max_attempt = max((it.attempt_count for it in claimed.batch), default=1)
    return LifecycleEventSpec(
        topic="shift.finished",
        agent_id=claimed.agent.agent_id,
        shift_id=claimed.shift_id,
        occurred_at_ns=finished_ns,
        payload={
            "shift_id": claimed.shift_id,
            "agent_id": claimed.agent.agent_id,
            "status": result.status,
            "error_code": result.error_code,
            "repo_before_sha": result.repo_before_sha,
            "repo_after_sha": result.repo_after_sha,
            "final_inbox_state": final_inbox,
            "attempt_count": max_attempt,
            "next_attempt_at_ns": next_attempt_ns,
            "no_op": result.no_op,
        },
    )


def build_consolidation_flagged_spec(
    *,
    agent_id: str,
    shift_id: str,
    finished_ns: int,
    result: ShiftExecutionResult,
) -> LifecycleEventSpec:
    """Build canonical agent.consolidation_flagged lifecycle event payload."""
    return LifecycleEventSpec(
        topic="agent.consolidation_flagged",
        agent_id=agent_id,
        shift_id=shift_id,
        occurred_at_ns=finished_ns,
        payload={
            "shift_id": shift_id,
            "agent_id": agent_id,
            "branch": result.consolidation_diverted_branch,
            "reason": "memory_drop_exceeds_50_percent",
            "summary": result.summary or "",
        },
    )


def build_sync_conflict_spec(
    *,
    agent_id: str,
    shift_id: str,
    finished_ns: int,
    result: ShiftExecutionResult,
    executive_agent_id: str = DEFAULT_EXECUTIVE_AGENT_ID,
) -> LifecycleEventSpec | None:
    """Build agent.sync_conflict lifecycle event payload if a Git conflict occurred."""
    conflict_branch = result.sync_conflict_branch
    if not (
        conflict_branch
        or result.error_code == "sync_conflict"
        or "conflict/" in (result.summary or "")
    ):
        return None
    return LifecycleEventSpec(
        topic="agent.sync_conflict",
        agent_id=agent_id,
        shift_id=shift_id,
        occurred_at_ns=finished_ns,
        actor_id="system",
        resource_ref=f"agent:{agent_id}",
        target_ids=tuple(dict.fromkeys((agent_id, executive_agent_id))),
        payload={
            "shift_id": shift_id,
            "agent_id": agent_id,
            "conflict_branch": conflict_branch or "",
            "error_code": result.error_code or "sync_conflict",
            "summary": result.summary or "",
        },
    )
