"""Primitive 3 (Company Persistence): agent_queue, fencing, leasing, and CompanyDispatcher."""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from time import time_ns
from typing import Any
from uuid import uuid4

from ..errors import DomainRefused, RunFenced
from ..foundation.contracts import (
    CallerPrincipal,
    CapabilityCatalog,
    DeskHandle,
    Gateway,
    GatewayClient,
    GatewayResponse,
    RunOutcome,
    Runner,
    RuntimeBinding,
    WakeEnvelope,
)
from ..foundation.storage.db import write_tx
from .access import get_principal, is_paused
from .ledger import settle_provider_cost

DEFAULT_LEASE_DURATION_NS = 300 * 10**9
DEFAULT_BASE_BACKOFF_NS = 5 * 10**9
DEFAULT_MAX_ATTEMPTS = 5


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    out = dict(row)
    out["payload"] = json.loads(out.get("payload_json") or "{}")
    return out


def enqueue_envelope(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    agent_id: str,
    source_kind: str,
    priority_tier: int,
    resource_ref: str = "",
    payload: Mapping[str, Any] | None = None,
    correlation_id: str | None = None,
    causation_id: str | None = None,
    loop_depth: int = 0,
    dedupe_key: str | None = None,
    trigger_id: str | None = None,
    trigger_revision: int | None = None,
    occurrence_key: str | None = None,
    next_attempt_at_ns: int | None = None,
    envelope_id: str | None = None,
    now_ns: int | None = None,
) -> dict[str, Any] | None:
    """Insert a queued WakeEnvelope row into agent_queue, deduplicating active queued keys."""
    if not 0 <= int(priority_tier) <= 4:
        raise DomainRefused("priority_tier must be within 0..4")
    ts = now_ns if now_ns is not None else time_ns()
    eid = (envelope_id or f"env-{uuid4().hex[:12]}").strip()
    corr = (correlation_id or f"corr-{uuid4().hex[:12]}").strip()
    attempt_at = int(next_attempt_at_ns) if next_attempt_at_ns is not None else ts
    payload_json = json.dumps(
        dict(payload or {}), sort_keys=True, separators=(",", ":")
    )
    try:
        conn.execute(
            """INSERT INTO agent_queue (
                   envelope_id, company_id, agent_id, source_kind, priority_tier,
                   state, dedupe_key, trigger_id, trigger_revision, occurrence_key,
                   resource_ref, payload_json, correlation_id, causation_id,
                   loop_depth, attempt_count, next_attempt_at_ns, run_id,
                   fencing_token, lease_expires_at_ns, private_desk_tainted,
                   last_error, created_at_ns, updated_at_ns
               ) VALUES (?, ?, ?, ?, ?, 'queued', ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, NULL, NULL, NULL, 0, NULL, ?, ?)""",
            (
                eid,
                company_id,
                agent_id,
                source_kind,
                int(priority_tier),
                dedupe_key,
                trigger_id,
                trigger_revision,
                occurrence_key,
                resource_ref or "",
                payload_json,
                corr,
                causation_id,
                max(0, int(loop_depth)),
                attempt_at,
                ts,
                ts,
            ),
        )
    except sqlite3.IntegrityError:
        # Deduplicated against idx_agent_queue_queued_dedupe or idx_agent_queue_trigger_occ.
        return None
    row = conn.execute(
        "SELECT * FROM agent_queue WHERE company_id = ? AND envelope_id = ?",
        (company_id, eid),
    ).fetchone()
    return _row_to_dict(row)


