"""Zone 2 Agent Inbox: single Actor delivery queue, fenced leases, co-batching, and retry state.

Strict ownership boundary:
- Owns all SQLite writes to the ``inbox`` table (``foundation/storage/ownership.py``).
- ``event`` is the single source of truth for event payload, topic, resource_ref, correlation_id,
  and loop_depth; ``inbox`` stores only delivery, priority, state, retry, and lease/fencing fields
  and projects the canonical event envelope via ``JOIN event``.
- Worker pool orchestration, live shift telemetry, budget checks, and post-shift settlement live
  in ``company/dispatcher.py``.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping, Sequence
from time import time_ns
from typing import Any
from uuid import uuid4

from ..errors import DomainRefused, RunFenced
from ..foundation.contracts import InboxItem, RunOutcome
from ..foundation.patterns import session_batch_thread_key
from .access import get_principal, is_paused

DEFAULT_LEASE_DURATION_NS = 120 * 1_000_000_000
DEFAULT_MAX_ATTEMPTS = 3
DEFAULT_BASE_BACKOFF_NS = 5 * 1_000_000_000
DEFAULT_MAX_BATCH_SIZE = 10
DEFAULT_AGENT_DAILY_INFERENCE_QUOTA_MINOR = 2_500_000
DEFAULT_COMPANY_DAILY_INFERENCE_QUOTA_MINOR = 10_000_000
DEFAULT_MAX_PARALLEL_AGENTS = 1
MAX_PARALLEL_AGENTS_CAP = 8

_INBOX_JOIN_SELECT = """SELECT i.item_id,
               i.company_id,
               i.agent_id,
               i.event_id,
               i.priority_tier,
               i.state,
               i.attempt_count,
               i.next_attempt_at_ns,
               i.run_id,
               i.fencing_token,
               i.lease_expires_at_ns,
               i.last_error,
               i.created_at_ns,
               i.updated_at_ns,
               e.seq AS _event_seq,
               e.topic AS topic,
               e.producer_domain AS _producer_domain,
               e.actor_id AS _event_actor_id,
               e.resource_ref AS _event_resource_ref,
               e.target_ids_json AS _event_target_ids_json,
               e.correlation_id AS correlation_id,
               e.loop_depth AS _event_loop_depth,
               e.payload_json AS _event_payload_json
          FROM inbox i
          JOIN event e
            ON e.company_id = i.company_id AND e.event_id = i.event_id"""


def validate_max_parallel_agents(value: int) -> int:
    """Validate bounded parallel worker count (strict int in 1..MAX_PARALLEL_AGENTS_CAP)."""
    if type(value) is not int or value < 1 or value > MAX_PARALLEL_AGENTS_CAP:
        raise DomainRefused(
            f"max_parallel_agents must be an integer between 1 and {MAX_PARALLEL_AGENTS_CAP}, got {value!r}"
        )
    return value


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    event_id = str(row["event_id"])
    topic = str(row["topic"])
    raw_resource = str(row["_event_resource_ref"] or "")
    resource_ref = raw_resource or f"event:{event_id}"
    ev_targets = json.loads(row["_event_target_ids_json"] or "[]")
    ev_payload = json.loads(row["_event_payload_json"] or "{}")
    envelope_payload = {
        "event_id": event_id,
        "event_seq": int(row["_event_seq"]),
        "topic": topic,
        "producer_domain": str(row["_producer_domain"] or ""),
        "actor_id": row["_event_actor_id"],
        "target_ids": ev_targets,
        "event_payload": ev_payload,
    }
    return {
        "item_id": str(row["item_id"]),
        "company_id": str(row["company_id"]),
        "agent_id": str(row["agent_id"]),
        "event_id": event_id,
        "topic": topic,
        "priority_tier": int(row["priority_tier"]),
        "state": str(row["state"]),
        "resource_ref": resource_ref,
        "payload": envelope_payload,
        "correlation_id": str(row["correlation_id"]),
        "causation_id": event_id,
        "loop_depth": int(row["_event_loop_depth"]) + 1,
        "attempt_count": int(row["attempt_count"]),
        "next_attempt_at_ns": int(row["next_attempt_at_ns"]),
        "run_id": row["run_id"],
        "fencing_token": row["fencing_token"],
        "lease_expires_at_ns": row["lease_expires_at_ns"],
        "last_error": row["last_error"],
        "created_at_ns": int(row["created_at_ns"]),
        "updated_at_ns": int(row["updated_at_ns"]),
    }


def _fetch_item_dict(
    conn: sqlite3.Connection, company_id: str, item_id: str
) -> dict[str, Any] | None:
    row = conn.execute(
        f"{_INBOX_JOIN_SELECT} WHERE i.company_id = ? AND i.item_id = ?",
        (company_id, item_id),
    ).fetchone()
    return _row_to_dict(row) if row is not None else None


def enqueue_inbox_item(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    agent_id: str,
    event_id: str,
    priority_tier: int = 1,
    next_attempt_at_ns: int | None = None,
    now_ns: int | None = None,
) -> dict[str, Any] | None:
    """Enqueue an Event into an agent's single Inbox (idempotent on (company_id, agent_id, event_id))."""
    if not (0 <= int(priority_tier) <= 4):
        raise DomainRefused(f"priority_tier must be 0..4, got {priority_tier}")
    agent = get_principal(conn, company_id, agent_id)
    if agent["kind"] != "agent" or agent["status"] != "active":
        raise DomainRefused(f"Cannot enqueue work for non-active agent: {agent_id}")

    ts = now_ns if now_ns is not None else time_ns()
    item_id = f"inb-{uuid4().hex[:12]}"
    due_ns = int(next_attempt_at_ns) if next_attempt_at_ns is not None else ts

    try:
        conn.execute(
            """INSERT INTO inbox (
                   item_id, company_id, agent_id, event_id, priority_tier,
                   state, attempt_count, next_attempt_at_ns,
                   created_at_ns, updated_at_ns
               ) VALUES (?, ?, ?, ?, ?, 'queued', 0, ?, ?, ?)""",
            (
                item_id,
                company_id,
                agent_id,
                event_id,
                int(priority_tier),
                due_ns,
                ts,
                ts,
            ),
        )
    except sqlite3.IntegrityError as exc:
        msg = str(exc)
        if (
            "UNIQUE constraint failed: inbox.company_id, inbox.agent_id, inbox.event_id"
            in msg
        ):
            return None
        raise

    return _fetch_item_dict(conn, company_id, item_id)


