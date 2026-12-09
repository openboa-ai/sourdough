"""Review feedback recording & transition event assembly for WorkBoardService."""

from __future__ import annotations

import json
from dataclasses import dataclass, replace

from sourdough.company.events.causal import next_causal_fields
from sourdough.company.governance.agents import DEFAULT_EXECUTIVE_AGENT_ID
from sourdough.company.governance.audit import AuditEventInput, AuditService
from sourdough.company.work.events import (
    EscalationEventInput,
    ParentRollupInput,
    build_escalation_event,
    build_parent_rollup_event,
    clean_agent_id,
    is_repeated_feedback,
    normalize_feedback_hash,
    resolve_active_agent_target,
    resolve_completed_target,
    resolve_escalation_target,
)
from sourdough.company.work.outcomes import cancel_outcome_review_timers
from sourdough.company.work.validation_spec import (
    assert_can_mutate_validation_spec,
    canonical_validation_spec_json,
    compute_validation_spec_sha256,
)
from sourdough.foundation.contracts.events import EventEnvelope
from sourdough.foundation.contracts.state import UnitOfWork
from sourdough.foundation.contracts.state_models import (
    ValidationStatus,
    WorkEntryKind,
    WorkEntryRecord,
    WorkItemRecord,
)
from sourdough.foundation.contracts.types import IdGenerator, is_board_principal
from sourdough.foundation.errors import PolicyDeniedError, ValidationFailedError
from sourdough.foundation.scrubbing import scrub_text


@dataclass(frozen=True, slots=True)
class FeedbackOutcome:
    """Result of recording review feedback and evaluating escalation circuit breakers."""

    entry_id: int
    review_round: int
    wake_target: str | None
    escalated_to: str | None = None
    escalation_reason: str = ""


@dataclass(frozen=True, slots=True)
class TransitionContext:
    """Grouped parameters for collecting WorkItem state-transition events."""

    cur: WorkItemRecord
    saved: WorkItemRecord
    actor_id: str
    review_feedback: str
    feedback_outcome: FeedbackOutcome | None
    now_ns: int
    trigger_loop_depth: int = 0
    correlation_id: str = ""
    causation_id: str | None = None
    unblocked_self: bool = False
    executive_agent_id: str = DEFAULT_EXECUTIVE_AGENT_ID


@dataclass(frozen=True, slots=True)
class FeedbackRecordInput:
    """Grouped parameters for recording one review round and evaluating circuit breakers."""

    cur: WorkItemRecord
    next_assignee: str | None
    next_reviewer: str | None
    actor_id: str
    feedback: str
    max_review_rounds: int
    now_ns: int
    shift_id: str | None = None
    executive_agent_id: str = DEFAULT_EXECUTIVE_AGENT_ID


def unresolved_blockers(uow: UnitOfWork, work_id: str) -> list[str]:
    unresolved: list[str] = []
    for blocker_id in uow.collab.list_blockers(work_id):
        blocker = uow.collab.get_work_item(blocker_id)
        if blocker is None or blocker.status != "done":
            unresolved.append(blocker_id)
    return unresolved


def record_review_feedback(uow: UnitOfWork, params: FeedbackRecordInput) -> FeedbackOutcome:
    """Record typed work_entry feedback & trip escalation on max_review_rounds or repeat hash."""
    clean_fb = scrub_text(params.feedback.strip())
    existing = uow.collab.list_work_entries(params.cur.work_id, kind="review_feedback", limit=200)
    review_round = len(existing) + 1
    repeated = is_repeated_feedback(existing, clean_fb)
    escalate = review_round >= params.max_review_rounds or repeated
    reason = "repeated_review_feedback" if repeated else "review_round_exceeded"
    esc_target = (
        resolve_escalation_target(
            uow,
            assignee_id=params.next_assignee,
            reviewer_id=params.next_reviewer,
            executive_agent_id=params.executive_agent_id,
        )
        if escalate
        else None
    )
    wake_target = resolve_active_agent_target(uow, params.next_assignee) or (
        resolve_active_agent_target(uow, params.executive_agent_id)
    )

    body_hash = normalize_feedback_hash(clean_fb)
    mentions = [] if escalate else ([wake_target] if wake_target else [])
    kind: WorkEntryKind = "escalation" if escalate else "review_feedback"
    meta = (
        {"reason": reason, "review_round": review_round, "escalated_to": esc_target}
        if escalate
        else {"review_round": review_round}
    )
    entry, _ = uow.collab.add_work_entry(
        WorkEntryRecord(
            entry_id=0,
            work_id=params.cur.work_id,
            author_id=params.actor_id,
            kind=kind,
            body=clean_fb,
            body_hash=body_hash,
            mentions_json=json.dumps(mentions),
            links_json="[]",
            meta_json=json.dumps(meta, sort_keys=True),
            shift_id=params.shift_id,
            created_at_ns=params.now_ns,
        )
    )
    return FeedbackOutcome(
        entry_id=entry.entry_id,
        review_round=review_round,
        wake_target=wake_target,
        escalated_to=esc_target,
        escalation_reason=reason if escalate else "",
    )


