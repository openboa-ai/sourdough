"""`$0`-LLM `Briefing` omitting `no_op` silence while surfacing Presence, Stops, and Spend."""

from __future__ import annotations

from dataclasses import asdict

from sourdough.company.runtime import (
    CompanyRuntime,
    get_company_required,
    row_to_changeset,
    row_to_finding,
    row_to_proposal,
    row_to_work,
)
from sourdough.domain.clock import utc_day_key, utc_month_key
from sourdough.domain.policy import compute_presence


def get_briefing(rt: CompanyRuntime) -> dict[str, object]:
    """Assemble deterministic `$0`-LLM founder Briefing snapshot from SQLite WAL."""
    company = get_company_required(rt)
    now_dt = rt.clock.now()
    day_key = utc_day_key(now_dt)
    month_key = utc_month_key(now_dt)

    pending_props = [
        asdict(row_to_proposal(dict(r)))
        for r in rt.db.fetchall(
            "SELECT * FROM proposals WHERE status = 'pending' ORDER BY created_at ASC LIMIT 50"
        )
    ]
    running_rows = rt.db.fetchall("SELECT * FROM work WHERE status = 'running' LIMIT 100")
    waiting_rows = rt.db.fetchall("SELECT * FROM work WHERE status = 'waiting' LIMIT 100")
    open_rows = rt.db.fetchall("SELECT * FROM work WHERE status = 'open' LIMIT 100")
    recent_done_rows = rt.db.fetchall(
        "SELECT * FROM work WHERE status = 'done' ORDER BY completed_at DESC LIMIT 20"
    )
    noop_count_row = rt.db.fetchone("SELECT COUNT(*) AS cnt FROM work WHERE status = 'no_op'")
    recent_changesets = [
        asdict(row_to_changeset(dict(r)))
        for r in rt.db.fetchall(
            "SELECT * FROM changesets WHERE status = 'merged' ORDER BY updated_at DESC LIMIT 20"
        )
    ]
    open_findings = [
        asdict(row_to_finding(dict(r)))
        for r in rt.db.fetchall(
            "SELECT * FROM findings WHERE status = 'open' ORDER BY created_at DESC LIMIT 30"
        )
    ]

    daily_row = rt.db.fetchone(
        """
        SELECT spent_micros FROM budget_windows
        WHERE window_kind = 'company_daily' AND scope_ref = ? AND window_key = ?
        """,
        (company.company_id, day_key),
    )
    monthly_row = rt.db.fetchone(
        """
        SELECT spent_micros, financial_committed_micros FROM budget_windows
        WHERE window_kind = 'company_monthly' AND scope_ref = ? AND window_key = ?
        """,
        (company.company_id, month_key),
    )
    audit_row = rt.db.fetchone(
        """
        SELECT spent_micros FROM budget_windows
        WHERE window_kind = 'audit_daily' AND scope_ref = ? AND window_key = ?
        """,
        (company.company_id, day_key),
    )

    presence = compute_presence(
        company_status=company.status,
        pending_proposals=len(pending_props),
        running_work=len(running_rows),
    )
    return {
        "company_id": company.company_id,
        "company_name": company.name,
        "status": company.status,
        "pause_reason": company.pause_reason,
        "presence": presence,
        "pending_proposals": pending_props,
        "landed_changesets": recent_changesets,
        "open_findings": open_findings,
        "completed_work": [
            {"work_id": w.work_id, "title": w.title, "completed_at": w.completed_at}
            for w in (row_to_work(dict(r)) for r in recent_done_rows)
        ],
        "counts": {
            "running": len(running_rows),
            "waiting": len(waiting_rows),
            "open_board": len(open_rows),
            "silent_no_op_omitted": int(noop_count_row["cnt"]) if noop_count_row else 0,
        },
        "spend": {
            "day_key": day_key,
            "month_key": month_key,
            "daily_spent_micros": int(daily_row["spent_micros"]) if daily_row else 0,
            "monthly_spent_micros": int(monthly_row["spent_micros"]) if monthly_row else 0,
            "financial_committed_micros": (
                int(monthly_row["financial_committed_micros"]) if monthly_row else 0
            ),
            "audit_daily_spent_micros": int(audit_row["spent_micros"]) if audit_row else 0,
        },
    }