def claim_next_envelope(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    agent_id: str | None = None,
    lease_duration_ns: int = DEFAULT_LEASE_DURATION_NS,
    now_ns: int | None = None,
) -> tuple[WakeEnvelope, dict[str, Any]] | None:
    """Atomically claim the highest-priority eligible queued envelope with a new fencing token."""
    if is_paused(conn, company_id, "company:all"):
        return None
    ts = now_ns if now_ns is not None else time_ns()

    agent_filter = "AND q.agent_id = ?" if agent_id is not None else ""
    params: list[Any] = [company_id, ts]
    if agent_id is not None:
        params.append(agent_id)

    row = conn.execute(
        f"""SELECT q.*
              FROM agent_queue q
              JOIN principal p
                ON p.company_id = q.company_id AND p.principal_id = q.agent_id
             WHERE q.company_id = ?
               AND q.state = 'queued'
               AND q.next_attempt_at_ns <= ?
               AND p.kind = 'agent'
               AND p.status = 'active'
               {agent_filter}
               AND NOT EXISTS (
                   SELECT 1 FROM agent_queue r
                    WHERE r.company_id = q.company_id
                      AND r.agent_id = q.agent_id
                      AND r.state = 'running'
               )
             ORDER BY q.priority_tier ASC, q.created_at_ns ASC, q.envelope_id ASC
             LIMIT 1""",
        params,
    ).fetchone()
    if row is None:
        return None

    target_agent = str(row["agent_id"])
    eid = str(row["envelope_id"])
    tok_row = conn.execute(
        "SELECT next_fencing_token FROM principal WHERE company_id = ? AND principal_id = ?",
        (company_id, target_agent),
    ).fetchone()
    if tok_row is None:
        return None
    fencing_token = int(tok_row["next_fencing_token"])
    run_id = f"run-{uuid4().hex[:12]}"
    lease_exp = ts + max(1_000_000_000, int(lease_duration_ns))

    conn.execute(
        """UPDATE principal
              SET next_fencing_token = next_fencing_token + 1
            WHERE company_id = ? AND principal_id = ?""",
        (company_id, target_agent),
    )
    conn.execute(
        """UPDATE agent_queue
              SET state = 'running',
                  run_id = ?,
                  fencing_token = ?,
                  lease_expires_at_ns = ?,
                  attempt_count = attempt_count + 1,
                  private_desk_tainted = 0,
                  updated_at_ns = ?
            WHERE company_id = ? AND envelope_id = ? AND state = 'queued'""",
        (run_id, fencing_token, lease_exp, ts, company_id, eid),
    )

    claimed_row = conn.execute(
        "SELECT * FROM agent_queue WHERE company_id = ? AND envelope_id = ?",
        (company_id, eid),
    ).fetchone()
    claimed = _row_to_dict(claimed_row)
    envelope = WakeEnvelope(
        envelope_id=str(claimed["envelope_id"]),
        company_id=company_id,
        agent_id=target_agent,
        source_kind=claimed["source_kind"],
        priority_tier=int(claimed["priority_tier"]),
        resource_ref=str(claimed["resource_ref"]),
        payload=claimed["payload"],
        correlation_id=str(claimed["correlation_id"]),
        causation_id=claimed["causation_id"],
        loop_depth=int(claimed["loop_depth"]),
        run_id=run_id,
        fencing_token=fencing_token,
    )
    return envelope, claimed


def verify_active_run(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    principal_id: str,
    run_id: str | None,
    fencing_token: int | None,
    now_ns: int | None = None,
) -> dict[str, Any]:
    """Verify an Agent caller's active (run_id, fencing_token, lease) via idx_agent_queue_run."""
    if not run_id or fencing_token is None:
        raise RunFenced("Agent gateway call requires active run_id and fencing_token")
    ts = now_ns if now_ns is not None else time_ns()
    row = conn.execute(
        """SELECT * FROM agent_queue
            WHERE company_id = ? AND run_id = ?""",
        (company_id, run_id),
    ).fetchone()
    if row is None:
        raise RunFenced(f"Unknown or closed run_id: {run_id}")
    if (
        str(row["agent_id"]) != principal_id
        or str(row["state"]) != "running"
        or row["fencing_token"] is None
        or int(row["fencing_token"]) != int(fencing_token)
        or row["lease_expires_at_ns"] is None
        or int(row["lease_expires_at_ns"]) <= ts
    ):
        raise RunFenced(f"Stale or expired run fencing token for run_id={run_id}")
    return _row_to_dict(row)


def mark_run_private_desk_tainted(
    conn: sqlite3.Connection,
    company_id: str,
    run_id: str,
    *,
    now_ns: int | None = None,
) -> None:
    ts = now_ns if now_ns is not None else time_ns()
    conn.execute(
        """UPDATE agent_queue
              SET private_desk_tainted = 1, updated_at_ns = ?
            WHERE company_id = ? AND run_id = ? AND state = 'running'""",
        (ts, company_id, run_id),
    )


