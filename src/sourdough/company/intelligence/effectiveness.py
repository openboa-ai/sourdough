"""Company Effectiveness v2 ($0 pure-SQL views upgrading company.scorecard)."""

from __future__ import annotations

import re
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TypedDict

from sourdough.foundation.contracts.repos import RepoStore
from sourdough.foundation.contracts.state import UnitOfWork
from sourdough.foundation.contracts.state_models import (
    AuditLogRecord,
    ShiftRecord,
    UsageRecord,
    WorkEntryRecord,
    WorkItemRecord,
)
from sourdough.foundation.contracts.types import is_board_principal, normalize_agent_id
from sourdough.foundation.coverage import BoundedList, CoverageAccumulator, CoverageStatus
from sourdough.foundation.errors import NotFoundError, SourdoughError
from sourdough.foundation.json_codec import parse_json_object

_DAY_NS = 24 * 60 * 60 * 1_000_000_000
_OUTCOME_KEYS: tuple[str, ...] = ("exceeded", "met", "missed", "mixed", "pending", "none")
COMPANY_INTENTS: tuple[str, ...] = (
    "core_value_delivery",
    "research_and_experimentation",
    "quality_and_verification",
    "ops_and_maintenance",
    "org_and_tooling",
    "incident_recovery",
    "governance_and_compliance",
    "noise_or_thrash",
)
_SHELF_LIFE_RELATION_LIMIT = 500
_WORD_RE = re.compile(r"[a-z]{4,}")
_STOPWORDS = frozenset(
    {
        "this",
        "that",
        "with",
        "from",
        "have",
        "will",
        "must",
        "should",
        "company",
        "charter",
        "work",
        "agent",
        "agents",
        "board",
        "sourdough",
        "their",
        "about",
        "into",
        "over",
        "under",
        "when",
        "where",
        "only",
    }
)
_HOTFIX_RE = re.compile(r"\b(?:hotfix|rollback|revert|regression|broken|remediat)")
_INTENT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "incident_recovery",
        re.compile(r"\b(?:incident|outage|hotfix|rollback|recover|remediat|alert|friction)"),
    ),
    (
        "governance_and_compliance",
        re.compile(r"\b(?:polic(?:y|ies)|audit|compliance|charter|approval|governance|readiness)"),
    ),
    (
        "quality_and_verification",
        re.compile(
            r"\b(?:tests?|testing|tested|verif(?:y|ied|ication|ying)|"
            r"validat(?:e|ed|es|ing|ion)|oracles?|review(?:s|ed|ing)?|benchmark(?:s|ed|ing)?|"
            r"eval(?:s|uat\w*)?|lint\w*|qa)\b"
        ),
    ),
    (
        "research_and_experimentation",
        re.compile(
            r"\b(?:research|experiment|prototype|explor(?:e|ed|ing|ation)|"
            r"spike|analy(?:sis|ze|se|zing|sing)|investigat)"
        ),
    ),
    (
        "org_and_tooling",
        re.compile(
            r"\b(?:skill|memory|desk|tooling|template|onboard|hir(?:e|ed|ing)|refactor|ci\b)"
        ),
    ),
    (
        "ops_and_maintenance",
        re.compile(
            r"\b(?:ops\b|maintenance|cleanup|reconcil|budget|monitor|"
            r"sync(?:ed|ing|s)?\b|migrat(?:e|ed|es|ing|ion))"
        ),
    ),
)


class CoveragePayload(TypedDict):
    """Typed epistemic coverage summary emitted alongside scorecard & attribution views."""

    status: CoverageStatus
    reasons: list[str]
    omitted_counts: dict[str, int]


class ThroughputView(TypedDict):
    """Throughput, autonomy, and deliverable shelf-life metrics."""

    cycle_time_p50_s: float | None
    cycle_time_p90_s: float | None
    autonomy_ratio: float | None
    board_elicitations: int
    verified_outcomes: int
    cost_per_verified_outcome_minor: float | None
    deliverable_shelf_life_days: float | None


class IntentBucket(TypedDict):
    """Aggregated shift count, share, tokens, and API cost for one strategic intent."""

    count: int
    share: float
    tokens: int
    api_cost_minor: int


