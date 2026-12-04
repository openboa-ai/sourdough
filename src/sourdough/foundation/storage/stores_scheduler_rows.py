"""Row mappers & inbox recovery helpers for SqlSchedulerStore."""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.engine import Connection, RowMapping

from sourdough.foundation.contracts.state_models import (
    EventSubscriptionRecord,
    InboxItemRecord,
    InboxState,
    ShiftRecord,
    ShiftStatus,
    TimerRecord,
)
from sourdough.foundation.storage.schema import inbox_table, shifts_table


def row_to_sub(row: RowMapping) -> EventSubscriptionRecord:
    return EventSubscriptionRecord(
        subscription_id=row["subscription_id"],
        agent_id=row["agent_id"],
        label=row["label"],
        topic_pattern=row["topic_pattern"],
        resource_filter=row["resource_filter"],
        enabled=bool(row["enabled"]),
        assigned_by=row["assigned_by"],
        created_at_ns=int(row["created_at_ns"]),
        updated_at_ns=int(row["updated_at_ns"]),
    )


def row_to_timer(row: RowMapping) -> TimerRecord:
    return TimerRecord(
        timer_id=row["timer_id"],
        agent_id=row["agent_id"],
        kind=row["kind"],
        label=row["label"],
        due_at_ns=int(row["due_at_ns"]),
        cron_expr=row["cron_expr"],
        interval_ns=int(row["interval_ns"]) if row["interval_ns"] is not None else None,
        timezone=row["timezone"],
        payload_json=row["payload_json"],
        status=row["status"],
        fire_count=int(row["fire_count"]),
        created_by=row["created_by"],
        created_at_ns=int(row["created_at_ns"]),
        updated_at_ns=int(row["updated_at_ns"]),
    )


def row_to_inbox(row: RowMapping) -> InboxItemRecord:
    return InboxItemRecord(
        item_id=row["item_id"],
        agent_id=row["agent_id"],
        event_id=row["event_id"],
        topic=row["topic"],
        event_payload_json=row["event_payload_json"],
        priority=int(row["priority"]),
        state=row["state"],
        attempt_count=int(row["attempt_count"]),
        next_attempt_at_ns=int(row["next_attempt_at_ns"]),
        shift_id=row["shift_id"],
        fencing_token=int(row["fencing_token"]) if row["fencing_token"] is not None else None,
        lease_expires_at_ns=(
            int(row["lease_expires_at_ns"]) if row["lease_expires_at_ns"] is not None else None
        ),
        last_error=row["last_error"],
        created_at_ns=int(row["created_at_ns"]),
        updated_at_ns=int(row["updated_at_ns"]),
    )


def row_to_shift(row: RowMapping) -> ShiftRecord:
    return ShiftRecord(
        shift_id=row["shift_id"],
        agent_id=row["agent_id"],
        fencing_token=int(row["fencing_token"]),
        execution_profile_snapshot_json=row["execution_profile_snapshot_json"],
        status=row["status"],
        started_at_ns=int(row["started_at_ns"]),
        sandbox_id=row["sandbox_id"],
        repo_before_sha=row["repo_before_sha"],
        repo_after_sha=row["repo_after_sha"],
        error_code=row["error_code"],
        finished_at_ns=int(row["finished_at_ns"]) if row["finished_at_ns"] is not None else None,
        work_id=row["work_id"],
        session_scope=str(row["session_scope"] or "ops"),
    )


def query_shifts(
    conn: Connection,
    *,
    agent_id: str | None = None,
    status: ShiftStatus | None = None,
    work_id: str | None = None,
    limit: int = 30,
    offset: int = 0,
) -> Sequence[ShiftRecord]:
    stmt = sa.select(shifts_table).order_by(shifts_table.c.started_at_ns.desc())
    if agent_id is not None:
        stmt = stmt.where(shifts_table.c.agent_id == agent_id)
    if status is not None:
        stmt = stmt.where(shifts_table.c.status == status)
    if work_id is not None:
        stmt = stmt.where(shifts_table.c.work_id == work_id)
    if offset > 0:
        stmt = stmt.offset(offset)
    stmt = stmt.limit(max(1, min(limit, 5000)))
    return [row_to_shift(r) for r in conn.execute(stmt).mappings()]


def query_inbox_items(
    conn: Connection,
    *,
    agent_id: str | None = None,
    state: InboxState | None = None,
    limit: int = 100,
) -> Sequence[InboxItemRecord]:
    stmt = sa.select(inbox_table).order_by(
        inbox_table.c.updated_at_ns.desc(), inbox_table.c.created_at_ns.desc()
    )
    if agent_id is not None:
        stmt = stmt.where(inbox_table.c.agent_id == agent_id)
    if state is not None:
        stmt = stmt.where(inbox_table.c.state == state)
    stmt = stmt.limit(max(1, min(limit, 5000)))
    return [row_to_inbox(r) for r in conn.execute(stmt).mappings()]


def reset_inbox_for_retry(conn: Connection, item_id: str, *, now_ns: int) -> InboxItemRecord | None:
    res = conn.execute(
        sa.update(inbox_table)
        .where(
            inbox_table.c.item_id == item_id,
            inbox_table.c.state.in_(["dead_letter", "cancelled", "queued"]),
        )
        .values(
            state="queued",
            attempt_count=0,
            next_attempt_at_ns=now_ns,
            shift_id=None,
            fencing_token=None,
            lease_expires_at_ns=None,
            last_error=None,
            updated_at_ns=now_ns,
        )
    )
    if res.rowcount == 0:
        return None
    row = (
        conn.execute(sa.select(inbox_table).where(inbox_table.c.item_id == item_id))
        .mappings()
        .first()
    )
    return row_to_inbox(row) if row is not None else None


def mark_inbox_cancelled(conn: Connection, item_id: str, *, now_ns: int) -> InboxItemRecord | None:
    res = conn.execute(
        sa.update(inbox_table)
        .where(
            inbox_table.c.item_id == item_id,
            inbox_table.c.state.in_(["queued", "dead_letter", "batched"]),
        )
        .values(
            state="cancelled",
            shift_id=None,
            fencing_token=None,
            lease_expires_at_ns=None,
            updated_at_ns=now_ns,
        )
    )
    if res.rowcount == 0:
        return None
    row = (
        conn.execute(sa.select(inbox_table).where(inbox_table.c.item_id == item_id))
        .mappings()
        .first()
    )
    return row_to_inbox(row) if row is not None else None
