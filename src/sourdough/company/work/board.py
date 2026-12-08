"""Unified Work-Centric OS board service: CRUD, relations, review, entries & outcomes."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Sequence
from dataclasses import dataclass, replace

from sourdough.company.governance.agents import resolve_executive_from_provider
from sourdough.company.work.entries import (
    AddWorkEntryInput,
    WorkEntryResult,
    execute_add_entry,
    has_open_blocking_elicitations,
    validate_parent_hierarchy,
)
from sourdough.company.work.events import (
    build_create_events,
    clean_agent_id,
    resolve_active_agent_target,
    verify_linked_branches_merged,
    verify_linked_branches_pushed,
)
from sourdough.company.work.models import (
    CreateWorkInput,
    UpdateWorkInput,
    WorkBoardHooks,
    WorkItemDetails,
)
from sourdough.company.work.outcomes import (
    OutcomeRecordResult,
    RecordOutcomeInput,
    execute_record_outcome,
    schedule_outcome_review_timer,
)
from sourdough.company.work.transitions import (
    FeedbackOutcome,
    FeedbackRecordInput,
    TransitionContext,
    collect_work_transition_events,
    record_review_feedback,
    unresolved_blockers,
)
from sourdough.foundation.contracts.events import EventTransport
from sourdough.foundation.contracts.repos import RepoBranch, RepoStore
from sourdough.foundation.contracts.state import StateStore, UnitOfWork
from sourdough.foundation.contracts.state_models import (
    WorkExecutionStats,
    WorkItemRecord,
    WorkQueryFilter,
    WorkRelationRecord,
    WorkStatus,
)
from sourdough.foundation.contracts.types import Clock, IdGenerator, SystemClock, UuidIdGenerator
from sourdough.foundation.errors import (
    NotFoundError,
    PreconditionFailedError,
    ValidationFailedError,
    VersionConflictError,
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
    del uow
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


class WorkBoardService:
    """Manages unified WorkItems, work_entries, directed relations, elicitations & outcomes."""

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

    def _max_review_rounds(self) -> int:
        if self._config_provider is not None:
            return self._config_provider().company.max_review_rounds
        return 3

    def _default_branch(self) -> str:
        if self._config_provider is not None:
            return self._config_provider().repo.default_branch
        return "main"

    def _executive_id(self) -> str:
        return resolve_executive_from_provider(self._config_provider)

    def list_items(self, filt: WorkQueryFilter | None = None) -> Sequence[WorkItemRecord]:
        f = filt or WorkQueryFilter()
        with self._state.begin_read() as ro:
            rows = ro.collab.list_work_items(
                status=f.status,
                assignee_id=clean_agent_id(f.assignee_id),
                kind=f.kind,
                outcome_status=f.outcome_status,
                parent_id=f.parent_id,
                limit=f.limit,
            )
        if f.reviewer_id is not None:
            clean_rev = f.reviewer_id.strip()
            rows = [
                w
                for w in rows
                if (w.reviewer_id or "") == clean_rev
                or clean_agent_id(w.reviewer_id) == clean_agent_id(clean_rev)
            ]
        if f.priority_max is not None:
            rows = [w for w in rows if w.priority <= f.priority_max]
        return rows

    def _assemble_details(
        self,
        ro: UnitOfWork,
        item: WorkItemRecord,
        *,
        include_entries: bool,
        entries_limit: int = 20,
        after_entry_id: int | None = None,
    ) -> WorkItemDetails:
        outgoing, incoming = ro.collab.list_relations(item.work_id)
        blocked_by = tuple(r.source_work_id for r in incoming if r.relation_kind == "blocks")
        dependents = tuple(r.target_work_id for r in outgoing if r.relation_kind == "blocks")
        follows_up = tuple(r.target_work_id for r in outgoing if r.relation_kind == "follows_up")
        followed_by = tuple(r.source_work_id for r in incoming if r.relation_kind == "follows_up")
        relates = tuple(
            dict.fromkeys(
                [r.target_work_id for r in outgoing if r.relation_kind == "relates_to"]
                + [r.source_work_id for r in incoming if r.relation_kind == "relates_to"]
            )
        )
        parent = ro.collab.get_work_item(item.parent_id) if item.parent_id else None
        children = tuple(ro.collab.list_children(item.work_id))
        entries = (
            tuple(
                ro.collab.list_work_entries(
                    item.work_id, limit=entries_limit, after_entry_id=after_entry_id
                )
            )
            if include_entries
            else ()
        )
        open_els = tuple(ro.collab.list_open_elicitations(work_id=item.work_id))
        stats = (
            ro.collab.get_work_execution_stats(item.work_id)
            if include_entries
            else WorkExecutionStats()
        )
        return WorkItemDetails(
            item=item,
            blocked_by=blocked_by,
            dependents=dependents,
            follows_up=follows_up,
            followed_by=followed_by,
            relates_to=relates,
            parent_title=parent.title if parent is not None else None,
            children=children,
            entries=entries,
            open_elicitations=open_els,
            execution_stats=stats,
        )

    def get_details_batch(self, work_ids: Sequence[str]) -> list[WorkItemDetails]:
        out: list[WorkItemDetails] = []
        with self._state.begin_read() as ro:
            for wid in work_ids:
                item = ro.collab.get_work_item(wid)
                if item is not None:
                    out.append(self._assemble_details(ro, item, include_entries=False))
        return out

    def get_details(
        self,
        work_id: str,
        *,
        entries_limit: int = 20,
        after_entry_id: int | None = None,
    ) -> WorkItemDetails:
        with self._state.begin_read() as ro:
            item = ro.collab.get_work_item(work_id)
            if item is None:
                raise NotFoundError(f"Work item '{work_id}' not found.")
            return self._assemble_details(
                ro,
                item,
                include_entries=True,
                entries_limit=entries_limit,
                after_entry_id=after_entry_id,
            )

    async def create_item(self, req: CreateWorkInput) -> tuple[WorkItemRecord, bool]:
        """Create an initiative or work item idempotently, validate hierarchy/DAG & emit wakes."""
        validate_create_input(req)
        now_ns = self._clock.now_ns()
        new_id = self._ids.new_id("wrk")

        with self._state.begin_write() as uow:
            validate_parent_hierarchy(uow, child_kind=req.kind, parent_id=req.parent_id)
            has_open_blocker = check_create_targets(uow, req)
            initial_status: WorkStatus = (
                "triage" if req.status == "triage" else ("blocked" if has_open_blocker else "open")
            )
            saved = uow.collab.create_work_item(
                WorkItemRecord(
                    work_id=new_id,
                    kind=req.kind,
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
                    expected_outcome=req.expected_outcome.strip(),
                    outcome_review_at_ns=resolve_outcome_review_at_ns(
                        req.outcome_review_at_ns, req.outcome_review_after_seconds, now_ns=now_ns
                    ),
                    version=1,
                    due_at_ns=req.due_at_ns,
                    created_at_ns=now_ns,
                    updated_at_ns=now_ns,
                )
            )
            deduped = saved.work_id != new_id
            if not deduped:
                attach_create_relations(uow, saved, req, now_ns=now_ns)
            triage_target = None
            if not deduped and (
                saved.status == "triage" or (saved.status == "open" and saved.assignee_id is None)
            ):
                triage_target = resolve_active_agent_target(uow, self._executive_id())
            uow.commit()

        if not deduped:
            for env in build_create_events(
                saved, req, now_ns=now_ns, triage_target=triage_target, ids=self._ids
            ):
                await self._transport.publish(env)
        return saved, deduped

    def _check_transition_guards(
        self,
        uow: UnitOfWork,
        cur: WorkItemRecord,
        resolved: ResolvedWorkUpdate,
        *,
        actor_id: str,
        branch_snapshot: Sequence[RepoBranch] | None = None,
    ) -> None:
        if (
            cur.status == "needs_input"
            and resolved.status in {"in_review", "done"}
            and has_open_blocking_elicitations(uow, cur.work_id)
        ):
            raise PreconditionFailedError(
                f"Work '{cur.work_id}' has unresolved elicitation(s) awaiting input.",
                hint="Reply to the open elicitation via work.comment first.",
            )
        source: RepoStore | Sequence[RepoBranch] | None = (
            branch_snapshot if branch_snapshot is not None else self._repo
        )
        if cur.status != "in_review" and resolved.status == "in_review":
            verify_linked_branches_pushed(
                source,
                work_id=cur.work_id,
                links_json=resolved.links_json,
                assignee_id=resolved.assignee_id,
                actor_id=actor_id,
            )
        if cur.status != "done" and resolved.status == "done":
            verify_linked_branches_merged(
                source,
                work_id=cur.work_id,
                links_json=resolved.links_json,
                assignee_id=resolved.assignee_id,
                default_branch=self._default_branch(),
            )

    async def update_item(self, req: UpdateWorkInput) -> tuple[WorkItemRecord, tuple[str, ...]]:
        """Apply CAS update, guards, review feedback, parent rollup & outcome timer scheduling."""
        now_ns = self._clock.now_ns()
        clean_fb = req.review_feedback.strip() if req.review_feedback else ""
        # Pre-fetch Git branch state strictly outside SQLite begin_write().
        branch_snapshot: list[RepoBranch] | None = (
            list(await asyncio.to_thread(self._repo.list_branches, prefix="work/"))
            if self._repo is not None and req.status in {"in_review", "done"}
            else None
        )

        with self._state.begin_write() as uow:
            cur = uow.collab.get_work_item(req.work_id)
            if cur is None:
                raise NotFoundError(f"Work item '{req.work_id}' not found.")
            if cur.version != req.expected_version:
                raise VersionConflictError(
                    f"Work item '{cur.work_id}' version mismatch "
                    f"(expected={req.expected_version}, actual={cur.version})."
                )
            next_parent = req.parent_id if req.parent_id is not None else cur.parent_id
            if req.parent_id is not None and req.parent_id != cur.parent_id:
                validate_parent_hierarchy(
                    uow, child_kind=cur.kind, parent_id=next_parent, work_id=cur.work_id
                )
            apply_relation_edits(uow, cur, req, now_ns=now_ns)
            unresolved_now = unresolved_blockers(uow, cur.work_id)
            next_status, next_assignee = resolve_claim_and_status(
                uow, cur, req, unresolved=unresolved_now
            )
            unblocked_self = (
                not req.claim
                and cur.status == "blocked"
                and bool(req.remove_blocked_by)
                and req.status is None
                and not unresolved_now
            )
            if unblocked_self:
                next_status = "open"
            next_links_json = (
                json.dumps(list(req.links)) if req.links is not None else cur.links_json
            )
            next_reviewer = req.reviewer_id if req.reviewer_id is not None else cur.reviewer_id
            self._check_transition_guards(
                uow,
                cur,
                ResolvedWorkUpdate(
                    parent_id=next_parent,
                    status=next_status,
                    assignee_id=next_assignee,
                    reviewer_id=next_reviewer,
                    links_json=next_links_json,
                    now_ns=now_ns,
                ),
                actor_id=req.actor_id,
                branch_snapshot=branch_snapshot,
            )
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
                        shift_id=req.shift_id,
                        executive_agent_id=self._executive_id(),
                    ),
                )
                if fb.escalated_to is not None:
                    next_status = "in_review"
                    next_reviewer = fb.escalated_to

            default_rev_s = (
                self._config_provider().company.default_outcome_review_seconds
                if self._config_provider is not None
                else 86400
            )
            updated_rec = build_updated_record(
                cur,
                req,
                ResolvedWorkUpdate(
                    parent_id=next_parent,
                    status=next_status,
                    assignee_id=next_assignee,
                    reviewer_id=next_reviewer,
                    links_json=next_links_json,
                    now_ns=now_ns,
                    default_outcome_review_seconds=default_rev_s,
                ),
            )
            saved = uow.collab.update_work_item_cas(
                updated_rec, expected_version=req.expected_version
            )
            if cur.status != "done" and saved.status == "done":
                schedule_outcome_review_timer(
                    uow,
                    work=saved,
                    actor_id=req.actor_id,
                    now_ns=now_ns,
                    ids=self._ids,
                    executive_agent_id=self._executive_id(),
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
                    unblocked_self=unblocked_self,
                    executive_agent_id=self._executive_id(),
                ),
                ids=self._ids,
                audit=self._audit,
            )
            uow.commit()

        if (
            cur.status != saved.status
            and saved.status in {"done", "cancelled"}
            and self._on_work_closed is not None
        ):
            self._on_work_closed(saved.work_id)
        for env in emitted_events:
            await self._transport.publish(env)
        return saved, tuple(unblocked_ids)

    async def add_entry(self, req: AddWorkEntryInput) -> WorkEntryResult:
        """Append a typed entry (comment, elicitation, status_update, verification) onto a Work."""
        now_ns = self._clock.now_ns()
        with self._state.begin_write() as uow:
            res = execute_add_entry(
                uow,
                req,
                now_ns=now_ns,
                ids=self._ids,
                executive_agent_id=self._executive_id(),
            )
            uow.commit()
        for env in res.events:
            await self._transport.publish(env)
        return res

    async def record_outcome(self, req: RecordOutcomeInput) -> OutcomeRecordResult:
        """Record observed post-completion outcome & optionally spawn follow-up works."""
        now_ns = self._clock.now_ns()
        with self._state.begin_write() as uow:
            res = execute_record_outcome(
                uow,
                req,
                now_ns=now_ns,
                ids=self._ids,
                executive_agent_id=self._executive_id(),
            )
            uow.commit()
        for env in res.events:
            await self._transport.publish(env)
        return res


__all__ = [
    "CreateWorkInput",
    "ResolvedWorkUpdate",
    "UpdateWorkInput",
    "WorkBoardHooks",
    "WorkBoardService",
    "WorkItemDetails",
]
