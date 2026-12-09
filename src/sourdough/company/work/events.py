"""WorkItem event builders, branch checks, review escalation & parent rollup helpers."""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass

from sourdough.company.events.causal import next_causal_fields
from sourdough.company.governance.agents import DEFAULT_EXECUTIVE_AGENT_ID
from sourdough.company.work.models import CreateWorkInput
from sourdough.foundation.contracts.events import EventEnvelope
from sourdough.foundation.contracts.repos import RepoBranch, RepoStore
from sourdough.foundation.contracts.state import UnitOfWork
from sourdough.foundation.contracts.state_models import WorkEntryRecord, WorkItemRecord
from sourdough.foundation.contracts.types import (
    IdGenerator,
    is_board_principal,
    normalize_agent_id,
)
from sourdough.foundation.errors import PreconditionFailedError
from sourdough.foundation.json_codec import dump_json
from sourdough.foundation.work_branches import extract_work_branches, work_branch_aliases


def clean_agent_id(actor_or_agent: str | None) -> str | None:
    if actor_or_agent is None:
        return None
    cleaned = (
        normalize_agent_id(actor_or_agent)
        if actor_or_agent.startswith("agent:")
        else actor_or_agent.strip()
    )
    return cleaned or None


def normalize_feedback_hash(feedback: str) -> str:
    """Compute canonical SHA-256 fingerprint of review feedback for identical-loop detection."""
    normalized = " ".join(feedback.strip().lower().split())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def is_repeated_feedback(existing_entries: Sequence[WorkEntryRecord], feedback: str) -> bool:
    """Return True if feedback matches the immediately preceding review_feedback entry hash."""
    prev = [e for e in existing_entries if e.kind == "review_feedback"]
    if not prev:
        return False
    prev_hash = prev[-1].body_hash or normalize_feedback_hash(prev[-1].body)
    return prev_hash == normalize_feedback_hash(feedback)


def resolve_active_agent_target(uow: UnitOfWork, candidate: str | None) -> str | None:
    """Return canonical agent_id iff candidate refers to an active non-board AI employee."""
    if not candidate or is_board_principal(candidate):
        return None
    clean = clean_agent_id(candidate)
    if not clean:
        return None
    rec = uow.agents.get(clean)
    return rec.agent_id if rec is not None and rec.status == "active" else None


def resolve_escalation_target(
    uow: UnitOfWork,
    *,
    assignee_id: str | None,
    reviewer_id: str | None,
    executive_agent_id: str = DEFAULT_EXECUTIVE_AGENT_ID,
) -> str:
    """Route escalated peer review to active executive unless already involved (-> board:owner)."""
    a_norm = clean_agent_id(assignee_id)
    r_norm = clean_agent_id(reviewer_id)
    if a_norm != executive_agent_id and r_norm != executive_agent_id:
        executive = resolve_active_agent_target(uow, executive_agent_id)
        if executive is not None:
            return executive
    return "board:owner"


def verify_linked_branches_pushed(
    repo: RepoStore | Sequence[RepoBranch] | None,
    *,
    work_id: str,
    links_json: str,
    assignee_id: str | None = None,
    actor_id: str | None = None,
) -> None:
    """Fail closed (409) when moving work to in_review with a linked work/* branch not pushed."""
    if repo is None:
        return
    raw_branches = extract_work_branches(links_json)
    if not raw_branches:
        return
    branches = repo if isinstance(repo, Sequence) else repo.list_branches(prefix="work/")
    existing = {b.name for b in branches}
    actor_agent = clean_agent_id(actor_id)
    for branch in raw_branches:
        aliases = work_branch_aliases(dump_json([branch], sort_keys=False), assignee_id)
        if any(a in existing for a in aliases):
            continue
        owner_hint = ""
        if actor_agent and not branch.startswith(f"work/{actor_agent}/"):
            slug = branch.rsplit("/", 1)[-1] or "deliverable"
            owner_hint = (
                f" Push to your own branch 'work/{actor_agent}/{slug}' (not '{branch}') and "
            )
        else:
            owner_hint = f" Run 'git push origin {branch}' and "
        raise PreconditionFailedError(
            f"Cannot submit work item '{work_id}' to 'in_review': linked branch '{branch}' "
            "does not exist on origin yet.",
            hint=(
                f"{owner_hint.strip()} run company.publish(mode='propose', branch=..., "
                f"work_id='{work_id}') before requesting review."
            ),
        )