def claim_next_inbox_item(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    agent_id: str | None = None,
    exclude_agent_ids: Sequence[str] = (),
    max_priority_tier: int | None = None,
    lease_duration_ns: int = DEFAULT_LEASE_DURATION_NS,
    max_batch_size: int = DEFAULT_MAX_BATCH_SIZE,
    now_ns: int | None = None,
) -> tuple[InboxItem, dict[str, Any]] | None:
    """Atomically claim the highest-priority due Inbox item and batch compatible sibling items.

    Enforces strictly 1 active worker per agent via idx_inbox_one_running: the highest-priority
    item transitions to 'running', while up to (max_batch_size - 1) compatible sibling due items
    for the same agent transition to 'batched' under the same (run_id, fencing_token) lease.
    Tier 4 background work (e.g. Dreaming) is never admitted while any other shift is active.
    """
    if is_paused(conn, company_id, "company:all"):
        return None
    ts = now_ns if now_ns is not None else time_ns()

    extra_filters: list[str] = []
    params: list[Any] = [company_id, ts]
    if agent_id is not None:
        extra_filters.append("AND i.agent_id = ?")
        params.append(agent_id)
    cleaned_excludes = tuple(
        dict.fromkeys(str(aid).strip() for aid in exclude_agent_ids if str(aid).strip())
    )
    if cleaned_excludes:
        placeholders = ", ".join("?" for _ in cleaned_excludes)
        extra_filters.append(f"AND i.agent_id NOT IN ({placeholders})")
        params.extend(cleaned_excludes)
    if max_priority_tier is not None:
        extra_filters.append("AND i.priority_tier <= ?")
        params.append(int(max_priority_tier))
    extra_sql = "\n               ".join(extra_filters)

    candidate = conn.execute(
        f"""{_INBOX_JOIN_SELECT}
              JOIN principal p
                ON p.company_id = i.company_id AND p.principal_id = i.agent_id
             WHERE i.company_id = ?
               AND i.state = 'queued'
               AND i.next_attempt_at_ns <= ?
               AND p.kind = 'agent'
               AND p.status = 'active'
               AND NOT EXISTS (
                   SELECT 1 FROM inbox r
                    WHERE r.company_id = i.company_id
                      AND r.agent_id = i.agent_id
                      AND r.state = 'running'
               )
               AND NOT (
                   i.priority_tier = 4
                   AND EXISTS (
                       SELECT 1 FROM inbox r2
                        WHERE r2.company_id = i.company_id
                          AND r2.state IN ('running', 'batched')
                   )
               )
               AND NOT EXISTS (
                   SELECT 1 FROM pause ps
                    WHERE ps.company_id = i.company_id
                      AND ps.status = 'active'
                      AND ps.scope_ref = ('agent:' || i.agent_id)
               )
               AND NOT EXISTS (
                   SELECT 1 FROM gateway_call gc
                    WHERE gc.company_id = i.company_id
                      AND gc.action = 'desk.rollback_memory'
                      AND gc.resource_ref = ('desk:' || i.agent_id)
                      AND gc.effect_state = 'prepared'
               )
               {extra_sql}
             ORDER BY i.priority_tier ASC, i.next_attempt_at_ns ASC, i.created_at_ns ASC
             LIMIT 1""",
        params,
    ).fetchone()
    if candidate is None:
        return None

    cand_dict = _row_to_dict(candidate)
    target_agent = str(cand_dict["agent_id"])
    item_id = str(cand_dict["item_id"])
    run_id = f"run-{uuid4().hex[:12]}"
    lease_until = ts + max(1_000_000_000, int(lease_duration_ns))

    p_row = conn.execute(
        "SELECT next_fencing_token FROM principal WHERE company_id = ? AND principal_id = ?",
        (company_id, target_agent),
    ).fetchone()
    if p_row is None:
        return None
    fencing_token = int(p_row["next_fencing_token"])
    conn.execute(
        """UPDATE principal
              SET next_fencing_token = next_fencing_token + 1
            WHERE company_id = ? AND principal_id = ?""",
        (company_id, target_agent),
    )

    primary_tier = int(cand_dict["priority_tier"])
    cur = conn.execute(
        """UPDATE inbox
              SET state = 'running',
                  run_id = ?,
                  fencing_token = ?,
                  lease_expires_at_ns = ?,
                  attempt_count = attempt_count + 1,
                  updated_at_ns = ?
            WHERE company_id = ? AND item_id = ? AND state = 'queued'""",
        (run_id, fencing_token, lease_until, ts, company_id, item_id),
    )
    if cur.rowcount != 1:
        return None

    # Tier 4 background work never co-batches with Tier 0-3 items.
    # Sibling items with a distinct resumable session thread stay queued for their own shift.
    batch_limit = 1 if primary_tier == 4 else max(1, int(max_batch_size))
    primary_payload = cand_dict["payload"]
    primary_thread_key = session_batch_thread_key(
        topic=str(cand_dict["topic"]),
        resource_ref=str(cand_dict["resource_ref"]),
        payload=primary_payload if isinstance(primary_payload, Mapping) else {},
    )
    sibling_dicts: list[dict[str, Any]] = []
    if batch_limit > 1:
        scan_limit = max(64, (batch_limit - 1) * 8)
        siblings = conn.execute(
            f"""{_INBOX_JOIN_SELECT}
                WHERE i.company_id = ?
                  AND i.agent_id = ?
                  AND i.state = 'queued'
                  AND i.priority_tier < 4
                  AND i.next_attempt_at_ns <= ?
                ORDER BY i.priority_tier ASC, i.next_attempt_at_ns ASC, i.created_at_ns ASC
                LIMIT ?""",
            (company_id, target_agent, ts, scan_limit),
        ).fetchall()
        for sib in siblings:
            if len(sibling_dicts) >= batch_limit - 1:
                break
            sib_dict = _row_to_dict(sib)
            sib_payload = sib_dict["payload"]
            sib_thread_key = session_batch_thread_key(
                topic=str(sib_dict["topic"]),
                resource_ref=str(sib_dict["resource_ref"]),
                payload=sib_payload if isinstance(sib_payload, Mapping) else {},
            )
            if sib_thread_key is not None and sib_thread_key != primary_thread_key:
                continue
            sib_id = str(sib_dict["item_id"])
            upd = conn.execute(
                """UPDATE inbox
                      SET state = 'batched',
                          run_id = ?,
                          fencing_token = ?,
                          lease_expires_at_ns = ?,
                          attempt_count = attempt_count + 1,
                          updated_at_ns = ?
                    WHERE company_id = ? AND item_id = ? AND state = 'queued'""",
                (
                    run_id,
                    fencing_token,
                    lease_until,
                    ts,
                    company_id,
                    sib_id,
                ),
            )
            if upd.rowcount == 1:
                updated_sib = _fetch_item_dict(conn, company_id, sib_id)
                if updated_sib is not None:
                    sibling_dicts.append(updated_sib)

    row_dict = _fetch_item_dict(conn, company_id, item_id)
    assert row_dict is not None

    bundled: list[dict[str, Any]] = []
    for entry in (row_dict, *sibling_dicts):
        bundled.append(
            {
                "item_id": str(entry["item_id"]),
                "event_id": str(entry["event_id"]),
                "topic": str(entry["topic"]),
                "priority_tier": int(entry["priority_tier"]),
                "resource_ref": str(entry["resource_ref"]),
                "correlation_id": str(entry["correlation_id"]),
                "payload": entry["payload"],
            }
        )

    item = InboxItem(
        item_id=str(row_dict["item_id"]),
        company_id=company_id,
        agent_id=target_agent,
        event_id=str(row_dict["event_id"]),
        topic=str(row_dict["topic"]),
        priority_tier=int(row_dict["priority_tier"]),
        resource_ref=str(row_dict["resource_ref"]),
        payload=row_dict["payload"],
        correlation_id=str(row_dict["correlation_id"]),
        causation_id=row_dict["causation_id"],
        loop_depth=int(row_dict["loop_depth"]),
        run_id=run_id,
        fencing_token=fencing_token,
        bundled_events=tuple(bundled),
    )
    return item, row_dict