def is_run_private_desk_tainted(
    conn: sqlite3.Connection,
    company_id: str,
    run_id: str | None,
) -> bool:
    if not run_id:
        return False
    row = conn.execute(
        """SELECT private_desk_tainted FROM agent_queue
            WHERE company_id = ? AND run_id = ?""",
        (company_id, run_id),
    ).fetchone()
    return bool(row is not None and int(row["private_desk_tainted"]) == 1)


def complete_envelope(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    envelope_id: str,
    run_id: str,
    outcome: RunOutcome,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    base_backoff_ns: int = DEFAULT_BASE_BACKOFF_NS,
    now_ns: int | None = None,
) -> dict[str, Any]:
    """Finalize an active run's agent_queue row cleanly according to RunOutcome.status."""
    ts = now_ns if now_ns is not None else time_ns()
    row = conn.execute(
        "SELECT * FROM agent_queue WHERE company_id = ? AND envelope_id = ?",
        (company_id, envelope_id),
    ).fetchone()
    if row is None:
        raise DomainRefused(f"Envelope not found: {envelope_id}")

    # If the envelope was already transitioned by Pause/Emergency Shutdown, preserve it.
    if str(row["state"]) != "running" or str(row["run_id"] or "") != run_id:
        return _row_to_dict(row)

    attempt_count = int(row["attempt_count"])
    if outcome.status == "completed":
        new_state = "done"
        next_attempt = int(row["next_attempt_at_ns"])
        last_error = None
    elif outcome.status == "waiting":
        new_state = "waiting"
        next_attempt = int(row["next_attempt_at_ns"])
        last_error = None
    elif outcome.status == "interrupted":
        new_state = "queued"
        next_attempt = ts
        last_error = outcome.error_code or "interrupted"
    elif outcome.status == "transient_error":
        last_error = outcome.error_code or "transient_error"
        if attempt_count >= max_attempts:
            new_state = "dead_letter"
            next_attempt = ts
        else:
            new_state = "queued"
            delay = int(base_backoff_ns) * (2 ** max(0, attempt_count - 1))
            next_attempt = ts + delay
    else:
        new_state = "failed"
        next_attempt = ts
        last_error = outcome.error_code or "fatal_error"

    conn.execute(
        """UPDATE agent_queue
              SET state = ?,
                  run_id = NULL,
                  fencing_token = NULL,
                  lease_expires_at_ns = NULL,
                  next_attempt_at_ns = ?,
                  last_error = ?,
                  updated_at_ns = ?
            WHERE company_id = ? AND envelope_id = ? AND run_id = ?""",
        (new_state, next_attempt, last_error, ts, company_id, envelope_id, run_id),
    )
    updated = conn.execute(
        "SELECT * FROM agent_queue WHERE company_id = ? AND envelope_id = ?",
        (company_id, envelope_id),
    ).fetchone()
    return _row_to_dict(updated)


def wake_waiting_envelopes(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    agent_id: str,
    now_ns: int | None = None,
) -> int:
    """Resume any 'waiting' envelopes for agent_id back into 'queued'."""
    ts = now_ns if now_ns is not None else time_ns()
    cur = conn.execute(
        """UPDATE agent_queue
              SET state = 'queued',
                  next_attempt_at_ns = ?,
                  updated_at_ns = ?
            WHERE company_id = ? AND agent_id = ? AND state = 'waiting'""",
        (ts, ts, company_id, agent_id),
    )
    return int(cur.rowcount)


def reclaim_expired_runs(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    base_backoff_ns: int = DEFAULT_BASE_BACKOFF_NS,
    now_ns: int | None = None,
) -> int:
    """Reclaim crashed/expired 'running' leases back to 'queued' or 'dead_letter'."""
    ts = now_ns if now_ns is not None else time_ns()
    rows = conn.execute(
        """SELECT envelope_id, attempt_count FROM agent_queue
            WHERE company_id = ?
              AND state = 'running'
              AND lease_expires_at_ns IS NOT NULL
              AND lease_expires_at_ns <= ?""",
        (company_id, ts),
    ).fetchall()
    reclaimed = 0
    for row in rows:
        eid = str(row["envelope_id"])
        attempts = int(row["attempt_count"])
        if attempts >= max_attempts:
            new_state = "dead_letter"
            next_attempt = ts
        else:
            new_state = "queued"
            next_attempt = ts + int(base_backoff_ns) * (2 ** max(0, attempts - 1))
        cur = conn.execute(
            """UPDATE agent_queue
                  SET state = ?,
                      run_id = NULL,
                      fencing_token = NULL,
                      lease_expires_at_ns = NULL,
                      next_attempt_at_ns = ?,
                      last_error = 'lease_expired',
                      updated_at_ns = ?
                WHERE company_id = ? AND envelope_id = ? AND state = 'running'""",
            (new_state, next_attempt, ts, company_id, eid),
        )
        reclaimed += int(cur.rowcount)
    return reclaimed


