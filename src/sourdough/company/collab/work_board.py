"""Active Blackboard Shared Work Board service (REQ-COL-04..05, ADR-38, ADR-39)."""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from sourdough.company.audit import AuditService
from sourdough.company.collab.work_events import (
    clean_agent_id,
    verify_linked_branches_merged,
    verify_linked_branches_pushed,
)
from sourdough.company.collab.work_transitions import (
    FeedbackOutcome,
    FeedbackRecordInput,
    TransitionContext,
    collect_work_transition_events,
    record_review_feedback,
    unresolved_blockers,
)
from sourdough.company.events.causal import next_causal_fields
from sourdough.foundation.config import RuntimeConfig
from sourdough.foundation.contracts.events import EventEnvelope, EventTransport
from sourdough.foundation.contracts.repos import RepoStore
from sourdough.foundation.contracts.state import StateStore, UnitOfWork
from sourdough.foundation.contracts.state_models import (
    WorkDependencyRecord,
    WorkItemRecord,
    WorkStatus,
)
from sourdough.foundation.contracts.types import Clock, IdGenerator, SystemClock, UuidIdGenerator
from sourdough.foundation.errors import (
    NotFoundError,
    PreconditionFailedError,
    ValidationFailedError,
)


@dataclass(frozen=True, slots=True)
class CreateWorkInput:
    """Parameters for creating a domain-neutral WorkItem with optional DAG blockers."""

    title: str
    created_by: str
    description: str = ""
    priority: int = 2
    assignee_id: str | None = None
    reviewer_id: str | None = None
    parent_id: str | None = None
    links: tuple[str, ...] = ()
    thread_root_id: int | None = None
    blocked_by: tuple[str, ...] = ()
    idempotency_key: str | None = None
    due_at_ns: int | None = None
    trigger_loop_depth: int = 0
    correlation_id: str = ""
    causation_id: str | None = None


@dataclass(frozen=True, slots=True)
class UpdateWorkInput:
    """Consolidated CAS update (claim, status, assignment, links, DAG edges)."""

    work_id: str
    expected_version: int
    actor_id: str
    claim: bool = False
    override_blockers: bool = False
    status: WorkStatus | None = None
    title: str | None = None
    description: str | None = None
    priority: int | None = None
    assignee_id: str | None = None
    reviewer_id: str | None = None
    links: tuple[str, ...] | None = None
    add_blocked_by: tuple[str, ...] = ()
    review_feedback: str | None = None
    trigger_loop_depth: int = 0
    correlation_id: str = ""
    causation_id: str | None = None


@dataclass(frozen=True, slots=True)
class WorkItemDetails:
    """Rich work item view bundling item, blockers, dependents & linked thread root."""

    item: WorkItemRecord
    blocked_by: tuple[str, ...]
    dependents: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class WorkBoardHooks:
    """Optional collaborator hooks for WorkBoardService (config, repo, audit, scope cleanup)."""

    config_provider: Callable[[], RuntimeConfig] | None = None
    repo: RepoStore | None = None
    audit: AuditService | None = None
    on_work_closed: Callable[[str], None] | None = None