def _unblock_dependents(
    uow: UnitOfWork,
    *,
    done_work_id: str,
    actor_id: str,
    now_ns: int,
    causal: tuple[int, str, str | None],
    ids: IdGenerator,
) -> tuple[list[str], list[EventEnvelope]]:
    unblocked: list[str] = []
    events: list[EventEnvelope] = []
    depth, corr, caus = causal
    for dep_id in uow.collab.list_dependents(done_work_id):
        dep = uow.collab.get_work_item(dep_id)
        if dep is None or dep.status != "blocked" or unresolved_blockers(uow, dep_id):
            continue
        uow.collab.update_work_item_cas(
            replace(dep, status="open", updated_at_ns=now_ns),
            expected_version=dep.version,
        )
        unblocked.append(dep_id)
        ev_id = ids.new_id("ev")
        events.append(
            EventEnvelope(
                event_id=ev_id,
                topic="work.unblocked",
                source="core.collab",
                actor_id="system",
                resource_ref=f"work:{dep_id}",
                target_ids=(dep.assignee_id,) if dep.assignee_id else (),
                dedupe_key=f"work-unblocked:{dep_id}:by:{done_work_id}",
                correlation_id=corr or ev_id,
                causation_id=caus,
                loop_depth=depth,
                occurred_at_ns=now_ns,
                payload={
                    "work_id": dep_id,
                    "unblocked_by": done_work_id,
                    "triggered_by_actor": actor_id,
                },
            )
        )
    return unblocked, events


def _append_feedback_events(
    uow: UnitOfWork,
    ctx: TransitionContext,
    *,
    causal: tuple[int, str, str | None],
    ids: IdGenerator,
    audit: AuditService | None,
) -> list[EventEnvelope]:
    fb = ctx.feedback_outcome
    if fb is None:
        return []
    depth, corr, caus = causal
    if fb.escalated_to is not None:
        if audit is not None:
            audit.record_in_uow(
                uow,
                AuditEventInput(
                    actor_id=ctx.actor_id,
                    action="work.escalate",
                    resource=f"work:{ctx.saved.work_id}",
                    outcome="allowed",
                    reason_code=fb.escalation_reason,
                    metadata={
                        "review_round": fb.review_round,
                        "escalation_target": fb.escalated_to,
                        "entry_id": fb.entry_id,
                    },
                ),
                now_ns=ctx.now_ns,
            )
        return [
            build_escalation_event(
                EscalationEventInput(
                    saved=ctx.saved,
                    actor_id=ctx.actor_id,
                    escalation_target=fb.escalated_to,
                    reason=fb.escalation_reason,
                    review_round=fb.review_round,
                    feedback=ctx.review_feedback,
                    now_ns=ctx.now_ns,
                    trigger_loop_depth=ctx.trigger_loop_depth,
                    correlation_id=ctx.correlation_id,
                    causation_id=ctx.causation_id,
                ),
                ids=ids,
            )
        ]
    if not ctx.review_feedback:
        return []
    return [
        EventEnvelope(
            event_id=ids.new_id("ev"),
            topic="work.changes_requested",
            source="core.collab",
            actor_id=ctx.actor_id,
            resource_ref=f"work:{ctx.saved.work_id}",
            target_ids=(fb.wake_target,) if fb.wake_target else (),
            dedupe_key=f"work-changes:{ctx.saved.work_id}:v{ctx.saved.version}",
            correlation_id=corr,
            causation_id=caus,
            loop_depth=depth,
            occurred_at_ns=ctx.now_ns,
            payload={
                "work_id": ctx.saved.work_id,
                "title": ctx.saved.title,
                "entry_id": fb.entry_id,
                "review_feedback": ctx.review_feedback,
                "review_round": fb.review_round,
                "wake_target": fb.wake_target,
            },
        )
    ]


