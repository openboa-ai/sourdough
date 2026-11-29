"""Shared constants, read-only SQLite snapshot helpers, and common query helpers for projections."""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import sys
from collections.abc import Iterator, Sequence
from contextlib import closing, contextmanager
from hashlib import sha256
from pathlib import Path
from typing import Any

from ...desk.paths import (
    check_no_symlinks as _check_no_symlinks,
    drafts_directory as _drafts_directory,
)
from ...company.governance import ALLOWED_AVATAR_VARIANTS
from ...work.claims import DutyRefused
from ...runtime.domains import DomainPlugin, load_domain_plugins
from ...storage.db import open_reader, read_tx, scoped_reader
from ...storage.restrictions import list_restrictions
from ...storage.schema import installed_domains

PROJECTION_AGENTS_GRAPH = "agents-graph-v1"
PROJECTION_AGENT_DETAIL = "agent-detail-v1"
PROJECTION_MESSAGES = "messages-v1"
PROJECTION_APPROVALS = "approvals-v1"
PROJECTION_FINANCE = "finance-v1"
PROJECTION_ORG = "org-v1"
PROJECTION_RESTRICTIONS = "restrictions-v1"
PROJECTION_SYSTEM_SAFETY = "system-safety-v1"
PROJECTION_SYSTEM_EVALS = "system-evals-v1"
PROJECTION_SYSTEM_AUDIT = "system-audit-v1"

PROJECTION_ORDER_TRACE = "order-trace-v1"
PROJECTION_STRATEGIES = "strategies-v1"
PROJECTION_TRADING_DESK = "trading-desk-v1"

CORE_CLIENT_PROJECTIONS: tuple[str, ...] = (
    PROJECTION_AGENTS_GRAPH,
    PROJECTION_AGENT_DETAIL,
    PROJECTION_MESSAGES,
    PROJECTION_APPROVALS,
    PROJECTION_FINANCE,
    PROJECTION_ORG,
    PROJECTION_RESTRICTIONS,
    PROJECTION_SYSTEM_SAFETY,
    PROJECTION_SYSTEM_EVALS,
    PROJECTION_SYSTEM_AUDIT,
)

ALL_CLIENT_PROJECTIONS: tuple[str, ...] = (
    *CORE_CLIENT_PROJECTIONS,
    PROJECTION_ORDER_TRACE,
    PROJECTION_STRATEGIES,
    PROJECTION_TRADING_DESK,
)

_DEFAULT_AVATAR_VARIANTS: tuple[str, ...] = (
    "wide-oval-top",
    "tall-capsule-right",
    "round-triangle-bottom",
    "round-diamond-left",
    "low-dome-bottom",
    "wide-crown-top",
    "bean-top",
    "round-pentagon-bottom",
)


@contextmanager
def _open_projection_snapshot(store: Path) -> Iterator[sqlite3.Connection]:
    """Open a bounded read-only SQLite snapshot via scoped_reader."""
    pkg = sys.modules.get(__package__ or "")
    pkg_open_reader = getattr(pkg, "open_reader", None) if pkg is not None else None
    pkg_read_tx = getattr(pkg, "read_tx", None) if pkg is not None else None
    if (pkg_open_reader is not None and pkg_open_reader is not open_reader) or (
        pkg_read_tx is not None and pkg_read_tx is not read_tx
    ):
        reader_fn = pkg_open_reader if pkg_open_reader is not None else open_reader
        tx_fn = pkg_read_tx if pkg_read_tx is not None else read_tx
        with closing(reader_fn(store)) as db, tx_fn(db):
            yield db
    else:
        with scoped_reader(store) as db:
            yield db


def _count_private_drafts_for_projection(store: Path, agent_id: str) -> int:
    """Count private drafts via the projections package symbol so test hooks remain observable."""
    pkg = sys.modules.get(__package__ or "")
    fn = (
        getattr(pkg, "_count_private_drafts", _count_private_drafts)
        if pkg is not None
        else _count_private_drafts
    )
    return int(fn(store, agent_id))


def _apply_core_enrichers(
    projection_name: str,
    db: sqlite3.Connection,
    company_id: str,
    payload: dict[str, Any],
    domain_plugins: Sequence[DomainPlugin] | None,
    *,
    context: dict[str, Any] | None = None,
) -> None:
    domains = set(installed_domains(db))
    non_core = domains - {"core"}
    if not non_core:
        return
    plugins = (
        tuple(domain_plugins) if domain_plugins is not None else load_domain_plugins()
    )
    for plugin in plugins:
        if plugin.domain_name in domains:
            plugin.enrich_core_projection(
                projection_name, db, company_id, payload, context=context
            )


