"""Calm `$0`-LLM Briefing and strict 3-state Presence computation from SQLite."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from sourdough.company.validators import (
    policy_from_mapping,
    require_company_row,
    validate_page_bounds,
)
from sourdough.domain.clock import Clock, utc_day_key, utc_month_key
from sourdough.domain.policy import review_daily_limit_micros

if TYPE_CHECKING:
    from sourdough.domain.types import PresenceState
    from sourdough.platform.db import CompanyDatabase, ReadSqlTx


def _fetch_briefing_collections(
    tx: ReadSqlTx,
    *,
    pending_proposals_limit: int,
    pending_proposals_offset: int,
    recent_merges_limit: int,
    recent_merges_offset: int,
    open_findings_limit: int,
    open_findings_offset: int,
) -> tuple[
    list[dict[str, object]],
    bool,
    list[dict[str, object]],
    bool,
    list[dict[str, object]],
    bool,
]:
    pending_props, pending_props_trunc = tx.fetch_bounded(
        "SELECT * FROM proposals WHERE status = 'pending' "
        "ORDER BY created_at ASC, proposal_id ASC LIMIT -1 OFFSET ?",
        (pending_proposals_offset,),
        limit=pending_proposals_limit,
    )
    recent_merges, recent_merges_trunc = tx.fetch_bounded(
        "SELECT task_id, agent_id, title, rollback_sha, reverted_sha, undone_at, "
        "completed_at FROM tasks WHERE status = 'done' AND rollback_sha IS NOT NULL "
        "ORDER BY completed_at DESC, task_id ASC LIMIT -1 OFFSET ?",
        (recent_merges_offset,),
        limit=recent_merges_limit,
    )
    open_findings, open_findings_trunc = tx.fetch_bounded(
        "SELECT * FROM findings WHERE status = 'open' "
        "ORDER BY CASE severity WHEN 'critical' THEN 0 WHEN 'warning' THEN 1 ELSE 2 END ASC, "
        "created_at DESC, finding_id ASC LIMIT -1 OFFSET ?",
        (open_findings_offset,),
        limit=open_findings_limit,
    )
    return (
        pending_props,
        pending_props_trunc,
        recent_merges,
        recent_merges_trunc,
        open_findings,
        open_findings_trunc,
    )


def _fetch_briefing_counts(tx: ReadSqlTx, *, day_key: str) -> dict[str, int]:
    return {
        "pending_proposals": tx.fetch_int(
            "SELECT COUNT(*) FROM proposals WHERE status = 'pending'"
        ),
        "recent_merges": tx.fetch_int(
            "SELECT COUNT(*) FROM tasks WHERE status = 'done' AND rollback_sha IS NOT NULL"
        ),
        "open_findings": tx.fetch_int("SELECT COUNT(*) FROM findings WHERE status = 'open'"),
        "open_critical_findings": tx.fetch_int(
            "SELECT COUNT(*) FROM findings f "
            "LEFT JOIN tasks rt ON rt.task_id = f.task_id "
            "LEFT JOIN tasks pt ON pt.task_id = rt.parent_task_id "
            "WHERE f.status = 'open' AND f.severity = 'critical' AND NOT ("
            "  COALESCE(rt.mode, '') = 'review' "
            "  AND json_type(f.evidence_json) = 'object' "
            "  AND COALESCE(json_extract(f.evidence_json, '$.outcome'), '') = 'changes_requested' "
            "  AND COALESCE(pt.status, '') IN ('queued', 'running', 'waiting_children')"
            ")"
        ),
        "active_tasks": tx.fetch_int(
            "SELECT COUNT(*) FROM tasks t JOIN agents a ON a.agent_id = t.agent_id "
            "WHERE a.status = 'active' AND t.status IN ('queued','running','waiting_children')"
        ),
        "stranded_paused_agent_tasks": tx.fetch_int(
            "SELECT COUNT(*) FROM tasks t JOIN agents a ON a.agent_id = t.agent_id "
            "WHERE a.status = 'paused' AND t.status IN ('queued','running','waiting_children')"
        ),
        "stranded_budget_agent_tasks": tx.fetch_int(
            "SELECT COUNT(*) FROM tasks t JOIN agents a ON a.agent_id = t.agent_id "
            "LEFT JOIN budget_windows bw ON bw.window_kind = 'agent_daily' "
            "AND bw.scope_ref = a.agent_id AND bw.window_key = ? "
            "WHERE a.status = 'active' AND t.status = 'queued' "
            "AND COALESCE(bw.spent_micros, 0) >= a.daily_budget_micros",
            (day_key,),
        ),
        "queued_review_tasks": tx.fetch_int(
            "SELECT COUNT(*) FROM tasks t JOIN agents a ON a.agent_id = t.agent_id "
            "WHERE a.status = 'active' AND t.status = 'queued' AND t.mode = 'review'"
        ),
        "runnable_non_review_work": tx.fetch_int(
            "SELECT COUNT(*) FROM tasks t JOIN agents a ON a.agent_id = t.agent_id "
            "WHERE a.status = 'active' "
            "AND (t.status = 'running' OR (t.status = 'queued' AND t.mode != 'review'))"
        ),
        "blocked_tasks": tx.fetch_int(
            "SELECT COUNT(*) FROM tasks t WHERE t.status = 'blocked_proposal' "
            "AND NOT EXISTS ("
            "SELECT 1 FROM proposals p JOIN agents a ON a.agent_id = t.agent_id "
            "WHERE p.task_id = t.task_id AND p.status = 'approved' "
            "AND p.fulfillment_status = 'pending' AND a.status = 'active'"
            ")"
        ),
        "unknown_external_actions": tx.fetch_int(
            "SELECT COUNT(*) FROM external_actions WHERE status = 'unknown'"
        ),
        "executing_external_actions": tx.fetch_int(
            "SELECT COUNT(*) FROM external_actions WHERE status = 'executing'"
        ),
        "pending_fulfillments": tx.fetch_int(
            "SELECT COUNT(*) FROM proposals WHERE fulfillment_status = 'pending'"
        ),
    }


def build_briefing(
    db: CompanyDatabase,
    clock: Clock,
    *,
    pending_proposals_limit: int = 100,
    pending_proposals_offset: int = 0,
    recent_merges_limit: int = 20,
    recent_merges_offset: int = 0,
    open_findings_limit: int = 50,
    open_findings_offset: int = 0,
) -> dict[str, object]:
    """Compute calm `$0`-LLM Briefing and strict 3-state Presence from SQLite."""
    pending_proposals_limit, pending_proposals_offset = validate_page_bounds(
        pending_proposals_limit, pending_proposals_offset
    )
    recent_merges_limit, recent_merges_offset = validate_page_bounds(
        recent_merges_limit, recent_merges_offset
    )
    open_findings_limit, open_findings_offset = validate_page_bounds(
        open_findings_limit, open_findings_offset
    )
    now_dt = clock.now_utc()
    day_key, month_key = utc_day_key(now_dt), utc_month_key(now_dt)
    with db.read_tx() as tx:
        comp = require_company_row(tx)
        cid = str(comp["company_id"])
        policy = policy_from_mapping(json.loads(str(comp["policy_json"])))
        (
            pending_props,
            pending_props_trunc,
            recent_merges,
            recent_merges_trunc,
            open_findings,
            open_findings_trunc,
        ) = _fetch_briefing_collections(
            tx,
            pending_proposals_limit=pending_proposals_limit,
            pending_proposals_offset=pending_proposals_offset,
            recent_merges_limit=recent_merges_limit,
            recent_merges_offset=recent_merges_offset,
            open_findings_limit=open_findings_limit,
            open_findings_offset=open_findings_offset,
        )
        counts = _fetch_briefing_counts(tx, day_key=day_key)
        day_row = tx.fetchone(
            "SELECT spent_micros, financial_committed_micros FROM budget_windows "
            "WHERE window_kind = 'company_daily' AND scope_ref = ? AND window_key = ?",
            (cid, day_key),
        )
        month_row = tx.fetchone(
            "SELECT spent_micros, financial_committed_micros FROM budget_windows "
            "WHERE window_kind = 'company_monthly' AND scope_ref = ? AND window_key = ?",
            (cid, month_key),
        )
        review_day_row = tx.fetchone(
            "SELECT spent_micros FROM budget_windows "
            "WHERE window_kind = 'review_daily' AND scope_ref = ? AND window_key = ?",
            (cid, day_key),
        )
    day_spent = int(str(day_row["spent_micros"])) if day_row else 0
    month_spent = int(str(month_row["spent_micros"])) if month_row else 0
    review_day_spent = int(str(review_day_row["spent_micros"])) if review_day_row else 0
    review_budget_stalled = (
        review_day_spent >= review_daily_limit_micros(policy)
        and counts["queued_review_tasks"] > 0
        and counts["runnable_non_review_work"] == 0
        and counts["pending_fulfillments"] == 0
        and counts["executing_external_actions"] == 0
    )
    budget_blocked = (
        day_spent >= policy.daily_budget_micros
        or month_spent >= policy.monthly_budget_micros
        or counts["stranded_budget_agent_tasks"] > 0
        or review_budget_stalled
    )
    presence: PresenceState
    if (
        comp["status"] != "active"
        or counts["pending_proposals"] > 0
        or counts["unknown_external_actions"] > 0
        or counts["blocked_tasks"] > 0
        or counts["stranded_paused_agent_tasks"] > 0
        or counts["open_critical_findings"] > 0
        or budget_blocked
    ):
        presence = "waiting_on_you"
    elif (
        counts["active_tasks"] > 0
        or counts["pending_fulfillments"] > 0
        or counts["executing_external_actions"] > 0
    ):
        presence = "working"
    else:
        presence = "quiet"
    return {
        "presence": presence,
        "company": {
            "company_id": cid,
            "name": comp["name"],
            "status": comp["status"],
            "pause_reason": comp["pause_reason"],
        },
        "pending_proposals": pending_props,
        "recent_merges": recent_merges,
        "open_findings": open_findings,
        "truncated": {
            "pending_proposals": pending_props_trunc,
            "recent_merges": recent_merges_trunc,
            "open_findings": open_findings_trunc,
        },
        "totals": {
            "pending_proposals": counts["pending_proposals"],
            "recent_merges": counts["recent_merges"],
            "open_findings": counts["open_findings"],
            "open_critical_findings": counts["open_critical_findings"],
            "stranded_paused_agent_tasks": counts["stranded_paused_agent_tasks"],
            "stranded_budget_agent_tasks": counts["stranded_budget_agent_tasks"],
            "blocked_tasks": counts["blocked_tasks"],
            "unknown_external_actions": counts["unknown_external_actions"],
            "active_tasks": counts["active_tasks"],
            "pending_fulfillments": counts["pending_fulfillments"],
            "executing_external_actions": counts["executing_external_actions"],
        },
        "budget": {
            "day_key": day_key,
            "month_key": month_key,
            "company_daily_spent_micros": day_spent,
            "company_daily_limit_micros": policy.daily_budget_micros,
            "review_daily_spent_micros": review_day_spent,
            "review_daily_limit_micros": review_daily_limit_micros(policy),
            "company_monthly_spent_micros": month_spent,
            "company_monthly_limit_micros": policy.monthly_budget_micros,
            "financial_monthly_committed_micros": (
                int(str(month_row["financial_committed_micros"])) if month_row else 0
            ),
            "financial_monthly_limit_micros": policy.financial_monthly_limit_micros,
        },
    }