def verify_linked_branches_merged(
    repo: RepoStore | Sequence[RepoBranch] | None,
    *,
    work_id: str,
    links_json: str,
    assignee_id: str | None = None,
    default_branch: str = "main",
) -> None:
    """Fail closed (409) when marking work done while any linked work/* branch is unmerged."""
    if repo is None:
        return
    linked_branches = work_branch_aliases(links_json, assignee_id)
    if not linked_branches:
        return
    branches = repo if isinstance(repo, Sequence) else repo.list_branches(prefix="work/")
    by_name = {b.name: b for b in branches}
    for branch in linked_branches:
        info = by_name.get(branch)
        if info is not None and not info.merged:
            raise PreconditionFailedError(
                f"Cannot mark work item '{work_id}' as 'done' while linked branch '{branch}' "
                f"still has unmerged commits against '{default_branch}'.",
                hint=(
                    f"Run company.publish(mode='merge', branch='{branch}', "
                    f"work_id='{work_id}', complete_work=true) to merge and complete atomically."
                ),
            )


def resolve_completed_target(
    uow: UnitOfWork,
    *,
    created_by: str,
    actor_id: str,
) -> tuple[str, ...]:
    """Target work.completed to active creator agent when distinct from completing actor."""
    creator = resolve_active_agent_target(uow, created_by)
    actor = clean_agent_id(actor_id)
    return (creator,) if creator is not None and creator != actor else ()


def build_create_events(
    saved: WorkItemRecord,
    req: CreateWorkInput,
    *,
    now_ns: int,
    triage_target: str | None,
    ids: IdGenerator,
) -> list[EventEnvelope]:
    """Build creation, triage, assignment, or ready-unassigned events for a new WorkItem."""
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


@dataclass(frozen=True, slots=True)
class ParentRollupInput:
    """Parameters for checking and emitting a work.children_completed rollup event."""

    saved: WorkItemRecord
    actor_id: str
    now_ns: int
    causal: tuple[int, str, str | None]
    executive_agent_id: str = DEFAULT_EXECUTIVE_AGENT_ID


def build_parent_rollup_event(
    uow: UnitOfWork,
    params: ParentRollupInput,
    *,
    ids: IdGenerator,
) -> EventEnvelope | None:
    """Emit work.children_completed when all non-cancelled siblings of parent_id reach done."""
    saved = params.saved
    if not saved.parent_id:
        return None
    siblings = uow.collab.list_children(saved.parent_id)
    active_siblings = [s for s in siblings if s.status != "cancelled"]
    if not active_siblings or not all(s.status == "done" for s in active_siblings):
        return None
    parent = uow.collab.get_work_item(saved.parent_id)
    if parent is None or parent.status in {"done", "cancelled"}:
        return None
    target: str | None = None
    for candidate in (parent.assignee_id, parent.created_by, params.executive_agent_id):
        resolved = resolve_active_agent_target(uow, candidate)
        if resolved is not None:
            target = resolved
            break
    ev_id = ids.new_id("ev")
    loop_depth, corr_id, causation_id = params.causal
    return EventEnvelope(
        event_id=ev_id,
        topic="work.children_completed",
        source="core.collab",
        actor_id="system",
        resource_ref=f"work:{parent.work_id}",
        target_ids=(target,) if target else (),
        dedupe_key=f"work-children-done:{parent.work_id}:by:{saved.work_id}",
        correlation_id=corr_id or ev_id,
        causation_id=causation_id,
        loop_depth=loop_depth,
        occurred_at_ns=params.now_ns,
        payload={
            "work_id": parent.work_id,
            "parent_id": parent.work_id,
            "parent_title": parent.title,
            "completed_child_id": saved.work_id,
            "triggered_by_actor": params.actor_id,
            "child_count": len(active_siblings),
        },
    )


@dataclass(frozen=True, slots=True)
class EscalationEventInput:
    """Parameters for building a peer-review escalation board.escalation envelope."""

    saved: WorkItemRecord
    actor_id: str
    escalation_target: str
    reason: str
    review_round: int
    feedback: str
    now_ns: int
    trigger_loop_depth: int = 0
    correlation_id: str = ""
    causation_id: str | None = None


def build_escalation_event(params: EscalationEventInput, *, ids: IdGenerator) -> EventEnvelope:
    """Build board.escalation event halting peer review ping-pong."""
    ev_id = ids.new_id("ev")
    loop_depth, corr_id, caus_id = next_causal_fields(
        actor_id=params.actor_id,
        trigger_loop_depth=params.trigger_loop_depth,
        correlation_id=params.correlation_id,
        causation_id=params.causation_id,
        fallback_correlation_id=ev_id,
    )
    target = params.escalation_target
    targets = (target,) if not is_board_principal(target) else ()
    return EventEnvelope(
        event_id=ev_id,
        topic="board.escalation",
        source="core.collab",
        actor_id=params.actor_id,
        resource_ref=f"work:{params.saved.work_id}",
        target_ids=targets,
        dedupe_key=f"work-escalation:{params.saved.work_id}:r{params.review_round}",
        correlation_id=corr_id,
        causation_id=caus_id,
        loop_depth=loop_depth,
        occurred_at_ns=params.now_ns,
        payload={
            "work_id": params.saved.work_id,
            "title": params.saved.title,
            "reason": params.reason,
            "review_round": params.review_round,
            "escalation_target": target,
            "review_feedback": params.feedback,
        },
    )