def _should_wake_assignee(cur: WorkItemRecord, saved: WorkItemRecord, actor_id: str) -> bool:
    if not saved.assignee_id or saved.status in {"blocked", "triage", "done", "cancelled"}:
        return False
    if saved.assignee_id == clean_agent_id(actor_id):
        return False
    return saved.assignee_id != cur.assignee_id or (
        saved.status == "open" and cur.status in {"triage", "done", "cancelled", "blocked"}
    )


def _append_cancelled_events(
    uow: UnitOfWork,
    ctx: TransitionContext,
    *,
    causal: tuple[int, str, str | None],
    ids: IdGenerator,
) -> list[EventEnvelope]:
    saved = ctx.saved
    depth, corr, caus = causal
    cancel_outcome_review_timers(uow, saved.work_id, now_ns=ctx.now_ns)
    blocked_deps: list[str] = []
    targets: list[str] = []
    for dep_id in uow.collab.list_dependents(saved.work_id):
        dep = uow.collab.get_work_item(dep_id)
        if dep is None or dep.status in {"done", "cancelled"}:
            continue
        blocked_deps.append(dep_id)
        owner = resolve_active_agent_target(uow, dep.assignee_id)
        if owner is not None and owner not in targets:
            targets.append(owner)
    if blocked_deps and not targets:
        executive = resolve_active_agent_target(uow, ctx.executive_agent_id)
        if executive is not None:
            targets.append(executive)
    events: list[EventEnvelope] = [
        EventEnvelope(
            event_id=ids.new_id("ev"),
            topic="work.cancelled",
            source="core.collab",
            actor_id="system" if blocked_deps else ctx.actor_id,
            resource_ref=f"work:{saved.work_id}",
            target_ids=tuple(targets),
            dedupe_key=f"work-cancelled:{saved.work_id}:v{saved.version}",
            correlation_id=corr,
            causation_id=caus,
            loop_depth=depth,
            occurred_at_ns=ctx.now_ns,
            payload={
                "work_id": saved.work_id,
                "title": saved.title,
                "parent_id": saved.parent_id,
                "blocked_dependent_ids": blocked_deps,
                "triggered_by_actor": ctx.actor_id,
            },
        )
    ]
    rollup = build_parent_rollup_event(
        uow,
        ParentRollupInput(saved, ctx.actor_id, ctx.now_ns, causal, ctx.executive_agent_id),
        ids=ids,
    )
    if rollup is not None:
        events.append(rollup)
    return events