def verify_active_run(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    principal_id: str,
    run_id: str | None,
    fencing_token: int | None,
    now_ns: int | None = None,
) -> dict[str, Any]:
    """Enforce single active fenced run lease for every Agent Gateway call."""
    if not run_id or fencing_token is None:
        raise RunFenced("Agent Gateway call missing run_id or fencing_token")
    ts = now_ns if now_ns is not None else time_ns()
    row = conn.execute(
        f"""{_INBOX_JOIN_SELECT}
            WHERE i.company_id = ? AND i.agent_id = ? AND i.run_id = ? AND i.state = 'running'""",
        (company_id, principal_id, run_id),
    ).fetchone()
    if row is None:
        any_row = conn.execute(
            """SELECT state FROM inbox
                WHERE company_id = ? AND agent_id = ? AND run_id = ?
                LIMIT 1""",
            (company_id, principal_id, run_id),
        ).fetchone()
        if any_row is not None:
            raise RunFenced(
                f"Run {run_id} is no longer running (state={any_row['state']})"
            )
        raise RunFenced(f"Unknown run_id for {principal_id}: {run_id}")
    if int(row["fencing_token"] or 0) != int(fencing_token):
        raise RunFenced(
            f"Stale fencing_token for run {run_id}: expected {row['fencing_token']}, got {fencing_token}"
        )
    lease_exp = int(row["lease_expires_at_ns"] or 0)
    if lease_exp <= ts:
        raise RunFenced(f"Run {run_id} lease expired at {lease_exp}")
    return _row_to_dict(row)


