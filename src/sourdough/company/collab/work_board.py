"""Domain-neutral Dependency-Aware Shared Work Board service (REQ-COL-04..05)."""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass

from sourdough.foundation.contracts.events import EventEnvelope, EventTransport
from sourdough.foundation.contracts.state import StateStore, UnitOfWork
from sourdough.foundation.contracts.state_models import (
    ChannelRecord,
    MessageRecord,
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


@dataclass(frozen=True, slots=True)
class WorkItemDetails:
    """Rich work item view bundling item, blockers, dependents & linked thread root."""

    item: WorkItemRecord
    blocked_by: tuple[str, ...]
    dependents: tuple[str, ...]


def _unresolved_blockers(uow: UnitOfWork, work_id: str) -> list[str]:
    unresolved: list[str] = []
    for blocker_id in uow.collab.list_blockers(work_id):
        blocker = uow.collab.get_work_item(blocker_id)
        if blocker is None or blocker.status != "done":
            unresolved.append(blocker_id)
    return unresolved


def _clean_agent_id(actor_or_agent: str | None) -> str | None:
    if actor_or_agent is None:
        return None
    if actor_or_agent.startswith("agent:"):
        return actor_or_agent.removeprefix("agent:")
    return actor_or_agent


class WorkBoardService:
    """Manages domain-neutral work_items, CAS claiming, acyclic DAG & auto-unblocking."""

    def __init__(
        self,
        *,
        state: StateStore,
        transport: EventTransport,
        clock: Clock | None = None,
        ids: IdGenerator | None = None,
    ) -> None:
        self._state = state
        self._transport = transport
        self._clock: Clock = clock or SystemClock()
        self._ids: IdGenerator = ids or UuidIdGenerator()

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
                status=status, assignee_id=_clean_agent_id(assignee_id), limit=limit
            )
        if reviewer_id is not None:
            clean_rev = reviewer_id.strip()
            rows = [
                w
                for w in rows
                if (w.reviewer_id or "") == clean_rev
                or _clean_agent_id(w.reviewer_id) == _clean_agent_id(clean_rev)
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
        """Create a work item idempotently with optional acyclic blocked_by dependencies."""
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
                assignee_id=_clean_agent_id(req.assignee_id),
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
            targets = (saved.assignee_id,) if saved.assignee_id else ()
            await self._transport.publish(
                EventEnvelope(
                    event_id=self._ids.new_id("ev"),
                    topic="work.created",
                    source="core.collab",
                    actor_id=req.created_by,
                    resource_ref=f"work:{saved.work_id}",
                    target_ids=targets,
                    dedupe_key=f"work-created:{saved.work_id}",
                    occurred_at_ns=now_ns,
                    payload={
                        "work_id": saved.work_id,
                        "title": saved.title,
                        "status": saved.status,
                    },
                )
            )
        return saved, deduped

    def _unblock_dependents(
        self, uow: UnitOfWork, *, done_work_id: str, actor_id: str, now_ns: int
    ) -> tuple[list[str], list[EventEnvelope]]:
        unblocked: list[str] = []
        events: list[EventEnvelope] = []
        for dep_id in uow.collab.list_dependents(done_work_id):
            dep = uow.collab.get_work_item(dep_id)
            if dep is None or dep.status != "blocked" or _unresolved_blockers(uow, dep_id):
                continue
            uow.collab.update_work_item_cas(
                WorkItemRecord(
                    **{
                        **{f: getattr(dep, f) for f in WorkItemRecord.__dataclass_fields__},
                        "status": "open",
                        "updated_at_ns": now_ns,
                    }
                ),
                expected_version=dep.version,
            )
            unblocked.append(dep_id)
            events.append(
                EventEnvelope(
                    event_id=self._ids.new_id("ev"),
                    topic="work.unblocked",
                    source="core.collab",
                    actor_id=actor_id,
                    resource_ref=f"work:{dep_id}",
                    target_ids=(dep.assignee_id,) if dep.assignee_id else (),
                    dedupe_key=f"work-unblocked:{dep_id}:by:{done_work_id}",
                    occurred_at_ns=now_ns,
                    payload={"work_id": dep_id, "unblocked_by": done_work_id},
                )
            )
        return unblocked, events

    def _apply_claim_guard(
        self, uow: UnitOfWork, cur: WorkItemRecord, req: UpdateWorkInput
    ) -> tuple[WorkStatus, str | None]:
        if not req.claim:
            next_assignee = (
                _clean_agent_id(req.assignee_id) if req.assignee_id is not None else cur.assignee_id
            )
            return req.status or cur.status, next_assignee
        if cur.status != "open":
            raise PreconditionFailedError(
                f"Cannot claim work '{cur.work_id}' in status '{cur.status}'."
            )
        unresolved = _unresolved_blockers(uow, cur.work_id)
        if unresolved and not req.override_blockers:
            raise PreconditionFailedError(
                f"Work '{cur.work_id}' is blocked by unresolved items: {unresolved}.",
                hint="Wait for blockers to reach 'done' or pass override_blockers=true.",
            )
        return "in_progress", _clean_agent_id(req.actor_id)

    def _record_review_feedback(
        self,
        uow: UnitOfWork,
        *,
        cur: WorkItemRecord,
        next_assignee: str | None,
        actor_id: str,
        feedback: str,
        now_ns: int,
    ) -> tuple[int, int, str | None]:
        thread_root_id = cur.thread_root_id
        ch = uow.collab.get_channel_by_name("general")
        if ch is None:
            channels = uow.collab.list_channels()
            ch = channels[0] if channels else None
        if ch is None:
            ch = ChannelRecord(
                channel_id=self._ids.new_id("ch"),
                kind="public",
                name="general",
                topic="Company-wide coordination",
                created_by=actor_id,
                created_at_ns=now_ns,
            )
            uow.collab.create_channel(ch)
        if thread_root_id is None:
            root_msg = uow.collab.post_message(
                MessageRecord(
                    message_id=0,
                    channel_id=ch.channel_id,
                    sender_id=actor_id,
                    thread_root_id=None,
                    idempotency_key=None,
                    body=f"[Work {cur.work_id}] {cur.title}",
                    mentions_json="[]",
                    links_json=json.dumps([f"work:{cur.work_id}"]),
                    created_at_ns=now_ns,
                )
            )
            thread_root_id = root_msg.message_id
        existing_thread = uow.collab.list_thread_messages(thread_root_id, limit=200)
        review_round = (
            sum(1 for m in existing_thread if m.body.startswith("[Changes Requested")) + 1
        )
        wake_target = _clean_agent_id(next_assignee)
        if wake_target:
            rec = uow.agents.get(wake_target)
            if rec is None or rec.status != "active":
                wake_target = None
        if wake_target is None:
            ceo = uow.agents.get("ceo")
            if ceo is not None and ceo.status == "active":
                wake_target = "ceo"
        target_channel_id = existing_thread[0].channel_id if existing_thread else ch.channel_id
        mentions = [wake_target] if wake_target else []
        uow.collab.post_message(
            MessageRecord(
                message_id=0,
                channel_id=target_channel_id,
                sender_id=actor_id,
                thread_root_id=thread_root_id,
                idempotency_key=None,
                body=f"[Changes Requested · Round {review_round}] {feedback}",
                mentions_json=json.dumps(mentions),
                links_json=json.dumps([f"work:{cur.work_id}"]),
                created_at_ns=now_ns,
            )
        )
        return thread_root_id, review_round, wake_target

    async def update_item(self, req: UpdateWorkInput) -> tuple[WorkItemRecord, tuple[str, ...]]:
        """Apply CAS update, claim guards, DAG validation & emit review/unblocked events."""
        now_ns = self._clock.now_ns()
        unblocked_ids: list[str] = []
        emitted_events: list[EventEnvelope] = []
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
            next_thread_root = cur.thread_root_id
            review_round = 0
            wake_target: str | None = None
            if clean_fb:
                next_thread_root, review_round, wake_target = self._record_review_feedback(
                    uow,
                    cur=cur,
                    next_assignee=next_assignee,
                    actor_id=req.actor_id,
                    feedback=clean_fb,
                    now_ns=now_ns,
                )
            updated_rec = WorkItemRecord(
                work_id=cur.work_id,
                parent_id=cur.parent_id,
                idempotency_key=cur.idempotency_key,
                title=req.title.strip() if req.title is not None else cur.title,
                description=req.description if req.description is not None else cur.description,
                priority=req.priority if req.priority is not None else cur.priority,
                status=next_status,
                assignee_id=next_assignee,
                reviewer_id=req.reviewer_id if req.reviewer_id is not None else cur.reviewer_id,
                created_by=cur.created_by,
                links_json=(
                    json.dumps(list(req.links)) if req.links is not None else cur.links_json
                ),
                thread_root_id=next_thread_root,
                version=cur.version,
                due_at_ns=cur.due_at_ns,
                created_at_ns=cur.created_at_ns,
                updated_at_ns=now_ns,
            )
            saved = uow.collab.update_work_item_cas(
                updated_rec, expected_version=req.expected_version
            )
            if clean_fb:
                emitted_events.append(
                    EventEnvelope(
                        event_id=self._ids.new_id("ev"),
                        topic="work.changes_requested",
                        source="core.collab",
                        actor_id=req.actor_id,
                        resource_ref=f"work:{saved.work_id}",
                        target_ids=(wake_target,) if wake_target else (),
                        dedupe_key=f"work-changes:{saved.work_id}:v{saved.version}",
                        occurred_at_ns=now_ns,
                        payload={
                            "work_id": saved.work_id,
                            "title": saved.title,
                            "review_feedback": clean_fb,
                            "review_round": review_round,
                            "loop_guard_warning": review_round >= 5,
                            "thread_root_id": saved.thread_root_id,
                            "wake_target": wake_target,
                        },
                    )
                )
            if cur.status != "in_review" and saved.status == "in_review":
                rev_target = _clean_agent_id(saved.reviewer_id)
                emitted_events.append(
                    EventEnvelope(
                        event_id=self._ids.new_id("ev"),
                        topic="work.review_requested",
                        source="core.collab",
                        actor_id=req.actor_id,
                        resource_ref=f"work:{saved.work_id}",
                        target_ids=(rev_target,) if rev_target else (),
                        dedupe_key=f"work-review:{saved.work_id}:v{saved.version}",
                        occurred_at_ns=now_ns,
                        payload={"work_id": saved.work_id, "title": saved.title},
                    )
                )
            if cur.status != "done" and saved.status == "done":
                unblocked_ids, unblock_evs = self._unblock_dependents(
                    uow, done_work_id=saved.work_id, actor_id=req.actor_id, now_ns=now_ns
                )
                emitted_events.append(
                    EventEnvelope(
                        event_id=self._ids.new_id("ev"),
                        topic="work.completed",
                        source="core.collab",
                        actor_id=req.actor_id,
                        resource_ref=f"work:{saved.work_id}",
                        target_ids=(),
                        dedupe_key=f"work-done:{saved.work_id}:v{saved.version}",
                        occurred_at_ns=now_ns,
                        payload={
                            "work_id": saved.work_id,
                            "title": saved.title,
                            "unblocked_work_ids": list(unblocked_ids),
                        },
                    )
                )
                emitted_events.extend(unblock_evs)
            uow.commit()

        for env in emitted_events:
            await self._transport.publish(env)
        return saved, tuple(unblocked_ids)
