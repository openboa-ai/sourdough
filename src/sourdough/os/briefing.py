"""Calm `$0`-LLM Briefing and strict 3-state Presence computation from SQLite."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from sourdough.kernel.clock import Clock, utc_day_key, utc_month_key
from sourdough.kernel.errors import NotFoundError
from sourdough.os.validators import policy_from_mapping

if TYPE_CHECKING:
    from sourdough.boundary.db import CompanyDatabase, ReadSqlTx
    from sourdough.kernel.types import PresenceState


def require_company_row(tx: ReadSqlTx) -> dict[str, object]:
    """Fetch the singleton company row or fail closed with `company_not_initialized`."""
    row = tx.fetchone("SELECT * FROM company WHERE singleton_slot = 1")
    if row is None:
        raise NotFoundError("company_not_initialized", "Company has not been initialized yet.")
    return row


def build_briefing(db: CompanyDatabase, clock: Clock) -> dict[str, object]:
    """Compute calm `$0`-LLM Briefing and strict 3-state Presence from SQLite."""
    now_dt = clock.now_utc()
    day_key, month_key = utc_day_key(now_dt), utc_month_key(now_dt)
    with db.read_tx() as tx:
        comp = require_company_row(tx)
        cid = str(comp["company_id"])
        policy = policy_from_mapping(json.loads(str(comp["policy_json"])))
        pending_props, _ = tx.fetch_bounded(
            "SELECT * FROM proposals WHERE status = 'pending' ORDER BY created_at ASC",
            limit=100,
        )
        active_tasks = tx.fetchone(
            "SELECT COUNT(*) AS c FROM tasks t JOIN agents a ON a.agent_id = t.agent_id "
            "WHERE a.status = 'active' AND t.status IN ('queued','running','waiting_children')"
        )
        blocked_tasks = tx.fetchone(
            "SELECT COUNT(*) AS c FROM tasks t WHERE t.status = 'blocked_proposal' "
            "AND NOT EXISTS ("
            "SELECT 1 FROM proposals p JOIN agents a ON a.agent_id = t.agent_id "
            "WHERE p.task_id = t.task_id AND p.status = 'approved' "
            "AND p.fulfillment_status = 'pending' AND a.status = 'active'"
            ")"
        )
        unknown_ext = tx.fetchone(
            "SELECT COUNT(*) AS c FROM external_actions WHERE status = 'unknown'"
        )
        exec_ext = tx.fetchone(
            "SELECT COUNT(*) AS c FROM external_actions WHERE status = 'executing'"
        )
        pending_fulfill = tx.fetchone(
            "SELECT COUNT(*) AS c FROM proposals WHERE fulfillment_status = 'pending'"
        )
        recent_merges, _ = tx.fetch_bounded(
            "SELECT task_id, agent_id, title, rollback_sha, reverted_sha, undone_at, "
            "completed_at FROM tasks WHERE status = 'done' AND rollback_sha IS NOT NULL "
            "ORDER BY completed_at DESC",
            limit=20,
        )
        open_findings, _ = tx.fetch_bounded(
            "SELECT * FROM findings WHERE status = 'open' ORDER BY created_at DESC", limit=50
        )
        crit_findings = tx.fetchone(
            "SELECT COUNT(*) AS c FROM findings WHERE status = 'open' AND severity = 'critical'"
        )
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
    active_cnt = int(str(active_tasks["c"])) if active_tasks is not None else 0
    blocked_cnt = int(str(blocked_tasks["c"])) if blocked_tasks is not None else 0
    unknown_cnt = int(str(unknown_ext["c"])) if unknown_ext is not None else 0
    exec_cnt = int(str(exec_ext["c"])) if exec_ext is not None else 0
    fulfill_cnt = int(str(pending_fulfill["c"])) if pending_fulfill is not None else 0
    has_critical = crit_findings is not None and int(str(crit_findings["c"])) > 0
    month_spent = int(str(month_row["spent_micros"])) if month_row else 0
    budget_blocked = active_cnt > 0 and month_spent >= policy.monthly_budget_micros
    presence: PresenceState
    if (
        comp["status"] != "active"
        or pending_props
        or unknown_cnt > 0
        or blocked_cnt > 0
        or has_critical
        or budget_blocked
    ):
        presence = "waiting_on_you"
    elif active_cnt > 0 or fulfill_cnt > 0 or exec_cnt > 0:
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
        "budget": {
            "day_key": day_key,
            "month_key": month_key,
            "company_daily_spent_micros": int(str(day_row["spent_micros"])) if day_row else 0,
            "company_daily_limit_micros": policy.daily_budget_micros,
            "company_monthly_spent_micros": month_spent,
            "company_monthly_limit_micros": policy.monthly_budget_micros,
            "financial_monthly_committed_micros": (
                int(str(month_row["financial_committed_micros"])) if month_row else 0
            ),
            "financial_monthly_limit_micros": policy.financial_monthly_limit_micros,
        },
    }
