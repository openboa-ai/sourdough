"""Keep a published assignment separate from work accepted after its final check."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from sourdough.company.tasks import (
    create_publication_successor_task,
    require_settled_publication,
    restore_submitted_task_metadata,
)
from sourdough.foundation.scrubbing import SecretScrubber
from sourdough.runtime.continuity_store import (
    get_task_publication,
    mark_task_publication_settled,
)
from sourdough.runtime.sessions import (
    append_session_event,
    list_session_events,
    task_has_untrusted_external,
)

if TYPE_CHECKING:
    from sourdough.company.task_attestations import TaskRecord
    from sourdough.foundation.clock import Clock
    from sourdough.platform.db.runtime import SqlWriteHandle

__all__ = (
    "assignment_notice",
    "require_settled_publication",
    "settle_publication_inputs",
)


def assignment_notice(task_id: str, fields: str) -> str:
    """Point the owner at the current task without embedding old instructions."""
    return (
        f"Task updated ({fields}). "
        f"Current assignment available through task_query(task_id='{task_id}')."
    )


def _carry_inputs(
    tx: SqlWriteHandle,
    *,
    source: str,
    after: int,
    destination: str,
    destination_task: str,
    clock: Clock,
    scrubber: SecretScrubber | None,
) -> None:
    """Preserve the order and provenance of late direct inputs, excluding trigger deliveries."""
    while True:
        page = list_session_events(tx, session_id=source, after_seq=after)
        for event in page.items:
            after = event.event_seq
            if event.event_type != "turn_input" or event.input_kind == "trigger_batch":
                continue
            payload = json.loads(event.payload_json)
            if event.input_kind == "assignment_edit":
                fields = str(payload.get("changed_fields") or "assignment")
                payload = {"text": assignment_notice(destination_task, fields)}
            append_session_event(
                tx,
                session_id=destination,
                event_type="turn_input",
                provenance=event.provenance,
                payload=payload,
                clock=clock,
                input_kind=(
                    "assignment_edit"
                    if event.input_kind == "assignment_edit"
                    else "carried_forward"
                ),
                scrubber=scrubber,
            )
        if not page.has_more:
            return


def _clean_excerpt(text: str, scrubber: SecretScrubber, *, limit: int = 240) -> str:
    cleaned = scrubber.scrub_text(text)
    compact = " ".join(cleaned.split())
    if len(compact) <= limit:
        return compact
    return compact[: limit - 3].rstrip() + "..."


def _successor_opening_text(
    *,
    origin_task_id: str,
    commit_sha: str,
    next_task_id: str,
    submitted_title: str,
    submitted_description: str,
    current_title: str,
    current_description: str,
    edited: bool,
    scrubber: SecretScrubber | None,
) -> str:
    active_scrubber = scrubber or SecretScrubber()
    lines = [
        (
            f"Task {origin_task_id} was published at {commit_sha}. "
            "Consider the following changes against that result. "
            f"Read the current assignment with task_query(task_id='{next_task_id}')."
        )
    ]
    sub_title = _clean_excerpt(submitted_title, active_scrubber, limit=120)
    sub_desc = _clean_excerpt(submitted_description, active_scrubber, limit=240)
    cur_title = _clean_excerpt(current_title, active_scrubber, limit=120)
    cur_desc = _clean_excerpt(current_description, active_scrubber, limit=240)
    if edited and (cur_title != sub_title or cur_desc != sub_desc):
        pub_line = f"Published assignment: {sub_title}" + (f" — {sub_desc}" if sub_desc else "")
        cur_line = f"Updated assignment ({next_task_id}): {cur_title}" + (
            f" — {cur_desc}" if cur_desc else ""
        )
        lines.extend((pub_line, cur_line))
    elif sub_title:
        lines.append(f"Published assignment: {sub_title}")
    return "\n".join(lines)


def settle_publication_inputs(
    tx: SqlWriteHandle,
    *,
    task: TaskRecord,
    commit_sha: str,
    now_iso: str,
    trace_id: str,
    clock: Clock,
    scrubber: SecretScrubber | None,
    cancelled: bool = False,
) -> None:
    """Transfer late inputs into a successor task atomically using `task_publications` truth."""
    pub = get_task_publication(tx, task.task_id)
    if pub is None:
        return
    mark_task_publication_settled(tx, task_id=task.task_id)
    late = tx.fetchone(
        "SELECT COUNT(*) AS late_count, "
        "MAX(CASE WHEN input_kind = 'assignment_edit' THEN 1 ELSE 0 END) AS edited "
        "FROM session_events "
        "WHERE session_id = ? AND event_seq > ? AND event_type = 'turn_input' "
        "AND COALESCE(input_kind, 'direct') <> 'trigger_batch';",
        (pub.session_id, pub.receipt_event_seq),
    )
    if late is None or int(late["late_count"] or 0) == 0:
        return
    was_edited = bool(late["edited"])
    if was_edited:
        restore_submitted_task_metadata(
            tx,
            task_id=task.task_id,
            title=pub.submitted_title,
            description=pub.submitted_description,
            priority_lane=pub.submitted_priority_lane,
        )
    if cancelled or task.status == "cancelled":
        return
    next_id, successor = create_publication_successor_task(
        tx,
        origin=task,
        commit_sha=commit_sha,
        now_iso=now_iso,
        trace_id=trace_id,
        source_session_id=pub.session_id,
        after_event_seq=pub.receipt_event_seq,
        clock=clock,
    )
    append_session_event(
        tx,
        session_id=successor.session_id,
        event_type="turn_input",
        provenance="untrusted_external"
        if task_has_untrusted_external(tx, task.task_id)
        else "internal_workspace",
        payload={
            "text": _successor_opening_text(
                origin_task_id=task.task_id,
                commit_sha=commit_sha,
                next_task_id=next_id,
                submitted_title=pub.submitted_title,
                submitted_description=pub.submitted_description,
                current_title=task.title,
                current_description=task.description,
                edited=was_edited,
                scrubber=scrubber,
            )
        },
        clock=clock,
        scrubber=scrubber,
    )
    _carry_inputs(
        tx,
        source=pub.session_id,
        after=pub.receipt_event_seq,
        destination=successor.session_id,
        destination_task=next_id,
        clock=clock,
        scrubber=scrubber,
    )
