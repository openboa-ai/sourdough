"""Per-mission delivery budget subtree rollups, 100% dispatch caps & 80% soft wrap-up notices."""

from __future__ import annotations

from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass
from typing import NotRequired, TypedDict, Unpack

from sourdough.company.budgets import CompanyBudgetGuard
from sourdough.company.ledger.service import compute_api_cost_minor
from sourdough.foundation.config import RuntimeConfig
from sourdough.foundation.contracts.proxy import UsageRecordInput
from sourdough.foundation.contracts.state import StateStore, UnitOfWork
from sourdough.foundation.contracts.state_models import OperationalSignalRecord, WorkItemRecord
from sourdough.foundation.contracts.types import (
    Clock,
    IdGenerator,
    SystemClock,
    UuidIdGenerator,
    normalize_agent_id,
    normalize_usd_micro,
)
from sourdough.foundation.errors import SourdoughError
from sourdough.foundation.json_codec import JsonMapping, JsonObject, dump_json
from sourdough.foundation.telemetry import get_logger

_log = get_logger("sourdough.mission_budgets")
_SIGNAL_PERSIST_ERRORS = (
    SourdoughError,
    OSError,
    TimeoutError,
    RuntimeError,
    ValueError,
    TypeError,
)

SOFT_WRAP_UP_RATIO = 0.80
_MAX_ANCESTOR_DEPTH = 16


class ShiftBudgetNoticeOptions(TypedDict):
    """Shift actor, threshold, and signal-persistence options for build_shift_budget_notice."""

    actor_id: str
    shift_id: str | None
    soft_ratio: NotRequired[float]
    emit_signal: NotRequired[bool]


def _notice_utilization(notice: JsonMapping) -> float:
    raw = notice.get("utilization")
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return float(raw)
    return 0.0


@dataclass(frozen=True, slots=True)
class MissionBudgetSnapshot:
    """Evaluated delivery budget utilization over a WorkItem (and its subtree)."""

    work_id: str
    work_title: str
    budget_usd_minor: int | None
    budget_tokens: int | None
    budget_max_shifts: int | None
    usd_used_minor: int
    tokens_used: int
    shifts_used: int
    peak_dimension: str
    utilization: float
    soft_wrap_up: bool
    exhausted: bool

    def to_notice(self) -> JsonObject:
        """Serialize as a compact provider-agnostic budget_notice payload with remaining budget."""
        usd_rem = (
            max(0, self.budget_usd_minor - self.usd_used_minor)
            if self.budget_usd_minor is not None
            else None
        )
        tok_rem = (
            max(0, self.budget_tokens - self.tokens_used)
            if self.budget_tokens is not None
            else None
        )
        shifts_rem = (
            max(0, self.budget_max_shifts - self.shifts_used)
            if self.budget_max_shifts is not None
            else None
        )
        dim_map: dict[str, tuple[int, int | None, int | None]] = {
            "budget_usd_minor": (self.usd_used_minor, self.budget_usd_minor, usd_rem),
            "budget_tokens": (self.tokens_used, self.budget_tokens, tok_rem),
            "budget_max_shifts": (self.shifts_used, self.budget_max_shifts, shifts_rem),
        }
        used_v, cap_v, rem_v = dim_map.get(self.peak_dimension, (0, None, None))
        rem_detail = (
            f": {used_v}/{cap_v}, {rem_v} remaining"
            if cap_v is not None and rem_v is not None
            else ""
        )
        return {
            "scope": "mission",
            "work_id": self.work_id,
            "work_title": self.work_title,
            "dimension": self.peak_dimension,
            "utilization": round(self.utilization, 4),
            "used": used_v,
            "limit": cap_v,
            "remaining": rem_v,
            "usd_used_minor": self.usd_used_minor,
            "budget_usd_minor": self.budget_usd_minor,
            "usd_remaining_minor": usd_rem,
            "tokens_used": self.tokens_used,
            "budget_tokens": self.budget_tokens,
            "tokens_remaining": tok_rem,
            "shifts_used": self.shifts_used,
            "budget_max_shifts": self.budget_max_shifts,
            "shifts_remaining": shifts_rem,
            "message": (
                f"Mission '{self.work_id}' budget pressure "
                f"({int(self.utilization * 100)}% of {self.peak_dimension} used{rem_detail}). "
                "Wrap up current deliverable cleanly, commit/record state, and avoid extra turns."
            ),
        }


def collect_work_subtree_ids(uow: UnitOfWork, root_work_id: str) -> tuple[str, ...]:
    """Return deduplicated (root + all descendants) work_ids with cycle protection."""
    seen: set[str] = {root_work_id}
    ordered: list[str] = [root_work_id]
    queue: deque[str] = deque([root_work_id])
    while queue:
        cur_id = queue.popleft()
        for child in uow.collab.list_children(cur_id):
            if child.work_id not in seen:
                seen.add(child.work_id)
                ordered.append(child.work_id)
                queue.append(child.work_id)
    return tuple(ordered)


