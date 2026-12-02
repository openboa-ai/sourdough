"""Zone 2 idle-time Dreaming eligibility gate and Priority Tier 4 event enqueue.

Evaluates company-wide idle invariants, per-agent shift/cooldown/daily caps, budget and
Vault provider key readiness, and routes ``system:dream_due`` strictly at priority_tier=4.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Mapping
from pathlib import Path
from time import time_ns
from typing import Any

from ..errors import DomainRefused
from ..foundation import desk_fs
from ..foundation.storage.db import store_dir_from_connection
from .access import get_principal, is_paused, list_principals
from .events import EventBus, publish_event
from .inbox import (
    DEFAULT_AGENT_DAILY_INFERENCE_QUOTA_MINOR,
    DEFAULT_COMPANY_DAILY_INFERENCE_QUOTA_MINOR,
    enqueue_inbox_item,
)
from .ledger import company_cash_balance, inference_spend_minor
from .llm_proxy import normalize_proxy_provider
from .memory_index import collect_channel_visibility_scope

DREAM_TOPIC = "system:dream_due"
DREAM_MIN_SHIFTS = 3
DREAM_COOLDOWN_NS = 21_600_000_000_000  # 6 hours
DREAM_DAILY_WINDOW_NS = 86_400_000_000_000  # 24 hours
DREAM_MAX_AGENT_PER_DAY = 2
DREAM_MAX_COMPANY_PER_DAY = 8

VaultKeyCheckFn = Callable[[str], bool]
CliAdapterReadyFn = Callable[[str, Path], bool]


def _check_company_wide_idle_gates(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    ts: int,
    since_ns: int,
    max_company_daily_inference_minor: int | None,
) -> tuple[bool, str]:
    """Check all company-wide SQL idle/budget/cap gates once per tick."""
    if is_paused(conn, company_id, "company:all"):
        return False, "company_paused"

    # Zero Tier 0-3 queued/running/batched work company-wide (explicitly excluding 'waiting').
    active_work = conn.execute(
        """SELECT COUNT(*) AS n
             FROM inbox
            WHERE company_id = ?
              AND state IN ('queued', 'running', 'batched')
              AND priority_tier IN (0, 1, 2, 3)""",
        (company_id,),
    ).fetchone()
    if active_work is not None and int(active_work["n"]) > 0:
        return False, "higher_priority_work_pending"

    # Zero due active timers company-wide.
    due_timers = conn.execute(
        """SELECT COUNT(*) AS n
             FROM timer
            WHERE company_id = ?
              AND status = 'active'
              AND due_at_ns <= ?""",
        (company_id, ts),
    ).fetchone()
    if due_timers is not None and int(due_timers["n"]) > 0:
        return False, "due_timer_pending"

    company_day_row = conn.execute(
        """SELECT COUNT(*) AS n
             FROM inbox i
             JOIN event e
               ON e.company_id = i.company_id AND e.event_id = i.event_id
            WHERE i.company_id = ?
              AND e.topic = ?
              AND i.created_at_ns >= ?
              AND i.state != 'cancelled'""",
        (company_id, DREAM_TOPIC, since_ns),
    ).fetchone()
    if (
        company_day_row is not None
        and int(company_day_row["n"]) >= DREAM_MAX_COMPANY_PER_DAY
    ):
        return False, "company_daily_dream_cap_reached"

    if company_cash_balance(conn, company_id) <= 0:
        return False, "company_cash_exhausted"

    if max_company_daily_inference_minor is not None:
        company_spend = inference_spend_minor(conn, company_id, since_ns=since_ns)
        if company_spend >= max_company_daily_inference_minor:
            return False, "company_inference_quota_exceeded"

    return True, "eligible"


def _check_agent_sql_gates(
    conn: sqlite3.Connection,
    company_id: str,
    agent_id: str,
    *,
    since_ns: int,
    max_agent_daily_inference_minor: int | None,
) -> tuple[bool, str, Mapping[str, Any] | None]:
    """Check per-agent SQL gates (pause, active status, inbox idle, daily cap, inference quota)."""
    if is_paused(conn, company_id, f"agent:{agent_id}"):
        return False, "agent_paused", None

    principal = get_principal(conn, company_id, agent_id)
    if principal["kind"] != "agent" or principal["status"] != "active":
        return False, "agent_inactive", None

    pending_agent_work = conn.execute(
        """SELECT COUNT(*) AS n
             FROM inbox
            WHERE company_id = ?
              AND agent_id = ?
              AND state IN ('queued', 'running', 'batched')""",
        (company_id, agent_id),
    ).fetchone()
    if pending_agent_work is not None and int(pending_agent_work["n"]) > 0:
        return False, "agent_inbox_busy", None

    agent_day_row = conn.execute(
        """SELECT COUNT(*) AS n
             FROM inbox i
             JOIN event e
               ON e.company_id = i.company_id AND e.event_id = i.event_id
            WHERE i.company_id = ?
              AND i.agent_id = ?
              AND e.topic = ?
              AND i.created_at_ns >= ?
              AND i.state != 'cancelled'""",
        (company_id, agent_id, DREAM_TOPIC, since_ns),
    ).fetchone()
    if agent_day_row is not None and int(agent_day_row["n"]) >= DREAM_MAX_AGENT_PER_DAY:
        return False, "agent_daily_dream_cap_reached", None

    if max_agent_daily_inference_minor is not None:
        agent_spend = inference_spend_minor(
            conn, company_id, actor_id=agent_id, since_ns=since_ns
        )
        if agent_spend >= max_agent_daily_inference_minor:
            return False, "agent_inference_quota_exceeded", None

    return True, "eligible", principal


def _check_agent_non_sql_gates(
    raw_binding: Any,
    state: Mapping[str, Any],
    *,
    desk_root: Path,
    ts: int,
    has_vault_key_fn: VaultKeyCheckFn | None,
    cli_adapter_ready_fn: CliAdapterReadyFn | None = None,
) -> tuple[bool, str]:
    """Check per-agent Desk FS, CLI runtime, and Vault gates (designed to run OUTSIDE DB write_tx)."""
    completed_shifts = int(state.get("completed_shifts_since_dream") or 0)
    if completed_shifts < DREAM_MIN_SHIFTS:
        return False, "insufficient_completed_shifts"

    last_dream_at = int(state.get("last_dream_at_ns") or 0)
    if last_dream_at > 0 and (ts - last_dream_at) < DREAM_COOLDOWN_NS:
        return False, "cooldown_active"

    if not isinstance(raw_binding, Mapping):
        return False, "missing_runtime_binding"
    adapter_name = str(raw_binding.get("adapter") or "").strip().lower()
    provider_name = str(raw_binding.get("provider") or "").strip().lower()
    if adapter_name == "scripted" or provider_name == "scripted":
        return True, "eligible"

    if adapter_name == "codex_cli":
        if cli_adapter_ready_fn is not None and cli_adapter_ready_fn(
            "codex_cli", desk_root
        ):
            return True, "eligible"
        if has_vault_key_fn is not None:
            mapped_provider = normalize_proxy_provider(provider_name)
            if has_vault_key_fn(mapped_provider):
                return True, "eligible"
            return (
                False,
                "cli_runtime_unavailable"
                if cli_adapter_ready_fn is not None
                else "missing_vault_provider_key",
            )
        if cli_adapter_ready_fn is not None:
            return False, "cli_runtime_unavailable"
        return True, "eligible"

    if has_vault_key_fn is not None:
        mapped_provider = normalize_proxy_provider(provider_name)
        if not has_vault_key_fn(mapped_provider):
            return False, "missing_vault_provider_key"

    return True, "eligible"


def evaluate_dream_eligibility(
    conn: sqlite3.Connection,
    company_id: str,
    agent_id: str,
    desk_root: Path,
    *,
    now_ns: int | None = None,
    has_vault_key_fn: VaultKeyCheckFn | None = None,
    cli_adapter_ready_fn: CliAdapterReadyFn | None = None,
    max_agent_daily_inference_minor: int
    | None = DEFAULT_AGENT_DAILY_INFERENCE_QUOTA_MINOR,
    max_company_daily_inference_minor: int
    | None = DEFAULT_COMPANY_DAILY_INFERENCE_QUOTA_MINOR,
) -> tuple[bool, str]:
    """Evaluate all company-wide and per-agent gates for Tier 4 idle-time Dreaming."""
    ts = now_ns if now_ns is not None else time_ns()
    since_ns = ts - DREAM_DAILY_WINDOW_NS

    if is_paused(conn, company_id, "company:all"):
        return False, "company_paused"
    if is_paused(conn, company_id, f"agent:{agent_id}"):
        return False, "agent_paused"

    principal = get_principal(conn, company_id, agent_id)
    if principal["kind"] != "agent" or principal["status"] != "active":
        return False, "agent_inactive"

    company_ok, company_reason = _check_company_wide_idle_gates(
        conn,
        company_id,
        ts=ts,
        since_ns=since_ns,
        max_company_daily_inference_minor=max_company_daily_inference_minor,
    )
    if not company_ok:
        return False, company_reason

    agent_ok, agent_reason, _principal = _check_agent_sql_gates(
        conn,
        company_id,
        agent_id,
        since_ns=since_ns,
        max_agent_daily_inference_minor=max_agent_daily_inference_minor,
    )
    if not agent_ok:
        return False, agent_reason

    state = desk_fs.read_dream_state(desk_root)
    return _check_agent_non_sql_gates(
        principal.get("runtime_binding"),
        state,
        desk_root=desk_root,
        ts=ts,
        has_vault_key_fn=has_vault_key_fn,
        cli_adapter_ready_fn=cli_adapter_ready_fn,
    )


def list_dream_candidate_agents(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    store_dir: Path | None = None,
    now_ns: int | None = None,
    max_agent_daily_inference_minor: int
    | None = DEFAULT_AGENT_DAILY_INFERENCE_QUOTA_MINOR,
    max_company_daily_inference_minor: int
    | None = DEFAULT_COMPANY_DAILY_INFERENCE_QUOTA_MINOR,
) -> tuple[list[dict[str, Any]], str]:
    """Phase A (SQL only): check hoisted company-wide gates once and collect SQL-eligible agents."""
    ts = now_ns if now_ns is not None else time_ns()
    since_ns = ts - DREAM_DAILY_WINDOW_NS
    company_ok, company_reason = _check_company_wide_idle_gates(
        conn,
        company_id,
        ts=ts,
        since_ns=since_ns,
        max_company_daily_inference_minor=max_company_daily_inference_minor,
    )
    if not company_ok:
        return [], company_reason

    effective_store_dir = (
        store_dir.absolute()
        if store_dir is not None
        else store_dir_from_connection(conn)
    )
    candidates: list[dict[str, Any]] = []
    last_reason = "no_active_agents"
    for agent in list_principals(conn, company_id, kind="agent", status="active"):
        agent_id = str(agent["principal_id"])
        raw_desk = str(agent.get("desk_path") or "").strip()
        if not raw_desk:
            last_reason = "missing_desk_path"
            continue
        try:
            desk_root = desk_fs.resolve_desk_root(
                effective_store_dir, raw_desk, principal_id=agent_id
            )
        except DomainRefused:
            last_reason = "invalid_desk_path"
            continue
        ok, reason, _principal = _check_agent_sql_gates(
            conn,
            company_id,
            agent_id,
            since_ns=since_ns,
            max_agent_daily_inference_minor=max_agent_daily_inference_minor,
        )
        if not ok:
            last_reason = reason
            continue
        candidates.append(
            {
                "principal_id": agent_id,
                "desk_root": desk_root,
                "runtime_binding": agent.get("runtime_binding"),
            }
        )
    return candidates, ("eligible" if candidates else last_reason)


def filter_dream_candidates_outside_lock(
    candidates: list[dict[str, Any]],
    *,
    now_ns: int | None = None,
    has_vault_key_fn: VaultKeyCheckFn | None = None,
    cli_adapter_ready_fn: CliAdapterReadyFn | None = None,
) -> tuple[list[dict[str, Any]], str]:
    """Phase A (FS + CLI/Vault outside DB lock): filter by shifts/cooldown/runtime and sort fairly."""
    ts = now_ns if now_ns is not None else time_ns()
    eligible: list[dict[str, Any]] = []
    last_reason = "no_candidates"
    for cand in candidates:
        desk_root = Path(cand["desk_root"]).absolute()
        state = desk_fs.read_dream_state(desk_root)
        ok, reason = _check_agent_non_sql_gates(
            cand.get("runtime_binding"),
            state,
            desk_root=desk_root,
            ts=ts,
            has_vault_key_fn=has_vault_key_fn,
            cli_adapter_ready_fn=cli_adapter_ready_fn,
        )
        if not ok:
            last_reason = reason
            continue
        eligible.append(
            {
                "principal_id": str(cand["principal_id"]),
                "desk_root": desk_root,
                "last_dream_at_ns": int(state.get("last_dream_at_ns") or 0),
                "completed_shifts_since_dream": int(
                    state.get("completed_shifts_since_dream") or 0
                ),
            }
        )
    # Fair scheduling: agents that dreamed least recently go first, tie-broken by principal_id.
    eligible.sort(key=lambda c: (int(c["last_dream_at_ns"]), str(c["principal_id"])))
    return eligible, ("eligible" if eligible else last_reason)


def _collect_dream_channel_scope(
    conn: sqlite3.Connection, company_id: str
) -> tuple[list[str], list[str], list[str]]:
    """Classify company channels so Tier 4 Dreaming only stages company-visible channel context."""
    return collect_channel_visibility_scope(conn, company_id)


def commit_first_eligible_dream(
    conn: sqlite3.Connection,
    company_id: str,
    filtered_candidates: list[dict[str, Any]],
    *,
    now_ns: int | None = None,
    max_agent_daily_inference_minor: int
    | None = DEFAULT_AGENT_DAILY_INFERENCE_QUOTA_MINOR,
    max_company_daily_inference_minor: int
    | None = DEFAULT_COMPANY_DAILY_INFERENCE_QUOTA_MINOR,
) -> tuple[str | None, str]:
    """Phase B (short write_tx): re-verify SQL idle gates and enqueue the top eligible Dream event."""
    if not filtered_candidates:
        return None, "no_eligible_candidates"
    ts = now_ns if now_ns is not None else time_ns()
    since_ns = ts - DREAM_DAILY_WINDOW_NS
    company_ok, company_reason = _check_company_wide_idle_gates(
        conn,
        company_id,
        ts=ts,
        since_ns=since_ns,
        max_company_daily_inference_minor=max_company_daily_inference_minor,
    )
    if not company_ok:
        return None, company_reason

    bus = EventBus()
    last_reason = "no_eligible_candidates"
    for cand in filtered_candidates:
        agent_id = str(cand["principal_id"])
        agent_ok, agent_reason, _principal = _check_agent_sql_gates(
            conn,
            company_id,
            agent_id,
            since_ns=since_ns,
            max_agent_daily_inference_minor=max_agent_daily_inference_minor,
        )
        if not agent_ok:
            last_reason = agent_reason
            continue
        allowed_session_keys, restricted_session_keys, restricted_refs = (
            _collect_dream_channel_scope(conn, company_id)
        )
        publish_event(
            conn,
            company_id,
            topic=DREAM_TOPIC,
            producer_domain="core",
            actor_id=company_id,
            resource_ref=f"desk:{agent_id}",
            target_ids=(agent_id,),
            correlation_id=f"dream-{agent_id}-{ts}",
            payload={
                "agent_id": agent_id,
                "last_dream_at_ns": int(cand.get("last_dream_at_ns") or 0),
                "completed_shifts_since_dream": int(
                    cand.get("completed_shifts_since_dream") or 0
                ),
                "allowed_session_thread_keys": allowed_session_keys,
                "restricted_session_thread_keys": restricted_session_keys,
                "restricted_resource_refs": restricted_refs,
            },
            occurred_at_ns=ts,
        )
        bus.route(conn, company_id, enqueue_fn=enqueue_inbox_item, now_ns=ts)
        return agent_id, "enqueued"
    return None, last_reason


def maybe_enqueue_dream(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    store_dir: Path | None = None,
    now_ns: int | None = None,
    has_vault_key_fn: VaultKeyCheckFn | None = None,
    cli_adapter_ready_fn: CliAdapterReadyFn | None = None,
    max_agent_daily_inference_minor: int
    | None = DEFAULT_AGENT_DAILY_INFERENCE_QUOTA_MINOR,
    max_company_daily_inference_minor: int
    | None = DEFAULT_COMPANY_DAILY_INFERENCE_QUOTA_MINOR,
) -> str | None:
    """Publish and route one Priority Tier 4 system:dream_due event if an employee is eligible."""
    ts = now_ns if now_ns is not None else time_ns()
    sql_candidates, _reason = list_dream_candidate_agents(
        conn,
        company_id,
        store_dir=store_dir,
        now_ns=ts,
        max_agent_daily_inference_minor=max_agent_daily_inference_minor,
        max_company_daily_inference_minor=max_company_daily_inference_minor,
    )
    if not sql_candidates:
        return None
    filtered, _reason = filter_dream_candidates_outside_lock(
        sql_candidates,
        now_ns=ts,
        has_vault_key_fn=has_vault_key_fn,
        cli_adapter_ready_fn=cli_adapter_ready_fn,
    )
    if not filtered:
        return None
    agent_id, _commit_reason = commit_first_eligible_dream(
        conn,
        company_id,
        filtered,
        now_ns=ts,
        max_agent_daily_inference_minor=max_agent_daily_inference_minor,
        max_company_daily_inference_minor=max_company_daily_inference_minor,
    )
    return agent_id


__all__ = [
    "DREAM_COOLDOWN_NS",
    "DREAM_DAILY_WINDOW_NS",
    "DREAM_MAX_AGENT_PER_DAY",
    "DREAM_MAX_COMPANY_PER_DAY",
    "DREAM_MIN_SHIFTS",
    "DREAM_TOPIC",
    "commit_first_eligible_dream",
    "evaluate_dream_eligibility",
    "filter_dream_candidates_outside_lock",
    "list_dream_candidate_agents",
    "maybe_enqueue_dream",
]