class StrategicOutputView(TypedDict):
    """Intent distribution, noise ratio, and charter alignment note."""

    by_intent: dict[str, IntentBucket]
    noise_ratio: float
    charter_alignment_note: str


class DailySpendRow(TypedDict):
    """Per-day API cost and token total."""

    day: str
    api_cost_minor: int
    tokens_total: int


class InitiativeAttributionRow(TypedDict):
    """Deduplicated initiative subtree spend and completion rollup."""

    work_id: str
    title: str
    unique_shift_count: int
    tokens_total: int
    api_cost_minor: int
    outcome_status: str
    children_done: int
    children_total: int


class AttributionView(TypedDict):
    """Daily spend, initiative rollups, outcome attribution, and coverage."""

    daily_cash_spend_minor: int
    daily_spend_by_day: list[DailySpendRow]
    initiatives: list[InitiativeAttributionRow]
    outcome_attribution: dict[str, dict[str, int]]
    coverage: CoveragePayload


class RouterReasonBucket(TypedDict):
    """Usage and cache-hit totals grouped by model router_reason."""

    records: int
    requests: int
    input_tokens: int
    output_tokens: int
    cached_tokens: int
    api_cost_minor: int
    cache_hit_ratio: float | None


class RouterAndCacheView(TypedDict):
    """Prompt-cache efficiency and router-reason breakdown."""

    cache_hit_ratio: float | None
    total_cached_tokens: int
    total_input_tokens: int
    by_router_reason: dict[str, RouterReasonBucket]


class EffectivenessViews(TypedDict):
    """All four pure-SQL ($0) Effectiveness v2 views."""

    throughput: ThroughputView
    strategic_output: StrategicOutputView
    attribution: AttributionView
    router_and_cache: RouterAndCacheView


@dataclass(frozen=True, slots=True)
class EffectivenessInput:
    """Windowed authoritative records already observed by CoverageAccumulator."""

    shifts: Sequence[ShiftRecord]
    usage: Sequence[UsageRecord]
    denied_audits: Sequence[AuditLogRecord]
    works: Sequence[WorkItemRecord]
    entries: Sequence[WorkEntryRecord]
    since_ns: int
    until_ns: int
    coverage: CoveragePayload
    followup_hotfix_ns_by_work: Mapping[str, int]
    charter_text: str | None = None
    target_agent_id: str | None = None


def _ratio(num: int | float, den: int | float) -> float | None:
    return round(float(num) / float(den), 4) if den > 0 else None


def _percentile(sorted_vals: Sequence[float], q: float) -> float | None:
    if not sorted_vals:
        return None
    if len(sorted_vals) == 1:
        return round(sorted_vals[0], 2)
    pos = q * (len(sorted_vals) - 1)
    lo = int(pos)
    hi = min(lo + 1, len(sorted_vals) - 1)
    frac = pos - lo
    val = sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * frac
    return round(val, 2)


def load_shelf_life_followups(
    ro: UnitOfWork,
    works: Sequence[WorkItemRecord],
    *,
    since_ns: int,
    until_ns: int,
    cov: CoverageAccumulator,
) -> dict[str, int]:
    """Find earliest hotfix/rollback follow-up timestamps for completed works in window."""
    by_id = {w.work_id: w for w in works}
    completed_ids = [
        w.work_id
        for w in works
        if w.status == "done" and since_ns <= (w.completed_at_ns or w.updated_at_ns) <= until_ns
    ]
    bounded = BoundedList.from_sequence(completed_ids, limit=_SHELF_LIFE_RELATION_LIMIT)
    cov.observe_bounded_list("shelf_life_followups", bounded)
    hotfix_at: dict[str, int] = {}
    for wid in bounded.items:
        _, incoming = ro.collab.list_relations(wid, relation_kind="follows_up")
        for edge in incoming:
            follower = by_id.get(edge.source_work_id)
            if follower is None:
                continue
            text = f"{follower.title} {follower.description}".lower()
            if _HOTFIX_RE.search(text):
                prev = hotfix_at.get(wid)
                if prev is None or follower.created_at_ns < prev:
                    hotfix_at[wid] = follower.created_at_ns
    return hotfix_at


