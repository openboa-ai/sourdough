"""Post-completion business Outcome recording & follow-up loop lifecycle."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Literal

from sourdough.company.events.causal import next_causal_fields
from sourdough.company.governance.agents import DEFAULT_EXECUTIVE_AGENT_ID
from sourdough.company.work.entries import (
    extract_entry_mentions,
    resolve_active_agents,
)
from sourdough.company.work.events import (
    clean_agent_id,
    normalize_feedback_hash,
    resolve_active_agent_target,
)
from sourdough.foundation.contracts.events import EventEnvelope
from sourdough.foundation.contracts.state import UnitOfWork
from sourdough.foundation.contracts.state_models import (
    TimerRecord,
    WorkEntryRecord,
    WorkItemRecord,
    WorkOutcomeStatus,
    WorkRelationRecord,
    WorkStatus,
)
from sourdough.foundation.contracts.types import IdGenerator
from sourdough.foundation.errors import (
    NotFoundError,
    PreconditionFailedError,
    ValidationFailedError,
)
from sourdough.foundation.json_codec import JsonMapping, JsonObject, dump_json
from sourdough.foundation.scrubbing import scrub_text

_VALID_VERDICTS = frozenset({"exceeded", "met", "missed", "mixed"})
_VALID_ATTRIBUTIONS = frozenset({"skill", "variance", "process_gap", "external_shock"})

OutcomeVerdict = Literal["exceeded", "met", "missed", "mixed"]
OutcomeAttribution = Literal["skill", "variance", "process_gap", "external_shock"]


@dataclass(frozen=True, slots=True)
class FollowUpWorkSpec:
    """Declarative follow-up WorkItem spawned atomically from a recorded outcome."""

    title: str
    description: str = ""
    priority: int = 2
    assignee_id: str | None = None
    reviewer_id: str | None = None
    expected_outcome: str = ""


@dataclass(frozen=True, slots=True)
class RecordOutcomeInput:
    """Parameters for recording post-completion business outcome & spawning follow-ups."""

    work_id: str
    actor_id: str
    verdict: OutcomeVerdict
    summary: str
    details: str = ""
    attribution: OutcomeAttribution | None = None
    metrics: JsonMapping | None = None
    links: tuple[str, ...] = ()
    mentions: tuple[str, ...] = ()
    follow_ups: tuple[FollowUpWorkSpec, ...] = ()
    idempotency_key: str | None = None
    shift_id: str | None = None
    trigger_loop_depth: int = 0
    correlation_id: str = ""
    causation_id: str | None = None


@dataclass(frozen=True, slots=True)
class OutcomeRecordResult:
    """Result of recording an outcome entry and optional derived follow-up works."""

    entry: WorkEntryRecord
    deduplicated: bool
    work: WorkItemRecord
    follow_up_works: tuple[WorkItemRecord, ...]
    events: tuple[EventEnvelope, ...]


@dataclass(frozen=True, slots=True)
class OutcomeTimerContext:
    """Execution context for scheduling an idempotent outcome review timer."""

    actor_id: str
    now_ns: int
    ids: IdGenerator
    executive_agent_id: str = DEFAULT_EXECUTIVE_AGENT_ID


@dataclass(frozen=True, slots=True)
class _FollowUpSpawnContext:
    """Causal and timing context for spawning follow-up work items."""

    causal: tuple[int, str, str | None]
    now_ns: int
    ids: IdGenerator


def schedule_outcome_review_timer(
    uow: UnitOfWork,
    work: WorkItemRecord,
    ctx: OutcomeTimerContext,
) -> None:
    """Register idempotent one-shot work.outcome_due timer when work completes with review time."""
    if work.outcome_review_at_ns is None:
        return
    owner: str | None = None
    parent = uow.collab.get_work_item(work.parent_id) if work.parent_id else None
    for cand in (work.assignee_id, parent.assignee_id if parent else None, ctx.executive_agent_id):
        resolved = resolve_active_agent_target(uow, cand)
        if resolved is not None:
            owner = resolved
            break
    if owner is None:
        return
    label = f"outcome-review-{work.work_id}"
    for existing in uow.scheduler.list_timers(status="active", limit=500):
        if existing.label == label:
            return
    uow.scheduler.upsert_timer(
        TimerRecord(
            timer_id=ctx.ids.new_id("tmr"),
            agent_id=owner,
            kind="once",
            label=label,
            due_at_ns=work.outcome_review_at_ns,
            timezone="UTC",
            payload_json=dump_json(
                {"topic": "work.outcome_due", "work_id": work.work_id}, sort_keys=False
            ),
            status="active",
            fire_count=0,
            created_by=ctx.actor_id,
            created_at_ns=ctx.now_ns,
            updated_at_ns=ctx.now_ns,
        )
    )


def cancel_outcome_review_timers(uow: UnitOfWork, work_id: str, *, now_ns: int) -> None:
    label = f"outcome-review-{work_id}"
    for timer in uow.scheduler.list_timers(status="active", limit=500):
        if timer.label == label:
            uow.scheduler.update_timer_schedule(
                timer.timer_id,
                due_at_ns=timer.due_at_ns,
                status="cancelled",
                fire_count=timer.fire_count,
                updated_at_ns=now_ns,
            )


def _validate_outcome_request(
    uow: UnitOfWork, req: RecordOutcomeInput
) -> tuple[WorkItemRecord, str]:
    if req.verdict not in _VALID_VERDICTS:
        raise ValidationFailedError(
            "verdict must be one of ('exceeded', 'met', 'missed', 'mixed')."
        )
    if req.attribution is not None and req.attribution not in _VALID_ATTRIBUTIONS:
        raise ValidationFailedError(
            "attribution must be one of ('skill', 'variance', 'process_gap', 'external_shock')."
        )
    summary = scrub_text(req.summary.strip())
    if not summary:
        raise ValidationFailedError("Outcome summary cannot be empty.")
    work = uow.collab.get_work_item(req.work_id)
    if work is None:
        raise NotFoundError(f"Work item '{req.work_id}' not found.")
    if work.status not in {"done", "cancelled"}:
        raise PreconditionFailedError(
            f"Cannot record outcome on work '{work.work_id}' in status '{work.status}'.",
            hint="Outcomes are recorded after execution reaches 'done' or 'cancelled'.",
        )
    for idx, fspec in enumerate(req.follow_ups):
        if not fspec.title.strip():
            raise ValidationFailedError(f"follow_ups[{idx}].title cannot be empty.")
    return work, summary


def _spawn_follow_up_works(
    uow: UnitOfWork,
    work: WorkItemRecord,
    req: RecordOutcomeInput,
    ctx: _FollowUpSpawnContext,
) -> tuple[list[WorkItemRecord], list[EventEnvelope]]:
    depth, corr, caus = ctx.causal
    follow_up_records: list[WorkItemRecord] = []
    events: list[EventEnvelope] = []
    actor_clean = clean_agent_id(req.actor_id)
    for fspec in req.follow_ups:
        fw_assignee = clean_agent_id(fspec.assignee_id)
        fw_status: WorkStatus = "open"
        fw_rec = uow.collab.create_work_item(
            WorkItemRecord(
                work_id=ctx.ids.new_id("wrk"),
                kind="work",
                parent_id=work.parent_id if work.kind == "work" else work.work_id,
                title=fspec.title.strip(),
                description=fspec.description,
                priority=max(0, min(4, int(fspec.priority))),
                status=fw_status,
                assignee_id=fw_assignee,
                reviewer_id=fspec.reviewer_id,
                created_by=req.actor_id,
                links_json="[]",
                expected_outcome=fspec.expected_outcome,
                version=1,
                created_at_ns=ctx.now_ns,
                updated_at_ns=ctx.now_ns,
            )
        )
        uow.collab.add_relation(
            WorkRelationRecord(
                source_work_id=fw_rec.work_id,
                target_work_id=work.work_id,
                relation_kind="follows_up",
                created_by=req.actor_id,
                created_at_ns=ctx.now_ns,
            )
        )
        follow_up_records.append(fw_rec)
        if fw_assignee and fw_assignee != actor_clean:
            events.append(
                EventEnvelope(
                    event_id=ctx.ids.new_id("ev"),
                    topic="work.assigned",
                    source="core.collab",
                    actor_id=req.actor_id,
                    resource_ref=f"work:{fw_rec.work_id}",
                    target_ids=(fw_assignee,),
                    dedupe_key=f"work-assigned:{fw_rec.work_id}:v1:{fw_assignee}",
                    correlation_id=corr,
                    causation_id=caus,
                    loop_depth=depth,
                    occurred_at_ns=ctx.now_ns,
                    payload={
                        "work_id": fw_rec.work_id,
                        "title": fw_rec.title,
                        "status": fw_rec.status,
                        "assignee_id": fw_assignee,
                        "follows_up": work.work_id,
                    },
                )
            )
    return follow_up_records, events


def execute_record_outcome(
    uow: UnitOfWork,
    req: RecordOutcomeInput,
    *,
    now_ns: int,
    ids: IdGenerator,
    executive_agent_id: str = DEFAULT_EXECUTIVE_AGENT_ID,
) -> OutcomeRecordResult:
    """Record post-completion business outcome, cancel review timer & spawn follow-up works."""
    work, summary = _validate_outcome_request(uow, req)
    body_text = scrub_text(req.details.strip()) if req.details.strip() else summary
    mentions = extract_entry_mentions(body_text, req.mentions)
    base_meta: JsonObject = {
        "verdict": req.verdict,
        "attribution": req.attribution,
        "metrics": dict(req.metrics) if req.metrics else {},
        "follow_up_work_ids": [],
    }
    entry, deduped = uow.collab.add_work_entry(
        WorkEntryRecord(
            entry_id=0,
            work_id=work.work_id,
            author_id=req.actor_id,
            kind="outcome",
            idempotency_key=req.idempotency_key,
            body=body_text,
            body_hash=normalize_feedback_hash(body_text),
            mentions_json=dump_json(list(mentions), sort_keys=False),
            links_json=dump_json(list(req.links), sort_keys=False),
            meta_json=dump_json(base_meta, sort_keys=True),
            shift_id=req.shift_id,
            created_at_ns=now_ns,
        )
    )
    if deduped:
        return OutcomeRecordResult(
            entry=entry,
            deduplicated=True,
            work=work,
            follow_up_works=(),
            events=(),
        )

    ev_id = ids.new_id("ev")
    causal = next_causal_fields(
        actor_id=req.actor_id,
        trigger_loop_depth=req.trigger_loop_depth,
        correlation_id=req.correlation_id,
        causation_id=req.causation_id,
        fallback_correlation_id=ev_id,
    )
    follow_ups, events = _spawn_follow_up_works(
        uow, work, req, _FollowUpSpawnContext(causal=causal, now_ns=now_ns, ids=ids)
    )
    if follow_ups:
        base_meta["follow_up_work_ids"] = [fw.work_id for fw in follow_ups]
        meta_json = dump_json(base_meta, sort_keys=True)
        uow.collab.update_work_entry_meta(entry.entry_id, meta_json=meta_json)
        entry = uow.collab.get_work_entry(entry.entry_id) or entry

    outcome_st: WorkOutcomeStatus = req.verdict
    updated_work = uow.collab.update_work_item_cas(
        replace(work, outcome_status=outcome_st, outcome_summary=summary, updated_at_ns=now_ns),
        expected_version=work.version,
    )
    cancel_outcome_review_timers(uow, work.work_id, now_ns=now_ns)

    # Anti-storm wake rule: met/exceeded skips wake unless explicitly mentioned.
    wake_cands = list(mentions)
    if req.verdict in {"missed", "mixed"}:
        wake_cands.append(work.assignee_id or executive_agent_id)
    targets = resolve_active_agents(uow, wake_cands, exclude_actor=req.actor_id)
    depth, corr, caus = causal
    events.append(
        EventEnvelope(
            event_id=ev_id,
            topic="work.outcome_recorded",
            source="core.collab",
            actor_id=req.actor_id,
            resource_ref=f"work:{work.work_id}",
            target_ids=targets,
            dedupe_key=f"work-outcome:{work.work_id}:{entry.entry_id}",
            correlation_id=corr,
            causation_id=caus,
            loop_depth=depth,
            occurred_at_ns=now_ns,
            payload={
                "work_id": work.work_id,
                "entry_id": entry.entry_id,
                "verdict": req.verdict,
                "attribution": req.attribution,
                "summary": summary,
                "follow_up_work_ids": [fw.work_id for fw in follow_ups],
            },
        )
    )
    return OutcomeRecordResult(
        entry=entry,
        deduplicated=False,
        work=updated_work,
        follow_up_works=tuple(follow_ups),
        events=tuple(events),
    )
