"""Pure validation, relation mutation, and record-builder helpers for WorkBoardService."""

from __future__ import annotations

from dataclasses import dataclass, replace

from sourdough.company.collab.work_events import clean_agent_id
from sourdough.company.collab.work_types import CreateWorkInput, UpdateWorkInput
from sourdough.company.events.causal import next_causal_fields
from sourdough.foundation.contracts.events import EventEnvelope
from sourdough.foundation.contracts.state import UnitOfWork
from sourdough.foundation.contracts.state_models import (
    WorkItemRecord,
    WorkRelationRecord,
    WorkStatus,
)
from sourdough.foundation.contracts.types import IdGenerator
from sourdough.foundation.errors import (
    NotFoundError,
    PreconditionFailedError,
    ValidationFailedError,
)


@dataclass(frozen=True, slots=True)
class ResolvedWorkUpdate:
    """Resolved target state values used to build the updated WorkItemRecord."""

    parent_id: str | None
    status: WorkStatus
    assignee_id: str | None
    reviewer_id: str | None
    links_json: str
    now_ns: int
    default_outcome_review_seconds: int = 86400


def resolve_outcome_review_at_ns(
    explicit_ns: int | None, after_seconds: int | None, *, now_ns: int
) -> int | None:
    """Resolve explicit timestamp or relative delay into an outcome review timestamp."""
    if explicit_ns is not None:
        return explicit_ns
    if after_seconds is not None and after_seconds > 0:
        return now_ns + after_seconds * 1_000_000_000
    return None


def validate_create_input(req: CreateWorkInput) -> None:
    if not req.title.strip():
        raise ValidationFailedError("Work item title cannot be empty.")
    if not (0 <= req.priority <= 4):
        raise ValidationFailedError("Work item priority must be between 0 and 4.")
    if req.kind not in {"initiative", "work"}:
        raise ValidationFailedError("Work item kind must be 'initiative' or 'work'.")
    if req.status not in {"open", "triage"}:
        raise ValidationFailedError("Initial work status must be 'open' or 'triage'.")


def check_create_targets(uow: UnitOfWork, req: CreateWorkInput) -> bool:
    has_open_blocker = False
    for bid in req.blocked_by:
        blocker = uow.collab.get_work_item(bid)
        if blocker is None:
            raise NotFoundError(f"Blocker work item '{bid}' not found.")
        if blocker.status != "done":
            has_open_blocker = True
    for target_id in (*req.follows_up, *req.relates_to):
        if uow.collab.get_work_item(target_id) is None:
            raise NotFoundError(f"Related work item '{target_id}' not found.")
    return has_open_blocker


def attach_create_relations(
    uow: UnitOfWork, saved: WorkItemRecord, req: CreateWorkInput, *, now_ns: int
) -> None:
    for bid in req.blocked_by:
        uow.collab.add_relation(
            WorkRelationRecord(bid, saved.work_id, "blocks", req.created_by, now_ns)
        )
    for fid in req.follows_up:
        uow.collab.add_relation(
            WorkRelationRecord(saved.work_id, fid, "follows_up", req.created_by, now_ns)
        )
    for rid in req.relates_to:
        uow.collab.add_relation(
            WorkRelationRecord(saved.work_id, rid, "relates_to", req.created_by, now_ns)
        )


def apply_relation_edits(
    uow: UnitOfWork, cur: WorkItemRecord, req: UpdateWorkInput, *, now_ns: int
) -> None:
    for bid in req.add_blocked_by:
        if uow.collab.get_work_item(bid) is None:
            raise NotFoundError(f"Blocker work item '{bid}' not found.")
        uow.collab.add_relation(
            WorkRelationRecord(bid, cur.work_id, "blocks", req.actor_id, now_ns)
        )
    for bid in req.remove_blocked_by:
        uow.collab.remove_relation(bid, cur.work_id, "blocks")
    for fid in req.add_follows_up:
        if uow.collab.get_work_item(fid) is None:
            raise NotFoundError(f"Follow-up target work item '{fid}' not found.")
        uow.collab.add_relation(
            WorkRelationRecord(cur.work_id, fid, "follows_up", req.actor_id, now_ns)
        )
    for rid in req.add_relates_to:
        if uow.collab.get_work_item(rid) is None:
            raise NotFoundError(f"Related work item '{rid}' not found.")
        uow.collab.add_relation(
            WorkRelationRecord(cur.work_id, rid, "relates_to", req.actor_id, now_ns)
        )


def resolve_claim_and_status(
    uow: UnitOfWork,
    cur: WorkItemRecord,
    req: UpdateWorkInput,
    *,
    unresolved: list[str],
) -> tuple[WorkStatus, str | None]:
    """Resolve target status/assignee enforcing atomic agent-only pull claim invariants."""
    if not req.claim:
        next_assignee = (
            clean_agent_id(req.assignee_id) if req.assignee_id is not None else cur.assignee_id
        )
        next_status = req.status or cur.status
        if cur.status == "triage" and next_status == "open" and unresolved:
            next_status = "blocked"
        return next_status, next_assignee
    if cur.status != "open":
        raise PreconditionFailedError(
            f"Cannot claim work '{cur.work_id}' in status '{cur.status}'."
        )
    if not req.actor_id.startswith("agent:"):
        raise PreconditionFailedError(f"Only agent actors can claim open work '{cur.work_id}'.")
    caller = clean_agent_id(req.actor_id)
    if not caller:
        raise PreconditionFailedError("Invalid agent actor_id for work claim.")
    if cur.assignee_id is not None and cur.assignee_id != caller:
        raise PreconditionFailedError(
            f"Work '{cur.work_id}' is already assigned to '{cur.assignee_id}'."
        )
    if unresolved and not req.override_blockers:
        raise PreconditionFailedError(
            f"Work '{cur.work_id}' is blocked by unresolved items: {unresolved}.",
            hint="Wait for blockers to reach 'done' or pass override_blockers=true.",
        )
    return "in_progress", caller