class WorkBoardService:
    """Manages active Blackboard work_items, CAS claiming, DAG unblocking & parent rollup."""

    def __init__(
        self,
        *,
        state: StateStore,
        transport: EventTransport,
        clock: Clock | None = None,
        ids: IdGenerator | None = None,
        hooks: WorkBoardHooks | None = None,
    ) -> None:
        h = hooks or WorkBoardHooks()
        self._state = state
        self._transport = transport
        self._clock: Clock = clock or SystemClock()
        self._ids: IdGenerator = ids or UuidIdGenerator()
        self._config_provider = h.config_provider
        self._repo = h.repo
        self._audit = h.audit
        self._on_work_closed = h.on_work_closed

    def set_on_work_closed(self, callback: Callable[[str], None]) -> None:
        """Register post-wiring callback notifying Context VM when work reaches done/cancelled."""
        self._on_work_closed = callback

    def _max_review_rounds(self) -> int:
        if self._config_provider is not None:
            return self._config_provider().company.max_review_rounds
        return 3

    def _default_branch(self) -> str:
        if self._config_provider is not None:
            return self._config_provider().repo.default_branch
        return "main"

    def list_items(
        self,
        *,
        status: WorkStatus | None = None,
        assignee_id: str | None = None,
        reviewer_id: str | None = None,
        limit: int = 20,
    ) -> Sequence[WorkItemRecord]:
        with self._state.begin_read() as ro:
            rows = ro.collab.list_work_items(
                status=status, assignee_id=clean_agent_id(assignee_id), limit=limit
            )
        if reviewer_id is not None:
            clean_rev = reviewer_id.strip()
            rows = [
                w
                for w in rows
                if (w.reviewer_id or "") == clean_rev
                or clean_agent_id(w.reviewer_id) == clean_agent_id(clean_rev)
            ]
        return rows

    def get_details_batch(self, work_ids: Sequence[str]) -> list[WorkItemDetails]:
        out: list[WorkItemDetails] = []
        with self._state.begin_read() as ro:
            for wid in work_ids:
                item = ro.collab.get_work_item(wid)
                if item is None:
                    continue
                out.append(
                    WorkItemDetails(
                        item=item,
                        blocked_by=tuple(ro.collab.list_blockers(wid)),
                        dependents=tuple(ro.collab.list_dependents(wid)),
                    )
                )
        return out

    def get_details(self, work_id: str) -> WorkItemDetails:
        with self._state.begin_read() as ro:
            item = ro.collab.get_work_item(work_id)
            if item is None:
                raise NotFoundError(f"Work item '{work_id}' not found.")
            blockers = tuple(ro.collab.list_blockers(work_id))
            dependents = tuple(ro.collab.list_dependents(work_id))
        return WorkItemDetails(item=item, blocked_by=blockers, dependents=dependents)

    async def create_item(self, req: CreateWorkInput) -> tuple[WorkItemRecord, bool]:
        """Create a work item idempotently, validate DAG blockers & emit work.assigned."""
        if not req.title.strip():
            raise ValidationFailedError("Work item title cannot be empty.")
        if not (0 <= req.priority <= 4):
            raise ValidationFailedError("Work item priority must be between 0 and 4.")
        now_ns = self._clock.now_ns()
        new_id = self._ids.new_id("wrk")

        with self._state.begin_write() as uow:
            has_open_blocker = False
            for bid in req.blocked_by:
                blocker = uow.collab.get_work_item(bid)
                if blocker is None:
                    raise NotFoundError(f"Blocker work item '{bid}' not found.")
                if blocker.status != "done":
                    has_open_blocker = True
            initial_status: WorkStatus = "blocked" if has_open_blocker else "open"
            candidate = WorkItemRecord(
                work_id=new_id,
                parent_id=req.parent_id,
                idempotency_key=req.idempotency_key,
                title=req.title.strip(),
                description=req.description,
                priority=req.priority,
                status=initial_status,
                assignee_id=clean_agent_id(req.assignee_id),
                reviewer_id=req.reviewer_id,
                created_by=req.created_by,
                links_json=json.dumps(list(req.links)),
                thread_root_id=req.thread_root_id,
                version=1,
                due_at_ns=req.due_at_ns,
                created_at_ns=now_ns,
                updated_at_ns=now_ns,
            )
            saved = uow.collab.create_work_item(candidate)
            deduped = saved.work_id != new_id
            if not deduped:
                for bid in req.blocked_by:
                    uow.collab.add_dependency(WorkDependencyRecord(saved.work_id, bid))
            uow.commit()

        if not deduped:
            await self._publish_create_events(saved, req, now_ns=now_ns)
        return saved, deduped

    async def _publish_create_events(
        self, saved: WorkItemRecord, req: CreateWorkInput, *, now_ns: int
    ) -> None:
        ev_id = self._ids.new_id("ev")
        depth, corr, caus = next_causal_fields(
            actor_id=req.created_by,
            trigger_loop_depth=req.trigger_loop_depth,
            correlation_id=req.correlation_id,
            causation_id=req.causation_id,
            fallback_correlation_id=ev_id,
        )
        actor_agent = clean_agent_id(req.created_by)
        should_wake_assignee = bool(
            saved.assignee_id and saved.assignee_id != actor_agent and saved.status != "blocked"
        )
        await self._transport.publish(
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
                    "title": saved.title,
                    "status": saved.status,
                    "parent_id": saved.parent_id,
                    "assignee_id": saved.assignee_id,
                },
            )
        )
        if should_wake_assignee and saved.assignee_id:
            await self._transport.publish(
                EventEnvelope(
                    event_id=self._ids.new_id("ev"),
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

    def _apply_claim_guard(
        self, uow: UnitOfWork, cur: WorkItemRecord, req: UpdateWorkInput
    ) -> tuple[WorkStatus, str | None]:
        if not req.claim:
            next_assignee = (
                clean_agent_id(req.assignee_id) if req.assignee_id is not None else cur.assignee_id
            )
            return req.status or cur.status, next_assignee
        if cur.status != "open":
            raise PreconditionFailedError(
                f"Cannot claim work '{cur.work_id}' in status '{cur.status}'."
            )
        unresolved = unresolved_blockers(uow, cur.work_id)
        if unresolved and not req.override_blockers:
            raise PreconditionFailedError(
                f"Work '{cur.work_id}' is blocked by unresolved items: {unresolved}.",
                hint="Wait for blockers to reach 'done' or pass override_blockers=true.",
            )
        return "in_progress", clean_agent_id(req.actor_id)

    async def update_item(self, req: UpdateWorkInput) -> tuple[WorkItemRecord, tuple[str, ...]]:
        """Apply CAS update, claim/merge guards, review escalation & parent rollup events."""
        now_ns = self._clock.now_ns()
        clean_fb = req.review_feedback.strip() if req.review_feedback else ""

        with self._state.begin_write() as uow:
            cur = uow.collab.get_work_item(req.work_id)
            if cur is None:
                raise NotFoundError(f"Work item '{req.work_id}' not found.")
            for bid in req.add_blocked_by:
                if uow.collab.get_work_item(bid) is None:
                    raise NotFoundError(f"Blocker work item '{bid}' not found.")
                uow.collab.add_dependency(WorkDependencyRecord(cur.work_id, bid))

            next_status, next_assignee = self._apply_claim_guard(uow, cur, req)
            next_links_json = (
                json.dumps(list(req.links)) if req.links is not None else cur.links_json
            )
            if cur.status != "in_review" and next_status == "in_review":
                verify_linked_branches_pushed(
                    self._repo,
                    work_id=cur.work_id,
                    links_json=next_links_json,
                    assignee_id=next_assignee,
                    actor_id=req.actor_id,
                )
            if cur.status != "done" and next_status == "done":
                verify_linked_branches_merged(
                    self._repo,
                    work_id=cur.work_id,
                    links_json=next_links_json,
                    assignee_id=next_assignee,
                    default_branch=self._default_branch(),
                )

            next_reviewer = req.reviewer_id if req.reviewer_id is not None else cur.reviewer_id
            next_thread_root = cur.thread_root_id
            fb: FeedbackOutcome | None = None
            if clean_fb:
                fb = record_review_feedback(
                    uow,
                    FeedbackRecordInput(
                        cur=cur,
                        next_assignee=next_assignee,
                        next_reviewer=next_reviewer,
                        actor_id=req.actor_id,
                        feedback=clean_fb,
                        max_review_rounds=self._max_review_rounds(),
                        now_ns=now_ns,
                    ),
                    ids=self._ids,
                )
                next_thread_root = fb.thread_root_id
                if fb.escalated_to is not None:
                    next_status = "in_review"
                    next_reviewer = fb.escalated_to

            updated_rec = WorkItemRecord(
                work_id=cur.work_id,
                parent_id=cur.parent_id,
                idempotency_key=cur.idempotency_key,
                title=req.title.strip() if req.title is not None else cur.title,
                description=req.description if req.description is not None else cur.description,
                priority=req.priority if req.priority is not None else cur.priority,
                status=next_status,
                assignee_id=next_assignee,
                reviewer_id=next_reviewer,
                created_by=cur.created_by,
                links_json=next_links_json,
                thread_root_id=next_thread_root,
                version=cur.version,
                due_at_ns=cur.due_at_ns,
                created_at_ns=cur.created_at_ns,
                updated_at_ns=now_ns,
            )
            saved = uow.collab.update_work_item_cas(
                updated_rec, expected_version=req.expected_version
            )
            unblocked_ids, emitted_events = collect_work_transition_events(
                uow,
                TransitionContext(
                    cur=cur,
                    saved=saved,
                    actor_id=req.actor_id,
                    review_feedback=clean_fb,
                    feedback_outcome=fb,
                    now_ns=now_ns,
                    trigger_loop_depth=req.trigger_loop_depth,
                    correlation_id=req.correlation_id,
                    causation_id=req.causation_id,
                ),
                ids=self._ids,
                audit=self._audit,
            )
            uow.commit()

        if saved.status in {"done", "cancelled"} and self._on_work_closed is not None:
            self._on_work_closed(saved.work_id)
        for env in emitted_events:
            await self._transport.publish(env)
        return saved, tuple(unblocked_ids)