def read_charter_text_safe(repo: RepoStore | None, *, default_branch: str) -> str | None:
    """Safely read CHARTER.md from RepoStore for deterministic strategic alignment hints."""
    if repo is None:
        return None
    try:
        return repo.read_file("CHARTER.md", ref=default_branch).decode("utf-8")
    except NotFoundError, FileNotFoundError, SourdoughError, OSError, UnicodeDecodeError:
        return None


def _is_board_elicitation(entry: WorkEntryRecord) -> bool:
    if entry.kind != "elicitation":
        return False
    meta = parse_json_object(entry.meta_json)
    target = str(meta.get("target_id") or "").strip()
    if not target:
        return entry.author_id.startswith("agent:")
    return is_board_principal(target)


def _matches_target_agent(raw_id: str | None, target_agent_id: str | None) -> bool:
    if target_agent_id is None:
        return True
    return raw_id is not None and bool(raw_id) and normalize_agent_id(raw_id) == target_agent_id


def _find_missed_outcome_ts(
    entries: Sequence[WorkEntryRecord], *, work_id: str, done_ts: int
) -> int:
    missed_ts: int | None = None
    fallback_ts: int | None = None
    for e in entries:
        if e.kind != "outcome" or e.work_id != work_id or e.created_at_ns < done_ts:
            continue
        if fallback_ts is None or e.created_at_ns < fallback_ts:
            fallback_ts = e.created_at_ns
        meta = parse_json_object(e.meta_json)
        if (meta.get("verdict") == "missed" or meta.get("outcome_status") == "missed") and (
            missed_ts is None or e.created_at_ns < missed_ts
        ):
            missed_ts = e.created_at_ns
    if missed_ts is not None:
        return missed_ts
    return fallback_ts if fallback_ts is not None else done_ts


def _compute_throughput(inp: EffectivenessInput) -> ThroughputView:
    completed = [
        w
        for w in inp.works
        if w.status == "done"
        and inp.since_ns <= (w.completed_at_ns or w.updated_at_ns) <= inp.until_ns
        and _matches_target_agent(w.assignee_id, inp.target_agent_id)
    ]
    cycle_times = sorted(
        ((w.completed_at_ns or w.updated_at_ns) - w.created_at_ns) / 1_000_000_000
        for w in completed
        if (w.completed_at_ns or w.updated_at_ns) >= w.created_at_ns
    )
    succeeded_shifts = sum(1 for s in inp.shifts if s.status == "succeeded")
    board_elicits = sum(
        1
        for e in inp.entries
        if inp.since_ns <= e.created_at_ns <= inp.until_ns
        and _is_board_elicitation(e)
        and _matches_target_agent(e.author_id, inp.target_agent_id)
    )
    autonomy: float | None
    if board_elicits > 0:
        autonomy = round(succeeded_shifts / board_elicits, 4)
    elif succeeded_shifts > 0:
        autonomy = float(succeeded_shifts)
    else:
        autonomy = None

    verified_outcomes = sum(1 for w in completed if w.outcome_status in {"met", "exceeded"})
    total_api_cost = sum(u.cost_minor or 0 for u in inp.usage if u.billing_mode == "api_usage")
    cost_per_verified = (
        round(total_api_cost / verified_outcomes, 2) if verified_outcomes > 0 else None
    )

    survival_days: list[float] = []
    for w in completed:
        done_ts = w.completed_at_ns or w.updated_at_ns
        end_ts = inp.until_ns
        if w.outcome_status == "missed":
            end_ts = _find_missed_outcome_ts(inp.entries, work_id=w.work_id, done_ts=done_ts)
        hotfix_ts = inp.followup_hotfix_ns_by_work.get(w.work_id)
        if hotfix_ts is not None and hotfix_ts < end_ts:
            end_ts = hotfix_ts
        survival_days.append(max(0.0, (end_ts - done_ts) / _DAY_NS))
    survival_days.sort()

    return {
        "cycle_time_p50_s": _percentile(cycle_times, 0.50),
        "cycle_time_p90_s": _percentile(cycle_times, 0.90),
        "autonomy_ratio": autonomy,
        "board_elicitations": board_elicits,
        "verified_outcomes": verified_outcomes,
        "cost_per_verified_outcome_minor": cost_per_verified,
        "deliverable_shelf_life_days": _percentile(survival_days, 0.50),
    }