def _json_loads_safe(raw: str | None, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return default


def _count_private_drafts(store: Path, agent_id: str) -> int:
    """Count unique private Desk draft stems without opening, reading, or naming any file."""
    try:
        root = store.resolve(strict=False).parent
        drafts_dir = _drafts_directory(store, agent_id)
        if not _check_no_symlinks(drafts_dir, root):
            return 0
        dir_st = os.lstat(drafts_dir)
        if stat.S_ISLNK(dir_st.st_mode) or not stat.S_ISDIR(dir_st.st_mode):
            return 0
        stems: set[str] = set()
        for entry in drafts_dir.iterdir():
            name = entry.name
            if name.startswith("."):
                continue
            st = os.lstat(entry)
            if (
                stat.S_ISLNK(st.st_mode)
                or not stat.S_ISREG(st.st_mode)
                or st.st_nlink != 1
            ):
                continue
            stems.add(entry.stem if entry.suffix else name)
        return len(stems)
    except (OSError, DutyRefused):
        return 0


def _agent_directory(
    db: sqlite3.Connection, company_id: str
) -> dict[str, dict[str, Any]]:
    founder_row = db.execute(
        "SELECT founder_id FROM founding_receipt WHERE company_id = ?",
        (company_id,),
    ).fetchone()
    founder_id = str(founder_row[0]) if founder_row else None

    rows = db.execute(
        """SELECT a.id, a.execution_profile,
                  g.id, g.scope,
                  p.display_name, p.role_label, p.avatar_variant, p.monthly_budget_minor,
                  ar.cutoff, ar.reason,
                  ho.state, ho.purpose, ho.attempts,
                  hr.allocated_turns
           FROM agent a
           LEFT JOIN standing_grant g ON g.agent_id = a.id
           LEFT JOIN agent_profile p ON p.agent_id = a.id
           LEFT JOIN agent_archive ar ON ar.agent_id = a.id
           LEFT JOIN hire_onboarding ho ON ho.agent_id = a.id
           LEFT JOIN hire_receipt hr ON hr.agent_id = a.id
           WHERE a.company_id = ?
           ORDER BY CASE WHEN a.id = ? THEN 0 ELSE 1 END, a.rowid ASC""",
        (company_id, founder_id or ""),
    ).fetchall()

    directory: dict[str, dict[str, Any]] = {}
    for idx, row in enumerate(rows):
        agent_id = str(row[0])
        is_founder = agent_id == founder_id
        scope = str(row[3]) if row[3] is not None else ""
        default_role = "CEO" if is_founder else "Operations & QA"
        default_name = (
            "Founder · CEO" if is_founder else agent_id.replace("-", " ").title()
        )
        raw_avatar = str(row[6]).strip() if row[6] is not None else ""
        avatar_variant = (
            raw_avatar
            if raw_avatar in ALLOWED_AVATAR_VARIANTS
            else _DEFAULT_AVATAR_VARIANTS[idx % len(_DEFAULT_AVATAR_VARIANTS)]
        )
        directory[agent_id] = {
            "agent_id": agent_id,
            "is_ceo": is_founder,
            "execution_profile": str(row[1]),
            "grant_id": None if row[2] is None else str(row[2]),
            "grant_scope": scope,
            "display_name": str(row[4]) if row[4] else default_name,
            "role_label": str(row[5]) if row[5] else default_role,
            "avatar_variant": avatar_variant,
            "monthly_budget_minor": int(row[7]) if row[7] is not None else 0,
            "archived": row[8] is not None,
            "archive_reason": None if row[9] is None else str(row[9]),
            "onboarding_state": None if row[10] is None else str(row[10]),
            "onboarding_purpose": None if row[11] is None else str(row[11]),
            "onboarding_attempts": int(row[12]) if row[12] is not None else 0,
            "allocated_turns": int(row[13]) if row[13] is not None else None,
        }
    return directory


def _active_restrictions_rows(
    db: sqlite3.Connection, company_id: str
) -> list[dict[str, Any]]:
    return [
        rec.to_dict() for rec in list_restrictions(db, company_id, active_only=False)
    ]


def _sum_gl_accounts(db: sqlite3.Connection) -> dict[str, int]:
    rows = db.execute(
        """SELECT account, SUM(amount_minor)
           FROM journal_line
           GROUP BY account"""
    ).fetchall()
    return {str(r[0]): int(r[1]) for r in rows}


def _sum_gl_accounts_by_currency(db: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = db.execute(
        """SELECT jl.account, je.currency, COALESCE(je.units_per_whole, 100), SUM(jl.amount_minor)
           FROM journal_line jl
           JOIN journal_entry je ON je.id = jl.entry_id
           GROUP BY jl.account, je.currency, COALESCE(je.units_per_whole, 100)
           ORDER BY jl.account ASC, je.currency ASC, COALESCE(je.units_per_whole, 100) ASC"""
    ).fetchall()
    return [
        {
            "account": str(r[0]),
            "currency": str(r[1]),
            "units_per_whole": int(r[2]),
            "balance_minor": int(r[3]),
        }
        for r in rows
    ]


_CLOSE_REASON_LABELS: dict[str, str] = {
    "missing-cost-receipt": "Missing cost receipt",
    "cash-mismatch": "Cash balance mismatch",
    "chart-mismatch": "Chart mapping mismatch",
    "unit-mismatch": "Currency unit mismatch",
    "unmatched-cost": "Unmatched cost",
    "undeclared-cost": "Undeclared cost",
}


def _humanize_close_reason(reason: str) -> str:
    clean = reason.strip()
    if not clean:
        return "Close issue"
    mapped = _CLOSE_REASON_LABELS.get(clean)
    if mapped is not None:
        return mapped
    return clean.replace("-", " ").replace("_", " ").capitalize()


def _format_close_reference(reference: Any) -> tuple[list[str], str]:
    if isinstance(reference, list):
        parts = [
            str(item) for item in reference if item is not None and str(item).strip()
        ]
        return parts, " · ".join(parts)
    if isinstance(reference, tuple):
        parts = [
            str(item) for item in reference if item is not None and str(item).strip()
        ]
        return parts, " · ".join(parts)
    if reference is None:
        return [], ""
    text = str(reference).strip()
    return ([text] if text else []), text


def _close_issues_summary(
    db: sqlite3.Connection,
    *,
    directory: dict[str, dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    rows = db.execute(
        """SELECT request_id, scope, supersedes, request, receipt, assessed_ns
           FROM accounting_close
           ORDER BY rowid DESC"""
    ).fetchall()
    closes: list[dict[str, Any]] = []
    for r in rows:
        req = _json_loads_safe(str(r[3]), {})
        rec = _json_loads_safe(str(r[4]), {})
        raw_issues = rec.get("issues", []) if isinstance(rec, dict) else []
        if not isinstance(raw_issues, list):
            raw_issues = []

        normalized_issues: list[dict[str, Any]] = []
        for raw_issue in raw_issues:
            if isinstance(raw_issue, dict):
                reason = str(
                    raw_issue.get("reason") or raw_issue.get("detail") or "issue"
                )
                owner = str(raw_issue.get("owner") or "")
                owner_name = (
                    directory.get(owner, {}).get("display_name", owner)
                    if directory and owner
                    else owner
                )
                ref_parts, ref_label = _format_close_reference(
                    raw_issue.get("reference")
                )
                normalized = dict(raw_issue)
                normalized["reason"] = reason
                normalized["reason_label"] = _humanize_close_reason(reason)
                normalized["owner"] = owner
                normalized["owner_name"] = owner_name
                normalized["reference"] = ref_parts
                normalized["reference_label"] = ref_label
                normalized_issues.append(normalized)
            else:
                text = str(raw_issue)
                normalized_issues.append(
                    {
                        "reason": text,
                        "reason_label": _humanize_close_reason(text),
                        "detail": text,
                        "owner": "",
                        "owner_name": "",
                        "reference": [],
                        "reference_label": "",
                    }
                )

        explicit_status = (
            str(rec.get("status")).strip()
            if isinstance(rec, dict)
            and isinstance(rec.get("status"), str)
            and str(rec.get("status")).strip()
            else None
        )
        status = explicit_status or (
            "closed" if not normalized_issues else "open_issues"
        )

        from_date = (
            str(req["from_date"])
            if isinstance(req, dict) and req.get("from_date")
            else None
        )
        through_date = (
            str(req["through_date"])
            if isinstance(req, dict) and req.get("through_date")
            else None
        )
        cash_account = (
            str(req["cash_account"])
            if isinstance(req, dict) and req.get("cash_account")
            else None
        )
        currency = (
            str(req["currency"])
            if isinstance(req, dict) and req.get("currency")
            else None
        )
        units_per_whole = (
            int(req["units_per_whole"])
            if isinstance(req, dict) and isinstance(req.get("units_per_whole"), int)
            else 100
        )
        explicit_period = (
            str(req["period"]).strip()
            if isinstance(req, dict)
            and isinstance(req.get("period"), str)
            and str(req.get("period")).strip()
            else None
        )
        if explicit_period:
            period: str | None = explicit_period
        elif from_date and through_date:
            period = (
                from_date
                if from_date == through_date
                else f"{from_date} to {through_date}"
            )
        else:
            period = from_date or through_date

        raw_scope = str(r[1])
        if cash_account and currency:
            scope_label = f"{cash_account} · {currency}"
        else:
            parsed_scope = _json_loads_safe(raw_scope, None)
            if isinstance(parsed_scope, list) and len(parsed_scope) >= 4:
                scope_label = f"{parsed_scope[2]} · {parsed_scope[3]}"
                if period is None and parsed_scope[0] and parsed_scope[1]:
                    period = (
                        str(parsed_scope[0])
                        if parsed_scope[0] == parsed_scope[1]
                        else f"{parsed_scope[0]} to {parsed_scope[1]}"
                    )
            else:
                scope_label = raw_scope

        entry = {
            "request_id": str(r[0]),
            "scope": raw_scope,
            "scope_label": scope_label,
            "supersedes": None if r[2] is None else str(r[2]),
            "status": status,
            "assessed_ns": None if r[5] is None else int(r[5]),
            "issues": normalized_issues,
            "period": period,
            "from_date": from_date,
            "through_date": through_date,
            "cash_account": cash_account,
            "currency": currency,
            "units_per_whole": units_per_whole,
            "book_cash_minor": (
                int(rec["book_cash_minor"])
                if isinstance(rec, dict) and isinstance(rec.get("book_cash_minor"), int)
                else None
            ),
            "cash_difference_minor": (
                int(rec["cash_difference_minor"])
                if isinstance(rec, dict)
                and isinstance(rec.get("cash_difference_minor"), int)
                else None
            ),
        }
        closes.append(entry)

    superseded_ids = {c["supersedes"] for c in closes if c["supersedes"]}
    open_issues: list[dict[str, Any]] = []
    for close in closes:
        if close["request_id"] in superseded_ids:
            continue
        for issue in close["issues"]:
            open_issues.append(
                issue
                | {
                    "close_request_id": close["request_id"],
                    "period": close["period"],
                    "scope_label": close["scope_label"],
                }
            )
    return closes, open_issues


def _resolve_agent_live_states(
    db: sqlite3.Connection,
    company_id: str,
    directory: dict[str, dict[str, Any]],
) -> tuple[
    dict[str, dict[str, Any]],
    dict[str, dict[str, Any]],
    dict[str, dict[str, Any]],
]:
    """Compute representative run, latest work item, and unified live status per agent."""
    active_runs: dict[str, dict[str, Any]] = {}
    run_wait_keys: dict[str, str | None] = {}
    for r in db.execute(
        """SELECT run_id, agent_id, work_item_id, duty_kind, status,
                  fencing_token, budget_ceiling_minor, updated_at_ns, wait_event_key
           FROM work_runs
           WHERE company_id = ?
           ORDER BY CASE status WHEN 'running' THEN 0 WHEN 'waiting' THEN 1 ELSE 2 END,
                    updated_at_ns DESC, rowid DESC""",
        (company_id,),
    ).fetchall():
        aid = str(r[1])
        if aid not in active_runs:
            active_runs[aid] = {
                "run_id": str(r[0]),
                "work_item_id": str(r[2]),
                "duty_kind": str(r[3]),
                "status": str(r[4]),
                "fencing_token": int(r[5]),
                "budget_ceiling_minor": int(r[6]),
                "updated_at_ns": int(r[7]),
            }
            raw_wait_key = r[8]
            run_wait_keys[aid] = (
                str(raw_wait_key).strip()
                if isinstance(raw_wait_key, str) and raw_wait_key.strip()
                else None
            )

    latest_items: dict[str, dict[str, Any]] = {}
    for r in db.execute(
        """SELECT work_item_id, owner_agent_id, duty_kind, state, payload_json, updated_at_ns
           FROM work_items
           WHERE company_id = ? AND duty_kind != 'company.founding'
           ORDER BY updated_at_ns DESC, rowid DESC""",
        (company_id,),
    ).fetchall():
        aid = str(r[1])
        if aid not in latest_items:
            p = _json_loads_safe(str(r[4]), {})
            summary = (
                str(p.get("summary") or p.get("title") or r[2])
                if isinstance(p, dict)
                else str(r[2])
            )
            latest_items[aid] = {
                "work_item_id": str(r[0]),
                "duty_kind": str(r[2]),
                "state": str(r[3]),
                "summary": summary,
                "updated_at_ns": int(r[5]),
            }

    open_peer_by_id: dict[str, tuple[str, str, dict[str, Any]]] = {}
    for r in db.execute(
        """SELECT request_id, requester_agent_id, recipient_agent_id,
                  requester_work_item_id, question
           FROM work_peer_requests
           WHERE company_id = ? AND state = 'open'""",
        (company_id,),
    ).fetchall():
        req_id = str(r[0])
        req_aid = str(r[1])
        recip_aid = str(r[2])
        req_work_item_id = str(r[3])
        open_peer_by_id[req_id] = (
            req_aid,
            req_work_item_id,
            {
                "kind": "peer",
                "agent_id": recip_aid,
                "agent_name": directory.get(recip_aid, {}).get(
                    "display_name", recip_aid
                ),
                "request_id": req_id,
                "question": str(r[4]),
            },
        )

    open_board_by_id: dict[str, tuple[str, dict[str, Any]]] = {}
    for r in db.execute(
        """SELECT question_id, created_by_agent_id, title
           FROM decision_question
           WHERE company_id = ? AND state = 'open'""",
        (company_id,),
    ).fetchall():
        q_id = str(r[0])
        open_board_by_id[q_id] = (
            str(r[1]),
            {
                "kind": "board",
                "question_id": q_id,
                "title": str(r[2]),
            },
        )

    live_states: dict[str, dict[str, Any]] = {}
    for aid, info in directory.items():
        run = active_runs.get(aid)
        item = latest_items.get(aid)
        waiting_on: dict[str, Any] | None = None
        if info["archived"]:
            live_status = "archived"
            avatar_state = "done"
        elif info["onboarding_state"] == "blocked":
            live_status = "blocked"
            avatar_state = "blocked"
        elif run and run["status"] == "running":
            live_status = "working"
            avatar_state = "working"
        elif run and run["status"] == "waiting":
            live_status = "waiting"
            avatar_state = "waiting"
            wait_key = run_wait_keys.get(aid)
            if wait_key:
                if wait_key.startswith("peer_response:"):
                    req_id = wait_key.removeprefix("peer_response:")
                    peer_entry = open_peer_by_id.get(req_id)
                    if (
                        peer_entry is not None
                        and peer_entry[0] == aid
                        and peer_entry[1] == run["work_item_id"]
                    ):
                        waiting_on = peer_entry[2]
                else:
                    candidate_qid = wait_key
                    for prefix in (
                        "decision_question:",
                        "board_decision:",
                        "decision:",
                        "approval:",
                    ):
                        if wait_key.startswith(prefix):
                            candidate_qid = wait_key.removeprefix(prefix)
                            break
                    board_entry = open_board_by_id.get(candidate_qid)
                    if board_entry is not None:
                        waiting_on = board_entry[1]
        elif item and item["state"] in ("due", "scheduled"):
            live_status = "ready"
            avatar_state = "ready"
        else:
            live_status = "idle"
            avatar_state = "ready"
        live_states[aid] = {
            "live_status": live_status,
            "avatar_state": avatar_state,
            "active_run": run,
            "waiting_on": waiting_on,
        }
    return active_runs, latest_items, live_states


def projection_etag(payload: dict[str, Any], event_seq: int) -> str:
    """Compute a stable ETag over projection payload excluding volatile as_of_ns."""
    stable = {k: v for k, v in payload.items() if k != "as_of_ns"}
    digest = sha256(
        json.dumps(stable, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:16]
    return f'"{digest}:{event_seq}"'
