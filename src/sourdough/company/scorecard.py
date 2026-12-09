"""Quantitative per-agent and company scorecard derived from Core SQL tables."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TypedDict, Unpack

from sourdough.company.intelligence.effectiveness import (
    AttributionView,
    CoveragePayload,
    EffectivenessInput,
    RouterAndCacheView,
    StrategicOutputView,
    ThroughputView,
    build_effectiveness_views,
    load_shelf_life_followups,
    read_charter_text_safe,
)
from sourdough.foundation.contracts.repos import RepoStore
from sourdough.foundation.contracts.state import StateStore, UnitOfWork
from sourdough.foundation.contracts.state_models import (
    AgentRecord,
    AgentStatus,
    AuditLogRecord,
    ShiftRecord,
    UsageRecord,
    WorkEntryRecord,
    WorkItemRecord,
)
from sourdough.foundation.contracts.types import Clock, SystemClock, normalize_agent_id
from sourdough.foundation.coverage import BoundedList, CoverageAccumulator
from sourdough.foundation.json_codec import JsonMapping, parse_json_object

_DAY_NS = 24 * 60 * 60 * 1_000_000_000
MAX_SCORECARD_WINDOW_DAYS = 90
_OUTCOME_KEYS = ("exceeded", "met", "missed", "mixed", "pending", "none")
_SHIFTS_QUERY_LIMIT = 5000
_USAGE_QUERY_LIMIT = 5000
_AUDITS_QUERY_LIMIT = 2000
_WORKS_QUERY_LIMIT = 5000
_ENTRIES_QUERY_LIMIT = 5000
_ELICIT_REPLY_LIMIT = 500
_ELICIT_REPLIES_QUERY_LIMIT = 5000


class ScorecardOptions(TypedDict, total=False):
    """Optional scope, window, clock, and repository options for compute_scorecard."""

    agent_id: str | None
    window_days: int
    clock: Clock | None
    repo: RepoStore | None
    default_branch: str


class ShiftMetrics(TypedDict):
    """Shift execution success and no-op summary."""

    shifts_total: int
    shifts_succeeded: int
    shift_success_rate: float | None
    error_counts_by_code: dict[str, int]
    noop_shifts: int
    noop_ratio: float | None


class UsageMetrics(TypedDict):
    """Token consumption, cache efficiency, and API cost summary."""

    total_llm_requests: int
    avg_llm_requests_per_shift: float | None
    total_input_tokens: int
    total_output_tokens: int
    total_cached_tokens: int
    cache_hit_ratio: float | None
    api_cost_minor: int
    direct_work_tokens: int
    all_in_tokens_per_completed_work: float | None


class WorkAndReviewMetrics(TypedDict):
    """Completed work, review quality, and outcome verdict summary."""

    works_completed: int
    first_pass_review_rate: float | None
    avg_review_rounds: float | None
    escalation_rate: float | None
    outcome_verdicts: dict[str, int]
    reviews_completed: int
    changes_requested_rate: float | None
    post_merge_miss_rate: float | None


class ScorecardMetricsRow(ShiftMetrics, UsageMetrics, WorkAndReviewMetrics):
    """Unified execution, usage, audit, work, and elicitation metrics row."""

    policy_denials: int
    thrashing_count: int
    elicitation_turnaround_s: float | None


class AgentScorecardRow(ScorecardMetricsRow):
    """Per-agent scorecard row extending ScorecardMetricsRow with employee identity."""

    agent_id: str
    name: str
    role: str
    status: AgentStatus


class ScorecardPayload(TypedDict):
    """Complete quantitative company or agent scorecard with Effectiveness v2 views."""

    window_days: int
    since_ns: int
    until_ns: int
    scope: str
    coverage: CoveragePayload
    company_totals: ScorecardMetricsRow
    by_agent: list[AgentScorecardRow]
    throughput: ThroughputView
    strategic_output: StrategicOutputView
    attribution: AttributionView
    router_and_cache: RouterAndCacheView


@dataclass(frozen=True, slots=True)
class _ScorecardData:
    agents: Sequence[AgentRecord]
    shifts: Sequence[ShiftRecord]
    usage: Sequence[UsageRecord]
    denied_audits: Sequence[AuditLogRecord]
    works: Sequence[WorkItemRecord]
    entries: Sequence[WorkEntryRecord]
    replies_by_root: Mapping[int, list[WorkEntryRecord]]
    since_ns: int
    until_ns: int
    coverage: CoveragePayload
    followup_hotfix_ns_by_work: Mapping[str, int]


def _ratio(num: int | float, den: int | float) -> float | None:
    return round(float(num) / float(den), 4) if den > 0 else None


def _clean_id(raw: str | None) -> str:
    return normalize_agent_id(raw) if raw else ""


def _load_window_data(
    ro: UnitOfWork, *, target_agent_id: str | None, since_ns: int, until_ns: int
) -> _ScorecardData:
    cov = CoverageAccumulator()
    all_agents = list(ro.agents.list())
    agents = (
        [a for a in all_agents if a.agent_id == target_agent_id]
        if target_agent_id is not None
        else all_agents
    )
    raw_shifts = list(
        ro.scheduler.list_shifts(
            agent_id=target_agent_id,
            since_ns=since_ns,
            limit=_SHIFTS_QUERY_LIMIT,
        )
    )
    cov.observe_bounded_query("shifts", returned=len(raw_shifts), limit=_SHIFTS_QUERY_LIMIT)
    shifts = [s for s in raw_shifts if since_ns <= s.started_at_ns <= until_ns]

    raw_usage = list(
        ro.ledger.list_usage(
            agent_id=target_agent_id,
            since_ns=since_ns,
            limit=_USAGE_QUERY_LIMIT,
        )
    )
    cov.observe_bounded_query("usage", returned=len(raw_usage), limit=_USAGE_QUERY_LIMIT)
    usage = [u for u in raw_usage if since_ns <= u.recorded_at_ns <= until_ns]

    actor_filter = f"agent:{target_agent_id}" if target_agent_id is not None else None
    raw_audits = list(
        ro.audit.list_entries(
            actor_id=actor_filter,
            outcome="denied",
            since_ns=since_ns,
            limit=_AUDITS_QUERY_LIMIT,
        )
    )
    cov.observe_bounded_query("denied_audits", returned=len(raw_audits), limit=_AUDITS_QUERY_LIMIT)
    denied_audits = [a for a in raw_audits if since_ns <= a.occurred_at_ns <= until_ns]

    works = list(ro.collab.list_work_items(limit=_WORKS_QUERY_LIMIT))
    cov.observe_bounded_query("work_items", returned=len(works), limit=_WORKS_QUERY_LIMIT)

    entries = list(
        ro.collab.list_entries_by_kinds(
            (
                "review_feedback",
                "escalation",
                "elicitation",
                "outcome",
                "comment",
                "verification",
                "status_update",
            ),
            limit=_ENTRIES_QUERY_LIMIT,
        )
    )
    cov.observe_bounded_query("work_entries", returned=len(entries), limit=_ENTRIES_QUERY_LIMIT)

    elicit_ids = [
        e.entry_id for e in entries if e.kind == "elicitation" and e.created_at_ns >= since_ns
    ]
    bounded_elicits = BoundedList.from_sequence(elicit_ids, limit=_ELICIT_REPLY_LIMIT)
    cov.observe_bounded_list("elicitation_replies", bounded_elicits)
    replies_by_root: dict[int, list[WorkEntryRecord]] = {}
    if bounded_elicits.items:
        replies = list(ro.collab.list_entry_replies(bounded_elicits.items))
        cov.observe_bounded_query(
            "elicitation_reply_rows", returned=len(replies), limit=_ELICIT_REPLIES_QUERY_LIMIT
        )
        for rep in replies:
            if rep.reply_to_entry_id is not None:
                replies_by_root.setdefault(rep.reply_to_entry_id, []).append(rep)
    followups = load_shelf_life_followups(ro, works, since_ns=since_ns, until_ns=until_ns, cov=cov)
    return _ScorecardData(
        agents=agents,
        shifts=shifts,
        usage=usage,
        denied_audits=denied_audits,
        works=works,
        entries=entries,
        replies_by_root=replies_by_root,
        since_ns=since_ns,
        until_ns=until_ns,
        coverage={
            "status": cov.status,
            "reasons": list(cov.reasons),
            "omitted_counts": cov.omitted_counts,
        },
        followup_hotfix_ns_by_work=followups,
    )


def _compute_shift_metrics(shifts: Sequence[ShiftRecord]) -> ShiftMetrics:
    settled = [s for s in shifts if s.status != "running"]
    succeeded = [s for s in settled if s.status == "succeeded"]
    noop_count = sum(1 for s in settled if s.no_op)
    errors: dict[str, int] = {}
    for s in settled:
        if s.status != "succeeded":
            code = (s.error_code or s.status).strip()
            errors[code] = errors.get(code, 0) + 1
    return {
        "shifts_total": len(settled),
        "shifts_succeeded": len(succeeded),
        "shift_success_rate": _ratio(len(succeeded), len(settled)),
        "error_counts_by_code": dict(sorted(errors.items())),
        "noop_shifts": noop_count,
        "noop_ratio": _ratio(noop_count, len(settled)),
    }


def _compute_usage_metrics(
    usage: Sequence[UsageRecord],
    *,
    work_shift_ids: set[str],
    shifts_total: int,
    works_completed: int,
) -> UsageMetrics:
    total_reqs = sum(u.request_count for u in usage)
    in_tok = sum(u.input_tokens for u in usage)
    out_tok = sum(u.output_tokens for u in usage)
    cached_tok = sum(u.cached_tokens for u in usage)
    api_cost = sum(u.cost_minor or 0 for u in usage if u.billing_mode == "api_usage")
    direct_tok = sum(
        u.input_tokens + u.output_tokens
        for u in usage
        if u.shift_id and u.shift_id in work_shift_ids
    )
    all_tokens = in_tok + out_tok
    return {
        "total_llm_requests": total_reqs,
        "avg_llm_requests_per_shift": _ratio(total_reqs, shifts_total),
        "total_input_tokens": in_tok,
        "total_output_tokens": out_tok,
        "total_cached_tokens": cached_tok,
        "cache_hit_ratio": _ratio(cached_tok, in_tok),
        "api_cost_minor": api_cost,
        "direct_work_tokens": direct_tok,
        "all_in_tokens_per_completed_work": (
            round(all_tokens / works_completed, 1) if works_completed > 0 else None
        ),
    }


def _compute_work_and_review_metrics(
    data: _ScorecardData, *, agent_id: str | None
) -> WorkAndReviewMetrics:
    completed = [
        w
        for w in data.works
        if w.status == "done"
        and (w.completed_at_ns or w.updated_at_ns) >= data.since_ns
        and (w.completed_at_ns or w.updated_at_ns) <= data.until_ns
    ]
    authored = (
        [w for w in completed if _clean_id(w.assignee_id) == agent_id]
        if agent_id is not None
        else completed
    )
    reviewed = (
        [w for w in completed if _clean_id(w.reviewer_id) == agent_id]
        if agent_id is not None
        else [w for w in completed if (w.reviewer_id or "").strip()]
    )

    fb_by_work: dict[str, int] = {}
    esc_works: set[str] = set()
    reviewer_fb_works: dict[str, set[str]] = {}
    for e in data.entries:
        if e.kind == "review_feedback":
            fb_by_work[e.work_id] = fb_by_work.get(e.work_id, 0) + 1
            reviewer_fb_works.setdefault(e.work_id, set()).add(_clean_id(e.author_id))
        elif e.kind == "escalation":
            esc_works.add(e.work_id)
            meta = parse_json_object(e.meta_json)
            if "review_round" in meta or meta.get("reason") in {
                "review_round_exceeded",
                "repeated_review_feedback",
            }:
                fb_by_work[e.work_id] = fb_by_work.get(e.work_id, 0) + 1
                reviewer_fb_works.setdefault(e.work_id, set()).add(_clean_id(e.author_id))

    first_pass = sum(1 for w in authored if fb_by_work.get(w.work_id, 0) == 0)
    total_rounds = sum(fb_by_work.get(w.work_id, 0) for w in authored)
    escalated = sum(1 for w in authored if w.work_id in esc_works)
    verdicts = dict.fromkeys(_OUTCOME_KEYS, 0)
    for w in authored:
        key = w.outcome_status if w.outcome_status in verdicts else "none"
        verdicts[key] += 1

    changes_req = sum(
        1
        for w in reviewed
        if (
            agent_id in reviewer_fb_works.get(w.work_id, set())
            if agent_id is not None
            else fb_by_work.get(w.work_id, 0) > 0
        )
    )
    post_merge_miss = sum(1 for w in reviewed if w.outcome_status in {"missed", "mixed"})
    return {
        "works_completed": len(authored),
        "first_pass_review_rate": _ratio(first_pass, len(authored)),
        "avg_review_rounds": _ratio(total_rounds, len(authored)),
        "escalation_rate": _ratio(escalated, len(authored)),
        "outcome_verdicts": verdicts,
        "reviews_completed": len(reviewed),
        "changes_requested_rate": _ratio(changes_req, len(reviewed)),
        "post_merge_miss_rate": _ratio(post_merge_miss, len(reviewed)),
    }


def _compute_elicitation_turnaround_s(
    data: _ScorecardData, *, agent_id: str | None
) -> float | None:
    durations_s: list[float] = []
    for e in data.entries:
        if e.kind != "elicitation" or e.created_at_ns < data.since_ns:
            continue
        meta = parse_json_object(e.meta_json)
        target = _clean_id(str(meta.get("target_id") or ""))
        if agent_id is not None and target != agent_id:
            continue
        replies = data.replies_by_root.get(e.entry_id) or []
        matching = [r for r in replies if not target or _clean_id(r.author_id) == target] or replies
        if not matching:
            continue
        earliest = min(r.created_at_ns for r in matching)
        if earliest >= e.created_at_ns:
            durations_s.append((earliest - e.created_at_ns) / 1_000_000_000)
    if not durations_s:
        return None
    return round(sum(durations_s) / len(durations_s), 2)


def _compute_audit_metrics(
    audits: Sequence[AuditLogRecord], *, agent_id: str | None
) -> tuple[int, int]:
    rows = (
        [a for a in audits if _clean_id(a.actor_id) == agent_id]
        if agent_id is not None
        else list(audits)
    )
    thrashing = sum(1 for a in rows if a.reason_code == "thrashing_detected")
    return len(rows) - thrashing, thrashing


def _build_metrics_row(data: _ScorecardData, *, agent_id: str | None) -> ScorecardMetricsRow:
    shifts = [s for s in data.shifts if agent_id is None or s.agent_id == agent_id]
    usage = [u for u in data.usage if agent_id is None or _clean_id(u.agent_id) == agent_id]
    work_shift_ids = {s.shift_id for s in shifts if s.work_id}
    shift_m = _compute_shift_metrics(shifts)
    work_m = _compute_work_and_review_metrics(data, agent_id=agent_id)
    usage_m = _compute_usage_metrics(
        usage,
        work_shift_ids=work_shift_ids,
        shifts_total=shift_m["shifts_total"],
        works_completed=work_m["works_completed"],
    )
    policy_denials, thrashing_count = _compute_audit_metrics(data.denied_audits, agent_id=agent_id)
    return {
        **shift_m,
        **usage_m,
        **work_m,
        "policy_denials": policy_denials,
        "thrashing_count": thrashing_count,
        "elicitation_turnaround_s": _compute_elicitation_turnaround_s(data, agent_id=agent_id),
    }


def _build_agent_metrics_row(data: _ScorecardData, *, agent: AgentRecord) -> AgentScorecardRow:
    base = _build_metrics_row(data, agent_id=agent.agent_id)
    return {
        **base,
        "agent_id": agent.agent_id,
        "name": agent.name,
        "role": agent.role,
        "status": agent.status,
    }


def compute_scorecard(
    state: StateStore,
    **opts: Unpack[ScorecardOptions],
) -> ScorecardPayload:
    """Compute bounded quantitative scorecard + Effectiveness v2 views strictly from SQL tables."""
    agent_id = opts.get("agent_id")
    window_days = opts.get("window_days", 7)
    clock = opts.get("clock")
    repo = opts.get("repo")
    default_branch = opts.get("default_branch", "main")
    days = max(1, min(int(window_days), MAX_SCORECARD_WINDOW_DAYS))
    until_ns = (clock or SystemClock()).now_ns()
    since_ns = max(0, until_ns - days * _DAY_NS)
    target = normalize_agent_id(agent_id) if agent_id and agent_id.strip() else None
    with state.begin_read() as ro:
        data = _load_window_data(ro, target_agent_id=target, since_ns=since_ns, until_ns=until_ns)
    by_agent = [_build_agent_metrics_row(data, agent=ag) for ag in data.agents]
    company_totals: ScorecardMetricsRow = (
        by_agent[0]
        if (target is not None and by_agent)
        else _build_metrics_row(data, agent_id=None)
    )
    eff_views = build_effectiveness_views(
        EffectivenessInput(
            shifts=data.shifts,
            usage=data.usage,
            denied_audits=data.denied_audits,
            works=data.works,
            entries=data.entries,
            since_ns=since_ns,
            until_ns=until_ns,
            coverage=data.coverage,
            followup_hotfix_ns_by_work=data.followup_hotfix_ns_by_work,
            charter_text=read_charter_text_safe(repo, default_branch=default_branch),
            target_agent_id=target,
        )
    )
    return {
        "window_days": days,
        "since_ns": since_ns,
        "until_ns": until_ns,
        "scope": f"agent:{target}" if target else "company",
        "coverage": data.coverage,
        "company_totals": company_totals,
        "by_agent": by_agent,
        **eff_views,
    }


def _fmt_pct(val: object) -> str:
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return f"{round(float(val) * 100)}%"
    return "n/a"


def format_scorecard_pulse(row: JsonMapping, *, window_days: int = 7) -> str:
    """Format a compact 2-line quantitative self-scorecard summary for Dreaming/Pulse."""
    succ = row.get("shift_success_rate")
    cache = row.get("cache_hit_ratio")
    fpr = row.get("first_pass_review_rate")
    noop = row.get("noop_ratio")
    line1 = (
        f"- 7d execution ({window_days}d): shifts={row.get('shifts_total', 0)} "
        f"(success={_fmt_pct(succ)}, noop={_fmt_pct(noop)}), "
        f"cache_hit={_fmt_pct(cache)}, avg_llm_reqs={row.get('avg_llm_requests_per_shift') or 0}"
    )
    line2 = (
        f"- 7d quality & safety: works_done={row.get('works_completed', 0)} "
        f"(first_pass={_fmt_pct(fpr)}, avg_rounds={row.get('avg_review_rounds') or 0}), "
        f"policy_denials={row.get('policy_denials', 0)}, "
        f"thrashing={row.get('thrashing_count', 0)}"
    )
    return f"{line1}\n{line2}"


__all__ = [
    "MAX_SCORECARD_WINDOW_DAYS",
    "AgentScorecardRow",
    "ScorecardMetricsRow",
    "ScorecardOptions",
    "ScorecardPayload",
    "compute_scorecard",
    "format_scorecard_pulse",
]