def collect_work_transition_events(
    uow: UnitOfWork,
    ctx: TransitionContext,
    *,
    ids: IdGenerator,
    audit: AuditService | None,
) -> tuple[list[str], list[EventEnvelope]]:
    """Build all authoritative WorkItem state-transition events for one CAS update."""
    causal = next_causal_fields(
        actor_id=ctx.actor_id,
        trigger_loop_depth=ctx.trigger_loop_depth,
        correlation_id=ctx.correlation_id,
        causation_id=ctx.causation_id,
        fallback_correlation_id=ids.new_id("ev"),
    )
    depth, corr, caus = causal
    events = _append_feedback_events(uow, ctx, causal=causal, ids=ids, audit=audit)
    unblocked_ids: list[str] = []
    cur, saved = ctx.cur, ctx.saved

    if ctx.unblocked_self and saved.status == "open":
        unblocked_ids.append(saved.work_id)
        events.append(
            EventEnvelope(
                event_id=ids.new_id("ev"),
                topic="work.unblocked",
                source="core.collab",
                actor_id="system",
                resource_ref=f"work:{saved.work_id}",
                target_ids=(saved.assignee_id,) if saved.assignee_id else (),
                dedupe_key=f"work-unblocked:{saved.work_id}:v{saved.version}",
                correlation_id=corr,
                causation_id=caus,
                loop_depth=depth,
                occurred_at_ns=ctx.now_ns,
                payload={
                    "work_id": saved.work_id,
                    "unblocked_by": "relation_removed",
                    "triggered_by_actor": ctx.actor_id,
                },
            )
        )
    elif _should_wake_assignee(cur, saved, ctx.actor_id) and saved.assignee_id:
        events.append(
            EventEnvelope(
                event_id=ids.new_id("ev"),
                topic="work.assigned",
                source="core.collab",
                actor_id=ctx.actor_id,
                resource_ref=f"work:{saved.work_id}",
                target_ids=(saved.assignee_id,),
                dedupe_key=f"work-assigned:{saved.work_id}:v{saved.version}:{saved.assignee_id}",
                correlation_id=corr,
                causation_id=caus,
                loop_depth=depth,
                occurred_at_ns=ctx.now_ns,
                payload={
                    "work_id": saved.work_id,
                    "title": saved.title,
                    "status": saved.status,
                    "assignee_id": saved.assignee_id,
                },
            )
        )
    elif (
        cur.status == "triage"
        and saved.status == "open"
        and saved.assignee_id is None
        and resolve_active_agent_target(uow, ctx.executive_agent_id) is not None
        and clean_agent_id(ctx.actor_id) != ctx.executive_agent_id
    ):
        events.append(
            EventEnvelope(
                event_id=ids.new_id("ev"),
                topic="work.ready_unassigned",
                source="core.collab",
                actor_id=ctx.actor_id,
                resource_ref=f"work:{saved.work_id}",
                target_ids=(ctx.executive_agent_id,),
                dedupe_key=f"work-ready-unassigned:{saved.work_id}:v{saved.version}",
                correlation_id=corr,
                causation_id=caus,
                loop_depth=depth,
                occurred_at_ns=ctx.now_ns,
                payload={
                    "work_id": saved.work_id,
                    "title": saved.title,
                    "priority": saved.priority,
                    "status": saved.status,
                },
            )
        )

    fb = ctx.feedback_outcome
    entered_review = cur.status != "in_review" and saved.status == "in_review"
    reviewer_swapped = (
        saved.status == "in_review"
        and saved.reviewer_id != cur.reviewer_id
        and (fb is None or fb.escalated_to is None)
    )
    if entered_review or reviewer_swapped:
        rev_raw = saved.reviewer_id or ""
        rev_target = None if is_board_principal(rev_raw) else clean_agent_id(rev_raw)
        events.append(
            EventEnvelope(
                event_id=ids.new_id("ev"),
                topic="work.review_requested",
                source="core.collab",
                actor_id=ctx.actor_id,
                resource_ref=f"work:{saved.work_id}",
                target_ids=(rev_target,) if rev_target else (),
                dedupe_key=f"work-review:{saved.work_id}:v{saved.version}",
                correlation_id=corr,
                causation_id=caus,
                loop_depth=depth,
                occurred_at_ns=ctx.now_ns,
                payload={"work_id": saved.work_id, "title": saved.title},
            )
        )

    if cur.status != "done" and saved.status == "done":
        unblocked_ids, unblock_evs = _unblock_dependents(
            uow,
            done_work_id=saved.work_id,
            actor_id=ctx.actor_id,
            now_ns=ctx.now_ns,
            causal=causal,
            ids=ids,
        )
        rollup = build_parent_rollup_event(
            uow,
            ParentRollupInput(saved, ctx.actor_id, ctx.now_ns, causal, ctx.executive_agent_id),
            ids=ids,
        )
        rollup_targets = frozenset(rollup.target_ids) if rollup is not None else frozenset()
        completed_targets = tuple(
            target
            for target in resolve_completed_target(
                uow, created_by=saved.created_by, actor_id=ctx.actor_id
            )
            if target not in rollup_targets
        )
        events.append(
            EventEnvelope(
                event_id=ids.new_id("ev"),
                topic="work.completed",
                source="core.collab",
                actor_id=ctx.actor_id,
                resource_ref=f"work:{saved.work_id}",
                target_ids=completed_targets,
                dedupe_key=f"work-done:{saved.work_id}:v{saved.version}",
                correlation_id=corr,
                causation_id=caus,
                loop_depth=depth,
                occurred_at_ns=ctx.now_ns,
                payload={
                    "work_id": saved.work_id,
                    "title": saved.title,
                    "parent_id": saved.parent_id,
                    "unblocked_work_ids": list(unblocked_ids),
                },
            )
        )
        events.extend(unblock_evs)
        if rollup is not None:
            events.append(rollup)
    elif cur.status != "cancelled" and saved.status == "cancelled":
        events.extend(_append_cancelled_events(uow, ctx, causal=causal, ids=ids))

    return unblocked_ids, events


def validate_work_budget_fields(
    budget_usd_minor: int | None,
    budget_tokens: int | None,
    budget_max_shifts: int | None,
) -> None:
    """Reject negative per-mission delivery budget caps."""
    for name, val in (
        ("budget_usd_minor", budget_usd_minor),
        ("budget_tokens", budget_tokens),
        ("budget_max_shifts", budget_max_shifts),
    ):
        if val is not None and val < 0:
            raise ValidationFailedError(f"{name} must be >= 0 (got {val}).")


