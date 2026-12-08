"""Effectful Memory Consolidation loading, planning & outcome finalization (REQ-REF-16)."""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from sourdough.company.dispatch_inputs import (
    LifecycleEventSpec,
    build_consolidation_flagged_spec,
)
from sourdough.foundation.contracts.execution import (
    ConsolidationFeedbackInput,
    ConsolidationOutcomeInput,
    ConsolidationPlan,
    ConsolidationPlannerPort,
    SessionStore,
    ShiftExecutionResult,
)
from sourdough.foundation.contracts.state import StateStore
from sourdough.foundation.contracts.state_models import InboxItemRecord
from sourdough.foundation.contracts.types import normalize_agent_id
from sourdough.foundation.inbox_payload import unwrap_inbox_data


def load_agent_consolidation_feedback(
    state: StateStore,
    agent_id: str,
    *,
    after_entry_id: int,
    after_audit_denied_ns: int = 0,
) -> tuple[ConsolidationFeedbackInput, ...]:
    """Load contrastive critiques, escalations, failed verifications & denied audits (ADR-48)."""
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
        try:
            meta = json.loads(entry.meta_json or "{}")
        except json.JSONDecodeError:
            meta = {}
        out.append(
            ConsolidationOutcomeInput(
                entry_id=entry.entry_id,
                work_id=work.work_id,
                title=work.title,
                expected_outcome=work.expected_outcome,
                outcome_status=work.outcome_status,
                summary=work.outcome_summary,
                body=entry.body,
                meta=meta if isinstance(meta, dict) else {},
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


ADAPTIVE_OUTCOME_THRESHOLD = 3
ADAPTIVE_FEEDBACK_THRESHOLD = 2
ADAPTIVE_SHIFT_THRESHOLD = 10


def maybe_build_adaptive_consolidation_spec(
    *,
    state: StateStore,
    sessions: SessionStore | None,
    consolidation: ConsolidationPlannerPort | None,
    agent_id: str,
    shift_id: str,
    finished_ns: int,
) -> LifecycleEventSpec | None:
    """Emit adaptive memory.consolidation_due when outcomes>=3, feedback>=2, or shifts>=10."""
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
    flagged = finalize_consolidation_outcome(
        consolidation=inp.consolidation,
        agent_id=inp.agent_id,
        shift_id=inp.shift_id,
        result=inp.result,
        cons_plan=inp.cons_plan,
        finished_ns=inp.finished_ns,
    )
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
    *,
    consolidation: ConsolidationPlannerPort | None,
    agent_id: str,
    shift_id: str,
    result: ShiftExecutionResult,
    cons_plan: ConsolidationPlan | None,
    finished_ns: int,
) -> LifecycleEventSpec | None:
    """Record diversion or advance consolidation cursors; return optional flagged event spec."""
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