def _has_any_budget_cap(work: WorkItemRecord) -> bool:
    return (
        work.budget_usd_minor is not None
        or work.budget_tokens is not None
        or work.budget_max_shifts is not None
    )


def _inflight_subtree_delta(
    shift_ids: Sequence[str],
    inflight_usage: Sequence[UsageRecordInput],
    config: RuntimeConfig | None,
) -> tuple[int, int]:
    """Sum live in-flight (usd_micro, tokens) belonging to any shift_id in the mission subtree."""
    if not inflight_usage or not shift_ids:
        return 0, 0
    target_shifts = set(shift_ids)
    usd_delta = 0
    tok_delta = 0
    for rec in inflight_usage:
        if rec.shift_id not in target_shifts:
            continue
        tok_delta += rec.input_tokens + rec.output_tokens
        if config is not None and rec.billing_mode == "api_usage":
            cost, cur, exp = compute_api_cost_minor(rec, config)
            if cost is not None and cost > 0:
                usd_delta += normalize_usd_micro(cost, cur, exp)
    return usd_delta, tok_delta


def evaluate_work_budget_in_uow(
    uow: UnitOfWork,
    work: WorkItemRecord,
    *,
    soft_ratio: float = SOFT_WRAP_UP_RATIO,
    inflight_usage: Sequence[UsageRecordInput] = (),
    config: RuntimeConfig | None = None,
) -> MissionBudgetSnapshot | None:
    """Evaluate exact deduplicated subtree spend (persisted + live in-flight) against caps."""
    if not _has_any_budget_cap(work):
        return None
    inflight_ids = tuple(r.shift_id for r in inflight_usage if r.shift_id)
    usage = uow.collab.get_work_subtree_usage((work.work_id,), candidate_shift_ids=inflight_ids)
    live_usd, live_tok = _inflight_subtree_delta(usage.shift_ids, inflight_usage, config)
    usd_used = usage.usd_used_minor + live_usd
    tokens_used = usage.tokens_used + live_tok
    dimensions = (
        ("budget_usd_minor", usd_used, work.budget_usd_minor),
        ("budget_tokens", tokens_used, work.budget_tokens),
        ("budget_max_shifts", usage.shifts_used, work.budget_max_shifts),
    )
    peak_ratio = 0.0
    peak_dim = ""
    exhausted = False
    for name, used, cap in dimensions:
        if cap is None:
            continue
        if cap <= 0:
            exhausted = True
            peak_ratio = max(peak_ratio, 1.0)
            peak_dim = name
            continue
        ratio = used / cap
        if ratio >= 1.0:
            exhausted = True
        if ratio >= peak_ratio:
            peak_ratio = ratio
            peak_dim = name
    return MissionBudgetSnapshot(
        work_id=work.work_id,
        work_title=work.title,
        budget_usd_minor=work.budget_usd_minor,
        budget_tokens=work.budget_tokens,
        budget_max_shifts=work.budget_max_shifts,
        usd_used_minor=usd_used,
        tokens_used=tokens_used,
        shifts_used=usage.shifts_used,
        peak_dimension=peak_dim,
        utilization=peak_ratio,
        soft_wrap_up=(not exhausted) and (peak_ratio >= soft_ratio),
        exhausted=exhausted,
    )


def evaluate_effective_mission_budget_in_uow(
    uow: UnitOfWork,
    work_id: str,
    *,
    soft_ratio: float = SOFT_WRAP_UP_RATIO,
    inflight_usage: Sequence[UsageRecordInput] = (),
    config: RuntimeConfig | None = None,
) -> MissionBudgetSnapshot | None:
    """Check work_id and its ancestor initiatives; return exhausted or highest-pressure cap."""
    snaps: list[MissionBudgetSnapshot] = []
    seen: set[str] = set()
    cur_id: str | None = work_id
    depth = 0
    while cur_id and cur_id not in seen and depth < _MAX_ANCESTOR_DEPTH:
        seen.add(cur_id)
        depth += 1
        item = uow.collab.get_work_item(cur_id)
        if item is None:
            break
        snap = evaluate_work_budget_in_uow(
            uow,
            item,
            soft_ratio=soft_ratio,
            inflight_usage=inflight_usage,
            config=config,
        )
        if snap is not None:
            snaps.append(snap)
        cur_id = item.parent_id
    if not snaps:
        return None
    exhausted = [s for s in snaps if s.exhausted]
    if exhausted:
        return max(exhausted, key=lambda s: s.utilization)
    return max(snaps, key=lambda s: s.utilization)


def evaluate_effective_mission_budget(
    state: StateStore,
    work_id: str,
    *,
    soft_ratio: float = SOFT_WRAP_UP_RATIO,
) -> MissionBudgetSnapshot | None:
    """Read-transaction wrapper around evaluate_effective_mission_budget_in_uow."""
    with state.begin_read() as ro:
        return evaluate_effective_mission_budget_in_uow(ro, work_id, soft_ratio=soft_ratio)


