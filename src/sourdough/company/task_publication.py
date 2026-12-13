"""Keep a published assignment separate from work accepted after its final check."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from sourdough.company.tasks import (
    create_publication_successor_task,
    require_settled_publication,
    restore_submitted_task_metadata,
)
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
    from sourdough.foundation.scrubbing import SecretScrubber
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
    if late["edited"]:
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
            "text": (
                f"Task {task.task_id} was published at {commit_sha}. "
                "Consider the following changes against that result. "
                f"Read the current assignment with task_query(task_id='{next_id}')."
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