def renew_active_run_lease(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    run_id: str,
    fencing_token: int,
    lease_duration_ns: int = DEFAULT_LEASE_DURATION_NS,
    now_ns: int | None = None,
) -> bool:
    """Extend lease_expires_at_ns for an active fenced run (primary + co-batched rows)."""
    ts = now_ns if now_ns is not None else time_ns()
    new_exp = ts + max(1_000_000_000, int(lease_duration_ns))
    cur = conn.execute(
        """UPDATE inbox
              SET lease_expires_at_ns = ?,
                  updated_at_ns = ?
            WHERE company_id = ?
              AND run_id = ?
              AND fencing_token = ?
              AND state = 'running'
              AND lease_expires_at_ns > ?""",
        (new_exp, ts, company_id, run_id, int(fencing_token), ts),
    )
    if cur.rowcount != 1:
        return False
    conn.execute(
        """UPDATE inbox
              SET lease_expires_at_ns = ?,
                  updated_at_ns = ?
            WHERE company_id = ?
              AND run_id = ?
              AND fencing_token = ?
              AND state = 'batched'""",
        (new_exp, ts, company_id, run_id, int(fencing_token)),
    )
    return True


def revert_claimed_run(
    conn: sqlite3.Connection,
    company_id: str,
    run_id: str,
    *,
    reason: str,
    now_ns: int | None = None,
) -> None:
    """Return a newly claimed run back to 'queued' without penalizing attempt_count (e.g. pre-flight budget hold)."""
    ts = now_ns if now_ns is not None else time_ns()
    conn.execute(
        """UPDATE inbox
              SET state = 'queued',
                  run_id = NULL,
                  fencing_token = NULL,
                  lease_expires_at_ns = NULL,
                  attempt_count = MAX(0, attempt_count - 1),
                  last_error = ?,
                  updated_at_ns = ?
            WHERE company_id = ? AND run_id = ? AND state IN ('running', 'batched')""",
        (reason, ts, company_id, run_id),
    )


