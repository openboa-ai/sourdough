"""Agent Inbox (single Actor Mailbox per agent): fenced leases, retries, cost settlement, and shift memory finalization."""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from time import time_ns
from typing import Any
from uuid import uuid4

from ..errors import DomainRefused, RunFenced
from ..foundation import desk_fs
from ..foundation.contracts import (
    CallerPrincipal,
    CapabilityCatalog,
    DeskHandle,
    Gateway,
    GatewayClient,
    GatewayResponse,
    InboxItem,
    Runner,
    RunOutcome,
    RuntimeBinding,
)
from ..foundation.logging_utils import get_logger, log_scrubbed
from ..foundation.patterns import session_batch_thread_key
from ..foundation.storage.db import store_dir_from_connection, write_tx
from .access import activate_pause, get_principal, is_paused
from .ledger import company_cash_balance, inference_spend_minor, settle_provider_cost
from .memory_index import (
    MemoryIndexStore,
    append_shift_episode,
    resolve_item_channel_scope,
)
from .vault import CompanyVault

_LOGGER = get_logger("company.inbox")

DEFAULT_LEASE_DURATION_NS = 120 * 1_000_000_000
DEFAULT_MAX_ATTEMPTS = 3
DEFAULT_BASE_BACKOFF_NS = 5 * 1_000_000_000
DEFAULT_MAX_BATCH_SIZE = 10
DEFAULT_AGENT_DAILY_INFERENCE_QUOTA_MINOR = 2_500_000
DEFAULT_COMPANY_DAILY_INFERENCE_QUOTA_MINOR = 10_000_000
DEFAULT_MAX_PARALLEL_AGENTS = 1
MAX_PARALLEL_AGENTS_CAP = 8
_INFERENCE_QUOTA_WINDOW_NS = 86_400 * 1_000_000_000


def validate_max_parallel_agents(value: int) -> int:
    """Validate bounded parallel worker count (strict int in 1..MAX_PARALLEL_AGENTS_CAP)."""
    if type(value) is not int or value < 1 or value > MAX_PARALLEL_AGENTS_CAP:
        raise DomainRefused(
            f"max_parallel_agents must be an integer between 1 and {MAX_PARALLEL_AGENTS_CAP}, got {value!r}"
        )
    return value