def build_updated_record(
    cur: WorkItemRecord, req: UpdateWorkInput, res: ResolvedWorkUpdate
) -> WorkItemRecord:
    next_expected = (
        req.expected_outcome.strip() if req.expected_outcome is not None else cur.expected_outcome
    )
    resolved_req_review = resolve_outcome_review_at_ns(
        req.outcome_review_at_ns, req.outcome_review_after_seconds, now_ns=res.now_ns
    )
    next_review_at = (
        resolved_req_review if resolved_req_review is not None else cur.outcome_review_at_ns
    )
    next_completed_at = cur.completed_at_ns
    next_outcome_status = cur.outcome_status
    if cur.status != "done" and res.status == "done":
        next_completed_at = res.now_ns
        if next_review_at is None and next_expected and res.default_outcome_review_seconds > 0:
            next_review_at = res.now_ns + res.default_outcome_review_seconds * 1_000_000_000
        if next_outcome_status == "none" and (next_expected or next_review_at is not None):
            next_outcome_status = "pending"
    elif cur.status != "cancelled" and res.status == "cancelled":
        next_completed_at = res.now_ns
    return replace(
        cur,
        parent_id=res.parent_id,
        title=req.title.strip() if req.title is not None else cur.title,
        description=req.description if req.description is not None else cur.description,
        priority=req.priority if req.priority is not None else cur.priority,
        status=res.status,
        assignee_id=res.assignee_id,
        reviewer_id=res.reviewer_id,
        links_json=res.links_json,
        expected_outcome=next_expected,
        outcome_status=next_outcome_status,
        outcome_review_at_ns=next_review_at,
        due_at_ns=req.due_at_ns if req.due_at_ns is not None else cur.due_at_ns,
        completed_at_ns=next_completed_at,
        updated_at_ns=res.now_ns,
    )


def build_create_events(
    saved: WorkItemRecord,
    req: CreateWorkInput,
    *,
    now_ns: int,
    triage_target: str | None,
    ids: IdGenerator,
) -> list[EventEnvelope]:
    ev_id = ids.new_id("ev")
    depth, corr, caus = next_causal_fields(
        actor_id=req.created_by,
        trigger_loop_depth=req.trigger_loop_depth,
        correlation_id=req.correlation_id,
        causation_id=req.causation_id,
        fallback_correlation_id=ev_id,
    )
    events: list[EventEnvelope] = [
        EventEnvelope(
            event_id=ev_id,
            topic="work.created",
            source="core.collab",
            actor_id=req.created_by,
            resource_ref=f"work:{saved.work_id}",
            target_ids=(),
            dedupe_key=f"work-created:{saved.work_id}",
            correlation_id=corr,
            causation_id=caus,
            loop_depth=depth,
            occurred_at_ns=now_ns,
            payload={
                "work_id": saved.work_id,
                "kind": saved.kind,
                "title": saved.title,
                "status": saved.status,
                "parent_id": saved.parent_id,
                "assignee_id": saved.assignee_id,
            },
        )
    ]
    actor_agent = clean_agent_id(req.created_by)
    if saved.status == "triage" and triage_target and triage_target != actor_agent:
        events.append(
            EventEnvelope(
                event_id=ids.new_id("ev"),
                topic="work.triaged_in",
                source="core.collab",
                actor_id=req.created_by,
                resource_ref=f"work:{saved.work_id}",
                target_ids=(triage_target,),
                dedupe_key=f"work-triaged:{saved.work_id}",
                correlation_id=corr,
                causation_id=caus,
                loop_depth=depth,
                occurred_at_ns=now_ns,
                payload={
                    "work_id": saved.work_id,
                    "title": saved.title,
                    "priority": saved.priority,
                },
            )
        )
        return events
    if saved.assignee_id and saved.assignee_id != actor_agent and saved.status == "open":
        events.append(
            EventEnvelope(
                event_id=ids.new_id("ev"),
                topic="work.assigned",
                source="core.collab",
                actor_id=req.created_by,
                resource_ref=f"work:{saved.work_id}",
                target_ids=(saved.assignee_id,),
                dedupe_key=f"work-assigned:{saved.work_id}:v{saved.version}:{saved.assignee_id}",
                correlation_id=corr,
                causation_id=caus,
                loop_depth=depth,
                occurred_at_ns=now_ns,
                payload={
                    "work_id": saved.work_id,
                    "title": saved.title,
                    "status": saved.status,
                    "assignee_id": saved.assignee_id,
                },
            )
        )
    elif (
        saved.assignee_id is None
        and saved.status == "open"
        and triage_target
        and triage_target != actor_agent
    ):
        events.append(
            EventEnvelope(
                event_id=ids.new_id("ev"),
                topic="work.ready_unassigned",
                source="core.collab",
                actor_id=req.created_by,
                resource_ref=f"work:{saved.work_id}",
                target_ids=(triage_target,),
                dedupe_key=f"work-ready-unassigned:{saved.work_id}:v{saved.version}",
                correlation_id=corr,
                causation_id=caus,
                loop_depth=depth,
                occurred_at_ns=now_ns,
                payload={
                    "work_id": saved.work_id,
                    "title": saved.title,
                    "priority": saved.priority,
                    "status": saved.status,
                },
            )
        )
    return events