def has_active_foreground_work(conn: sqlite3.Connection, company_id: str) -> bool:
    """Return True if any Tier 0-3 Inbox item is queued, running, or batched."""
    row = conn.execute(
        """SELECT 1
             FROM inbox
            WHERE company_id = ?
              AND state IN ('queued', 'running', 'batched')
              AND priority_tier IN (0, 1, 2, 3)
            LIMIT 1""",
        (company_id,),
    ).fetchone()
    return row is not None


def complete_inbox_item(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    item_id: str,
    run_id: str,
    outcome: RunOutcome,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    base_backoff_ns: int = DEFAULT_BASE_BACKOFF_NS,
    now_ns: int | None = None,
) -> dict[str, Any]:
    """Transition a claimed Inbox item (and co-batched sibling items under run_id) according to RunOutcome."""
    ts = now_ns if now_ns is not None else time_ns()
    existing = _fetch_item_dict(conn, company_id, item_id)
    if existing is None:
        raise DomainRefused(f"Unknown inbox item: {item_id}")
    if existing["state"] != "running" or existing["run_id"] != run_id:
        return existing

    run_rows = conn.execute(
        """SELECT item_id, attempt_count
             FROM inbox
            WHERE company_id = ? AND run_id = ? AND state IN ('running', 'batched')""",
        (company_id, run_id),
    ).fetchall()

    for r in run_rows:
        rid_item = str(r["item_id"])
        attempts = int(r["attempt_count"])
        if outcome.status == "completed":
            new_state = "done"
            next_attempt = ts
            last_err = None
        elif outcome.status == "waiting":
            new_state = "waiting"
            next_attempt = ts
            last_err = None
        elif outcome.status == "interrupted":
            new_state = "queued"
            next_attempt = ts
            last_err = outcome.error_code or "interrupted"
        elif outcome.status == "transient_error":
            if attempts >= max_attempts:
                new_state = "dead_letter"
                next_attempt = ts
            else:
                backoff = int(base_backoff_ns) * (2 ** max(0, attempts - 1))
                new_state = "queued"
                next_attempt = ts + backoff
            last_err = outcome.error_code or "transient_error"
        else:
            new_state = "failed"
            next_attempt = ts
            last_err = outcome.error_code or "fatal_error"

        clear_run = new_state == "queued"
        conn.execute(
            """UPDATE inbox
                  SET state = ?,
                      run_id = CASE WHEN ? THEN NULL ELSE run_id END,
                      fencing_token = NULL,
                      lease_expires_at_ns = NULL,
                      next_attempt_at_ns = ?,
                      last_error = ?,
                      updated_at_ns = ?
                WHERE company_id = ? AND item_id = ? AND run_id = ?""",
            (
                new_state,
                1 if clear_run else 0,
                next_attempt,
                last_err,
                ts,
                company_id,
                rid_item,
                run_id,
            ),
        )

    updated = _fetch_item_dict(conn, company_id, item_id)
    assert updated is not None
    return updated