def enqueue_inbox_item(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    agent_id: str,
    event_id: str,
    topic: str,
    priority_tier: int = 1,
    resource_ref: str = "",
    payload: Mapping[str, Any] | None = None,
    correlation_id: str | None = None,
    causation_id: str | None = None,
    loop_depth: int = 0,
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
    corr = (correlation_id or f"corr-{uuid4().hex[:12]}").strip()
    payload_json = json.dumps(
        dict(payload or {}), sort_keys=True, separators=(",", ":")
    )
    due_ns = int(next_attempt_at_ns) if next_attempt_at_ns is not None else ts

    try:
        conn.execute(
            """INSERT INTO inbox (
                   item_id, company_id, agent_id, event_id, topic, priority_tier,
                   state, resource_ref, payload_json, correlation_id, causation_id,
                   loop_depth, attempt_count, next_attempt_at_ns,
                   created_at_ns, updated_at_ns
               ) VALUES (?, ?, ?, ?, ?, ?, 'queued', ?, ?, ?, ?, ?, 0, ?, ?, ?)""",
            (
                item_id,
                company_id,
                agent_id,
                event_id,
                topic,
                int(priority_tier),
                resource_ref or "",
                payload_json,
                corr,
                causation_id,
                max(0, int(loop_depth)),
                due_ns,
                ts,
                ts,
            ),
        )
    except sqlite3.IntegrityError:
        return None

    row = conn.execute(
        "SELECT * FROM inbox WHERE company_id = ? AND item_id = ?",
        (company_id, item_id),
    ).fetchone()
    return _row_to_dict(row)


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    out = dict(row)
    out["payload"] = json.loads(out.get("payload_json") or "{}")
    return out


def claim_next_inbox_item(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    agent_id: str | None = None,
    max_priority_tier: int | None = None,
    lease_duration_ns: int = DEFAULT_LEASE_DURATION_NS,
    max_batch_size: int = DEFAULT_MAX_BATCH_SIZE,
    now_ns: int | None = None,
) -> tuple[InboxItem, dict[str, Any]] | None:
    """Atomically claim the highest-priority due Inbox item and batch any sibling due items for that agent.

    Enforces strictly 1 active worker per agent via idx_inbox_one_running: the highest-priority
    item transitions to 'running', while up to (max_batch_size - 1) sibling due items for the
    same agent transition to 'batched' under the same (run_id, fencing_token) lease.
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
    if max_priority_tier is not None:
        extra_filters.append("AND i.priority_tier <= ?")
        params.append(int(max_priority_tier))
    extra_sql = "\n               ".join(extra_filters)

    candidate = conn.execute(
        f"""SELECT i.*
              FROM inbox i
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

    target_agent = str(candidate["agent_id"])
    item_id = str(candidate["item_id"])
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

    primary_tier = int(candidate["priority_tier"])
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

    # Tier 4 background work (e.g. Dreaming) never co-batches with Tier 0-3 items.
    # Sibling items with a distinct resumable session thread (different channel or
    # approval origin) stay queued for their own shift so session transcripts never mix.
    batch_limit = 1 if primary_tier == 4 else max(1, int(max_batch_size))
    primary_payload = json.loads(str(candidate["payload_json"] or "{}"))
    primary_thread_key = session_batch_thread_key(
        topic=str(candidate["topic"]),
        resource_ref=str(candidate["resource_ref"]),
        payload=primary_payload if isinstance(primary_payload, Mapping) else {},
    )
    sibling_dicts: list[dict[str, Any]] = []
    if batch_limit > 1:
        scan_limit = max(64, (batch_limit - 1) * 8)
        siblings = conn.execute(
            """SELECT * FROM inbox
                WHERE company_id = ?
                  AND agent_id = ?
                  AND state = 'queued'
                  AND priority_tier < 4
                  AND next_attempt_at_ns <= ?
                ORDER BY priority_tier ASC, next_attempt_at_ns ASC, created_at_ns ASC
                LIMIT ?""",
            (company_id, target_agent, ts, scan_limit),
        ).fetchall()
        for sib in siblings:
            if len(sibling_dicts) >= batch_limit - 1:
                break
            sib_payload = json.loads(str(sib["payload_json"] or "{}"))
            sib_thread_key = session_batch_thread_key(
                topic=str(sib["topic"]),
                resource_ref=str(sib["resource_ref"]),
                payload=sib_payload if isinstance(sib_payload, Mapping) else {},
            )
            if sib_thread_key is not None and sib_thread_key != primary_thread_key:
                continue
            sib_id = str(sib["item_id"])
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
                sib_row = conn.execute(
                    "SELECT * FROM inbox WHERE company_id = ? AND item_id = ?",
                    (company_id, sib_id),
                ).fetchone()
                if sib_row is not None:
                    sibling_dicts.append(_row_to_dict(sib_row))

    updated = conn.execute(
        "SELECT * FROM inbox WHERE company_id = ? AND item_id = ?",
        (company_id, item_id),
    ).fetchone()
    row_dict = _row_to_dict(updated)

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
        """SELECT * FROM inbox
            WHERE company_id = ? AND agent_id = ? AND run_id = ? AND state = 'running'""",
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
    """Extend lease_expires_at_ns for an active fenced run (primary + co-batched rows).

    Returns True only while the run is still active with matching (run_id, fencing_token)
    and has not already expired or been interrupted.
    """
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
    """Transition a claimed Inbox item (and any co-batched sibling items under run_id) according to RunOutcome."""
    ts = now_ns if now_ns is not None else time_ns()
    row = conn.execute(
        "SELECT * FROM inbox WHERE company_id = ? AND item_id = ?",
        (company_id, item_id),
    ).fetchone()
    if row is None:
        raise DomainRefused(f"Unknown inbox item: {item_id}")
    if row["state"] != "running" or row["run_id"] != run_id:
        return _row_to_dict(row)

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

    updated = conn.execute(
        "SELECT * FROM inbox WHERE company_id = ? AND item_id = ?",
        (company_id, item_id),
    ).fetchone()
    return _row_to_dict(updated)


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
        """SELECT event_id, correlation_id, loop_depth, topic, resource_ref, payload_json
             FROM inbox
            WHERE company_id = ? AND run_id = ? AND state = 'running'
            LIMIT 1""",
        (company_id, run_id),
    ).fetchone()
    if row is None:
        return None
    return {
        "event_id": str(row["event_id"]),
        "correlation_id": str(row["correlation_id"]),
        "loop_depth": int(row["loop_depth"]),
        "topic": str(row["topic"]),
        "resource_ref": str(row["resource_ref"]),
        "payload": json.loads(row["payload_json"] or "{}"),
    }