def interrupt_running_envelopes(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    cause_category: str,
    agent_id: str | None = None,
    now_ns: int | None = None,
) -> list[str]:
    """Interrupt running shifts on Pause or retirement.

    - board_pause / safety_hold: running -> queued (resumable post-pause).
    - emergency_shutdown / retirement: running -> cancelled.
    """
    ts = now_ns if now_ns is not None else time_ns()
    target_state = (
        "cancelled"
        if cause_category in ("emergency_shutdown", "retirement")
        else "queued"
    )
    clauses = ["company_id = ?", "state = 'running'"]
    params: list[Any] = [company_id]
    if agent_id is not None:
        clauses.append("agent_id = ?")
        params.append(agent_id)
    rows = conn.execute(
        f"SELECT envelope_id, run_id FROM agent_queue WHERE {' AND '.join(clauses)}",
        params,
    ).fetchall()
    interrupted_runs: list[str] = []
    for row in rows:
        if row["run_id"]:
            interrupted_runs.append(str(row["run_id"]))
        conn.execute(
            """UPDATE agent_queue
                  SET state = ?,
                      run_id = NULL,
                      fencing_token = NULL,
                      lease_expires_at_ns = NULL,
                      next_attempt_at_ns = ?,
                      last_error = ?,
                      updated_at_ns = ?
                WHERE company_id = ? AND envelope_id = ? AND state = 'running'""",
            (
                target_state,
                ts,
                cause_category,
                ts,
                company_id,
                str(row["envelope_id"]),
            ),
        )
    return interrupted_runs


def cancel_agent_queued_envelopes(
    conn: sqlite3.Connection,
    company_id: str,
    agent_id: str,
    *,
    now_ns: int | None = None,
) -> int:
    ts = now_ns if now_ns is not None else time_ns()
    cur = conn.execute(
        """UPDATE agent_queue
              SET state = 'cancelled',
                  last_error = 'principal_retired',
                  updated_at_ns = ?
            WHERE company_id = ?
              AND agent_id = ?
              AND state IN ('queued', 'waiting')""",
        (ts, company_id, agent_id),
    )
    return int(cur.rowcount)