def _classify_shift_intent(
    shift: ShiftRecord,
    work: WorkItemRecord | None,
    thrashing_shift_ids: set[str],
) -> str:
    if (
        shift.no_op
        or shift.shift_id in thrashing_shift_ids
        or shift.status in {"failed", "timed_out", "cancelled"}
    ):
        return "noise_or_thrash"
    if shift.session_scope == "consolidation":
        return "org_and_tooling"
    haystack = f"{work.title} {work.description}".lower() if work is not None else ""
    for intent, pattern in _INTENT_PATTERNS:
        if pattern.search(haystack):
            return intent
    return "core_value_delivery"


def _charter_alignment_note(
    charter_text: str | None,
    completed_works: Sequence[WorkItemRecord],
    by_intent: Mapping[str, IntentBucket],
) -> str:
    core_share = float(by_intent["core_value_delivery"]["share"]) + float(
        by_intent["research_and_experimentation"]["share"]
    )
    noise_share = float(by_intent["noise_or_thrash"]["share"])
    if not charter_text or not charter_text.strip():
        return (
            f"Core + research share={round(core_share * 100)}%, "
            f"noise={round(noise_share * 100)}% (CHARTER.md unavailable)."
        )
    charter_terms = {w for w in _WORD_RE.findall(charter_text.lower()) if w not in _STOPWORDS}
    if not completed_works or not charter_terms:
        return (
            f"Core + research share={round(core_share * 100)}%, noise={round(noise_share * 100)}%."
        )
    matched = sum(
        1
        for w in completed_works
        if charter_terms.intersection(_WORD_RE.findall(f"{w.title} {w.description}".lower()))
    )
    return (
        f"Core + research share={round(core_share * 100)}%, noise={round(noise_share * 100)}%; "
        f"{matched}/{len(completed_works)} completed deliverable(s) align with CHARTER.md terms."
    )


def _compute_strategic_output(
    inp: EffectivenessInput, usage_by_shift: Mapping[str, list[UsageRecord]]
) -> StrategicOutputView:
    work_by_id = {w.work_id: w for w in inp.works}
    thrashing_ids = {
        a.shift_id
        for a in inp.denied_audits
        if a.shift_id and a.reason_code == "thrashing_detected"
    }
    settled = [s for s in inp.shifts if s.status != "running"]
    buckets: dict[str, IntentBucket] = {
        intent: {"count": 0, "share": 0.0, "tokens": 0, "api_cost_minor": 0}
        for intent in COMPANY_INTENTS
    }
    for sh in settled:
        intent = _classify_shift_intent(
            sh, work_by_id.get(sh.work_id) if sh.work_id else None, thrashing_ids
        )
        b = buckets[intent]
        b["count"] += 1
        for u in usage_by_shift.get(sh.shift_id, ()):
            b["tokens"] += u.input_tokens + u.output_tokens
            if u.billing_mode == "api_usage":
                b["api_cost_minor"] += u.cost_minor or 0
    total = len(settled)
    if total > 0:
        for b in buckets.values():
            b["share"] = round(b["count"] / total, 4)
    completed = [
        w
        for w in inp.works
        if w.status == "done"
        and inp.since_ns <= (w.completed_at_ns or w.updated_at_ns) <= inp.until_ns
        and _matches_target_agent(w.assignee_id, inp.target_agent_id)
    ]
    return {
        "by_intent": buckets,
        "noise_ratio": buckets["noise_or_thrash"]["share"],
        "charter_alignment_note": _charter_alignment_note(inp.charter_text, completed, buckets),
    }


def _collect_subtree_ids(root_id: str, children_by_parent: Mapping[str, list[str]]) -> set[str]:
    seen: set[str] = {root_id}
    queue: deque[str] = deque([root_id])
    while queue:
        cur = queue.popleft()
        for child_id in children_by_parent.get(cur, ()):
            if child_id not in seen:
                seen.add(child_id)
                queue.append(child_id)
    return seen


