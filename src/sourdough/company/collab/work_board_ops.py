"""Pure validation, relation mutation, and record-builder helpers for WorkBoardService."""

from __future__ import annotations

from dataclasses import dataclass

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
from sourdough.foundation.errors import NotFoundError, ValidationFailedError


@dataclass(frozen=True, slots=True)
class ResolvedWorkUpdate:
    """Resolved target state values used to build the updated WorkItemRecord."""

    parent_id: str | None
    status: WorkStatus
    assignee_id: str | None
    reviewer_id: str | None
    links_json: str
    now_ns: int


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


def build_updated_record(
    cur: WorkItemRecord, req: UpdateWorkInput, res: ResolvedWorkUpdate
) -> WorkItemRecord:
    next_expected = (
        req.expected_outcome.strip() if req.expected_outcome is not None else cur.expected_outcome
    )
    next_review_at = (
        req.outcome_review_at_ns
        if req.outcome_review_at_ns is not None
        else cur.outcome_review_at_ns
    )
    next_completed_at = cur.completed_at_ns
    next_outcome_status = cur.outcome_status
    if cur.status != "done" and res.status == "done":
        next_completed_at = res.now_ns
        if next_outcome_status == "none" and (next_expected or next_review_at is not None):
            next_outcome_status = "pending"
    return WorkItemRecord(
        work_id=cur.work_id,
        kind=cur.kind,
        parent_id=res.parent_id,
        idempotency_key=cur.idempotency_key,
        title=req.title.strip() if req.title is not None else cur.title,
        description=req.description if req.description is not None else cur.description,
        priority=req.priority if req.priority is not None else cur.priority,
        status=res.status,
        health=cur.health,
        assignee_id=res.assignee_id,
        reviewer_id=res.reviewer_id,
        created_by=cur.created_by,
        links_json=res.links_json,
        expected_outcome=next_expected,
        outcome_status=next_outcome_status,
        outcome_summary=cur.outcome_summary,
        outcome_review_at_ns=next_review_at,
        version=cur.version,
        due_at_ns=req.due_at_ns if req.due_at_ns is not None else cur.due_at_ns,
        completed_at_ns=next_completed_at,
        created_at_ns=cur.created_at_ns,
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
