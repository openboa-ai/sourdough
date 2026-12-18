"""Pure deterministic partitioned priority queue and DAG scheduling math."""

from __future__ import annotations

from typing import TYPE_CHECKING

from sourdough.domain.clock import parse_utc

if TYPE_CHECKING:
    import datetime as dt
    from collections.abc import Mapping, Sequence

    from sourdough.domain.types import WorkRecord


def can_dispatch_work(
    work: WorkRecord,
    *,
    running_works: Sequence[WorkRecord],
    max_concurrent_total: int,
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
    if len(running_works) >= max_concurrent_total:
        return False, "max_concurrent_total_cap"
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
    completed_ids: frozenset[str],
    now: dt.datetime,
) -> WorkRecord | None:
    """Pick the highest-priority eligible `WorkRecord` preserving FIFO within equal priority."""
    ordered = sorted(
        candidates,
        key=lambda w: (int(w.priority), w.available_at, w.created_at, w.work_id),
    )
    for work in ordered:
        if work.agent_id is None:
            continue
        agent_cap = agent_caps.get(work.agent_id, 1)
        ok, _ = can_dispatch_work(
            work,
            running_works=running_works,
            max_concurrent_total=max_concurrent_total,
            agent_max_concurrent=agent_cap,
            completed_ids=completed_ids,
            now=now,
        )
        if ok:
            return work
    return None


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
