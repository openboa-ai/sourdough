"""Memory Consolidation planning, shift-input hydration & lifecycle event builders."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal, NotRequired, TypedDict, Unpack
from urllib.parse import urlparse

from sourdough.company.dispatch.context_vm import SessionDecision
from sourdough.company.dispatch.wake_context import WakeContextOptions
from sourdough.company.governance.agents import DEFAULT_EXECUTIVE_AGENT_ID
from sourdough.foundation.config import ExecutionProfileConfig, RuntimeConfig
from sourdough.foundation.contracts.execution import (
    ConsolidationFeedbackInput,
    ConsolidationOutcomeInput,
    ConsolidationPlan,
    ConsolidationPlannerPort,
    SessionStore,
    ShiftExecutionInput,
    ShiftExecutionResult,
    ShiftTriggerEvent,
)
from sourdough.foundation.contracts.sandbox import (
    NetworkEndpointRule,
    RepoMountSpec,
    SandboxPolicy,
    SandboxResourceLimits,
)
from sourdough.foundation.contracts.state import StateStore
from sourdough.foundation.contracts.state_models import (
    AgentRecord,
    InboxItemRecord,
    ShiftStatus,
)
from sourdough.foundation.contracts.types import Clock, normalize_agent_id
from sourdough.foundation.errors import (
    DomainRefused,
    PolicyDeniedError,
    UnauthorizedError,
    ValidationFailedError,
)
from sourdough.foundation.inbox_payload import decode_inbox_payload, unwrap_inbox_data
from sourdough.foundation.json_codec import parse_json_object

ADAPTIVE_OUTCOME_THRESHOLD = 3
ADAPTIVE_FEEDBACK_THRESHOLD = 2
ADAPTIVE_SHIFT_THRESHOLD = 10


class WakeContextBuildOptions(TypedDict):
    """Keyword options for build_wake_context_options."""

    is_cons: bool
    authorized_actions: Sequence[str]
    executive_agent_id: NotRequired[str]
    clock: NotRequired[Clock | None]


class AdaptiveConsolidationOptions(TypedDict):
    """Target agent, shift, and timestamp options for maybe_build_adaptive_consolidation_spec."""

    agent_id: str
    shift_id: str
    finished_ns: int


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
    router_reason: str | None = None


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
    run_token: str = ""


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
            f"agent '{agent.agent_id}' (immutable {agent.adapter}/{agent.provider})."
        )
    return profile


def resolve_shift_max_turns(batch: Sequence[InboxItemRecord], config: RuntimeConfig) -> int:
    """Resolve event-class adaptive turn ceiling capped by max_llm_requests_per_shift."""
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


def build_wake_context_options(
    agent: AgentRecord,
    decision: SessionDecision,
    **opts: Unpack[WakeContextBuildOptions],
) -> WakeContextOptions:
    """Build WakeContextOptions for employee radar, Institutional Pulse & MEMORY.md hydration."""
    is_cons = opts["is_cons"]
    authorized_actions = opts["authorized_actions"]
    executive_agent_id = opts.get("executive_agent_id", DEFAULT_EXECUTIVE_AGENT_ID)
    clock = opts.get("clock")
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
        run_token=params.run_token,
    )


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
            "cleanup_incomplete": result.cleanup_incomplete,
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


def load_agent_consolidation_feedback(
    state: StateStore,
    agent_id: str,
    *,
    after_entry_id: int,
    after_audit_denied_ns: int = 0,
) -> tuple[ConsolidationFeedbackInput, ...]:
    """Load contrastive critiques, escalations, failed verifications & denied audits."""
    clean = normalize_agent_id(agent_id)
    with state.begin_read() as ro:
        work_fb = ro.collab.list_feedback_for_agent(clean, after_entry_id=after_entry_id, limit=40)
        denied = ro.audit.list_entries(actor_id=f"agent:{clean}", outcome="denied", limit=15)
    out: list[ConsolidationFeedbackInput] = []
    for entry, work in work_fb:
        kind_lit: Literal["review_feedback", "escalation", "verification_failed"] = (
            "verification_failed"
            if entry.kind == "verification"
            else ("escalation" if entry.kind == "escalation" else "review_feedback")
        )
        out.append(
            ConsolidationFeedbackInput(
                entry_id=entry.entry_id,
                source_kind=kind_lit,
                work_id=work.work_id,
                summary=work.title,
                body=entry.body[:600],
                created_at_ns=entry.created_at_ns,
            )
        )
    for rec in denied:
        if rec.occurred_at_ns <= after_audit_denied_ns:
            continue
        out.append(
            ConsolidationFeedbackInput(
                entry_id=0,
                source_kind="audit_denied",
                work_id="",
                summary=f"Policy denied {rec.action} on {rec.resource}",
                body=f"reason={rec.reason_code}",
                created_at_ns=rec.occurred_at_ns,
            )
        )
    return tuple(out)


def load_agent_consolidation_outcomes(
    state: StateStore, agent_id: str, *, after_entry_id: int
) -> tuple[ConsolidationOutcomeInput, ...]:
    """Load post-cursor work_entries(kind='outcome') for an employee's consolidation shift."""
    with state.begin_read() as ro:
        pairs = ro.collab.list_outcomes_for_agent(agent_id, after_entry_id=after_entry_id, limit=50)
    out: list[ConsolidationOutcomeInput] = []
    for entry, work in pairs:
        meta = parse_json_object(entry.meta_json)
        out.append(
            ConsolidationOutcomeInput(
                entry_id=entry.entry_id,
                work_id=work.work_id,
                title=work.title,
                expected_outcome=work.expected_outcome,
                outcome_status=work.outcome_status,
                summary=work.outcome_summary,
                body=entry.body,
                meta=meta,
                created_at_ns=entry.created_at_ns,
            )
        )
    return tuple(out)


