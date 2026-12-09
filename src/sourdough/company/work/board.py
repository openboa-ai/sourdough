"""Unified Work-Centric OS board service: CRUD, relations, review, entries & outcomes."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass, replace

from sourdough.company.governance.agents import resolve_executive_from_provider
from sourdough.company.governance.policy_service import is_board_actor
from sourdough.company.work.entries import (
    AddWorkEntryInput,
    WorkEntryResult,
    apply_relation_edits,
    attach_create_relations,
    check_create_targets,
    execute_add_entry,
    has_open_blocking_elicitations,
    validate_create_input,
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
    RepoValidationSnapshot,
    UpdateWorkInput,
    WorkBoardHooks,
    WorkItemDetails,
    validate_work_budget_fields,
)
from sourdough.company.work.outcomes import (
    OutcomeRecordResult,
    OutcomeTimerContext,
    RecordOutcomeInput,
    execute_record_outcome,
    schedule_outcome_review_timer,
)
from sourdough.company.work.transitions import (
    FeedbackOutcome,
    FeedbackRecordInput,
    ResolvedWorkGovernance,
    TransitionContext,
    WorkGovernancePatch,
    collect_work_transition_events,
    record_review_feedback,
    resolve_work_governance_update,
    unresolved_blockers,
)
from sourdough.company.work.validation_spec import (
    assert_work_validation_satisfied,
    canonical_validation_spec_json,
    snapshot_repo_for_validation,
)
from sourdough.foundation.contracts.events import EventTransport
from sourdough.foundation.contracts.repos import RepoBranch, RepoStore
from sourdough.foundation.contracts.state import StateStore, UnitOfWork
from sourdough.foundation.contracts.state_models import (
    WorkExecutionStats,
    WorkItemRecord,
    WorkQueryFilter,
    WorkStatus,
)
from sourdough.foundation.contracts.types import (
    Clock,
    IdGenerator,
    SystemClock,
    UuidIdGenerator,
    is_board_principal,
)
from sourdough.foundation.errors import (
    NotFoundError,
    PreconditionFailedError,
    VersionConflictError,
)
from sourdough.foundation.json_codec import dump_json


@dataclass(frozen=True, slots=True)
class _TransitionSnapshots:
    """Pre-fetched Git snapshots gathered outside begin_write()."""

    branches: tuple[RepoBranch, ...] | None = None
    validation: RepoValidationSnapshot | None = None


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
    governance: ResolvedWorkGovernance | None = None
    candidate_commit_sha: str | None = None


def resolve_outcome_review_at_ns(
    explicit_ns: int | None, after_seconds: int | None, *, now_ns: int
) -> int | None:
    """Resolve explicit timestamp or relative delay into an outcome review timestamp."""
    if explicit_ns is not None:
        return explicit_ns
    if after_seconds is not None and after_seconds > 0:
        return now_ns + after_seconds * 1_000_000_000
    return None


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
    gov = res.governance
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
        validation_spec_json=gov.validation_spec_json if gov else cur.validation_spec_json,
        validation_status=gov.validation_status if gov else cur.validation_status,
        budget_usd_minor=gov.budget_usd_minor if gov else cur.budget_usd_minor,
        budget_tokens=gov.budget_tokens if gov else cur.budget_tokens,
        budget_max_shifts=gov.budget_max_shifts if gov else cur.budget_max_shifts,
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
        self._policies = h.policies
        self._on_work_closed = h.on_work_closed

    def _is_board(self, actor_id: str) -> bool:
        if self._config_provider is not None:
            return is_board_actor(actor_id, self._config_provider())
        return is_board_principal(actor_id)

    def _has_work_grant(self, actor_id: str, action: str, work_id: str) -> bool:
        if self._policies is None:
            return False
        dec = self._policies.authorize(
            actor_id=actor_id,
            action=action,
            resource=f"work:{work_id}",
            record_audit=False,
        )
        return dec.allowed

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
        canonical_spec = (
            canonical_validation_spec_json(req.validation_spec_json)[0]
            if req.validation_spec_json is not None
            else None
        )
        validate_work_budget_fields(req.budget_usd_minor, req.budget_tokens, req.budget_max_shifts)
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
                    links_json=dump_json(list(req.links), sort_keys=False),
                    expected_outcome=req.expected_outcome.strip(),
                    outcome_review_at_ns=resolve_outcome_review_at_ns(
                        req.outcome_review_at_ns, req.outcome_review_after_seconds, now_ns=now_ns
                    ),
                    version=1,
                    due_at_ns=req.due_at_ns,
                    validation_spec_json=canonical_spec,
                    validation_status="pending" if canonical_spec is not None else None,
                    budget_usd_minor=req.budget_usd_minor,
                    budget_tokens=req.budget_tokens,
                    budget_max_shifts=req.budget_max_shifts,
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
        snapshots: _TransitionSnapshots,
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
            snapshots.branches if snapshots.branches is not None else self._repo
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
            eff_spec = (
                resolved.governance.validation_spec_json
                if resolved.governance is not None
                else cur.validation_spec_json
            )
            if eff_spec is not None:
                assert_work_validation_satisfied(
                    uow,
                    replace(
                        cur,
                        links_json=resolved.links_json,
                        assignee_id=resolved.assignee_id,
                        validation_spec_json=eff_spec,
                    ),
                    repo_snapshot=snapshots.validation,
                )

    async def _prefetch_repo_snapshots(self, req: UpdateWorkInput) -> _TransitionSnapshots:
        repo_val = req.repo_validation_snapshot
        if repo_val is None and req.status == "done" and self._repo is not None:
            repo_val = await asyncio.to_thread(
                snapshot_repo_for_validation, self._repo, default_branch=self._default_branch()
            )
        if req.repo_validation_snapshot is None and repo_val is not None:
            return _TransitionSnapshots(
                branches=tuple(b for b in repo_val.branches if b.name.startswith("work/")),
                validation=repo_val,
            )
        if self._repo is not None and req.status in {"in_review", "done"}:
            branches = tuple(await asyncio.to_thread(self._repo.list_branches, prefix="work/"))
            return _TransitionSnapshots(branches=branches, validation=repo_val)
        return _TransitionSnapshots(branches=None, validation=repo_val)

    def _build_governance_patch(self, req: UpdateWorkInput) -> WorkGovernancePatch:
        is_board = self._is_board(req.actor_id)
        spec_mut = req.validation_spec_set or req.validation_spec_json is not None
        usd_set = req.budget_usd_minor_set or req.budget_usd_minor is not None
        tok_set = req.budget_tokens_set or req.budget_tokens is not None
        sh_set = req.budget_max_shifts_set or req.budget_max_shifts is not None
        parent_set = req.parent_id is not None
        has_val = (
            self._has_work_grant(req.actor_id, "work.validation.manage", req.work_id)
            if spec_mut and not is_board
            else False
        )
        has_bud = (
            self._has_work_grant(req.actor_id, "budget.manage", req.work_id)
            if (usd_set or tok_set or sh_set or parent_set) and not is_board
            else False
        )
        return WorkGovernancePatch(
            actor_id=req.actor_id,
            is_board=is_board,
            has_manage_permission=has_val,
            has_budget_manage_permission=has_bud,
            validation_spec_set=spec_mut,
            validation_spec_json=req.validation_spec_json,
            budget_usd_minor_set=usd_set,
            budget_usd_minor=req.budget_usd_minor,
            budget_tokens_set=tok_set,
            budget_tokens=req.budget_tokens,
            budget_max_shifts_set=sh_set,
            budget_max_shifts=req.budget_max_shifts,
            parent_id_set=parent_set,
            next_parent_id=req.parent_id,
        )

    async def update_item(self, req: UpdateWorkInput) -> tuple[WorkItemRecord, tuple[str, ...]]:
        """Apply CAS update, guards, review feedback, parent rollup & outcome timer scheduling."""
        now_ns = self._clock.now_ns()
        clean_fb = req.review_feedback.strip() if req.review_feedback else ""
        # Pre-fetch Git branch state & governance grants strictly outside begin_write().
        snapshots = await self._prefetch_repo_snapshots(req)
        gov_patch = self._build_governance_patch(req)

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
            gov = resolve_work_governance_update(
                uow, cur, gov_patch, audit=self._audit, now_ns=now_ns
            )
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
                dump_json(list(req.links), sort_keys=False)
                if req.links is not None
                else cur.links_json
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
                    governance=gov,
                    candidate_commit_sha=req.candidate_commit_sha,
                ),
                actor_id=req.actor_id,
                snapshots=snapshots,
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
                    governance=gov,
                ),
            )
            saved = uow.collab.update_work_item_cas(
                updated_rec, expected_version=req.expected_version
            )
            if cur.status != "done" and saved.status == "done":
                schedule_outcome_review_timer(
                    uow,
                    saved,
                    OutcomeTimerContext(
                        actor_id=req.actor_id,
                        now_ns=now_ns,
                        ids=self._ids,
                        executive_agent_id=self._executive_id(),
                    ),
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
