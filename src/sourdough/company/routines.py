"""Cron-style Routine Scheduler (owns routine table; emits routine:due Events to EventBus)."""

from __future__ import annotations

import sqlite3
from time import time_ns
from typing import Any
from uuid import uuid4

from ..errors import DomainRefused
from .access import get_principal, is_paused
from .events import publish_event


def upsert_routine(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    owner_id: str,
    label: str,
    interval_ns: int,
    created_by: str,
    routine_id: str | None = None,
    next_fire_at_ns: int | None = None,
    enabled: bool = True,
    now_ns: int | None = None,
) -> dict[str, Any]:
    """Create or update a Cron-style recurring Routine that emits Event(topic='routine:due')."""
    clean_label = (label or "").strip()
    if not clean_label:
        raise DomainRefused("Routine label must be non-empty")
    if type(interval_ns) is not int or interval_ns <= 0:
        raise DomainRefused("Routine interval_ns must be a positive integer")

    owner = get_principal(conn, company_id, owner_id)
    if owner["kind"] not in ("agent", "company") or owner["status"] != "active":
        raise DomainRefused(
            f"Routine owner must be an active agent or company principal: {owner_id}"
        )

    ts = now_ns if now_ns is not None else time_ns()
    resolved_next = (
        int(next_fire_at_ns) if next_fire_at_ns is not None else ts + interval_ns
    )

    existing = None
    if routine_id is not None:
        existing = conn.execute(
            "SELECT * FROM routine WHERE company_id = ? AND routine_id = ?",
            (company_id, routine_id),
        ).fetchone()
    else:
        existing = conn.execute(
            """SELECT * FROM routine
                WHERE company_id = ? AND owner_id = ? AND label = ?""",
            (company_id, owner_id, clean_label),
        ).fetchone()

    if existing is not None:
        rid = str(existing["routine_id"])
        conn.execute(
            """UPDATE routine
                  SET enabled = ?,
                      interval_ns = ?,
                      next_fire_at_ns = ?,
                      label = ?,
                      updated_at_ns = ?
                WHERE company_id = ? AND routine_id = ?""",
            (
                1 if enabled else 0,
                interval_ns,
                resolved_next,
                clean_label,
                ts,
                company_id,
                rid,
            ),
        )
    else:
        rid = (routine_id or f"rtn-{uuid4().hex[:12]}").strip()
        conn.execute(
            """INSERT INTO routine (
                   routine_id, company_id, owner_id, label, enabled,
                   interval_ns, next_fire_at_ns, fire_count, created_by,
                   created_at_ns, updated_at_ns
               ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?)""",
            (
                rid,
                company_id,
                owner_id,
                clean_label,
                1 if enabled else 0,
                interval_ns,
                resolved_next,
                created_by,
                ts,
                ts,
            ),
        )

    row = conn.execute(
        "SELECT * FROM routine WHERE company_id = ? AND routine_id = ?",
        (company_id, rid),
    ).fetchone()
    return dict(row)


def disable_routine(
    conn: sqlite3.Connection,
    company_id: str,
    routine_id: str,
    *,
    now_ns: int | None = None,
) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM routine WHERE company_id = ? AND routine_id = ?",
        (company_id, routine_id),
    ).fetchone()
    if row is None:
        raise DomainRefused(f"Unknown routine: {routine_id}")
    ts = now_ns if now_ns is not None else time_ns()
    conn.execute(
        """UPDATE routine
              SET enabled = 0, updated_at_ns = ?
            WHERE company_id = ? AND routine_id = ?""",
        (ts, company_id, routine_id),
    )
    updated = conn.execute(
        "SELECT * FROM routine WHERE company_id = ? AND routine_id = ?",
        (company_id, routine_id),
    ).fetchone()
    return dict(updated)


def disable_agent_routines(
    conn: sqlite3.Connection,
    company_id: str,
    owner_id: str,
    *,
    now_ns: int | None = None,
) -> int:
    ts = now_ns if now_ns is not None else time_ns()
    cur = conn.execute(
        """UPDATE routine
              SET enabled = 0, updated_at_ns = ?
            WHERE company_id = ? AND owner_id = ? AND enabled = 1""",
        (ts, company_id, owner_id),
    )
    return int(cur.rowcount)


def list_routines(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    owner_id: str | None = None,
    enabled_only: bool = False,
) -> list[dict[str, Any]]:
    clauses = ["company_id = ?"]
    params: list[Any] = [company_id]
    if owner_id is not None:
        clauses.append("owner_id = ?")
        params.append(owner_id)
    if enabled_only:
        clauses.append("enabled = 1")
    rows = conn.execute(
        f"SELECT * FROM routine WHERE {' AND '.join(clauses)} ORDER BY created_at_ns ASC, routine_id ASC",
        params,
    ).fetchall()
    return [dict(r) for r in rows]


class RoutineScheduler:
    """Cron-style scheduler emitting Event(topic='routine:due') into EventBus when routines fall due.

    Completely decoupled from Inbox and Subscriptions. Missed intervals during Pause
    automatically coalesce into at most 1 catch-up event upon resume.
    """

    def tick(
        self,
        conn: sqlite3.Connection,
        company_id: str,
        *,
        now_ns: int | None = None,
    ) -> int:
        if is_paused(conn, company_id, "company:all"):
            return 0
        ts = now_ns if now_ns is not None else time_ns()
        rows = conn.execute(
            """SELECT * FROM routine
                WHERE company_id = ?
                  AND enabled = 1
                  AND next_fire_at_ns <= ?
                ORDER BY next_fire_at_ns ASC, routine_id ASC""",
            (company_id, ts),
        ).fetchall()
        emitted = 0
        for row in rows:
            rid = str(row["routine_id"])
            owner_id = str(row["owner_id"])
            label = str(row["label"])
            scheduled_ns = int(row["next_fire_at_ns"])
            iv = int(row["interval_ns"])
            steps_missed = max(0, (ts - scheduled_ns) // iv)
            next_fire = scheduled_ns + (steps_missed + 1) * iv

            owner = get_principal(conn, company_id, owner_id)
            target_ids = (owner_id,) if owner["kind"] == "agent" else ()
            ev = publish_event(
                conn,
                company_id,
                topic="routine:due",
                producer_domain="company",
                actor_id=company_id,
                resource_ref=f"routine:{rid}",
                target_ids=target_ids,
                source_event_id=f"routine:{rid}:{scheduled_ns}",
                correlation_id=f"routine-{rid}-{scheduled_ns}",
                payload={
                    "routine_id": rid,
                    "label": label,
                    "owner_id": owner_id,
                    "scheduled_at_ns": scheduled_ns,
                    "interval_ns": iv,
                },
                occurred_at_ns=ts,
            )
            if not ev.get("deduplicated"):
                emitted += 1
            conn.execute(
                """UPDATE routine
                      SET next_fire_at_ns = ?,
                          fire_count = fire_count + 1,
                          updated_at_ns = ?
                    WHERE routine_id = ?""",
                (next_fire, ts, rid),
            )
        return emitted


__all__ = [
    "RoutineScheduler",
    "disable_agent_routines",
    "disable_routine",
    "list_routines",
    "upsert_routine",
]