def extract_consolidation_min_shifts(batch: Sequence[InboxItemRecord]) -> int:
    """Read optional `min_shifts` threshold from a memory.consolidation_due inbox batch."""
    for item in batch:
        if item.topic != "memory.consolidation_due":
            continue
        data = unwrap_inbox_data(item.event_payload_json)
        val = data.get("min_shifts")
        if isinstance(val, int) and not isinstance(val, bool) and val >= 1:
            return val
    return 1


def plan_agent_consolidation(
    *,
    state: StateStore,
    sessions: SessionStore,
    consolidation: ConsolidationPlannerPort,
    agent_id: str,
    batch: Sequence[InboxItemRecord],
) -> ConsolidationPlan:
    """Assemble shift, outcome, and contrastive feedback inputs for consolidation planning."""
    recent = sessions.read_recent(agent_id, limit=200)
    outcomes = load_agent_consolidation_outcomes(
        state, agent_id, after_entry_id=consolidation.read_outcome_cursor(agent_id)
    )
    feedback = load_agent_consolidation_feedback(
        state,
        agent_id,
        after_entry_id=consolidation.read_feedback_cursor(agent_id),
        after_audit_denied_ns=consolidation.read_audit_denied_cursor(agent_id),
    )
    return consolidation.plan(
        agent_id,
        recent,
        recent_outcomes=outcomes,
        recent_feedback=feedback,
        min_shifts=extract_consolidation_min_shifts(batch),
    )


def maybe_build_adaptive_consolidation_spec(
    *,
    state: StateStore,
    sessions: SessionStore | None,
    consolidation: ConsolidationPlannerPort | None,
    **opts: Unpack[AdaptiveConsolidationOptions],
) -> LifecycleEventSpec | None:
    """Emit adaptive memory.consolidation_due when outcomes>=3, feedback>=2, or shifts>=10."""
    agent_id = opts["agent_id"]
    shift_id = opts["shift_id"]
    finished_ns = opts["finished_ns"]
    if consolidation is None or sessions is None:
        return None
    with state.begin_read() as ro:
        active_items = (
            *ro.scheduler.list_inbox_items(agent_id=agent_id, state="queued", limit=50),
            *ro.scheduler.list_inbox_items(agent_id=agent_id, state="running", limit=10),
        )
    if any(it.topic == "memory.consolidation_due" for it in active_items):
        return None
    plan = plan_agent_consolidation(
        state=state,
        sessions=sessions,
        consolidation=consolidation,
        agent_id=agent_id,
        batch=(),
    )
    if not (
        plan.outcome_count >= ADAPTIVE_OUTCOME_THRESHOLD
        or plan.feedback_count >= ADAPTIVE_FEEDBACK_THRESHOLD
        or plan.activity_shift_count >= ADAPTIVE_SHIFT_THRESHOLD
    ):
        return None
    return LifecycleEventSpec(
        topic="memory.consolidation_due",
        agent_id=agent_id,
        shift_id=shift_id,
        occurred_at_ns=finished_ns,
        actor_id="system",
        resource_ref=f"agent:{agent_id}",
        target_ids=(agent_id,),
        payload={
            "reason": "adaptive_threshold",
            "outcomes": plan.outcome_count,
            "feedback": plan.feedback_count,
            "shifts": plan.activity_shift_count,
        },
    )


