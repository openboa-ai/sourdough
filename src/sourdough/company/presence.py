"""L4 priority-ordered 10-condition `Presence`, `$0`-LLM `Briefing`, and honest vital signs."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING, Final

from pydantic import BaseModel, ConfigDict, Field, StrictInt, TypeAdapter
from pydantic import ValidationError as PydanticValidationError

from sourdough.foundation.clock import (
    Clock,
    format_utc,
    normalize_utc_str,
    utc_date_str,
    utc_month_start_str,
)
from sourdough.foundation.errors import ValidationError
from sourdough.platform.sovereignty import get_company, get_member, update_member_last_visited
from sourdough.security.budget import get_budget_window

if TYPE_CHECKING:
    from sourdough.foundation.types import PresenceState
    from sourdough.platform.db.runtime import SqlReadHandle, SqlWriteHandle

_PRESENCE_QUERY_LIMIT = 200
_DEFAULT_BRIEFING_LOOKBACK_DAYS = 7


class _MergeReceiptCodec(BaseModel):
    model_config = ConfigDict(extra="allow", frozen=True)
    checks_executed: StrictInt = 0
    checks_passed: StrictInt = 0
    artifact_refs: list[object] = Field(default_factory=list)


class _AgentBudgetPolicyCodec(BaseModel):
    model_config = ConfigDict(extra="allow", frozen=True)
    daily_operating_budget_micros: StrictInt | None = None
    daily_financial_limit_micros: StrictInt | None = None


_MERGE_RECEIPT_ADAPTER: Final[TypeAdapter[_MergeReceiptCodec]] = TypeAdapter(_MergeReceiptCodec)
_AGENT_BUDGET_POLICY_ADAPTER: Final[TypeAdapter[_AgentBudgetPolicyCodec]] = TypeAdapter(
    _AgentBudgetPolicyCodec
)
_EVIDENCE_REFS_ADAPTER: Final[TypeAdapter[list[object]]] = TypeAdapter(list[object])


def _parse_agent_budget_policy(raw: object) -> _AgentBudgetPolicyCodec:
    if raw is None:
        return _AgentBudgetPolicyCodec()
    text = str(raw).strip()
    if not text:
        return _AgentBudgetPolicyCodec()
    try:
        return _AGENT_BUDGET_POLICY_ADAPTER.validate_json(text)
    except PydanticValidationError:
        return _AgentBudgetPolicyCodec()


def _canonicalize_utc_input(raw: str, *, field_name: str) -> str:
    try:
        return normalize_utc_str(raw)
    except ValueError as exc:
        raise ValidationError(
            "invalid_timestamp",
            f"{field_name} must be a valid RFC 3339 timestamp with timezone offset.",
        ) from exc


def _parse_merge_receipt(raw: object) -> _MergeReceiptCodec:
    if raw is None:
        return _MergeReceiptCodec()
    text = str(raw).strip()
    if not text:
        return _MergeReceiptCodec()
    try:
        return _MERGE_RECEIPT_ADAPTER.validate_json(text)
    except PydanticValidationError:
        return _MergeReceiptCodec()


def _parse_evidence_refs(raw: object) -> list[object]:
    if raw is None:
        return []
    text = str(raw).strip()
    if not text:
        return []
    try:
        return _EVIDENCE_REFS_ADAPTER.validate_json(text)
    except PydanticValidationError:
        return []


@dataclass(frozen=True, slots=True)
class PresenceSnapshot:
    """Authoritative priority-ordered 3-state Presence (`Waiting on you > Working > Quiet`)."""

    presence: PresenceState
    reasons: tuple[str, ...]
    sovereign_queue: tuple[dict[str, object], ...]
    working_sessions_count: int
    pending_fulfillments_count: int
    queue_truncated: bool = False


def _collect_waiting_reasons_and_queue(
    handle: SqlReadHandle | SqlWriteHandle,
    *,
    month_str: str,
    month_prefix: str,
) -> tuple[list[str], list[dict[str, object]], bool]:
    company = get_company(handle)
    reasons: list[str] = []
    queue: list[dict[str, object]] = []
    truncated = False

    # 1. Pending proposals
    prop_page = handle.fetch_bounded(
        "SELECT proposal_id, task_id, stop_kind, action_kind, required_role, summary, expires_at "
        "FROM proposals WHERE status = 'pending' ORDER BY created_at ASC;",
        max_rows=_PRESENCE_QUERY_LIMIT,
    )
    truncated = truncated or prop_page.has_more
    for row in prop_page.items:
        reasons.append("pending_proposals")
        queue.append(
            {
                "kind": "proposal",
                "id": str(row["proposal_id"]),
                "task_id": str(row["task_id"]),
                "stop_kind": str(row["stop_kind"]),
                "action_kind": str(row["action_kind"]),
                "required_role": str(row["required_role"]),
                "summary": str(row["summary"]),
                "expires_at": str(row["expires_at"]),
            },
        )

    # 2. Manual Company Pause
    if company.paused:
        reasons.append("company_paused")
        queue.append(
            {"kind": "company_paused", "id": company.company_id, "summary": "Company is paused."},
        )

    # 3. Current-month operating budget exhausted
    if company.policy.monthly_budget_micros is not None:
        m_win = get_budget_window(
            handle,
            period_kind="monthly",
            window_date=month_str,
            scope_kind="operating",
            scope_ref="",
        )
        if m_win.spent_micros >= company.policy.monthly_budget_micros:
            reasons.append("monthly_budget_exhausted")
            queue.append(
                {
                    "kind": "monthly_budget_exhausted",
                    "id": month_prefix,
                    "summary": f"Monthly operating budget reached ({m_win.spent_micros} micros).",
                },
            )

    # 4. External actions stuck in `unknown`
    unk_page = handle.fetch_bounded(
        "SELECT external_action_id, session_id, action_risk, amount_micros, created_at "
        "FROM external_actions WHERE status = 'unknown' ORDER BY created_at ASC;",
        max_rows=_PRESENCE_QUERY_LIMIT,
    )
    truncated = truncated or unk_page.has_more
    for row in unk_page.items:
        reasons.append("external_action_unknown")
        queue.append(
            {
                "kind": "external_action_unknown",
                "id": str(row["external_action_id"]),
                "action_risk": str(row["action_risk"]),
                "amount_micros": row["amount_micros"],
                "summary": "Ambiguous external action awaits human reconciliation.",
            },
        )

    # 5. Circuit-broken triggers
    trig_page = handle.fetch_bounded(
        "SELECT trigger_id, owner_agent_id, paused_reason FROM triggers "
        "WHERE status = 'paused' AND paused_reason IS NOT NULL;",
        max_rows=_PRESENCE_QUERY_LIMIT,
    )
    truncated = truncated or trig_page.has_more
    for row in trig_page.items:
        reasons.append("trigger_circuit_broken")
        queue.append(
            {
                "kind": "trigger_circuit_broken",
                "id": str(row["trigger_id"]),
                "summary": f"Trigger circuit-broken: {row['paused_reason']!s}",
            },
        )

    if _collect_task_and_anomaly_blockers(
        handle,
        month_prefix=month_prefix,
        reasons=reasons,
        queue=queue,
    ):
        truncated = True
    return reasons, queue, truncated


def _collect_task_and_anomaly_blockers(
    handle: SqlReadHandle | SqlWriteHandle,
    *,
    month_prefix: str,
    reasons: list[str],
    queue: list[dict[str, object]],
) -> bool:
    truncated = False
    # 6. Blocked tasks
    blk_page = handle.fetch_bounded(
        "SELECT task_id, title FROM tasks WHERE status = 'blocked';",
        max_rows=_PRESENCE_QUERY_LIMIT,
    )
    truncated = truncated or blk_page.has_more
    for row in blk_page.items:
        reasons.append("task_blocked")
        queue.append(
            {"kind": "task_blocked", "id": str(row["task_id"]), "summary": str(row["title"])},
        )

    # 7. waiting_human tasks lacking an active-agent pending fulfillment
    wait_page = handle.fetch_bounded(
        "SELECT t.task_id, t.title FROM tasks t WHERE t.status = 'waiting_human' "
        "AND NOT EXISTS ("
        "  SELECT 1 FROM proposals p JOIN agents a ON a.agent_id = t.owner_agent_id "
        "  WHERE p.task_id = t.task_id AND p.fulfillment_status = 'pending' AND a.status = 'active'"
        ") AND NOT EXISTS ("
        "  SELECT 1 FROM proposals p WHERE p.task_id = t.task_id AND p.status = 'pending'"
        ");",
        max_rows=_PRESENCE_QUERY_LIMIT,
    )
    truncated = truncated or wait_page.has_more
    for row in wait_page.items:
        reasons.append("task_waiting_human_unfulfilled")
        queue.append(
            {"kind": "task_waiting_human", "id": str(row["task_id"]), "summary": str(row["title"])},
        )

    # 8. Non-terminal open|running task with zero active sessions
    strand_page = handle.fetch_bounded(
        "SELECT t.task_id, t.title FROM tasks t WHERE t.status IN ('open', 'running') "
        "AND NOT EXISTS ("
        "  SELECT 1 FROM sessions s WHERE s.task_id = t.task_id "
        "  AND s.status IN ('queued', 'running', 'waiting_proposal', 'waiting_async')"
        ");",
        max_rows=_PRESENCE_QUERY_LIMIT,
    )
    truncated = truncated or strand_page.has_more
    for row in strand_page.items:
        reasons.append("task_stranded_no_session")
        queue.append(
            {"kind": "task_stranded", "id": str(row["task_id"]), "summary": str(row["title"])},
        )

    # 9. Non-terminal task stranded on a paused agent
    paused_page = handle.fetch_bounded(
        "SELECT t.task_id, t.title, a.slug FROM tasks t "
        "JOIN agents a ON a.agent_id = t.owner_agent_id "
        "WHERE a.status = 'paused' AND t.status IN ('open', 'running');",
        max_rows=_PRESENCE_QUERY_LIMIT,
    )
    truncated = truncated or paused_page.has_more
    for row in paused_page.items:
        reasons.append("task_stranded_paused_agent")
        title_s = str(row["title"])
        slug_s = str(row["slug"])
        queue.append(
            {
                "kind": "agent_paused_task",
                "id": str(row["task_id"]),
                "summary": f"Task '{title_s}' stranded on paused agent '{slug_s}'.",
            },
        )

    # 10. Open critical OS anomaly findings (excluding expired prior-month monthly_exhausted)
    crit_page = handle.fetch_bounded(
        "SELECT finding_id, dedupe_key, title FROM findings "
        "WHERE status = 'open' AND kind = 'anomaly' AND source_session_id IS NULL "
        "AND dedupe_key LIKE 'critical:%' "
        "AND NOT ("
        "  dedupe_key LIKE 'critical:operating_budget.monthly_exhausted:%' "
        "  AND dedupe_key <> ?"
        ") ORDER BY created_at ASC;",
        (f"critical:operating_budget.monthly_exhausted:{month_prefix}",),
        max_rows=_PRESENCE_QUERY_LIMIT,
    )
    truncated = truncated or crit_page.has_more
    for row in crit_page.items:
        dkey = str(row["dedupe_key"] or "")
        reasons.append("critical_os_anomaly")
        queue.append(
            {
                "kind": "critical_finding",
                "id": str(row["finding_id"]),
                "dedupe_key": dkey,
                "summary": str(row["title"]),
            },
        )
    return truncated


def compute_presence(
    handle: SqlReadHandle | SqlWriteHandle,
    *,
    clock: Clock,
) -> PresenceSnapshot:
    """Evaluate all 10 `Waiting on you` conditions strictly before `Working` and `Quiet`."""
    now = clock.now_utc()
    now_iso = format_utc(now)
    month_str = utc_month_start_str(now)
    month_prefix = month_str[:7]
    with handle.read_snapshot() as snap:
        reasons, queue, truncated = _collect_waiting_reasons_and_queue(
            snap,
            month_str=month_str,
            month_prefix=month_prefix,
        )

        # Evaluate Working counts within the exact same WAL snapshot.
        run_row = snap.fetchone(
            "SELECT COUNT(*) AS c FROM sessions s JOIN agents a ON a.agent_id = s.agent_id "
            "WHERE a.status = 'active' AND ("
            "  s.status = 'running' "
            "  OR (s.status = 'queued' AND (s.not_before_at IS NULL OR s.not_before_at <= ?))"
            ");",
            (now_iso,),
        )
        working_sessions = int(run_row["c"] or 0) if run_row is not None else 0

        ful_row = snap.fetchone(
            "SELECT COUNT(*) AS c FROM proposals p "
            "JOIN tasks t ON t.task_id = p.task_id "
            "JOIN agents a ON a.agent_id = t.owner_agent_id "
            "WHERE p.fulfillment_status = 'pending' AND a.status = 'active';",
        )
        pending_fulfillments = int(ful_row["c"] or 0) if ful_row is not None else 0

        exec_row = snap.fetchone(
            "SELECT COUNT(*) AS c FROM external_actions WHERE status = 'executing';",
        )
        executing_actions = int(exec_row["c"] or 0) if exec_row is not None else 0

    dedup_reasons = tuple(dict.fromkeys(reasons))
    if dedup_reasons:
        state: PresenceState = "waiting_on_you"
    elif working_sessions > 0 or pending_fulfillments > 0 or executing_actions > 0:
        state = "working"
    else:
        state = "quiet"

    return PresenceSnapshot(
        presence=state,
        reasons=dedup_reasons,
        sovereign_queue=tuple(queue),
        working_sessions_count=working_sessions,
        pending_fulfillments_count=pending_fulfillments,
        queue_truncated=truncated,
    )


def compute_budget_summary(
    handle: SqlReadHandle | SqlWriteHandle,
    *,
    clock: Clock,
) -> dict[str, object]:
    """Return exact integer UTC `budget_windows` summary (`GET /budget`)."""
    now = clock.now_utc()
    day_str = utc_date_str(now)
    month_str = utc_month_start_str(now)

    with handle.read_snapshot() as snap:
        company = get_company(snap)
        op_daily = get_budget_window(
            snap, period_kind="daily", window_date=day_str, scope_kind="operating", scope_ref=""
        )
        op_monthly = get_budget_window(
            snap, period_kind="monthly", window_date=month_str, scope_kind="operating", scope_ref=""
        )
        fin_auto_daily = get_budget_window(
            snap,
            period_kind="daily",
            window_date=day_str,
            scope_kind="autonomous_financial",
            scope_ref="",
        )
        fin_auto_monthly = get_budget_window(
            snap,
            period_kind="monthly",
            window_date=month_str,
            scope_kind="autonomous_financial",
            scope_ref="",
        )
        fin_appr_daily = get_budget_window(
            snap,
            period_kind="daily",
            window_date=day_str,
            scope_kind="approved_financial",
            scope_ref="",
        )
        agents_page = snap.fetch_bounded(
            "SELECT agent_id, slug, status, policy_json FROM agents ORDER BY slug ASC;",
            max_rows=_PRESENCE_QUERY_LIMIT,
        )
        agent_daily_windows: list[dict[str, object]] = []
        for row in agents_page.items:
            agent_id = str(row["agent_id"])
            agent_policy = _parse_agent_budget_policy(row["policy_json"])
            ag_op = get_budget_window(
                snap,
                period_kind="daily",
                window_date=day_str,
                scope_kind="operating",
                scope_ref=agent_id,
            )
            ag_fin = get_budget_window(
                snap,
                period_kind="daily",
                window_date=day_str,
                scope_kind="autonomous_financial",
                scope_ref=agent_id,
            )
            agent_daily_windows.append(
                {
                    "agent_id": agent_id,
                    "slug": str(row["slug"]),
                    "status": str(row["status"]),
                    "daily_operating_budget_micros": agent_policy.daily_operating_budget_micros,
                    "daily_operating_spent_micros": ag_op.spent_micros,
                    "daily_operating_reserved_micros": ag_op.reserved_micros,
                    "daily_financial_limit_micros": agent_policy.daily_financial_limit_micros,
                    "daily_autonomous_financial_spent_micros": ag_fin.spent_micros,
                    "daily_autonomous_financial_reserved_micros": ag_fin.reserved_micros,
                }
            )
    return {
        "utc_date": day_str,
        "utc_month": month_str[:7],
        "daily_budget_micros": company.policy.daily_budget_micros,
        "daily_spent_micros": op_daily.spent_micros,
        "daily_reserved_micros": op_daily.reserved_micros,
        "monthly_budget_micros": company.policy.monthly_budget_micros,
        "monthly_spent_micros": op_monthly.spent_micros,
        "monthly_reserved_micros": op_monthly.reserved_micros,
        "daily_financial_limit_micros": company.policy.daily_financial_limit_micros,
        "daily_autonomous_financial_spent_micros": fin_auto_daily.spent_micros,
        "monthly_financial_limit_micros": company.policy.monthly_financial_limit_micros,
        "monthly_autonomous_financial_spent_micros": fin_auto_monthly.spent_micros,
        "daily_approved_financial_spent_micros": fin_appr_daily.spent_micros,
        "agent_daily_windows": agent_daily_windows,
        "agent_daily_windows_truncated": agents_page.has_more,
        "agent_daily_windows_coverage_complete": agents_page.coverage_complete,
    }


def compute_briefing(
    handle: SqlReadHandle | SqlWriteHandle,
    *,
    member_id: str,
    clock: Clock,
    since_override: str | None = None,
) -> dict[str, object]:
    """Compute `$0`-LLM deterministic structural delta & 4 honest vital signs (`GET /briefing`)."""
    now = clock.now_utc()
    now_iso = format_utc(now)
    default_since = format_utc(now - timedelta(days=_DEFAULT_BRIEFING_LOOKBACK_DAYS))
    with handle.read_snapshot() as snap:
        member = get_member(snap, member_id)
        since_iso = (
            _canonicalize_utc_input(since_override, field_name="since_override")
            if since_override is not None
            else (member.last_visited_at or default_since)
        )

        presence = compute_presence(snap, clock=clock)
        budget = compute_budget_summary(snap, clock=clock)

        done_page = snap.fetch_bounded(
            "SELECT task_id, title, priority_lane, rollback_ref, reverted_at, merge_receipt_json, "
            "human_interventions_count, completed_at FROM tasks "
            "WHERE status = 'done' AND completed_at > ? AND completed_at <= ? "
            "ORDER BY completed_at DESC;",
            (since_iso, now_iso),
            max_rows=100,
        )
        killed_page = snap.fetch_bounded(
            "SELECT task_id, title, updated_at FROM tasks "
            "WHERE status = 'cancelled' AND updated_at > ? AND updated_at <= ? "
            "ORDER BY updated_at DESC;",
            (since_iso, now_iso),
            max_rows=50,
        )
        findings_page = snap.fetch_bounded(
            "SELECT finding_id, kind, title, summary, evidence_refs_json, created_at "
            "FROM findings WHERE status = 'open' ORDER BY created_at DESC;",
            max_rows=50,
        )
        # Pre-aggregate retry task IDs once per window (O(P + T) vs O(T * P) correlated scan).
        done_stats_row = snap.fetchone(
            "WITH retry_tasks AS MATERIALIZED ("
            "  SELECT DISTINCT task_id FROM proposals "
            "  WHERE action_kind = 'deadlock_retry' AND created_at > ? AND created_at <= ?"
            ") "
            "SELECT "
            "  COUNT(*) AS total_done, "
            "  COALESCE(SUM(CASE WHEN t.human_interventions_count = 0 THEN 1 ELSE 0 END), 0) "
            "    AS autonomous_done, "
            "  COALESCE(SUM(CASE WHEN t.reverted_at IS NOT NULL THEN 1 ELSE 0 END), 0) "
            "    AS reverted_count, "
            "  COALESCE(SUM(CASE "
            "    WHEN t.reverted_at IS NOT NULL OR rt.task_id IS NOT NULL "
            "    THEN 1 ELSE 0 END), 0) AS unstable_done, "
            "  COALESCE(SUM(CASE "
            "    WHEN t.rollback_ref IS NOT NULL "
            "     AND json_valid(t.merge_receipt_json) = 1 "
            "     AND json_type(t.merge_receipt_json, '$.checks_executed') = 'integer' "
            "     AND CAST(json_extract(t.merge_receipt_json, '$.checks_executed') AS INTEGER) > 0 "
            "    THEN 1 ELSE 0 END), 0) AS verified_count "
            "FROM tasks t "
            "LEFT JOIN retry_tasks rt ON rt.task_id = t.task_id "
            "WHERE t.status = 'done' AND t.completed_at > ? AND t.completed_at <= ?;",
            (since_iso, now_iso, since_iso, now_iso),
        )
        window_reverts_row = snap.fetchone(
            "SELECT COUNT(*) AS c FROM tasks "
            "WHERE reverted_at IS NOT NULL AND reverted_at > ? AND reverted_at <= ?;",
            (since_iso, now_iso),
        )
        prop_count_row = snap.fetchone(
            "SELECT "
            "  COUNT(*) AS c, "
            "  COALESCE(SUM(CASE WHEN action_kind = 'deadlock_retry' THEN 1 ELSE 0 END), 0) "
            "    AS deadlock_retries "
            "FROM proposals WHERE created_at > ? AND created_at <= ?;",
            (since_iso, now_iso),
        )
        spend_row = snap.fetchone(
            "SELECT COALESCE(SUM(cost_micros), 0) AS s FROM audit_log "
            "WHERE event_name IN ("
            "  'spend.operating.settled', "
            "  'spend.sandbox.settled', "
            "  'spend.crash_conservative_settle'"
            ") AND created_at > ? AND created_at <= ?;",
            (since_iso, now_iso),
        )

    done_rows = done_page.items
    check_verified: list[dict[str, object]] = []
    unchecked_merges: list[dict[str, object]] = []
    zero_diff_done: list[dict[str, object]] = []
    artifacts: list[dict[str, object]] = []
    learning_merges: list[dict[str, object]] = []

    for row in done_rows:
        receipt = _parse_merge_receipt(row["merge_receipt_json"])
        checks_exec = receipt.checks_executed
        checks_pass = receipt.checks_passed
        item: dict[str, object] = {
            "task_id": str(row["task_id"]),
            "title": str(row["title"]),
            "rollback_ref": row["rollback_ref"],
            "reverted_at": row["reverted_at"],
            "checks_executed": checks_exec,
            "checks_passed": checks_pass,
            "completed_at": str(row["completed_at"]),
        }
        if int(row["priority_lane"] or 2) == 3 and row["rollback_ref"] is not None:
            learning_merges.append(item)
        if row["rollback_ref"] is None:
            zero_diff_done.append(item)
        elif checks_exec > 0:
            check_verified.append(item)
        else:
            unchecked_merges.append(item)

        artifacts.extend(
            {"task_id": str(row["task_id"]), **aref}
            for aref in receipt.artifact_refs
            if isinstance(aref, dict)
        )

    total_done = int(done_stats_row["total_done"] or 0) if done_stats_row is not None else 0
    autonomous_done = (
        int(done_stats_row["autonomous_done"] or 0) if done_stats_row is not None else 0
    )
    reverted_count = int(done_stats_row["reverted_count"] or 0) if done_stats_row is not None else 0
    unstable_done = int(done_stats_row["unstable_done"] or 0) if done_stats_row is not None else 0
    verified_count = int(done_stats_row["verified_count"] or 0) if done_stats_row is not None else 0

    window_reverts_count = (
        int(window_reverts_row["c"] or 0) if window_reverts_row is not None else 0
    )
    prior_cohort_reverts = max(0, window_reverts_count - reverted_count)
    effective_instability = unstable_done + prior_cohort_reverts

    proposals_in_window = int(prop_count_row["c"] or 0) if prop_count_row is not None else 0
    deadlock_retry_count = (
        int(prop_count_row["deadlock_retries"] or 0) if prop_count_row is not None else 0
    )
    window_spend_micros = int(spend_row["s"] or 0) if spend_row is not None else 0

    vital_signs = {
        "window_start_at": since_iso,
        "window_end_at": now_iso,
        "coverage_complete": True,
        "autonomous_completion_rate": (
            {"value": round(autonomous_done / total_done, 4), "sample_size": total_done}
            if total_done > 0
            else {"value": None, "sample_size": 0}
        ),
        "human_interrupt_rate": (
            {"value": round(proposals_in_window / verified_count, 4), "sample_size": verified_count}
            if verified_count > 0
            else {"value": None, "sample_size": 0}
        ),
        "stability_rate": (
            {
                "value": max(0.0, round(1.0 - (effective_instability / total_done), 4)),
                "revert_rate": round(window_reverts_count / total_done, 4),
                "window_reverts_count": window_reverts_count,
                "cohort_reverted_count": reverted_count,
                "deadlock_retry_rate": round(deadlock_retry_count / total_done, 4),
                "deadlock_retry_count": deadlock_retry_count,
                "sample_size": total_done,
            }
            if total_done > 0
            else {
                "value": None,
                "revert_rate": None,
                "window_reverts_count": window_reverts_count,
                "cohort_reverted_count": 0,
                "deadlock_retry_rate": None,
                "deadlock_retry_count": deadlock_retry_count,
                "sample_size": 0,
            }
        ),
        "verified_outcomes_per_usd": (
            {
                "value": round(verified_count / (window_spend_micros / 1_000_000), 4),
                "sample_size": verified_count,
            }
            if verified_count > 0 and window_spend_micros > 0
            else {"value": None, "sample_size": verified_count}
        ),
    }

    return {
        "presence": presence.presence,
        "presence_reasons": list(presence.reasons),
        "sovereign_queue": list(presence.sovereign_queue),
        "queue_truncated": presence.queue_truncated,
        "since": since_iso,
        "as_of": now_iso,
        "last_visited_at": member.last_visited_at,
        "done_tasks_truncated": done_page.has_more,
        "early_killed_truncated": killed_page.has_more,
        "open_findings_truncated": findings_page.has_more,
        "check_verified_merges": check_verified,
        "unchecked_merges": unchecked_merges,
        "zero_diff_completions": zero_diff_done,
        "artifacts": artifacts,
        "learning_merges": learning_merges,
        "early_killed_tasks": [
            {
                "task_id": str(r["task_id"]),
                "title": str(r["title"]),
                "updated_at": str(r["updated_at"]),
            }
            for r in killed_page.items
        ],
        "open_findings": [
            {
                "finding_id": str(r["finding_id"]),
                "kind": str(r["kind"]),
                "title": str(r["title"]),
                "summary": str(r["summary"]),
                "evidence_refs": _parse_evidence_refs(r["evidence_refs_json"]),
                "created_at": str(r["created_at"]),
            }
            for r in findings_page.items
        ],
        "budget": budget,
        "vital_signs": vital_signs,
    }


def ack_briefing(
    tx: SqlWriteHandle,
    *,
    member_id: str,
    ack_at: str | None,
    clock: Clock,
) -> str:
    """Advance per-member `members.last_visited_at` clamped to `<= now()`."""
    target = (
        _canonicalize_utc_input(ack_at, field_name="ack_at")
        if ack_at is not None
        else format_utc(clock.now_utc())
    )
    updated = update_member_last_visited(tx, member_id=member_id, ack_at_iso=target, clock=clock)
    return updated.last_visited_at or target
