"""Shift-sticky, cache-aware model/profile routing evaluated once at shift start."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from sourdough.company.dispatch.consolidation import (
    LifecycleEventSpec,
    resolve_execution_profile,
    resolve_execution_profile_ref,
)
from sourdough.company.mission_budgets import evaluate_effective_mission_budget_in_uow
from sourdough.foundation.config import ExecutionProfileConfig, RuntimeConfig
from sourdough.foundation.contracts.proxy import UsageRecordInput
from sourdough.foundation.contracts.state import InboxSettlementUpdate, UnitOfWork
from sourdough.foundation.contracts.state_models import (
    AgentRecord,
    WorkEntryRecord,
    WorkKind,
)
from sourdough.foundation.json_codec import dump_json


@dataclass(frozen=True, slots=True)
class ShiftRoutingInput:
    """Immutable shift-start routing features evaluated once before launching a shift."""

    agent: AgentRecord
    config: RuntimeConfig
    is_consolidation: bool = False
    work_kind: WorkKind | None = None
    intent: str | None = None
    escalation_count: int = 0


@dataclass(frozen=True, slots=True)
class ShiftRoutingDecision:
    """Shift-sticky execution profile selection + durable router_reason telemetry tag."""

    profile_ref: str
    profile: ExecutionProfileConfig
    router_reason: str


def _first_compatible_profile(
    agent: AgentRecord,
    config: RuntimeConfig,
    candidates: Sequence[str],
    *,
    exclude_ref: str,
) -> tuple[str, ExecutionProfileConfig] | None:
    for ref in candidates:
        if not ref or ref == exclude_ref:
            continue
        prof = config.execution_profiles.get(ref)
        if prof is None:
            continue
        if prof.adapter == agent.adapter and prof.provider == agent.provider:
            return ref, prof
    return None


def select_shift_execution_profile(inp: ShiftRoutingInput) -> ShiftRoutingDecision:
    """Select one ExecutionProfileConfig for the entire shift (never switched mid-shift)."""
    if inp.is_consolidation:
        ref = resolve_execution_profile_ref(inp.agent, inp.config, is_consolidation=True)
        prof = resolve_execution_profile(inp.agent, inp.config, is_consolidation=True)
        reason = (
            f"consolidation:dreaming_profile:{ref}"
            if inp.config.company.dreaming_profile_ref
            else f"consolidation:default:{ref}"
        )
        return ShiftRoutingDecision(profile_ref=ref, profile=prof, router_reason=reason)

    base_ref = inp.agent.execution_profile_ref
    base_prof = resolve_execution_profile(inp.agent, inp.config, is_consolidation=False)

    if inp.escalation_count > 0:
        upgraded = _first_compatible_profile(
            inp.agent, inp.config, ("escalation", "ceo"), exclude_ref=base_ref
        )
        if upgraded is not None:
            cand_ref, cand_prof = upgraded
            return ShiftRoutingDecision(
                profile_ref=cand_ref,
                profile=cand_prof,
                router_reason=f"escalation:count={inp.escalation_count}:profile={cand_ref}",
            )
        return ShiftRoutingDecision(
            profile_ref=base_ref,
            profile=base_prof,
            router_reason=f"escalation:count={inp.escalation_count}:retained={base_ref}",
        )

    if inp.work_kind == "initiative":
        upgraded = _first_compatible_profile(
            inp.agent, inp.config, ("planning", "initiative", "ceo"), exclude_ref=base_ref
        )
        if upgraded is not None:
            cand_ref, cand_prof = upgraded
            return ShiftRoutingDecision(
                profile_ref=cand_ref,
                profile=cand_prof,
                router_reason=f"work_kind:initiative:profile={cand_ref}",
            )
        return ShiftRoutingDecision(
            profile_ref=base_ref,
            profile=base_prof,
            router_reason=f"work_kind:initiative:retained={base_ref}",
        )

    if inp.intent:
        clean_intent = inp.intent.strip()
        if clean_intent:
            matched = _first_compatible_profile(
                inp.agent,
                inp.config,
                (f"intent:{clean_intent}", clean_intent),
                exclude_ref=base_ref,
            )
            if matched is not None:
                cand_ref, cand_prof = matched
                return ShiftRoutingDecision(
                    profile_ref=cand_ref,
                    profile=cand_prof,
                    router_reason=f"intent:{clean_intent}:profile={cand_ref}",
                )
            return ShiftRoutingDecision(
                profile_ref=base_ref,
                profile=base_prof,
                router_reason=f"intent:{clean_intent}:default={base_ref}",
            )

    return ShiftRoutingDecision(
        profile_ref=base_ref,
        profile=base_prof,
        router_reason=f"default:{base_ref}",
    )


def count_work_escalations(uow: UnitOfWork, work_id: str | None) -> int:
    """Count recorded escalation entries on work_id to inform shift-sticky model routing."""
    if not work_id:
        return 0
    return len(uow.collab.list_work_entries(work_id, kind="escalation", limit=20))


@dataclass(frozen=True, slots=True)
class MissionBudgetCheckInput:
    """Bundled pre-shift mission budget enforcement inputs."""

    work_id: str | None
    shift_id: str
    fencing: int
    now_ns: int
    config: RuntimeConfig | None = None
    executive_agent_id: str = ""
    inflight_usage: Sequence[UsageRecordInput] = ()


def check_mission_budget_before_shift(
    uow: UnitOfWork,
    req: MissionBudgetCheckInput,
) -> LifecycleEventSpec | None:
    """Enforce 100% per-mission delivery budget cap cleanly before creating a shift."""
    if not req.work_id:
        return None
    snap = evaluate_effective_mission_budget_in_uow(
        uow, req.work_id, inflight_usage=req.inflight_usage, config=req.config
    )
    if snap is None or not snap.exhausted:
        return None
    exec_id = req.executive_agent_id or (
        req.config.company.executive_agent_id if req.config else ""
    )
    err = f"mission_budget_exceeded:{snap.work_id}"
    uow.scheduler.settle_inbox_shift_fenced(
        InboxSettlementUpdate(
            shift_id=req.shift_id,
            final_state="dead_letter",
            updated_at_ns=req.now_ns,
            last_error=err,
            fencing_token=req.fencing,
        )
    )
    summary = (
        f"Mission '{snap.work_id}' reached 100% delivery budget cap on {snap.peak_dimension} "
        f"(usd_minor={snap.usd_used_minor}/{snap.budget_usd_minor}, "
        f"tokens={snap.tokens_used}/{snap.budget_tokens}, "
        f"shifts={snap.shifts_used}/{snap.budget_max_shifts}). "
        "Dispatch halted cleanly pending Board or supervisor budget increase."
    )
    uow.collab.add_work_entry(
        WorkEntryRecord(
            entry_id=0,
            work_id=snap.work_id,
            author_id="system",
            kind="escalation",
            body=summary,
            meta_json=dump_json(
                {
                    "kind": "mission_budget_exceeded",
                    "dimension": snap.peak_dimension,
                    "usd_used_minor": snap.usd_used_minor,
                    "budget_usd_minor": snap.budget_usd_minor,
                    "tokens_used": snap.tokens_used,
                    "budget_tokens": snap.budget_tokens,
                    "shifts_used": snap.shifts_used,
                    "budget_max_shifts": snap.budget_max_shifts,
                },
                sort_keys=True,
            ),
            idempotency_key=(
                f"mission_budget_cap:{snap.work_id}:{snap.peak_dimension}:"
                f"{snap.budget_usd_minor}:{snap.budget_tokens}:{snap.budget_max_shifts}"
            ),
            created_at_ns=req.now_ns,
        )
    )
    targets = (exec_id,) if exec_id else ()
    return LifecycleEventSpec(
        topic="company.health_alert",
        agent_id=exec_id or "system",
        shift_id=f"budget:{snap.work_id}",
        occurred_at_ns=req.now_ns,
        actor_id="system",
        resource_ref=f"work:{snap.work_id}",
        target_ids=targets,
        payload={
            "kind": "mission_budget_exceeded",
            "work_id": snap.work_id,
            "dimension": snap.peak_dimension,
            "summary": summary,
        },
    )


__all__ = [
    "MissionBudgetCheckInput",
    "ShiftRoutingDecision",
    "ShiftRoutingInput",
    "check_mission_budget_before_shift",
    "count_work_escalations",
    "select_shift_execution_profile",
]