def format_budget_pressure_md(notices: Sequence[JsonMapping]) -> str:
    """Format one or more 80% soft wrap-up notices into a concise wake-context Markdown block."""
    if not notices:
        return ""
    lines = [
        "## Budget Pressure",
        (
            "You are approaching an active budget ceiling (>= 80% utilized). "
            "Prioritize wrapping up the current milestone cleanly, persisting progress, "
            "and exiting without speculative extra turns:"
        ),
    ]
    for notice in notices:
        msg = str(notice.get("message") or "").strip()
        if msg:
            lines.append(f"- {msg}")
    return "\n".join(lines)


def persist_budget_pressure_signal(
    state: StateStore,
    notice: JsonMapping,
    *,
    clock: Clock | None = None,
    ids: IdGenerator | None = None,
) -> OperationalSignalRecord | None:
    """Upsert a deduplicated operational_signals(category='budget') warning for >= 80% pressure."""
    now_ns = (clock or SystemClock()).now_ns()
    id_gen = ids or UuidIdGenerator()
    scope = str(notice.get("scope") or "budget").strip()
    work_id = str(notice.get("work_id") or "").strip()
    agent_id = str(notice.get("agent_id") or "").strip()
    dimension = str(notice.get("dimension") or notice.get("peak_dimension") or "budget").strip()
    ref_part = (
        f"work:{work_id}" if work_id else (f"agent:{agent_id}" if agent_id else f"budget:{scope}")
    )
    dedupe_key = f"budget:pressure:{scope}:{ref_part}:{dimension}"
    summary = str(notice.get("message") or "").strip() or (
        f"Budget pressure detected on {ref_part} ({dimension})."
    )
    details = {
        k: v
        for k, v in notice.items()
        if k != "all_notices" and (v is None or isinstance(v, (str, int, float, bool)))
    }
    try:
        with state.begin_write() as uow:
            rec, _ = uow.signals.upsert_active(
                OperationalSignalRecord(
                    signal_id=id_gen.new_id("sig"),
                    category="budget",
                    severity="warning",
                    dedupe_key=dedupe_key,
                    resource_ref=ref_part,
                    status="open",
                    summary=summary,
                    details_json=dump_json(details, sort_keys=True, ensure_ascii=False),
                    detected_at_ns=now_ns,
                    updated_at_ns=now_ns,
                )
            )
            uow.commit()
            return rec
    except _SIGNAL_PERSIST_ERRORS as exc:
        _log.warning("budget_pressure_signal_persist_failed", dedupe_key=dedupe_key, error=str(exc))
        return None


def build_shift_budget_notice(
    state: StateStore,
    budget_guard: CompanyBudgetGuard | None,
    **opts: Unpack[ShiftBudgetNoticeOptions],
) -> JsonObject | None:
    """Build lightweight meta.budget_notice for ActionGateway when mission or daily >= 80%."""
    actor_id = opts["actor_id"]
    shift_id = opts["shift_id"]
    soft_ratio = opts.get("soft_ratio", SOFT_WRAP_UP_RATIO)
    emit_signal = opts.get("emit_signal", False)
    notices: list[JsonObject] = []
    inflight = budget_guard.inflight_usage_snapshot() if budget_guard is not None else ()
    cfg = budget_guard.current_config() if budget_guard is not None else None
    if shift_id:
        with state.begin_read() as ro:
            shift = ro.scheduler.get_shift(shift_id)
            if shift is not None and shift.work_id:
                snap = evaluate_effective_mission_budget_in_uow(
                    ro,
                    shift.work_id,
                    soft_ratio=soft_ratio,
                    inflight_usage=inflight,
                    config=cfg,
                )
                if snap is not None and (snap.soft_wrap_up or snap.exhausted):
                    notices.append(snap.to_notice())
    if budget_guard is not None and actor_id.startswith("agent:"):
        daily = budget_guard.evaluate_daily_pressure(
            normalize_agent_id(actor_id), inflight_usage=inflight, soft_ratio=soft_ratio
        )
        if daily is not None:
            notices.append(daily)
    if not notices:
        return None
    if emit_signal:
        for notice in notices:
            persist_budget_pressure_signal(state, notice)
    if len(notices) == 1:
        return notices[0]
    peak = max(notices, key=_notice_utilization)
    return {
        **peak,
        "all_notices": notices,
    }


__all__ = [
    "SOFT_WRAP_UP_RATIO",
    "MissionBudgetSnapshot",
    "build_shift_budget_notice",
    "collect_work_subtree_ids",
    "evaluate_effective_mission_budget",
    "evaluate_effective_mission_budget_in_uow",
    "evaluate_work_budget_in_uow",
    "format_budget_pressure_md",
    "persist_budget_pressure_signal",
]
