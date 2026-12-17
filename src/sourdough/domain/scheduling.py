"""Pure deterministic partitioned priority queue, commons quota, and DAG scheduling math."""

from __future__ import annotations

from typing import TYPE_CHECKING

from sourdough.domain.clock import parse_utc
from sourdough.domain.errors import ValidationError

if TYPE_CHECKING:
    import datetime as dt
    from collections.abc import Mapping, Sequence

    from sourdough.domain.types import RateLimitPolicy, WorkPriority, WorkRecord


def effective_priority(
    work: WorkRecord,
    *,
    now: dt.datetime,
    aging_seconds: int,
) -> int:
    """Return effective dispatch priority (ages P3 -> P2 after `aging_seconds`, never P1)."""
    if work.priority != 3 or aging_seconds <= 0:
        return int(work.priority)
    ready_at = parse_utc(work.available_at)
    waited_seconds = (now - ready_at).total_seconds()
    return 2 if waited_seconds >= aging_seconds else 3


def can_dispatch_work(
    work: WorkRecord,
    *,
    running_works: Sequence[WorkRecord],
    max_concurrent_total: int,
    p1_reserved_slots: int,
    agent_max_concurrent: int,
    completed_ids: frozenset[str],
    now: dt.datetime,
) -> tuple[bool, str]:
    """Check all deterministic dispatch preconditions for one queued `WorkRecord`."""
    if work.status != "queued" or work.agent_id is None:
        return False, "not_queued_or_unassigned"
    if parse_utc(work.available_at) > now:
        return False, "not_yet_available"
    if any(dep not in completed_ids for dep in work.depends_on):
        return False, "dependency_pending"
    if any(r.partition_key == work.partition_key for r in running_works):
        return False, "partition_busy"
    running_total = len(running_works)
    allowed_slots = (
        max_concurrent_total
        if work.priority == 1
        else max(0, max_concurrent_total - p1_reserved_slots)
    )
    if running_total >= allowed_slots:
        return False, "p1_reserved_or_total_cap"
    agent_running = sum(1 for r in running_works if r.agent_id == work.agent_id)
    if agent_running >= agent_max_concurrent:
        return False, "agent_concurrency_cap"
    return True, "ok"


def select_next_dispatchable(
    candidates: Sequence[WorkRecord],
    *,
    running_works: Sequence[WorkRecord],
    agent_caps: Mapping[str, int],
    max_concurrent_total: int,
    p1_reserved_slots: int,
    aging_seconds: int,
    completed_ids: frozenset[str],
    now: dt.datetime,
) -> WorkRecord | None:
    """Pick the highest-priority eligible `WorkRecord` preserving FIFO within equal priority."""
    ordered = sorted(
        candidates,
        key=lambda w: (
            effective_priority(w, now=now, aging_seconds=aging_seconds),
            w.available_at,
            w.created_at,
            w.work_id,
        ),
    )
    for work in ordered:
        if work.agent_id is None:
            continue
        agent_cap = agent_caps.get(work.agent_id, 1)
        ok, _ = can_dispatch_work(
            work,
            running_works=running_works,
            max_concurrent_total=max_concurrent_total,
            p1_reserved_slots=p1_reserved_slots,
            agent_max_concurrent=agent_cap,
            completed_ids=completed_ids,
            now=now,
        )
        if ok:
            return work
    return None


def check_commons_quota(
    *,
    connector_calls: int,
    agent_calls: int,
    priority: WorkPriority,
    policy: RateLimitPolicy,
    founder_override: bool = False,
) -> tuple[bool, str]:
    """Enforce shared connector commons cap, per-agent cap, and P1 emergency slot reservation."""
    if founder_override:
        return True, "founder_override"
    if connector_calls >= policy.max_calls:
        return False, "connector_rate_limit_exceeded"
    if priority != 1:
        non_p1_limit = max(0, policy.max_calls - policy.p1_reserved_calls)
        if connector_calls >= non_p1_limit:
            return False, "commons_reserved_for_p1"
    if agent_calls >= policy.per_agent_max_calls:
        return False, "agent_rate_limit_exceeded"
    return True, "ok"


def compute_audit_daily_cap_micros(
    company_daily_limit_micros: int,
    audit_budget_cap_bps: int,
) -> int:
    """Compute exact integer daily audit cap (`(daily_limit * bps) // 10_000`, zero float)."""
    if company_daily_limit_micros < 0 or not (0 <= audit_budget_cap_bps <= 10_000):
        raise ValidationError(
            "invalid_audit_budget_params",
            "Daily limit must be >= 0 and audit_budget_cap_bps in 0..10_000.",
        )
    return (company_daily_limit_micros * audit_budget_cap_bps) // 10_000


def has_dependency_cycle(
    work_id: str,
    depends_on: Sequence[str],
    graph: Mapping[str, tuple[str, ...]],
) -> bool:
    """Return True if adding `work_id -> depends_on` creates a cycle in the work dependency DAG."""
    if work_id in depends_on:
        return True
    visited: set[str] = set()
    stack = list(depends_on)
    while stack:
        current = stack.pop()
        if current == work_id:
            return True
        if current in visited:
            continue
        visited.add(current)
        stack.extend(graph.get(current, ()))
    return False