def reclaim_expired_runs(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    base_backoff_ns: int = DEFAULT_BASE_BACKOFF_NS,
    now_ns: int | None = None,
) -> int:
    """Requeue or dead-letter any running Inbox item (and its co-batched siblings) whose lease has expired."""
    ts = now_ns if now_ns is not None else time_ns()
    expired_runs = conn.execute(
        """SELECT DISTINCT run_id
             FROM inbox
            WHERE company_id = ?
              AND state = 'running'
              AND run_id IS NOT NULL
              AND lease_expires_at_ns IS NOT NULL
              AND lease_expires_at_ns <= ?""",
        (company_id, ts),
    ).fetchall()
    reclaimed = 0
    for r_row in expired_runs:
        rid = str(r_row["run_id"])
        members = conn.execute(
            """SELECT item_id, attempt_count
                 FROM inbox
                WHERE company_id = ? AND run_id = ? AND state IN ('running', 'batched')""",
            (company_id, rid),
        ).fetchall()
        for row in members:
            item_id = str(row["item_id"])
            attempts = int(row["attempt_count"])
            if attempts >= max_attempts:
                new_state = "dead_letter"
                next_attempt = ts
            else:
                new_state = "queued"
                next_attempt = ts + int(base_backoff_ns) * (2 ** max(0, attempts - 1))
            clear_run = new_state == "queued"
            conn.execute(
                """UPDATE inbox
                      SET state = ?,
                          run_id = CASE WHEN ? THEN NULL ELSE run_id END,
                          fencing_token = NULL,
                          lease_expires_at_ns = NULL,
                          next_attempt_at_ns = ?,
                          last_error = 'lease_expired',
                          updated_at_ns = ?
                    WHERE company_id = ? AND item_id = ? AND state IN ('running', 'batched')""",
                (
                    new_state,
                    1 if clear_run else 0,
                    next_attempt,
                    ts,
                    company_id,
                    item_id,
                ),
            )
            reclaimed += 1
    return reclaimed


def interrupt_running_items(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    cause_category: str,
    agent_id: str | None = None,
    now_ns: int | None = None,
) -> list[str]:
    """Fence active runs (primary + co-batched rows) on Pause/Retirement and return interrupted run_ids."""
    ts = now_ns if now_ns is not None else time_ns()
    clauses = ["company_id = ?", "state = 'running'"]
    params: list[Any] = [company_id]
    if agent_id is not None:
        clauses.append("agent_id = ?")
        params.append(agent_id)
    running = conn.execute(
        f"SELECT item_id, run_id FROM inbox WHERE {' AND '.join(clauses)}",
        params,
    ).fetchall()
    target_state = (
        "cancelled"
        if cause_category in ("emergency_shutdown", "retirement")
        else "queued"
    )
    interrupted_runs: list[str] = []
    for row in running:
        rid = row["run_id"]
        if rid:
            interrupted_runs.append(str(rid))
            conn.execute(
                """UPDATE inbox
                      SET state = ?,
                          run_id = NULL,
                          fencing_token = NULL,
                          lease_expires_at_ns = NULL,
                          next_attempt_at_ns = ?,
                          last_error = ?,
                          updated_at_ns = ?
                    WHERE company_id = ? AND run_id = ? AND state IN ('running', 'batched')""",
                (
                    target_state,
                    ts,
                    f"interrupted:{cause_category}",
                    ts,
                    company_id,
                    str(rid),
                ),
            )
        else:
            conn.execute(
                """UPDATE inbox
                      SET state = ?,
                          run_id = NULL,
                          fencing_token = NULL,
                          lease_expires_at_ns = NULL,
                          next_attempt_at_ns = ?,
                          last_error = ?,
                          updated_at_ns = ?
                    WHERE company_id = ? AND item_id = ? AND state = 'running'""",
                (
                    target_state,
                    ts,
                    f"interrupted:{cause_category}",
                    ts,
                    company_id,
                    row["item_id"],
                ),
            )
    return interrupted_runs


