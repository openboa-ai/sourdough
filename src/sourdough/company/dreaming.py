"""Zone 2 idle-time Dreaming eligibility gate and Priority Tier 4 event enqueue.

Evaluates company-wide idle invariants, per-agent shift/cooldown/daily caps, budget and
Vault provider key readiness, and routes ``system:dream_due`` strictly at priority_tier=4.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Mapping
from pathlib import Path
from time import time_ns

from ..foundation import desk_fs
from .access import get_principal, is_paused, list_principals
from .events import EventBus, publish_event
from .inbox import (
    DEFAULT_AGENT_DAILY_INFERENCE_QUOTA_MINOR,
    DEFAULT_COMPANY_DAILY_INFERENCE_QUOTA_MINOR,
    enqueue_inbox_item,
)
from .ledger import company_cash_balance, inference_spend_minor
from .llm_proxy import normalize_proxy_provider

DREAM_TOPIC = "system:dream_due"
DREAM_MIN_SHIFTS = 3
DREAM_COOLDOWN_NS = 21_600_000_000_000  # 6 hours
DREAM_DAILY_WINDOW_NS = 86_400_000_000_000  # 24 hours
DREAM_MAX_AGENT_PER_DAY = 2
DREAM_MAX_COMPANY_PER_DAY = 8

VaultKeyCheckFn = Callable[[str], bool]


def evaluate_dream_eligibility(
    conn: sqlite3.Connection,
    company_id: str,
    agent_id: str,
    desk_root: Path,
    *,
    now_ns: int | None = None,
    has_vault_key_fn: VaultKeyCheckFn | None = None,
    max_agent_daily_inference_minor: int
    | None = DEFAULT_AGENT_DAILY_INFERENCE_QUOTA_MINOR,
    max_company_daily_inference_minor: int
    | None = DEFAULT_COMPANY_DAILY_INFERENCE_QUOTA_MINOR,
) -> tuple[bool, str]:
    """Evaluate all company-wide and per-agent gates for Tier 4 idle-time Dreaming."""
    ts = now_ns if now_ns is not None else time_ns()

    if is_paused(conn, company_id, "company:all"):
        return False, "company_paused"
    if is_paused(conn, company_id, f"agent:{agent_id}"):
        return False, "agent_paused"

    principal = get_principal(conn, company_id, agent_id)
    if principal["kind"] != "agent" or principal["status"] != "active":
        return False, "agent_inactive"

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

    # Avoid enqueueing duplicate Dream items while one is already queued or running for this agent.
    pending_agent_work = conn.execute(
        """SELECT COUNT(*) AS n
             FROM inbox
            WHERE company_id = ?
              AND agent_id = ?
              AND state IN ('queued', 'running', 'batched')""",
        (company_id, agent_id),
    ).fetchone()
    if pending_agent_work is not None and int(pending_agent_work["n"]) > 0:
        return False, "agent_inbox_busy"

    state = desk_fs.read_dream_state(desk_root)
    completed_shifts = int(state.get("completed_shifts_since_dream") or 0)
    if completed_shifts < DREAM_MIN_SHIFTS:
        return False, "insufficient_completed_shifts"

    last_dream_at = int(state.get("last_dream_at_ns") or 0)
    if last_dream_at > 0 and (ts - last_dream_at) < DREAM_COOLDOWN_NS:
        return False, "cooldown_active"

    since_ns = ts - DREAM_DAILY_WINDOW_NS
    agent_day_row = conn.execute(
        """SELECT COUNT(*) AS n
             FROM inbox
            WHERE company_id = ?
              AND agent_id = ?
              AND topic = ?
              AND created_at_ns >= ?
              AND state != 'cancelled'""",
        (company_id, agent_id, DREAM_TOPIC, since_ns),
    ).fetchone()
    if agent_day_row is not None and int(agent_day_row["n"]) >= DREAM_MAX_AGENT_PER_DAY:
        return False, "agent_daily_dream_cap_reached"

    company_day_row = conn.execute(
        """SELECT COUNT(*) AS n
             FROM inbox
            WHERE company_id = ?
              AND topic = ?
              AND created_at_ns >= ?
              AND state != 'cancelled'""",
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

    if max_agent_daily_inference_minor is not None:
        agent_spend = inference_spend_minor(
            conn, company_id, actor_id=agent_id, since_ns=since_ns
        )
        if agent_spend >= max_agent_daily_inference_minor:
            return False, "agent_inference_quota_exceeded"

    raw_binding = principal.get("runtime_binding")
    if not isinstance(raw_binding, Mapping):
        return False, "missing_runtime_binding"
    adapter_name = str(raw_binding.get("adapter") or "").strip().lower()
    provider_name = str(raw_binding.get("provider") or "").strip().lower()
    if (
        adapter_name != "scripted"
        and provider_name != "scripted"
        and has_vault_key_fn is not None
    ):
        mapped_provider = normalize_proxy_provider(provider_name)
        if not has_vault_key_fn(mapped_provider):
            return False, "missing_vault_provider_key"

    return True, "eligible"


def maybe_enqueue_dream(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    now_ns: int | None = None,
    has_vault_key_fn: VaultKeyCheckFn | None = None,
    max_agent_daily_inference_minor: int
    | None = DEFAULT_AGENT_DAILY_INFERENCE_QUOTA_MINOR,
    max_company_daily_inference_minor: int
    | None = DEFAULT_COMPANY_DAILY_INFERENCE_QUOTA_MINOR,
) -> str | None:
    """Publish and route one Priority Tier 4 system:dream_due event if an employee is eligible."""
    ts = now_ns if now_ns is not None else time_ns()
    if is_paused(conn, company_id, "company:all"):
        return None

    agents = list_principals(conn, company_id, kind="agent", status="active")
    bus = EventBus()
    for agent in agents:
        agent_id = str(agent["principal_id"])
        raw_desk = str(agent.get("desk_path") or "").strip()
        if not raw_desk:
            continue
        desk_root = Path(raw_desk).absolute()
        eligible, _reason = evaluate_dream_eligibility(
            conn,
            company_id,
            agent_id,
            desk_root,
            now_ns=ts,
            has_vault_key_fn=has_vault_key_fn,
            max_agent_daily_inference_minor=max_agent_daily_inference_minor,
            max_company_daily_inference_minor=max_company_daily_inference_minor,
        )
        if not eligible:
            continue

        state = desk_fs.read_dream_state(desk_root)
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
                "last_dream_at_ns": int(state.get("last_dream_at_ns") or 0),
                "completed_shifts_since_dream": int(
                    state.get("completed_shifts_since_dream") or 0
                ),
            },
            occurred_at_ns=ts,
        )
        bus.route(conn, company_id, enqueue_fn=enqueue_inbox_item, now_ns=ts)
        return agent_id
    return None


__all__ = [
    "DREAM_COOLDOWN_NS",
    "DREAM_DAILY_WINDOW_NS",
    "DREAM_MAX_AGENT_PER_DAY",
    "DREAM_MAX_COMPANY_PER_DAY",
    "DREAM_MIN_SHIFTS",
    "DREAM_TOPIC",
    "evaluate_dream_eligibility",
    "maybe_enqueue_dream",
]