def _sum_unique_shift_usage(
    shift_ids: set[str], usage_by_shift: Mapping[str, list[UsageRecord]]
) -> tuple[int, int]:
    tokens = 0
    cost = 0
    for sid in shift_ids:
        for u in usage_by_shift.get(sid, ()):
            tokens += u.input_tokens + u.output_tokens
            if u.billing_mode == "api_usage":
                cost += u.cost_minor or 0
    return tokens, cost


def _compute_daily_spend(usage: Sequence[UsageRecord]) -> tuple[int, list[DailySpendRow]]:
    daily_cash = 0
    by_day: dict[str, dict[str, int]] = {}
    for u in usage:
        day_str = datetime.fromtimestamp(u.recorded_at_ns / 1_000_000_000, tz=UTC).strftime(
            "%Y-%m-%d"
        )
        day_row = by_day.setdefault(day_str, {"api_cost_minor": 0, "tokens_total": 0})
        day_row["tokens_total"] += u.input_tokens + u.output_tokens
        if u.billing_mode == "api_usage":
            cost = u.cost_minor or 0
            daily_cash += cost
            day_row["api_cost_minor"] += cost
    rows: list[DailySpendRow] = [
        {
            "day": day,
            "api_cost_minor": vals["api_cost_minor"],
            "tokens_total": vals["tokens_total"],
        }
        for day, vals in sorted(by_day.items())
    ]
    return daily_cash, rows


def _build_initiative_attribution(
    inp: EffectivenessInput,
    work_to_shifts: Mapping[str, set[str]],
    usage_by_shift: Mapping[str, list[UsageRecord]],
) -> list[InitiativeAttributionRow]:
    work_by_id = {w.work_id: w for w in inp.works}
    children_by_parent: dict[str, list[str]] = {}
    for w in inp.works:
        if w.parent_id:
            children_by_parent.setdefault(w.parent_id, []).append(w.work_id)
    roots = [
        w
        for w in inp.works
        if w.kind == "initiative" or (w.parent_id is None and w.work_id in children_by_parent)
    ]
    initiatives: list[InitiativeAttributionRow] = []
    for root in roots:
        subtree = _collect_subtree_ids(root.work_id, children_by_parent)
        unique_sids: set[str] = set()
        touched = inp.since_ns <= root.updated_at_ns <= inp.until_ns and _matches_target_agent(
            root.assignee_id, inp.target_agent_id
        )
        for wid in subtree:
            unique_sids.update(work_to_shifts.get(wid, ()))
            item = work_by_id.get(wid)
            if (
                item is not None
                and inp.since_ns <= item.updated_at_ns <= inp.until_ns
                and _matches_target_agent(item.assignee_id, inp.target_agent_id)
            ):
                touched = True
        if not unique_sids and not touched:
            continue
        tok_total, cost_total = _sum_unique_shift_usage(unique_sids, usage_by_shift)
        descendants = [wid for wid in subtree if wid != root.work_id]
        children_done = sum(
            1 for wid in descendants if work_by_id.get(wid) and work_by_id[wid].status == "done"
        )
        initiatives.append(
            {
                "work_id": root.work_id,
                "title": root.title,
                "unique_shift_count": len(unique_sids),
                "tokens_total": tok_total,
                "api_cost_minor": cost_total,
                "outcome_status": root.outcome_status,
                "children_done": children_done,
                "children_total": len(descendants),
            }
        )
    initiatives.sort(
        key=lambda r: (-int(r["api_cost_minor"]), -int(r["tokens_total"]), r["work_id"])
    )
    return initiatives


def _build_outcome_attribution(
    inp: EffectivenessInput,
    work_to_shifts: Mapping[str, set[str]],
    usage_by_shift: Mapping[str, list[UsageRecord]],
) -> dict[str, dict[str, int]]:
    outcome_works: dict[str, list[WorkItemRecord]] = {k: [] for k in _OUTCOME_KEYS}
    for w in inp.works:
        if not _matches_target_agent(w.assignee_id, inp.target_agent_id):
            continue
        in_win = (
            inp.since_ns <= (w.completed_at_ns or w.updated_at_ns) <= inp.until_ns
            or w.work_id in work_to_shifts
        )
        if not in_win:
            continue
        key: str = w.outcome_status if w.outcome_status in outcome_works else "none"
        outcome_works[key].append(w)
    out: dict[str, dict[str, int]] = {}
    for key in _OUTCOME_KEYS:
        bucket_shifts: set[str] = set()
        for w in outcome_works[key]:
            bucket_shifts.update(work_to_shifts.get(w.work_id, ()))
        toks, cost = _sum_unique_shift_usage(bucket_shifts, usage_by_shift)
        out[key] = {
            "work_count": len(outcome_works[key]),
            "unique_shift_count": len(bucket_shifts),
            "tokens_total": toks,
            "api_cost_minor": cost,
        }
    return out