@dataclass(frozen=True, slots=True)
class PostShiftConsolidationInput:
    """Bundled inputs for post-shift consolidation finalization & adaptive Dreaming check."""

    state: StateStore
    sessions: SessionStore | None
    consolidation: ConsolidationPlannerPort | None
    claimed_is_cons: bool
    agent_id: str
    shift_id: str
    result: ShiftExecutionResult
    cons_plan: ConsolidationPlan | None
    finished_ns: int


def collect_post_shift_consolidation_specs(
    inp: PostShiftConsolidationInput,
) -> list[LifecycleEventSpec]:
    """Finalize consolidation cursor/diversion and trigger adaptive Dreaming if due."""
    specs: list[LifecycleEventSpec] = []
    flagged = finalize_consolidation_outcome(inp)
    if flagged is not None:
        specs.append(flagged)
    if not inp.claimed_is_cons and inp.result.status == "succeeded" and not inp.result.no_op:
        adaptive = maybe_build_adaptive_consolidation_spec(
            state=inp.state,
            sessions=inp.sessions,
            consolidation=inp.consolidation,
            agent_id=inp.agent_id,
            shift_id=inp.shift_id,
            finished_ns=inp.finished_ns,
        )
        if adaptive is not None:
            specs.append(adaptive)
    return specs


def finalize_consolidation_outcome(
    inp: PostShiftConsolidationInput,
) -> LifecycleEventSpec | None:
    """Record diversion or advance consolidation cursors; return optional flagged event spec."""
    consolidation = inp.consolidation
    agent_id = inp.agent_id
    shift_id = inp.shift_id
    result = inp.result
    cons_plan = inp.cons_plan
    finished_ns = inp.finished_ns
    if result.consolidation_diverted_branch:
        if consolidation is not None:
            consolidation.record_diversion(
                agent_id,
                result.consolidation_diverted_branch,
                shift_id=cons_plan.newest_shift_id if cons_plan else None,
                updated_at_ns=finished_ns,
            )
        return build_consolidation_flagged_spec(
            agent_id=agent_id, shift_id=shift_id, finished_ns=finished_ns, result=result
        )
    if (
        cons_plan is not None
        and cons_plan.should_run
        and (
            cons_plan.newest_shift_id
            or cons_plan.newest_outcome_entry_id is not None
            or cons_plan.newest_feedback_entry_id is not None
            or cons_plan.newest_audit_denied_ns is not None
        )
        and result.status == "succeeded"
        and consolidation is not None
    ):
        consolidation.advance_cursor(
            agent_id,
            cons_plan.newest_shift_id,
            updated_at_ns=finished_ns,
            outcome_entry_id=cons_plan.newest_outcome_entry_id,
            feedback_entry_id=cons_plan.newest_feedback_entry_id,
            audit_denied_ns=cons_plan.newest_audit_denied_ns,
        )
    return None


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


@dataclass(frozen=True, slots=True)
class SettlementDisposition:
    """Pure inbox settlement decision computed from shift status and attempt counts."""

    final_inbox_state: Literal["done", "queued", "dead_letter"]
    next_attempt_at_ns: int
    max_attempts: int | None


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
    """Map unexpected provisioning/sync/runner exceptions to stable error codes."""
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