def list_inbox(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    agent_id: str | None = None,
    states: tuple[str, ...] | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    clauses = ["company_id = ?"]
    params: list[Any] = [company_id]
    if agent_id is not None:
        clauses.append("agent_id = ?")
        params.append(agent_id)
    if states:
        placeholders = ", ".join("?" for _ in states)
        clauses.append(f"state IN ({placeholders})")
        params.extend(states)
    params.append(max(1, min(500, int(limit))))
    rows = conn.execute(
        f"""SELECT * FROM inbox
             WHERE {" AND ".join(clauses)}
             ORDER BY priority_tier ASC, created_at_ns DESC
             LIMIT ?""",
        params,
    ).fetchall()
    return [_row_to_dict(r) for r in rows]


class _BoundGatewayClient:
    """Lightweight GatewayClient binding one verified CallerPrincipal."""

    def __init__(self, gateway: Gateway, actor: CallerPrincipal) -> None:
        self._gateway = gateway
        self._actor = actor

    def list_capabilities(self) -> CapabilityCatalog:
        return self._gateway.list_capabilities(self._actor)

    def call(
        self,
        action: str,
        args: Mapping[str, Any],
        *,
        call_id: str,
        idempotency_key: str | None = None,
    ) -> GatewayResponse:
        return self._gateway.call(
            self._actor,
            action,
            args,
            call_id=call_id,
            idempotency_key=idempotency_key,
        )


DeskOpener = Callable[[Path, str], DeskHandle]


@dataclass(frozen=True)
class _ClaimedShiftContext:
    item: InboxItem
    binding: RuntimeBinding
    is_paid_binding: bool
    raw_desk_path: str
    desk_path: Path | None
    resolved_store_dir: Path | None


class CompanyDispatcher:
    """Claims due Inbox items, executes stateless Runner shifts (single or bounded parallel), and settles Ledger in try/finally."""

    def __init__(
        self,
        *,
        conn: sqlite3.Connection,
        company_id: str,
        gateway: Gateway,
        runner: Runner,
        desk_opener: DeskOpener,
        lease_duration_ns: int = DEFAULT_LEASE_DURATION_NS,
        lease_renew_interval_s: float | None = None,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        base_backoff_ns: int = DEFAULT_BASE_BACKOFF_NS,
        max_agent_daily_inference_minor: int
        | None = DEFAULT_AGENT_DAILY_INFERENCE_QUOTA_MINOR,
        max_company_daily_inference_minor: int
        | None = DEFAULT_COMPANY_DAILY_INFERENCE_QUOTA_MINOR,
        max_parallel_agents: int = DEFAULT_MAX_PARALLEL_AGENTS,
        db_lock: threading.RLock | None = None,
        vault: CompanyVault | None = None,
        store_dir: Path | None = None,
    ) -> None:
        self._conn = conn
        self._company_id = company_id
        self._gateway = gateway
        self._runner = runner
        self._desk_opener = desk_opener
        self._lease_duration_ns = max(1_000_000_000, int(lease_duration_ns))
        if lease_renew_interval_s is not None:
            self._lease_renew_interval_s = max(0.05, float(lease_renew_interval_s))
        else:
            self._lease_renew_interval_s = min(
                30.0, max(0.05, (self._lease_duration_ns / 1_000_000_000.0) / 3.0)
            )
        self._max_attempts = max_attempts
        self._base_backoff_ns = base_backoff_ns
        self._max_agent_daily_inference_minor = max_agent_daily_inference_minor
        self._max_company_daily_inference_minor = max_company_daily_inference_minor
        self._max_parallel_agents = validate_max_parallel_agents(max_parallel_agents)
        self._db_lock = db_lock or threading.RLock()
        self._vault = vault
        self._store_dir = store_dir.absolute() if store_dir is not None else None
        self._stats_lock = threading.Lock()
        self._memory_finalizer_error_count = 0

    @property
    def max_parallel_agents(self) -> int:
        return self._max_parallel_agents

    @property
    def memory_finalizer_error_count(self) -> int:
        with self._stats_lock:
            return self._memory_finalizer_error_count

    def _inc_finalizer_errors(self) -> None:
        with self._stats_lock:
            self._memory_finalizer_error_count += 1

    def _signal_runner_interrupt(self, run_id: str) -> None:
        cancel_fn = getattr(self._runner, "cancel_run", None) or getattr(
            self._runner, "request_interrupt", None
        )
        if callable(cancel_fn):
            try:
                cancel_fn(run_id)
            except Exception:  # noqa: BLE001
                pass

    def _finalize_shift_memory_best_effort(
        self,
        *,
        item: InboxItem,
        outcome: RunOutcome,
        committed_done: bool,
        raw_desk_path: str,
        desk_path: Path,
        resolved_store_dir: Path | None,
        occurred_at_ns: int,
        restricted_scope_thread_key: str | None = None,
    ) -> None:
        """Fault-isolated Zone 2 post-shift finalizer: (1) episode append, (2) FTS5 sync, (3) Dream counter."""
        if not raw_desk_path:
            return
        effective_store_dir = resolved_store_dir or desk_path.parent.parent
        vault = self._vault
        if vault is None:
            gw_vault = getattr(self._gateway, "vault", None)
            vault = (
                gw_vault
                if isinstance(gw_vault, CompanyVault)
                else CompanyVault(use_keychain=False)
            )

        if item.topic == "system:dream_due":
            if outcome.status == "completed" and committed_done:
                try:
                    MemoryIndexStore(effective_store_dir).rebuild_agent_index(
                        self._company_id, item.agent_id, desk_path
                    )
                except Exception as exc:  # noqa: BLE001
                    self._inc_finalizer_errors()
                    log_scrubbed(
                        _LOGGER,
                        logging.WARNING,
                        "dream_post_commit_fts_rebuild_failed",
                        company_id=self._company_id,
                        agent_id=item.agent_id,
                        run_id=item.run_id,
                        error=str(exc),
                    )
            return

        # Step 1: Deterministic $0 daily episodic log append.
        episode_relpath: str | None = None
        try:
            episode_relpath, _res = append_shift_episode(
                desk_root=desk_path,
                item=item,
                outcome=outcome,
                vault=vault,
                occurred_at_ns=occurred_at_ns,
                restricted_scope_thread_key=restricted_scope_thread_key,
            )
        except Exception as exc:  # noqa: BLE001
            self._inc_finalizer_errors()
            log_scrubbed(
                _LOGGER,
                logging.WARNING,
                "shift_episode_append_failed",
                company_id=self._company_id,
                agent_id=item.agent_id,
                run_id=item.run_id,
                error=str(exc),
            )

        # Step 2: Sidecar FTS5 incremental sync (isolated so FTS5 errors never block Dream counter).
        if episode_relpath is not None:
            try:
                MemoryIndexStore(effective_store_dir).sync_file(
                    self._company_id, item.agent_id, desk_path, episode_relpath
                )
            except Exception as exc:  # noqa: BLE001
                self._inc_finalizer_errors()
                log_scrubbed(
                    _LOGGER,
                    logging.WARNING,
                    "shift_episode_fts_sync_failed",
                    company_id=self._company_id,
                    agent_id=item.agent_id,
                    run_id=item.run_id,
                    relpath=episode_relpath,
                    error=str(exc),
                )

        # Step 3: Increment completed_shifts_since_dream independently of FTS5 health (only for committed completions).
        if outcome.status == "completed" and committed_done:
            try:
                desk_fs.increment_completed_shifts_since_dream(desk_path)
            except Exception as exc:  # noqa: BLE001
                self._inc_finalizer_errors()
                log_scrubbed(
                    _LOGGER,
                    logging.WARNING,
                    "shift_dream_counter_increment_failed",
                    company_id=self._company_id,
                    agent_id=item.agent_id,
                    run_id=item.run_id,
                    error=str(exc),
                )

    def _check_budget_violation_locked(
        self,
        *,
        agent_id: str,
        is_paid_binding: bool,
        now_ns: int,
    ) -> tuple[str, str] | None:
        """Return (pause_scope_ref, reason) when cash or inference-spend quotas are exhausted."""
        cash_bal = company_cash_balance(self._conn, self._company_id)
        if cash_bal < 0:
            return ("company:all", "company_cash_overdrawn")
        total_spend = inference_spend_minor(self._conn, self._company_id)
        if (is_paid_binding or total_spend > 0) and cash_bal <= 0:
            return ("company:all", "company_cash_exhausted")
        window_start = now_ns - _INFERENCE_QUOTA_WINDOW_NS
        if self._max_company_daily_inference_minor is not None:
            company_24h = inference_spend_minor(
                self._conn, self._company_id, since_ns=window_start
            )
            if company_24h >= self._max_company_daily_inference_minor:
                return ("company:all", "company_inference_quota_exceeded")
        if self._max_agent_daily_inference_minor is not None:
            agent_24h = inference_spend_minor(
                self._conn,
                self._company_id,
                actor_id=agent_id,
                since_ns=window_start,
            )
            if agent_24h >= self._max_agent_daily_inference_minor:
                return (f"agent:{agent_id}", "agent_inference_quota_exceeded")
        return None

    def _revert_claimed_run_locked(self, run_id: str, *, reason: str, ts: int) -> None:
        self._conn.execute(
            """UPDATE inbox
                  SET state = 'queued',
                      run_id = NULL,
                      fencing_token = NULL,
                      lease_expires_at_ns = NULL,
                      attempt_count = MAX(0, attempt_count - 1),
                      last_error = ?,
                      updated_at_ns = ?
                WHERE company_id = ? AND run_id = ? AND state IN ('running', 'batched')""",
            (reason, ts, self._company_id, run_id),
        )

    def _claim_shifts_locked(
        self,
        *,
        max_workers: int,
        agent_id: str | None,
        ts: int,
    ) -> list[_ClaimedShiftContext]:
        """Claim up to max_workers due shifts for distinct active agents inside the caller's write_tx."""
        reclaim_expired_runs(
            self._conn,
            self._company_id,
            max_attempts=self._max_attempts,
            base_backoff_ns=self._base_backoff_ns,
            now_ns=ts,
        )
        if is_paused(self._conn, self._company_id, "company:all"):
            return []

        effective_store_dir = self._store_dir or store_dir_from_connection(self._conn)
        claimed_contexts: list[_ClaimedShiftContext] = []

        while len(claimed_contexts) < max_workers:
            # Never co-schedule Tier 4 background Dreaming alongside any Tier 0-3 shift.
            tier_cap = 3 if claimed_contexts else None
            claimed = claim_next_inbox_item(
                self._conn,
                self._company_id,
                agent_id=agent_id,
                max_priority_tier=tier_cap,
                lease_duration_ns=self._lease_duration_ns,
                now_ns=ts,
            )
            if claimed is None:
                break
            item, _row = claimed
            principal = get_principal(self._conn, self._company_id, item.agent_id)
            raw_binding = principal.get("runtime_binding") or {}
            binding = RuntimeBinding(
                provider=str(raw_binding.get("provider") or "scripted"),
                model=str(raw_binding.get("model") or "gpt-6.2-sol"),
                adapter=str(raw_binding.get("adapter") or "scripted"),
                profile_id=str(raw_binding.get("profile_id") or "default"),
            )
            is_paid_binding = (
                binding.adapter != "scripted" and binding.provider != "scripted"
            )
            violation = self._check_budget_violation_locked(
                agent_id=item.agent_id,
                is_paid_binding=is_paid_binding,
                now_ns=ts,
            )
            if violation is not None:
                pause_scope, reason = violation
                self._revert_claimed_run_locked(item.run_id, reason=reason, ts=ts)
                if not is_paused(self._conn, self._company_id, pause_scope):
                    activate_pause(
                        self._conn,
                        self._company_id,
                        triggered_by=self._company_id,
                        reason=reason,
                        scope_ref=pause_scope,
                        cause_category="safety_hold",
                        now_ns=ts,
                    )
                if pause_scope == "company:all":
                    # Revert any earlier items claimed in this same wave so zero shifts run under company pause.
                    for prev in claimed_contexts:
                        self._revert_claimed_run_locked(
                            prev.item.run_id, reason=reason, ts=ts
                        )
                    return []
                # Single-agent quota violation: keep searching for other unpaused agents.
                if agent_id is not None:
                    break
                continue

            raw_desk_path = str(principal.get("desk_path") or "").strip()
            desk_path: Path | None = None
            if raw_desk_path:
                try:
                    desk_path = desk_fs.resolve_desk_root(
                        effective_store_dir,
                        raw_desk_path,
                        principal_id=item.agent_id,
                    )
                except DomainRefused:
                    desk_path = None

            claimed_contexts.append(
                _ClaimedShiftContext(
                    item=item,
                    binding=binding,
                    is_paid_binding=is_paid_binding,
                    raw_desk_path=raw_desk_path,
                    desk_path=desk_path,
                    resolved_store_dir=effective_store_dir,
                )
            )
            # Tier 4 background work always runs alone with preemption enabled.
            if item.priority_tier == 4:
                break

        return claimed_contexts

    def _execute_claimed_shift(
        self,
        ctx: _ClaimedShiftContext,
        *,
        now_ns: int | None = None,
    ) -> tuple[InboxItem, RunOutcome]:
        """Execute one already-claimed shift strictly outside db_lock, then settle Ledger & memory."""
        item = ctx.item
        binding = ctx.binding
        is_paid_binding = ctx.is_paid_binding
        raw_desk_path = ctx.raw_desk_path
        desk_path = ctx.desk_path

        actor = CallerPrincipal(
            company_id=self._company_id,
            principal_id=item.agent_id,
            kind="agent",
            run_id=item.run_id,
            fencing_token=item.fencing_token,
        )
        gw_client: GatewayClient = _BoundGatewayClient(self._gateway, actor)

        renew_stop = threading.Event()
        renew_thread: threading.Thread | None = None
        if now_ns is None:

            def _renew_lease_loop() -> None:
                while not renew_stop.wait(self._lease_renew_interval_s):
                    if renew_stop.is_set():
                        return
                    try:
                        with self._db_lock, write_tx(self._conn):
                            renewed = renew_active_run_lease(
                                self._conn,
                                self._company_id,
                                run_id=item.run_id,
                                fencing_token=item.fencing_token,
                                lease_duration_ns=self._lease_duration_ns,
                            )
                        if not renewed:
                            return
                    except Exception as exc:  # noqa: BLE001
                        log_scrubbed(
                            _LOGGER,
                            logging.WARNING,
                            "run_lease_renewal_failed",
                            company_id=self._company_id,
                            agent_id=item.agent_id,
                            run_id=item.run_id,
                            error=str(exc),
                        )
                        return

            renew_thread = threading.Thread(
                target=_renew_lease_loop,
                name=f"sourdough-lease-{item.run_id}",
                daemon=True,
            )
            renew_thread.start()

        dream_preempt_thread: threading.Thread | None = None
        dream_preempt_check: Callable[[], bool] | None = None
        if item.topic == "system:dream_due":

            def _has_dream_preemption() -> bool:
                with self._db_lock:
                    if is_paused(self._conn, self._company_id, "company:all"):
                        return True
                    if is_paused(
                        self._conn, self._company_id, f"agent:{item.agent_id}"
                    ):
                        return True
                    hi_row = self._conn.execute(
                        """SELECT 1
                             FROM inbox
                            WHERE company_id = ?
                              AND state IN ('queued', 'running', 'batched')
                              AND priority_tier IN (0, 1, 2, 3)
                            LIMIT 1""",
                        (self._company_id,),
                    ).fetchone()
                    return hi_row is not None

            dream_preempt_check = _has_dream_preemption

            def _dream_preempt_watch_loop() -> None:
                while not renew_stop.wait(0.1):
                    if renew_stop.is_set():
                        return
                    try:
                        if _has_dream_preemption():
                            self._signal_runner_interrupt(item.run_id)
                            return
                    except Exception:  # noqa: BLE001
                        return

            dream_preempt_thread = threading.Thread(
                target=_dream_preempt_watch_loop,
                name=f"sourdough-dream-preempt-{item.run_id}",
                daemon=True,
            )
            dream_preempt_thread.start()

        outcome: RunOutcome | None = None
        try:
            if desk_path is None:
                outcome = RunOutcome(
                    status="fatal_error",
                    input_tokens=0,
                    cached_input_tokens=0,
                    output_tokens=0,
                    cost_minor=0,
                    error_code="missing_desk_path",
                )
            else:
                with self._db_lock:
                    still_active = not is_paused(
                        self._conn, self._company_id, "company:all"
                    ) and not is_paused(
                        self._conn, self._company_id, f"agent:{item.agent_id}"
                    )
                    if still_active:
                        try:
                            verify_active_run(
                                self._conn,
                                self._company_id,
                                principal_id=item.agent_id,
                                run_id=item.run_id,
                                fencing_token=item.fencing_token,
                                now_ns=now_ns,
                            )
                        except RunFenced:
                            still_active = False
                if not still_active:
                    outcome = RunOutcome(
                        status="interrupted",
                        input_tokens=0,
                        cached_input_tokens=0,
                        output_tokens=0,
                        cost_minor=0,
                        error_code="paused",
                    )
                else:
                    desk = self._desk_opener(desk_path, item.run_id)
                    if dream_preempt_check is not None:
                        outcome = self._runner.run_item(
                            item,
                            gw_client,
                            desk,
                            binding,
                            preempt_check=dream_preempt_check,
                        )
                    else:
                        outcome = self._runner.run_item(item, gw_client, desk, binding)
        except Exception as exc:  # noqa: BLE001
            log_scrubbed(
                _LOGGER,
                logging.WARNING,
                "shift_runner_exception",
                company_id=self._company_id,
                agent_id=item.agent_id,
                run_id=item.run_id,
                error_type=type(exc).__name__,
                error=str(exc),
            )
            outcome = RunOutcome(
                status="transient_error",
                input_tokens=0,
                cached_input_tokens=0,
                output_tokens=0,
                cost_minor=0,
                error_code=f"runner_exception:{type(exc).__name__}",
            )
        finally:
            renew_stop.set()
            if renew_thread is not None:
                renew_thread.join(timeout=2.0)
            if dream_preempt_thread is not None:
                dream_preempt_thread.join(timeout=2.0)
            if outcome is None:
                outcome = RunOutcome(
                    status="interrupted",
                    input_tokens=0,
                    cached_input_tokens=0,
                    output_tokens=0,
                    cost_minor=0,
                    error_code="interrupted",
                )
            settle_ts = now_ns if now_ns is not None else time_ns()
            sibling_interrupted_runs: list[str] = []
            with self._db_lock, write_tx(self._conn):
                settle_provider_cost(
                    self._conn,
                    self._company_id,
                    actor_id=item.agent_id,
                    run_id=item.run_id,
                    cost_minor=outcome.cost_minor,
                    currency=outcome.currency,
                    input_tokens=outcome.input_tokens,
                    cached_input_tokens=outcome.cached_input_tokens,
                    output_tokens=outcome.output_tokens,
                    model=outcome.actual_model or binding.model,
                    provider=outcome.actual_provider or binding.provider,
                    occurred_at_ns=settle_ts,
                )
                settled_row = complete_inbox_item(
                    self._conn,
                    self._company_id,
                    item_id=item.item_id,
                    run_id=item.run_id,
                    outcome=outcome,
                    max_attempts=self._max_attempts,
                    base_backoff_ns=self._base_backoff_ns,
                    now_ns=settle_ts,
                )
                committed_done = str(settled_row.get("state") or "") == "done"
                if outcome.cost_minor > 0:
                    post_violation = self._check_budget_violation_locked(
                        agent_id=item.agent_id,
                        is_paid_binding=is_paid_binding,
                        now_ns=settle_ts,
                    )
                    if post_violation is not None:
                        pause_scope, reason = post_violation
                        if not is_paused(self._conn, self._company_id, pause_scope):
                            activate_pause(
                                self._conn,
                                self._company_id,
                                triggered_by=self._company_id,
                                reason=reason,
                                scope_ref=pause_scope,
                                cause_category="safety_hold",
                                now_ns=settle_ts,
                            )
                        if pause_scope == "company:all":
                            sibling_interrupted_runs = interrupt_running_items(
                                self._conn,
                                self._company_id,
                                cause_category="safety_hold",
                                agent_id=None,
                                now_ns=settle_ts,
                            )
                shift_scope_kind, shift_scope_tk, _shift_ch_ref = (
                    resolve_item_channel_scope(
                        self._conn,
                        self._company_id,
                        topic=item.topic,
                        resource_ref=item.resource_ref,
                        payload=item.payload,
                        bundled_events=item.bundled_events,
                    )
                )
                restricted_scope_tk = (
                    shift_scope_tk if shift_scope_kind == "members" else None
                )
            for sibling_rid in sibling_interrupted_runs:
                self._signal_runner_interrupt(sibling_rid)
            if desk_path is not None:
                self._finalize_shift_memory_best_effort(
                    item=item,
                    outcome=outcome,
                    committed_done=committed_done,
                    raw_desk_path=raw_desk_path,
                    desk_path=desk_path,
                    resolved_store_dir=ctx.resolved_store_dir,
                    occurred_at_ns=settle_ts,
                    restricted_scope_thread_key=restricted_scope_tk,
                )
        return item, outcome

    def step_parallel(
        self,
        *,
        max_workers: int | None = None,
        agent_id: str | None = None,
        now_ns: int | None = None,
    ) -> list[tuple[InboxItem, RunOutcome]]:
        """Reclaim expired leases, claim up to max_workers distinct agents, and execute them concurrently."""
        workers = (
            self._max_parallel_agents
            if max_workers is None
            else validate_max_parallel_agents(max_workers)
        )
        ts = now_ns if now_ns is not None else time_ns()
        with self._db_lock, write_tx(self._conn):
            claimed = self._claim_shifts_locked(
                max_workers=workers,
                agent_id=agent_id,
                ts=ts,
            )
        if not claimed:
            return []
        if len(claimed) == 1:
            return [self._execute_claimed_shift(claimed[0], now_ns=now_ns)]

        results: list[tuple[InboxItem, RunOutcome]] = []
        with ThreadPoolExecutor(
            max_workers=len(claimed),
            thread_name_prefix="sourdough-shift",
        ) as pool:
            futures = [
                pool.submit(self._execute_claimed_shift, ctx, now_ns=now_ns)
                for ctx in claimed
            ]
            first_exc: BaseException | None = None
            for fut in futures:
                try:
                    results.append(fut.result())
                except BaseException as exc:  # noqa: BLE001
                    if first_exc is None:
                        first_exc = exc
            if first_exc is not None:
                raise first_exc
        return results

    def step(
        self,
        *,
        agent_id: str | None = None,
        now_ns: int | None = None,
    ) -> tuple[InboxItem, RunOutcome] | None:
        """Reclaim expired leases, then claim and run at most one eligible Inbox shift."""
        results = self.step_parallel(max_workers=1, agent_id=agent_id, now_ns=now_ns)
        return results[0] if results else None


__all__ = [
    "CompanyDispatcher",
    "DEFAULT_BASE_BACKOFF_NS",
    "DEFAULT_LEASE_DURATION_NS",
    "DEFAULT_MAX_ATTEMPTS",
    "DEFAULT_MAX_PARALLEL_AGENTS",
    "MAX_PARALLEL_AGENTS_CAP",
    "cancel_agent_queued_items",
    "claim_next_inbox_item",
    "complete_inbox_item",
    "enqueue_inbox_item",
    "get_active_run_context",
    "interrupt_running_items",
    "list_inbox",
    "reclaim_expired_runs",
    "renew_active_run_lease",
    "validate_max_parallel_agents",
    "verify_active_run",
    "wake_waiting_items",
]