def cancel_agent_queued_items(
    conn: sqlite3.Connection,
    company_id: str,
    agent_id: str,
    *,
    now_ns: int | None = None,
) -> int:
    ts = now_ns if now_ns is not None else time_ns()
    cur = conn.execute(
        """UPDATE inbox
              SET state = 'cancelled', updated_at_ns = ?
            WHERE company_id = ? AND agent_id = ? AND state IN ('queued', 'waiting')""",
        (ts, company_id, agent_id),
    )
    return int(cur.rowcount)


def wake_waiting_items(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    agent_id: str,
    now_ns: int | None = None,
) -> int:
    """Move an agent's yielded 'waiting' Inbox items back to 'queued'."""
    ts = now_ns if now_ns is not None else time_ns()
    cur = conn.execute(
        """UPDATE inbox
              SET state = 'queued',
                  run_id = NULL,
                  fencing_token = NULL,
                  lease_expires_at_ns = NULL,
                  next_attempt_at_ns = ?,
                  updated_at_ns = ?
            WHERE company_id = ? AND agent_id = ? AND state = 'waiting'""",
        (ts, ts, company_id, agent_id),
    )
    return int(cur.rowcount)


def get_active_run_context(
    conn: sqlite3.Connection,
    company_id: str,
    run_id: str | None,
) -> dict[str, Any] | None:
    """Return event propagation & routing metadata for an active run."""
    if not run_id:
        return None
    row = conn.execute(
        f"""{_INBOX_JOIN_SELECT}
            WHERE i.company_id = ? AND i.run_id = ? AND i.state = 'running'
            LIMIT 1""",
        (company_id, run_id),
    ).fetchone()
    if row is None:
        return None
    item = _row_to_dict(row)
    return {
        "event_id": str(item["event_id"]),
        "correlation_id": str(item["correlation_id"]),
        "loop_depth": int(item["loop_depth"]),
        "topic": str(item["topic"]),
        "resource_ref": str(item["resource_ref"]),
        "payload": item["payload"],
    }


def list_inbox(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    agent_id: str | None = None,
    states: tuple[str, ...] | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    clauses = ["i.company_id = ?"]
    params: list[Any] = [company_id]
    if agent_id is not None:
        clauses.append("i.agent_id = ?")
        params.append(agent_id)
    if states:
        placeholders = ", ".join("?" for _ in states)
        clauses.append(f"i.state IN ({placeholders})")
        params.extend(states)
    params.append(max(1, min(500, int(limit))))
    rows = conn.execute(
        f"""{_INBOX_JOIN_SELECT}
             WHERE {" AND ".join(clauses)}
             ORDER BY i.priority_tier ASC, i.created_at_ns DESC
             LIMIT ?""",
        params,
    ).fetchall()
    return [_row_to_dict(r) for r in rows]


__all__ = [
    "DEFAULT_AGENT_DAILY_INFERENCE_QUOTA_MINOR",
    "DEFAULT_BASE_BACKOFF_NS",
    "DEFAULT_COMPANY_DAILY_INFERENCE_QUOTA_MINOR",
    "DEFAULT_LEASE_DURATION_NS",
    "DEFAULT_MAX_ATTEMPTS",
    "DEFAULT_MAX_BATCH_SIZE",
    "DEFAULT_MAX_PARALLEL_AGENTS",
    "MAX_PARALLEL_AGENTS_CAP",
    "cancel_agent_queued_items",
    "claim_next_inbox_item",
    "complete_inbox_item",
    "enqueue_inbox_item",
    "get_active_run_context",
    "has_active_foreground_work",
    "interrupt_running_items",
    "list_inbox",
    "reclaim_expired_runs",
    "renew_active_run_lease",
    "revert_claimed_run",
    "validate_max_parallel_agents",
    "verify_active_run",
    "wake_waiting_items",
]
