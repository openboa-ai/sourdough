"""Review feedback recording & transition event assembly for WorkBoardService (ADR-38)."""

from __future__ import annotations

import json
from dataclasses import dataclass

from sourdough.company.audit import AuditEventInput, AuditService
from sourdough.company.collab.work_events import (
    EscalationEventInput,
    build_escalation_event,
    build_parent_rollup_event,
    clean_agent_id,
    is_repeated_feedback,
    resolve_completed_target,
    resolve_escalation_target,
)
from sourdough.company.events.causal import next_causal_fields
from sourdough.foundation.contracts.events import EventEnvelope
from sourdough.foundation.contracts.state import UnitOfWork
from sourdough.foundation.contracts.state_models import (
    ChannelRecord,
    MessageRecord,
    WorkItemRecord,
)
from sourdough.foundation.contracts.types import IdGenerator


@dataclass(frozen=True, slots=True)
class FeedbackOutcome:
    """Result of recording review feedback and evaluating escalation circuit breakers."""

    thread_root_id: int
    review_round: int
    wake_target: str | None
    escalated_to: str | None = None
    escalation_reason: str = ""


@dataclass(frozen=True, slots=True)
class TransitionContext:
    """Grouped parameters for collecting Blackboard WorkItem state-transition events."""

    cur: WorkItemRecord
    saved: WorkItemRecord
    actor_id: str
    review_feedback: str
    feedback_outcome: FeedbackOutcome | None
    now_ns: int
    trigger_loop_depth: int = 0
    correlation_id: str = ""
    causation_id: str | None = None


def unresolved_blockers(uow: UnitOfWork, work_id: str) -> list[str]:
    unresolved: list[str] = []
    for blocker_id in uow.collab.list_blockers(work_id):
        blocker = uow.collab.get_work_item(blocker_id)
        if blocker is None or blocker.status != "done":
            unresolved.append(blocker_id)
    return unresolved


def ensure_work_thread_root(
    uow: UnitOfWork, *, cur: WorkItemRecord, actor_id: str, now_ns: int, ids: IdGenerator
) -> tuple[int, str]:
    ch = uow.collab.get_channel_by_name("general")
    if ch is None:
        channels = uow.collab.list_channels()
        ch = channels[0] if channels else None
    if ch is None:
        ch = ChannelRecord(
            channel_id=ids.new_id("ch"),
            kind="public",
            name="general",
            topic="Company-wide coordination",
            created_by=actor_id,
            created_at_ns=now_ns,
        )
        uow.collab.create_channel(ch)
    if cur.thread_root_id is not None:
        return cur.thread_root_id, ch.channel_id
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
    return root_msg.message_id, ch.channel_id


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


def record_review_feedback(
    uow: UnitOfWork, params: FeedbackRecordInput, *, ids: IdGenerator
) -> FeedbackOutcome:
    """Record thread feedback & trip hard escalation on max_review_rounds or repeated feedback."""
    thread_root_id, fallback_ch_id = ensure_work_thread_root(
        uow, cur=params.cur, actor_id=params.actor_id, now_ns=params.now_ns, ids=ids
    )
    existing_thread = uow.collab.list_thread_messages(thread_root_id, limit=200)
    review_round = sum(1 for m in existing_thread if m.body.startswith("[Changes Requested")) + 1
    repeated = is_repeated_feedback(existing_thread, params.feedback)
    escalate = review_round >= params.max_review_rounds or repeated
    reason = "repeated_review_feedback" if repeated else "review_round_exceeded"
    esc_target = (
        resolve_escalation_target(
            uow, assignee_id=params.next_assignee, reviewer_id=params.next_reviewer
        )
        if escalate
        else None
    )
    wake_target = clean_agent_id(params.next_assignee)
    if wake_target:
        rec = uow.agents.get(wake_target)
        if rec is None or rec.status != "active":
            wake_target = None
    if wake_target is None:
        ceo = uow.agents.get("ceo")
        if ceo is not None and ceo.status == "active":
            wake_target = "ceo"
    target_ch = existing_thread[0].channel_id if existing_thread else fallback_ch_id
    mentions = [] if escalate else ([wake_target] if wake_target else [])
    prefix = (
        f"[Escalated · Round {review_round} -> {esc_target}]"
        if escalate
        else f"[Changes Requested · Round {review_round}]"
    )
    uow.collab.post_message(
        MessageRecord(
            message_id=0,
            channel_id=target_ch,
            sender_id=params.actor_id,
            thread_root_id=thread_root_id,
            idempotency_key=None,
            body=f"{prefix} {params.feedback}",
            mentions_json=json.dumps(mentions),
            links_json=json.dumps([f"work:{params.cur.work_id}"]),
            created_at_ns=params.now_ns,
        )
    )
    return FeedbackOutcome(
        thread_root_id=thread_root_id,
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
        ev_id = ids.new_id("ev")
        events.append(
            EventEnvelope(
                event_id=ev_id,
                topic="work.unblocked",
                source="core.collab",
                actor_id=actor_id,
                resource_ref=f"work:{dep_id}",
                target_ids=(dep.assignee_id,) if dep.assignee_id else (),
                dedupe_key=f"work-unblocked:{dep_id}:by:{done_work_id}",
                correlation_id=corr or ev_id,
                causation_id=caus,
                loop_depth=depth,
                occurred_at_ns=now_ns,
                payload={"work_id": dep_id, "unblocked_by": done_work_id},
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
                "review_feedback": ctx.review_feedback,
                "review_round": fb.review_round,
                "thread_root_id": ctx.saved.thread_root_id,
                "wake_target": fb.wake_target,
            },
        )
    ]


def collect_work_transition_events(
    uow: UnitOfWork,
    ctx: TransitionContext,
    *,
    ids: IdGenerator,
    audit: AuditService | None,
) -> tuple[list[str], list[EventEnvelope]]:
    """Build all authoritative Blackboard state-transition events for one CAS work update."""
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
    actor_agent = clean_agent_id(ctx.actor_id)

    if (
        saved.assignee_id
        and saved.assignee_id != cur.assignee_id
        and saved.assignee_id != actor_agent
    ):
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

    fb = ctx.feedback_outcome
    entered_review = cur.status != "in_review" and saved.status == "in_review"
    reviewer_swapped = (
        saved.status == "in_review"
        and saved.reviewer_id != cur.reviewer_id
        and (fb is None or fb.escalated_to is None)
    )
    if entered_review or reviewer_swapped:
        rev_raw = saved.reviewer_id or ""
        is_board_rev = rev_raw.startswith("board:") or rev_raw == "board"
        rev_target = None if is_board_rev else clean_agent_id(rev_raw)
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
        events.append(
            EventEnvelope(
                event_id=ids.new_id("ev"),
                topic="work.completed",
                source="core.collab",
                actor_id=ctx.actor_id,
                resource_ref=f"work:{saved.work_id}",
                target_ids=resolve_completed_target(
                    uow, created_by=saved.created_by, actor_id=ctx.actor_id
                ),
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
        rollup = build_parent_rollup_event(
            uow,
            saved=saved,
            actor_id=ctx.actor_id,
            now_ns=ctx.now_ns,
            ids=ids,
            causal=causal,
        )
        if rollup is not None:
            events.append(rollup)

    return unblocked_ids, events