def list_agent_queue(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    agent_id: str | None = None,
    states: Sequence[str] | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    clauses = ["company_id = ?"]
    params: list[Any] = [company_id]
    if agent_id is not None:
        clauses.append("agent_id = ?")
        params.append(agent_id)
    if states:
        placeholders = ",".join("?" for _ in states)
        clauses.append(f"state IN ({placeholders})")
        params.extend(states)
    params.append(max(1, min(500, int(limit))))
    rows = conn.execute(
        f"""SELECT * FROM agent_queue
             WHERE {" AND ".join(clauses)}
             ORDER BY
               CASE state WHEN 'running' THEN 0 WHEN 'queued' THEN 1 WHEN 'waiting' THEN 2 ELSE 3 END,
               priority_tier ASC,
               created_at_ns ASC
             LIMIT ?""",
        params,
    ).fetchall()
    return [_row_to_dict(r) for r in rows]


class _BoundGatewayClient:
    """Lightweight Company-side GatewayClient adapter (avoids importing agent/)."""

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


class CompanyDispatcher:
    """Claims queued envelopes, executes stateless Runner shifts, and settles Ledger in try/finally."""

    def __init__(
        self,
        *,
        conn: sqlite3.Connection,
        company_id: str,
        gateway: Gateway,
        runner: Runner,
        desk_opener: DeskOpener,
        lease_duration_ns: int = DEFAULT_LEASE_DURATION_NS,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        base_backoff_ns: int = DEFAULT_BASE_BACKOFF_NS,
        db_lock: threading.RLock | None = None,
    ) -> None:
        self._conn = conn
        self._company_id = company_id
        self._gateway = gateway
        self._runner = runner
        self._desk_opener = desk_opener
        self._lease_duration_ns = lease_duration_ns
        self._max_attempts = max_attempts
        self._base_backoff_ns = base_backoff_ns
        self._db_lock = db_lock or threading.RLock()

    def step(
        self,
        *,
        agent_id: str | None = None,
        now_ns: int | None = None,
    ) -> tuple[WakeEnvelope, RunOutcome] | None:
        """Reclaim expired leases, then claim and run at most one eligible shift."""
        ts = now_ns if now_ns is not None else time_ns()
        with self._db_lock, write_tx(self._conn):
            reclaim_expired_runs(
                self._conn,
                self._company_id,
                max_attempts=self._max_attempts,
                base_backoff_ns=self._base_backoff_ns,
                now_ns=ts,
            )
            if is_paused(self._conn, self._company_id, "company:all"):
                return None
            claimed = claim_next_envelope(
                self._conn,
                self._company_id,
                agent_id=agent_id,
                lease_duration_ns=self._lease_duration_ns,
                now_ns=ts,
            )
            if claimed is None:
                return None
            envelope, _row = claimed
            principal = get_principal(self._conn, self._company_id, envelope.agent_id)

        raw_binding = principal.get("runtime_binding") or {}
        binding = RuntimeBinding(
            provider=str(raw_binding.get("provider") or "scripted"),
            model=str(raw_binding.get("model") or "gpt-6.2-sol"),
            adapter=str(raw_binding.get("adapter") or "scripted"),
            profile_id=str(raw_binding.get("profile_id") or "default"),
        )
        desk_path = Path(str(principal.get("desk_path") or "")).absolute()
        desk = self._desk_opener(desk_path, envelope.run_id)
        actor = CallerPrincipal(
            company_id=self._company_id,
            principal_id=envelope.agent_id,
            kind="agent",
            run_id=envelope.run_id,
            fencing_token=envelope.fencing_token,
        )
        gw_client: GatewayClient = _BoundGatewayClient(self._gateway, actor)

        outcome: RunOutcome | None = None
        try:
            outcome = self._runner.run_envelope(envelope, gw_client, desk, binding)
        except Exception as exc:  # noqa: BLE001
            outcome = RunOutcome(
                status="transient_error",
                input_tokens=0,
                cached_input_tokens=0,
                output_tokens=0,
                cost_minor=0,
                error_code=f"runner_exception:{type(exc).__name__}",
            )
        finally:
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
            with self._db_lock, write_tx(self._conn):
                settle_provider_cost(
                    self._conn,
                    self._company_id,
                    actor_id=envelope.agent_id,
                    run_id=envelope.run_id,
                    cost_minor=outcome.cost_minor,
                    currency=outcome.currency,
                    input_tokens=outcome.input_tokens,
                    cached_input_tokens=outcome.cached_input_tokens,
                    output_tokens=outcome.output_tokens,
                    model=binding.model,
                    provider=binding.provider,
                    occurred_at_ns=settle_ts,
                )
                complete_envelope(
                    self._conn,
                    self._company_id,
                    envelope_id=envelope.envelope_id,
                    run_id=envelope.run_id,
                    outcome=outcome,
                    max_attempts=self._max_attempts,
                    base_backoff_ns=self._base_backoff_ns,
                    now_ns=settle_ts,
                )
        return envelope, outcome


__all__ = [
    "CompanyDispatcher",
    "DEFAULT_BASE_BACKOFF_NS",
    "DEFAULT_LEASE_DURATION_NS",
    "DEFAULT_MAX_ATTEMPTS",
    "cancel_agent_queued_envelopes",
    "claim_next_envelope",
    "complete_envelope",
    "enqueue_envelope",
    "interrupt_running_envelopes",
    "is_run_private_desk_tainted",
    "list_agent_queue",
    "mark_run_private_desk_tainted",
    "reclaim_expired_runs",
    "verify_active_run",
    "wake_waiting_envelopes",
]
