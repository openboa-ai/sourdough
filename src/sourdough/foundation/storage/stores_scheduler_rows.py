"""Row mappers & inbox recovery helpers for SqlSchedulerStore."""

from __future__ import annotations

import json
from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.engine import Connection, RowMapping

from sourdough.foundation.contracts.state import InboxSettlementUpdate
from sourdough.foundation.contracts.state_models import (
    EventSubscriptionRecord,
    InboxItemRecord,
    InboxState,
    ShiftRecord,
    ShiftStatus,
    TimerRecord,
)
from sourdough.foundation.storage.schema import agents_table, inbox_table, shifts_table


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


def inbox_batch_bucket(topic: str, event_payload_json: str) -> tuple[str, str | None]:
    """Classify an inbox item into an isolated session bucket (ADR-46.2).

    Prevents consolidation idle-skip from dropping unrelated events and prevents
    distinct work items from collapsing into the shared `"ops"` scope.
    """
    if topic == "memory.consolidation_due":
        return ("consolidation", None)
    try:
        raw = json.loads(event_payload_json)
    except json.JSONDecodeError:
        return ("ops", None)
    if not isinstance(raw, dict):
        return ("ops", None)
    inner = raw.get("payload")
    payload = inner if isinstance(inner, dict) else raw
    wid = payload.get("work_id") or raw.get("work_id")
    if not isinstance(wid, str) or not wid.strip():
        data = payload.get("data")
        if isinstance(data, dict):
            wid = data.get("work_id")
    if isinstance(wid, str) and wid.strip():
        return ("work", wid.strip())
    return ("ops", None)


def select_partitioned_batch(
    candidates: Sequence[RowMapping], max_batch_size: int
) -> list[RowMapping]:
    """Select up to `max_batch_size` due rows matching the anchor row's scope bucket."""
    if not candidates:
        return []
    limit = max(1, max_batch_size)
    anchor = inbox_batch_bucket(
        str(candidates[0]["topic"]), str(candidates[0]["event_payload_json"])
    )
    selected: list[RowMapping] = []
    for row in candidates:
        bucket = inbox_batch_bucket(str(row["topic"]), str(row["event_payload_json"]))
        if bucket == anchor:
            selected.append(row)
            if len(selected) >= limit:
                break
    return selected


def settle_shift_inbox_rows(conn: Connection, update: InboxSettlementUpdate) -> int:
    """Settle inbox items for one shift, enforcing optional fencing & per-item dead-lettering."""
    base_where = [
        inbox_table.c.shift_id == update.shift_id,
        inbox_table.c.state.in_(["running", "batched"]),
    ]
    if update.fencing_token is not None:
        base_where.append(inbox_table.c.fencing_token == update.fencing_token)

    total = 0
    if update.final_state == "queued" and update.max_attempts is not None:
        dead_res = conn.execute(
            sa.update(inbox_table)
            .where(*base_where, inbox_table.c.attempt_count >= update.max_attempts)
            .values(
                state="dead_letter",
                updated_at_ns=update.updated_at_ns,
                lease_expires_at_ns=None,
                last_error=update.last_error,
            )
        )
        total += int(dead_res.rowcount)
        base_where = [*base_where, inbox_table.c.attempt_count < update.max_attempts]

    values: dict[str, object] = {
        "state": update.final_state,
        "updated_at_ns": update.updated_at_ns,
        "lease_expires_at_ns": None,
        "last_error": update.last_error,
    }
    if update.final_state == "queued":
        values["shift_id"] = None
        values["fencing_token"] = None
        if update.next_attempt_at_ns is not None:
            values["next_attempt_at_ns"] = update.next_attempt_at_ns
    res = conn.execute(sa.update(inbox_table).where(*base_where).values(**values))
    return total + int(res.rowcount)


def _find_reclaimable_shifts(
    conn: Connection,
    *,
    now_ns: int,
    reclaim_all_running: bool,
    limit: int,
) -> list[tuple[str, str]]:
    cap = max(1, limit)
    seen: dict[str, str] = {}
    inbox_where = [inbox_table.c.state == "running"]
    if not reclaim_all_running:
        inbox_where.extend(
            [
                inbox_table.c.lease_expires_at_ns.is_not(None),
                inbox_table.c.lease_expires_at_ns <= now_ns,
            ]
        )
    rows = conn.execute(
        sa.select(inbox_table.c.shift_id, inbox_table.c.agent_id)
        .where(*inbox_where)
        .distinct()
        .limit(cap)
    ).all()
    for row in rows:
        if row.shift_id:
            seen[str(row.shift_id)] = str(row.agent_id)
    if reclaim_all_running and len(seen) < cap:
        orphan_stmt = sa.select(shifts_table.c.shift_id, shifts_table.c.agent_id).where(
            shifts_table.c.status == "running"
        )
        if seen:
            orphan_stmt = orphan_stmt.where(shifts_table.c.shift_id.notin_(list(seen)))
        orphan_rows = conn.execute(orphan_stmt.limit(cap - len(seen))).all()
        for row in orphan_rows:
            seen[str(row.shift_id)] = str(row.agent_id)
    return list(seen.items())


def reclaim_expired_shift_leases(
    conn: Connection,
    *,
    now_ns: int,
    reclaim_all_running: bool = False,
    max_attempts: int = 5,
    limit: int = 64,
) -> list[str]:
    """Reclaim expired (or all startup) running shift leases, bumping fencing tokens."""
    targets = _find_reclaimable_shifts(
        conn, now_ns=now_ns, reclaim_all_running=reclaim_all_running, limit=limit
    )
    reclaimed_shifts: list[str] = []
    for shift_id, agent_id in targets:
        conn.execute(
            sa.update(agents_table)
            .where(agents_table.c.agent_id == agent_id)
            .values(fencing_token=agents_table.c.fencing_token + 1)
        )
        settle_shift_inbox_rows(
            conn,
            InboxSettlementUpdate(
                shift_id=shift_id,
                final_state="queued",
                updated_at_ns=now_ns,
                next_attempt_at_ns=now_ns,
                last_error="shift_lease_expired",
                max_attempts=max_attempts,
            ),
        )
        conn.execute(
            sa.update(shifts_table)
            .where(shifts_table.c.shift_id == shift_id, shifts_table.c.status == "running")
            .values(
                status="timed_out",
                finished_at_ns=now_ns,
                error_code="shift_lease_expired",
            )
        )
        reclaimed_shifts.append(shift_id)
    return reclaimed_shifts