def _compute_attribution(
    inp: EffectivenessInput, usage_by_shift: Mapping[str, list[UsageRecord]]
) -> AttributionView:
    daily_cash, daily_by_day = _compute_daily_spend(inp.usage)
    known_window_shifts = {s.shift_id for s in inp.shifts} | set(usage_by_shift.keys())
    work_to_shifts: dict[str, set[str]] = {}
    for s in inp.shifts:
        if s.work_id:
            work_to_shifts.setdefault(s.work_id, set()).add(s.shift_id)
    for e in inp.entries:
        if e.shift_id and e.shift_id in known_window_shifts:
            work_to_shifts.setdefault(e.work_id, set()).add(e.shift_id)
    cov_copy: CoveragePayload = {
        "status": inp.coverage["status"],
        "reasons": list(inp.coverage["reasons"]),
        "omitted_counts": dict(inp.coverage["omitted_counts"]),
    }
    return {
        "daily_cash_spend_minor": daily_cash,
        "daily_spend_by_day": daily_by_day,
        "initiatives": _build_initiative_attribution(inp, work_to_shifts, usage_by_shift),
        "outcome_attribution": _build_outcome_attribution(inp, work_to_shifts, usage_by_shift),
        "coverage": cov_copy,
    }


def _compute_router_and_cache(usage: Sequence[UsageRecord]) -> RouterAndCacheView:
    total_in = sum(u.input_tokens for u in usage)
    total_cached = sum(u.cached_tokens for u in usage)
    grouped: dict[str, RouterReasonBucket] = {}
    for u in usage:
        reason = (u.router_reason or "").strip() or "default"
        row = grouped.setdefault(
            reason,
            {
                "records": 0,
                "requests": 0,
                "input_tokens": 0,
                "output_tokens": 0,
                "cached_tokens": 0,
                "api_cost_minor": 0,
                "cache_hit_ratio": None,
            },
        )
        row["records"] += 1
        row["requests"] += u.request_count
        row["input_tokens"] += u.input_tokens
        row["output_tokens"] += u.output_tokens
        row["cached_tokens"] += u.cached_tokens
        if u.billing_mode == "api_usage":
            row["api_cost_minor"] += u.cost_minor or 0
    for row in grouped.values():
        row["cache_hit_ratio"] = _ratio(row["cached_tokens"], row["input_tokens"])
    return {
        "cache_hit_ratio": _ratio(total_cached, total_in),
        "total_cached_tokens": total_cached,
        "total_input_tokens": total_in,
        "by_router_reason": dict(sorted(grouped.items())),
    }


def build_effectiveness_views(inp: EffectivenessInput) -> EffectivenessViews:
    """Compute all 4 pure-SQL ($0) Effectiveness v2 views from observed window records."""
    usage_by_shift: dict[str, list[UsageRecord]] = {}
    for u in inp.usage:
        if u.shift_id:
            usage_by_shift.setdefault(u.shift_id, []).append(u)
    return {
        "throughput": _compute_throughput(inp),
        "strategic_output": _compute_strategic_output(inp, usage_by_shift),
        "attribution": _compute_attribution(inp, usage_by_shift),
        "router_and_cache": _compute_router_and_cache(inp.usage),
    }


__all__ = [
    "COMPANY_INTENTS",
    "AttributionView",
    "CoveragePayload",
    "DailySpendRow",
    "EffectivenessInput",
    "EffectivenessViews",
    "InitiativeAttributionRow",
    "IntentBucket",
    "RouterAndCacheView",
    "RouterReasonBucket",
    "StrategicOutputView",
    "ThroughputView",
    "build_effectiveness_views",
    "load_shelf_life_followups",
    "read_charter_text_safe",
]