def assert_can_raise_mission_budget(
    cur: WorkItemRecord,
    *,
    actor_id: str,
    is_board: bool,
    has_budget_manage_permission: bool,
    next_usd: int | None,
    next_tokens: int | None,
    next_shifts: int | None,
) -> list[str]:
    """Require Board or explicit 'budget.manage' authority to raise or clear mission caps."""
    checks = (
        ("budget_usd_minor", cur.budget_usd_minor, next_usd),
        ("budget_tokens", cur.budget_tokens, next_tokens),
        ("budget_max_shifts", cur.budget_max_shifts, next_shifts),
    )
    raised = [
        field_name
        for field_name, old_val, new_val in checks
        if old_val is not None and (new_val is None or new_val > old_val)
    ]
    if not raised or is_board or has_budget_manage_permission:
        return raised
    raise PolicyDeniedError(
        f"Actor '{actor_id}' cannot raise or clear '{raised[0]}' on work '{cur.work_id}'.",
        hint="Raising or clearing mission budgets requires Board or explicit 'budget.manage'.",
    )


@dataclass(frozen=True, slots=True)
class WorkGovernancePatch:
    """Validation spec and per-mission budget edits supplied to WorkBoardService.update_item."""

    actor_id: str
    is_board: bool
    has_manage_permission: bool
    has_budget_manage_permission: bool = False
    validation_spec_set: bool = False
    validation_spec_json: str | None = None
    budget_usd_minor_set: bool = False
    budget_usd_minor: int | None = None
    budget_tokens_set: bool = False
    budget_tokens: int | None = None
    budget_max_shifts_set: bool = False
    budget_max_shifts: int | None = None


@dataclass(frozen=True, slots=True)
class ResolvedWorkGovernance:
    """Validated next governance fields for a WorkItemRecord."""

    validation_spec_json: str | None
    validation_status: ValidationStatus | None
    budget_usd_minor: int | None
    budget_tokens: int | None
    budget_max_shifts: int | None


def resolve_work_governance_update(
    uow: UnitOfWork,
    cur: WorkItemRecord,
    patch: WorkGovernancePatch,
    *,
    audit: AuditService | None = None,
    now_ns: int = 0,
) -> ResolvedWorkGovernance:
    """Validate & resolve validation_spec_json + mission budget caps with synchronous audit."""
    next_spec = cur.validation_spec_json
    next_val_status = cur.validation_status
    if patch.validation_spec_set:
        next_spec = (
            canonical_validation_spec_json(patch.validation_spec_json)[0]
            if patch.validation_spec_json is not None
            else None
        )
        if next_spec != cur.validation_spec_json:
            assert_can_mutate_validation_spec(
                cur,
                actor_id=patch.actor_id,
                is_board=patch.is_board,
                has_manage_permission=patch.has_manage_permission,
            )
            next_val_status = "pending" if next_spec is not None else None
            if audit is not None:
                meta = {
                    "had_spec": cur.validation_spec_json is not None,
                    "has_spec": next_spec is not None,
                    "spec_sha256": compute_validation_spec_sha256(next_spec) if next_spec else None,
                }
                ev = AuditEventInput(
                    actor_id=patch.actor_id,
                    action="work.validation.manage",
                    resource=f"work:{cur.work_id}",
                    outcome="allowed",
                    reason_code="validation_spec_updated",
                    metadata=meta,
                )
                audit.record_in_uow(uow, ev, now_ns=now_ns)
    next_usd = patch.budget_usd_minor if patch.budget_usd_minor_set else cur.budget_usd_minor
    next_tok = patch.budget_tokens if patch.budget_tokens_set else cur.budget_tokens
    next_sh = patch.budget_max_shifts if patch.budget_max_shifts_set else cur.budget_max_shifts
    validate_work_budget_fields(next_usd, next_tok, next_sh)
    raised_fields = assert_can_raise_mission_budget(
        cur,
        actor_id=patch.actor_id,
        is_board=patch.is_board,
        has_budget_manage_permission=patch.has_budget_manage_permission,
        next_usd=next_usd,
        next_tokens=next_tok,
        next_shifts=next_sh,
    )
    if raised_fields and audit is not None:
        audit.record_in_uow(
            uow,
            AuditEventInput(
                actor_id=patch.actor_id,
                action="budget.manage",
                resource=f"work:{cur.work_id}",
                outcome="allowed",
                reason_code="mission_budget_raised",
                metadata={"fields": raised_fields},
            ),
            now_ns=now_ns,
        )
    return ResolvedWorkGovernance(
        validation_spec_json=next_spec,
        validation_status=next_val_status,
        budget_usd_minor=next_usd,
        budget_tokens=next_tok,
        budget_max_shifts=next_sh,
    )
