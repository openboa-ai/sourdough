"""Durable Timer store & Scheduler (owns timer table; emits timer:due Events to EventBus).

Supports two timer categories in one clean schema:
- follow_up: one-shot deadline set mid-run (marked status='done' on fire)
- schedule: recurring cadence (due_at_ns updated to next occurrence on fire, with automatic
  Pause/downtime catch-up coalescing to at most 1 catch-up Event).

Timers never initiate runs directly: TimerScheduler publishes Event(topic='timer:due') to
the Event Bus, which routes into each target agent's single Inbox.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping
from time import time_ns
from typing import Any
from uuid import uuid4

from ..errors import DomainRefused
from .access import get_principal, is_paused
from .events import publish_event

MIN_SCHEDULE_INTERVAL_NS = 60 * 1_000_000_000
DEFAULT_MAX_AGENT_WAKES_PER_HOUR = 60
DEFAULT_MAX_COMPANY_WAKES_PER_HOUR = 300
_WAKE_WINDOW_NS = 3_600 * 1_000_000_000
PRIVATE_DESK_TAINT_KEY = "_private_desk_tainted"


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    out = dict(row)
    out["payload"] = json.loads(out.get("payload_json") or "{}")
    return out


def create_timer(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    owner_id: str,
    timer_kind: str,
    label: str,
    created_by: str,
    due_at_ns: int | None = None,
    delay_seconds: int | None = None,
    interval_ns: int | None = None,
    payload: Mapping[str, Any] | None = None,
    note: str | None = None,
    timer_id: str | None = None,
    tainted: bool = False,
    now_ns: int | None = None,
) -> dict[str, Any]:
    """Create a follow_up timer or upsert an active recurring schedule timer."""
    clean_kind = (timer_kind or "").strip()
    if clean_kind not in ("follow_up", "schedule"):
        raise DomainRefused(
            f"timer_kind must be 'follow_up' or 'schedule', got {timer_kind!r}"
        )
    clean_label = (label or "").strip()
    if not clean_label:
        raise DomainRefused("Timer label must be non-empty")

    owner = get_principal(conn, company_id, owner_id)
    if owner["kind"] not in ("agent", "company") or owner["status"] != "active":
        raise DomainRefused(
            f"Timer owner must be an active agent or company principal: {owner_id}"
        )

    ts = now_ns if now_ns is not None else time_ns()

    merged_payload = dict(payload or {})
    merged_payload.pop(PRIVATE_DESK_TAINT_KEY, None)
    if note is not None and str(note).strip():
        merged_payload["note"] = str(note).strip()
    if tainted:
        merged_payload[PRIVATE_DESK_TAINT_KEY] = True
    payload_json = json.dumps(merged_payload, sort_keys=True, separators=(",", ":"))

    if clean_kind == "follow_up":
        if interval_ns is not None:
            raise DomainRefused("follow_up timer must not specify interval_ns")
        if due_at_ns is not None:
            resolved_due = int(due_at_ns)
        elif delay_seconds is not None:
            if type(delay_seconds) is not int or delay_seconds < 0:
                raise DomainRefused("delay_seconds must be a non-negative integer")
            resolved_due = ts + delay_seconds * 1_000_000_000
        else:
            raise DomainRefused("follow_up timer requires due_at_ns or delay_seconds")
        resolved_interval: int | None = None
    else:
        if type(interval_ns) is not int or interval_ns < MIN_SCHEDULE_INTERVAL_NS:
            raise DomainRefused(
                f"schedule timer requires an integer interval_ns of at least "
                f"{MIN_SCHEDULE_INTERVAL_NS} (60s), got {interval_ns!r}"
            )
        resolved_interval = interval_ns
        if due_at_ns is not None:
            resolved_due = int(due_at_ns)
        elif delay_seconds is not None:
            if type(delay_seconds) is not int or delay_seconds < 0:
                raise DomainRefused("delay_seconds must be a non-negative integer")
            resolved_due = ts + delay_seconds * 1_000_000_000
        else:
            resolved_due = ts + resolved_interval

    existing = None
    if timer_id is not None:
        existing = conn.execute(
            "SELECT * FROM timer WHERE company_id = ? AND timer_id = ?",
            (company_id, timer_id),
        ).fetchone()
    elif clean_kind == "schedule":
        existing = conn.execute(
            """SELECT * FROM timer
                WHERE company_id = ?
                  AND owner_id = ?
                  AND timer_kind = 'schedule'
                  AND label = ?
                  AND status = 'active'""",
            (company_id, owner_id, clean_label),
        ).fetchone()

    if existing is not None:
        if str(existing["owner_id"]) != owner_id:
            raise DomainRefused(
                f"Timer {existing['timer_id']} belongs to {existing['owner_id']}, not {owner_id}"
            )
        tid = str(existing["timer_id"])
        conn.execute(
            """UPDATE timer
                  SET timer_kind = ?,
                      label = ?,
                      status = 'active',
                      due_at_ns = ?,
                      interval_ns = ?,
                      payload_json = ?,
                      updated_at_ns = ?
                WHERE company_id = ? AND timer_id = ?""",
            (
                clean_kind,
                clean_label,
                resolved_due,
                resolved_interval,
                payload_json,
                ts,
                company_id,
                tid,
            ),
        )
    else:
        tid = (timer_id or f"tmr-{uuid4().hex[:12]}").strip()
        conn.execute(
            """INSERT INTO timer (
                   timer_id, company_id, owner_id, timer_kind, label, status,
                   due_at_ns, interval_ns, payload_json, fire_count, created_by,
                   created_at_ns, updated_at_ns
               ) VALUES (?, ?, ?, ?, ?, 'active', ?, ?, ?, 0, ?, ?, ?)""",
            (
                tid,
                company_id,
                owner_id,
                clean_kind,
                clean_label,
                resolved_due,
                resolved_interval,
                payload_json,
                created_by,
                ts,
                ts,
            ),
        )

    row = conn.execute(
        "SELECT * FROM timer WHERE company_id = ? AND timer_id = ?",
        (company_id, tid),
    ).fetchone()
    return _row_to_dict(row)


def upsert_schedule_timer(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    owner_id: str,
    label: str,
    interval_ns: int,
    created_by: str,
    due_at_ns: int | None = None,
    payload: Mapping[str, Any] | None = None,
    note: str | None = None,
    timer_id: str | None = None,
    now_ns: int | None = None,
) -> dict[str, Any]:
    """Convenience helper to create or update a recurring schedule timer."""
    return create_timer(
        conn,
        company_id,
        owner_id=owner_id,
        timer_kind="schedule",
        label=label,
        created_by=created_by,
        due_at_ns=due_at_ns,
        interval_ns=interval_ns,
        payload=payload,
        note=note,
        timer_id=timer_id,
        now_ns=now_ns,
    )


def cancel_timer(
    conn: sqlite3.Connection,
    company_id: str,
    timer_id: str,
    *,
    now_ns: int | None = None,
) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM timer WHERE company_id = ? AND timer_id = ?",
        (company_id, timer_id),
    ).fetchone()
    if row is None:
        raise DomainRefused(f"Unknown timer: {timer_id}")
    ts = now_ns if now_ns is not None else time_ns()
    conn.execute(
        """UPDATE timer
              SET status = 'cancelled', updated_at_ns = ?
            WHERE company_id = ? AND timer_id = ?""",
        (ts, company_id, timer_id),
    )
    updated = conn.execute(
        "SELECT * FROM timer WHERE company_id = ? AND timer_id = ?",
        (company_id, timer_id),
    ).fetchone()
    return _row_to_dict(updated)


def cancel_agent_timers(
    conn: sqlite3.Connection,
    company_id: str,
    owner_id: str,
    *,
    now_ns: int | None = None,
) -> int:
    ts = now_ns if now_ns is not None else time_ns()
    cur = conn.execute(
        """UPDATE timer
              SET status = 'cancelled', updated_at_ns = ?
            WHERE company_id = ? AND owner_id = ? AND status = 'active'""",
        (ts, company_id, owner_id),
    )
    return int(cur.rowcount)


def get_timer(
    conn: sqlite3.Connection,
    company_id: str,
    timer_id: str,
) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM timer WHERE company_id = ? AND timer_id = ?",
        (company_id, timer_id),
    ).fetchone()
    if row is None:
        raise DomainRefused(f"Unknown timer: {timer_id}")
    return _row_to_dict(row)


def list_timers(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    owner_id: str | None = None,
    status: str | None = None,
    timer_kind: str | None = None,
    active_only: bool = False,
) -> list[dict[str, Any]]:
    clauses = ["company_id = ?"]
    params: list[Any] = [company_id]
    if owner_id is not None:
        clauses.append("owner_id = ?")
        params.append(owner_id)
    if active_only:
        clauses.append("status = 'active'")
    elif status is not None:
        clauses.append("status = ?")
        params.append(status)
    if timer_kind is not None:
        clauses.append("timer_kind = ?")
        params.append(timer_kind)
    rows = conn.execute(
        f"""SELECT * FROM timer
             WHERE {" AND ".join(clauses)}
             ORDER BY due_at_ns ASC, timer_id ASC""",
        params,
    ).fetchall()
    return [_row_to_dict(r) for r in rows]


class TimerScheduler:
    """Background timer scheduler polling due timers and emitting timer:due Events.

    On each pass (halted unconditionally during company:all Pause):
    1. Scans active timers with due_at_ns <= now.
    2. Updates each timer by category:
       - follow_up: marks status = 'done'.
       - schedule: advances due_at_ns past now (coalescing any missed intervals to 1).
    3. Enforces per-agent and per-company rolling 1-hour wake quotas before emitting
       Event(topic='timer:due') to EventBus (never writes to Inbox directly).
    """

    def __init__(
        self,
        *,
        max_agent_wakes_per_hour: int = DEFAULT_MAX_AGENT_WAKES_PER_HOUR,
        max_company_wakes_per_hour: int = DEFAULT_MAX_COMPANY_WAKES_PER_HOUR,
    ) -> None:
        self._max_agent_wakes_per_hour = max(1, int(max_agent_wakes_per_hour))
        self._max_company_wakes_per_hour = max(1, int(max_company_wakes_per_hour))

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
        window_start = ts - _WAKE_WINDOW_NS
        recent_rows = conn.execute(
            """SELECT payload_json
                 FROM event
                WHERE company_id = ?
                  AND topic = 'timer:due'
                  AND occurred_at_ns >= ?""",
            (company_id, window_start),
        ).fetchall()
        company_wakes = len(recent_rows)
        agent_wakes: dict[str, int] = {}
        for r in recent_rows:
            try:
                p = json.loads(r["payload_json"] or "{}")
            except json.JSONDecodeError:
                p = {}
            oid = str(p.get("owner_id") or "")
            if oid:
                agent_wakes[oid] = agent_wakes.get(oid, 0) + 1

        rows = conn.execute(
            """SELECT * FROM timer
                WHERE company_id = ?
                  AND status = 'active'
                  AND due_at_ns <= ?
                ORDER BY due_at_ns ASC, timer_id ASC""",
            (company_id, ts),
        ).fetchall()
        emitted = 0
        for row in rows:
            tid = str(row["timer_id"])
            owner_id = str(row["owner_id"])
            kind = str(row["timer_kind"])
            label = str(row["label"])
            scheduled_ns = int(row["due_at_ns"])
            iv = int(row["interval_ns"]) if row["interval_ns"] is not None else None
            extra_payload = json.loads(row["payload_json"] or "{}")

            quota_exhausted = (
                company_wakes >= self._max_company_wakes_per_hour
                or agent_wakes.get(owner_id, 0) >= self._max_agent_wakes_per_hour
            )
            if quota_exhausted:
                if kind == "schedule":
                    # Advance schedule cadence past now without firing so throttled schedules do not spin.
                    assert iv is not None and iv > 0
                    steps_missed = max(0, (ts - scheduled_ns) // iv)
                    next_due = scheduled_ns + (steps_missed + 1) * iv
                    conn.execute(
                        """UPDATE timer
                              SET due_at_ns = ?,
                                  updated_at_ns = ?
                            WHERE timer_id = ?""",
                        (next_due, ts, tid),
                    )
                # Defer follow_up reminders untouched (still 'active') until wake quota recovers.
                continue

            if kind == "follow_up":
                conn.execute(
                    """UPDATE timer
                          SET status = 'done',
                              fire_count = fire_count + 1,
                              updated_at_ns = ?
                        WHERE timer_id = ?""",
                    (ts, tid),
                )
            else:
                assert iv is not None and iv > 0
                steps_missed = max(0, (ts - scheduled_ns) // iv)
                next_due = scheduled_ns + (steps_missed + 1) * iv
                conn.execute(
                    """UPDATE timer
                          SET due_at_ns = ?,
                              fire_count = fire_count + 1,
                              updated_at_ns = ?
                        WHERE timer_id = ?""",
                    (next_due, ts, tid),
                )

            owner = get_principal(conn, company_id, owner_id)
            target_ids = (owner_id,) if owner["kind"] == "agent" else ()
            ev_payload: dict[str, Any] = {
                "timer_id": tid,
                "timer_kind": kind,
                "label": label,
                "owner_id": owner_id,
                "scheduled_at_ns": scheduled_ns,
                "interval_ns": iv,
            }
            if extra_payload:
                ev_payload["context"] = extra_payload
                if "note" in extra_payload:
                    ev_payload["note"] = extra_payload["note"]
                if extra_payload.get(PRIVATE_DESK_TAINT_KEY) is True:
                    ev_payload[PRIVATE_DESK_TAINT_KEY] = True

            ev = publish_event(
                conn,
                company_id,
                topic="timer:due",
                producer_domain="company",
                actor_id=company_id,
                resource_ref=f"timer:{tid}",
                target_ids=target_ids,
                source_event_id=f"timer:{tid}:{scheduled_ns}",
                correlation_id=str(
                    extra_payload.get("correlation_id") or f"timer-{tid}-{scheduled_ns}"
                ),
                payload=ev_payload,
                occurred_at_ns=ts,
            )
            if not ev.get("deduplicated"):
                emitted += 1
                company_wakes += 1
                agent_wakes[owner_id] = agent_wakes.get(owner_id, 0) + 1
        return emitted


__all__ = [
    "DEFAULT_MAX_AGENT_WAKES_PER_HOUR",
    "DEFAULT_MAX_COMPANY_WAKES_PER_HOUR",
    "MIN_SCHEDULE_INTERVAL_NS",
    "TimerScheduler",
    "cancel_agent_timers",
    "cancel_timer",
    "create_timer",
    "get_timer",
    "list_timers",
    "upsert_schedule_timer",
]
