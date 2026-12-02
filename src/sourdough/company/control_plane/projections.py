"""Pure read-only Control Plane projections over the 16 Core SQLite tables and registered Domains.

Zero direct writes, zero hardcoded domain names, and zero private Desk memory content leaks.
"""

from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from time import time_ns
from typing import Any

from ...errors import DomainRefused
from ...foundation import desk_fs, git_helper
from ...foundation.desk_fs import (
    MEMORY_SUMMARY_NOTICE,
    collect_memory_summary,
    resolve_desk_root,
)
from ...foundation.storage.db import store_dir_from_connection
from .. import access, events, inbox, interactions, ledger, timers
from ..gateway import CompanyGateway
from ..memory_index import resolve_item_channel_scope
from ..vault import CompanyVault
from .protocol import CONTROL_PLANE_VERSION

_AVATAR_VARIANTS = ("cobalt", "amber", "emerald", "plum", "coral", "teal")


def _safe_memory_summary(
    desk_path: Any,
    *,
    store_dir: Path | None = None,
) -> dict[str, Any]:
    raw = str(desk_path or "").strip()
    empty_summary: dict[str, Any] = {
        "file_count": 0,
        "total_bytes": 0,
        "memory_md_lines": 0,
        "memory_md_bytes": 0,
        "last_episode_date": None,
        "last_dream_at_ns": None,
        "completed_shifts_since_dream": 0,
        "last_version_id": None,
        "available_version_ids": [],
        "notice": MEMORY_SUMMARY_NOTICE,
    }
    if not raw:
        return empty_summary
    try:
        resolved = resolve_desk_root(store_dir, raw)
    except DomainRefused:
        return empty_summary
    return collect_memory_summary(resolved)


def _avatar_for_agent(agent_id: str, index: int) -> str:
    return _AVATAR_VARIANTS[
        (sum(ord(c) for c in agent_id) + index) % len(_AVATAR_VARIANTS)
    ]


def _latest_event_seq(conn: sqlite3.Connection, company_id: str) -> int:
    return events.latest_event_seq(conn, company_id)


def _active_domains(conn: sqlite3.Connection, company_id: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        """SELECT domain_name, version, status, manifest_json, installed_at_ns
             FROM domain_plugin
            WHERE company_id = ? AND status = 'active'
            ORDER BY domain_name ASC""",
        (company_id,),
    ).fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        item = dict(r)
        item["manifest"] = json.loads(item.get("manifest_json") or "{}")
        out.append(item)
    return out


def _pause_to_restriction(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "pause_id": str(row["pause_id"]),
        "restriction_id": str(row["pause_id"]),
        "cause_category": str(row["cause_category"]),
        "scope_ref": str(row["scope_ref"]),
        "revision": int(row["revision"]),
        "restriction_revision": int(row["revision"]),
        "status": str(row["status"]),
        "active": str(row["status"]) == "active",
        "operator_releasable": True,
        "reason": str(row["reason"]),
        "triggered_by": str(row["triggered_by"]),
        "released_by": row.get("released_by"),
        "recorded_at_ns": int(row["created_at_ns"]),
        "cleared_at_ns": row.get("released_at_ns"),
        "last_command_id": None,
    }


VALID_AVATAR_STATES: frozenset[str] = frozenset(
    {"ready", "thinking", "working", "waiting", "blocked", "done"}
)


def _agent_live_status(
    agent: Mapping[str, Any],
    *,
    company_paused: bool,
    agent_paused: bool = False,
    running_row: Mapping[str, Any] | None,
    waiting_row: Mapping[str, Any] | None,
) -> tuple[str, str]:
    if agent["status"] == "retired":
        return ("archived", "done")
    if company_paused or agent_paused:
        return ("paused", "blocked")
    if running_row is not None:
        return ("working", "working")
    if waiting_row is not None:
        return ("waiting", "waiting")
    return ("ready", "ready")


def _roles_for_agent(
    conn: sqlite3.Connection, company_id: str, agent_id: str
) -> list[str]:
    grants = access.list_active_grants(conn, company_id, agent_id)
    return sorted({str(g["role_name"]) for g in grants if g.get("role_name")})


def build_meta_payload(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    store_key: str,
    incarnation_id: str,
    daemon_pid: int,
    principal_id: str | None = None,
    resident_health: Mapping[str, Any] | None = None,
    artifact_dir: Path | None = None,
) -> dict[str, Any]:
    company = access.get_principal(conn, company_id, company_id)
    boards = access.list_principals(conn, company_id, kind="board", status="active")
    agents = access.list_principals(conn, company_id, kind="agent", status="active")
    founder_id = str(agents[0]["principal_id"]) if agents else None
    active_pauses = access.list_active_pauses(conn, company_id)
    company_paused = any(p["scope_ref"] == "company:all" for p in active_pauses)
    open_approvals = interactions.list_approvals(conn, company_id, status="open")
    domains = _active_domains(conn, company_id)
    charter_text = interactions.read_company_charter(
        conn, company_id, artifact_dir=artifact_dir
    )
    resolved_board = principal_id or (
        str(boards[0]["principal_id"]) if boards else "board-owner"
    )

    return {
        "control_plane_version": CONTROL_PLANE_VERSION,
        "company_id": company_id,
        "company_name": str(company["display_name"]),
        "charter_revision": "1",
        "charter_text": charter_text,
        "founder_id": founder_id,
        "store_key": store_key,
        "service_incarnation_id": incarnation_id,
        "schema_version": 1,
        "operational_status": "paused" if company_paused else "live",
        "active_pauses": [_pause_to_restriction(p) for p in active_pauses],
        "active_domains": [d["domain_name"] for d in domains],
        "domain_manifests": [d["manifest"] for d in domains],
        "daemon_pid": daemon_pid,
        "event_seq": _latest_event_seq(conn, company_id),
        "board_access": {
            "bootstrap_locked": False,
            "role": "board_control",
            "principal_id": resolved_board,
            "binding_revision": 1,
        },
        "pending_approvals_count": len(open_approvals),
        "active_restrictions_count": len(active_pauses),
        "supported_projections": [
            "agents-graph",
            "agent-detail",
            "messages",
            "approvals",
            "finance",
            "org",
            "pauses",
            "restrictions",
            "system-audit",
            "system-safety",
            "extensions/<domain>/<projection_id>",
        ],
        "supported_commands": {
            "company.pause": ["1"],
            "company.emergency_shutdown": ["1"],
            "company.resume": ["1"],
            "channel.post": ["1"],
            "approval.decide": ["1"],
            "principal.hire": ["1"],
            "principal.role_change": ["1"],
            "principal.retire": ["1"],
            "principal.update_runtime_binding": ["1"],
            "grant.issue": ["1"],
            "grant.revoke": ["1"],
            "role.create": ["1"],
            "skill.rollback": ["1"],
            "desk.rollback_memory": ["1"],
        },
        "resident_health": dict(resident_health) if resident_health else None,
    }


def _enrich_active_run(
    running: Mapping[str, Any],
    live_shift: Mapping[str, Any] | None,
) -> dict[str, Any]:
    base: dict[str, Any] = {
        "run_id": str(running["run_id"] or ""),
        "item_id": str(running["item_id"]),
        "event_id": str(running["event_id"]),
        "topic": str(running["topic"]),
        "status": "running",
        "fencing_token": int(running["fencing_token"] or 0),
        "budget_ceiling_minor": 0,
        "updated_at_ns": int(running["updated_at_ns"]),
    }
    if live_shift is not None and str(live_shift.get("run_id") or "") == base["run_id"]:
        base["current_phase"] = str(live_shift.get("current_phase") or "thinking")
        base["last_tool_action"] = live_shift.get("last_tool_action")
        base["last_tool_ok"] = live_shift.get("last_tool_ok")
        base["tool_calls_count"] = int(live_shift.get("tool_calls_count") or 0)
        base["started_at_ns"] = int(live_shift.get("started_at_ns") or 0)
        base["last_activity_at_ns"] = int(live_shift.get("last_activity_at_ns") or 0)
    return base


def build_agents_graph_projection(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    store_dir: Path | None = None,
    active_shifts: Sequence[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    now = time_ns()
    seq = _latest_event_seq(conn, company_id)
    live_by_agent = {
        str(s.get("agent_id") or ""): s
        for s in active_shifts
        if str(s.get("agent_id") or "")
    }
    effective_store_dir = (
        store_dir.absolute()
        if store_dir is not None
        else store_dir_from_connection(conn)
    )
    active_pauses = access.list_active_pauses(conn, company_id)
    company_paused = any(p["scope_ref"] == "company:all" for p in active_pauses)
    paused_agent_scopes = {
        str(p["scope_ref"])
        for p in active_pauses
        if str(p["scope_ref"]).startswith("agent:")
    }
    agents = access.list_principals(conn, company_id, kind="agent")
    all_inbox = inbox.list_inbox(
        conn,
        company_id,
        states=("running", "batched", "queued", "waiting"),
        limit=500,
    )
    all_timers = timers.list_timers(conn, company_id)
    all_subscriptions = events.list_subscriptions(conn, company_id)
    all_artifacts = interactions.list_artifacts(conn, company_id)
    roles = access.list_roles(conn, company_id)

    inbox_by_agent: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in all_inbox:
        inbox_by_agent[str(item["agent_id"])].append(item)

    timers_by_owner: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for tmr in all_timers:
        timers_by_owner[str(tmr["owner_id"])].append(tmr)

    subs_by_agent: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for sub in all_subscriptions:
        subs_by_agent[str(sub["agent_id"])].append(sub)

    artifacts_by_author: dict[str, int] = defaultdict(int)
    for art in all_artifacts:
        artifacts_by_author[str(art["author_id"])] += 1

    nodes: list[dict[str, Any]] = []
    for idx, agent in enumerate(agents):
        aid = str(agent["principal_id"])
        agent_inbox = inbox_by_agent.get(aid, [])
        running = next((q for q in agent_inbox if q["state"] == "running"), None)
        waiting = next((q for q in agent_inbox if q["state"] == "waiting"), None)
        queued_items = [q for q in agent_inbox if q["state"] == "queued"]
        agent_timers = [
            t for t in timers_by_owner.get(aid, []) if str(t["status"]) == "active"
        ]
        agent_subs = [s for s in subs_by_agent.get(aid, []) if int(s["enabled"]) == 1]
        agent_roles = _roles_for_agent(conn, company_id, aid)
        live_status, avatar_state = _agent_live_status(
            agent,
            company_paused=company_paused,
            agent_paused=(f"agent:{aid}" in paused_agent_scopes),
            running_row=running,
            waiting_row=waiting,
        )
        current_task = ""
        active_run = None
        if running is not None:
            batched_count = sum(
                1
                for q in agent_inbox
                if q["state"] == "batched" and q.get("run_id") == running.get("run_id")
            )
            batch_suffix = f" (+{batched_count} batched)" if batched_count > 0 else ""
            live_shift = live_by_agent.get(aid)
            active_run = _enrich_active_run(running, live_shift)
            tool_action = active_run.get("last_tool_action")
            if tool_action:
                current_task = f"{running['topic']} · {tool_action}{batch_suffix}"
            else:
                current_task = f"{running['topic']} ({running['resource_ref'] or 'company'}){batch_suffix}"
        elif queued_items:
            current_task = f"{len(queued_items)} in Inbox ({queued_items[0]['topic']})"
        elif company_paused:
            current_task = "Paused (company:all)"
        else:
            parts: list[str] = []
            if agent_timers:
                parts.append(f"{len(agent_timers)} timer(s)")
            if agent_subs:
                parts.append(f"{len(agent_subs)} subscription(s)")
            current_task = ", ".join(parts) if parts else "Ready"

        nodes.append(
            {
                "agent_id": aid,
                "display_name": str(agent["display_name"]),
                "role_label": str(
                    agent["title"] or ", ".join(agent_roles) or "Employee"
                ),
                "roles": agent_roles,
                "is_ceo": "founder" in agent_roles or idx == 0,
                "avatar_variant": _avatar_for_agent(aid, idx),
                "avatar_state": avatar_state,
                "live_status": live_status,
                "waiting_on": None,
                "archived": agent["status"] == "retired",
                "current_task": current_task,
                "active_run": active_run,
                "runtime_binding": agent.get("runtime_binding"),
                "last_event_seq": int(agent.get("last_event_seq") or 0),
                "queued_count": len(queued_items),
                "timers_count": len(agent_timers),
                "subscriptions_count": len(agent_subs),
                "inbox_items": queued_items[:10],
                "timers": agent_timers,
                "subscriptions": agent_subs,
                "monthly_budget_minor": 0,
                "memory_summary": _safe_memory_summary(
                    agent.get("desk_path"), store_dir=effective_store_dir
                ),
                "published_count": artifacts_by_author.get(aid, 0),
                "grant_scope": ", ".join(agent_roles) or "direct",
            }
        )

    return {
        "projection": "agents-graph-v1",
        "company_id": company_id,
        "as_of_ns": now,
        "event_seq": seq,
        "default_view_mode": "list",
        "company_control": {
            "operational_status": "paused" if company_paused else "live",
            "active_pauses": [_pause_to_restriction(p) for p in active_pauses],
            "per_agent_controls_allowed": False,
        },
        "roles_summary": [
            {
                "role_id": r["role_id"],
                "name": r["name"],
                "action_count": len(r["action_patterns"]),
            }
            for r in roles
        ],
        "inbox": [
            q
            for q in all_inbox
            if q["state"] in ("running", "batched", "queued", "waiting")
        ],
        "timers": [t for t in all_timers if str(t["status"]) == "active"],
        "subscriptions": [s for s in all_subscriptions if int(s["enabled"]) == 1],
        "nodes": nodes,
        "edges": [],
    }


def build_agent_detail_projection(
    conn: sqlite3.Connection,
    company_id: str,
    agent_id: str,
    *,
    store_dir: Path | None = None,
    active_shifts: Sequence[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    now = time_ns()
    seq = _latest_event_seq(conn, company_id)
    live_shift = next(
        (s for s in active_shifts if str(s.get("agent_id") or "") == agent_id),
        None,
    )
    effective_store_dir = (
        store_dir.absolute()
        if store_dir is not None
        else store_dir_from_connection(conn)
    )
    agent = access.get_principal(conn, company_id, agent_id)
    active_pauses = access.list_active_pauses(conn, company_id)
    company_paused = any(p["scope_ref"] == "company:all" for p in active_pauses)
    agent_paused = any(p["scope_ref"] == f"agent:{agent_id}" for p in active_pauses)
    active_inbox = inbox.list_inbox(
        conn,
        company_id,
        agent_id=agent_id,
        states=("running", "batched", "queued", "waiting"),
        limit=200,
    )
    recent_inbox = inbox.list_inbox(conn, company_id, agent_id=agent_id, limit=100)
    seen_item_ids: set[str] = set()
    agent_inbox: list[dict[str, Any]] = []
    for row_item in (*active_inbox, *recent_inbox):
        iid = str(row_item["item_id"])
        if iid not in seen_item_ids:
            seen_item_ids.add(iid)
            agent_inbox.append(row_item)
    agent_timers = timers.list_timers(conn, company_id, owner_id=agent_id)
    agent_subs = events.list_subscriptions(conn, company_id, agent_id=agent_id)
    grants = access.list_active_grants(conn, company_id, agent_id, now_ns=now)
    role_names = sorted({str(g["role_name"]) for g in grants if g.get("role_name")})
    artifacts = [
        a
        for a in interactions.list_artifacts(conn, company_id)
        if a["author_id"] == agent_id or a["custodian_id"] == agent_id
    ]
    approvals = [
        a
        for a in interactions.list_approvals(conn, company_id, limit=100)
        if a["requester_id"] == agent_id or a.get("decided_by") == agent_id
    ]
    messages = [
        m
        for m in interactions.list_messages(conn, company_id, limit=100)
        if m["sender_id"] == agent_id
    ]

    running = next((q for q in agent_inbox if q["state"] == "running"), None)
    waiting = next((q for q in agent_inbox if q["state"] == "waiting"), None)
    live_status, avatar_state = _agent_live_status(
        agent,
        company_paused=company_paused,
        agent_paused=agent_paused,
        running_row=running,
        waiting_row=waiting,
    )
    binding = agent.get("runtime_binding") or {}
    mem_summary = _safe_memory_summary(
        agent.get("desk_path"), store_dir=effective_store_dir
    )
    principals_by_id = {
        str(p["principal_id"]): str(p["display_name"])
        for p in access.list_principals(conn, company_id)
    }

    return {
        "projection": "agent-detail-v1",
        "company_id": company_id,
        "as_of_ns": now,
        "event_seq": seq,
        "company_control": {
            "operational_status": "paused" if company_paused else "live",
            "active_pauses": [_pause_to_restriction(p) for p in active_pauses],
            "per_agent_controls_allowed": False,
        },
        "profile": {
            "agent_id": agent_id,
            "display_name": str(agent["display_name"]),
            "role_label": str(agent["title"] or ", ".join(role_names) or "Employee"),
            "roles": role_names,
            "is_ceo": "founder" in role_names,
            "avatar_variant": _avatar_for_agent(agent_id, 0),
            "avatar_state": avatar_state,
            "live_status": live_status,
            "archived": agent["status"] == "retired",
            "last_event_seq": int(agent.get("last_event_seq") or 0),
            "current_task": (
                f"{running['topic']} · {live_shift['last_tool_action']}"
                if running
                and live_shift is not None
                and live_shift.get("last_tool_action")
                and str(live_shift.get("run_id") or "") == str(running["run_id"] or "")
                else (
                    f"{running['topic']} ({running['resource_ref'] or 'company'})"
                    if running
                    else "Ready"
                )
            ),
            "active_run": (
                _enrich_active_run(running, live_shift) if running else None
            ),
            "monthly_budget_minor": 0,
            "memory_summary": mem_summary,
            "published_count": len(artifacts),
            "grant_scope": ", ".join(role_names) or "direct",
            "execution_profile": str(binding.get("adapter") or "default"),
            "grant_id": str(grants[0]["grant_id"]) if grants else None,
            "archive_reason": None,
            "allocated_turns": None,
        },
        "runtime_binding": {
            "provider": str(binding.get("provider") or ""),
            "model": str(binding.get("model") or ""),
            "adapter": str(binding.get("adapter") or ""),
            "revision": "1",
            "sandbox_backend": "isolated_desk",
            "updated_at_ns": int(agent["created_at_ns"]),
        },
        "active_grants": [
            {
                "grant_id": g["grant_id"],
                "role_name": g.get("role_name"),
                "action_pattern": g.get("action_pattern"),
                "resource_pattern": g["resource_pattern"],
                "expires_at_ns": g.get("expires_at_ns"),
            }
            for g in grants
        ],
        "inbox": agent_inbox,
        "timers": agent_timers,
        "subscriptions": agent_subs,
        "desk_workspace": {
            "execution_profile": str(binding.get("adapter") or "default"),
            "desk_manifest_revision": "v1",
            "memory_summary": mem_summary,
            "published_count": len(artifacts),
            "work_run_count": len(agent_inbox),
        },
        "authority_budget": {
            "grant_id": str(grants[0]["grant_id"]) if grants else None,
            "grant_scope": ", ".join(role_names) or "direct",
            "can_hire": any(r == "founder" for r in role_names),
            "hiring_slots": None,
            "hiring_turns": None,
            "monthly_budget_minor": 0,
            "allocated_turns": None,
            "prohibitions": [
                "No direct SQLite DB access",
                "No raw Vault credentials",
                "No unmediated external egress",
            ],
        },
        "tabs": {
            "inbox_items": [
                {
                    "item_id": str(q["item_id"]),
                    "run_id": str(q["run_id"] or q["item_id"]),
                    "event_id": str(q["event_id"]),
                    "topic": str(q["topic"]),
                    "priority_tier": int(q["priority_tier"]),
                    "state": str(q["state"]),
                    "resource_ref": str(q["resource_ref"]),
                    "fencing_token": int(q["fencing_token"] or 0),
                    "attempt_count": int(q["attempt_count"]),
                    "next_attempt_at_ns": int(q["next_attempt_at_ns"]),
                    "payload": q["payload"],
                    "last_error": q.get("last_error"),
                    "created_at_ns": int(q["created_at_ns"]),
                    "updated_at_ns": int(q["updated_at_ns"]),
                }
                for q in agent_inbox
            ],
            "timers": agent_timers,
            "subscriptions": agent_subs,
            "interactions_and_talks": [
                {
                    "message_id": str(m["message_id"]),
                    "project_id": str(m["channel_id"]),
                    "sender_id": str(m["sender_id"]),
                    "sender_name": principals_by_id.get(
                        str(m["sender_id"]), str(m["sender_id"])
                    ),
                    "sender_role": str(agent["title"] or "Employee"),
                    "body": str(m["body"]),
                    "asset_id": m.get("artifact_id"),
                    "audience": [str(m["channel_id"])],
                }
                for m in messages
            ],
            "published_reports": [
                {
                    "asset_id": str(a["artifact_id"]),
                    "project_id": str(a.get("channel_id") or "general"),
                    "work_item_id": str(a["artifact_id"]),
                    "audience": [str(a["visibility"])],
                    "content": str(a["title"]),
                }
                for a in artifacts
            ],
            "approvals": approvals,
        },
    }


def _classify_desk_file_kind(relpath: str) -> str:
    if relpath == "MEMORY.md":
        return "memory_index"
    if relpath == "AGENTS.md":
        return "instruction"
    if relpath.startswith("skills/"):
        return "skill"
    if relpath.startswith("memory/") and relpath.count("/") == 1:
        return "episode"
    return "memory"


def build_agent_desk_projection(
    conn: sqlite3.Connection,
    company_id: str,
    agent_id: str,
    *,
    store_dir: Path | None = None,
    vault: CompanyVault | None = None,
    file_path: str | None = None,
    commit_sha: str | None = None,
) -> dict[str, Any]:
    """Read-only Desk Explorer projection: non-restricted Desk files, scrubbed content, Git commits, and commit diffs."""
    now = time_ns()
    ev_seq = _latest_event_seq(conn, company_id)
    effective_store_dir = (
        store_dir if store_dir is not None else store_dir_from_connection(conn)
    )
    agent = access.find_principal(conn, company_id, agent_id)
    if agent is None or str(agent["kind"]) != "agent":
        raise DomainRefused(f"Unknown agent principal: {agent_id}")

    def _scrub(text: str) -> str:
        if vault is not None:
            return vault.scrub_text(text)
        cleaned, _n = desk_fs.scrub_secret_patterns_with_count(text)
        return cleaned

    raw_desk = str(agent.get("desk_path") or "").strip()
    if not raw_desk:
        return {
            "projection": "agent-desk-v1",
            "company_id": company_id,
            "agent_id": agent_id,
            "as_of_ns": now,
            "event_seq": ev_seq,
            "files": [],
            "selected_file": None,
            "commits": [],
            "selected_commit": None,
            "rollback_versions": [],
        }

    desk_root = resolve_desk_root(effective_store_dir, raw_desk, principal_id=agent_id)
    restricted_refs: set[str] = set()
    restricted_tks: set[str] = set()
    for ch in interactions.list_channels(conn, company_id):
        if str(ch.get("visibility") or "company") == "members":
            cid_ch = str(ch["channel_id"])
            restricted_refs.add(f"channel:{cid_ch}")
            restricted_tks.add(
                desk_fs.derive_thread_key(
                    topic="message:posted",
                    resource_ref=f"channel:{cid_ch}",
                    payload={"channel_id": cid_ch},
                    run_id="",
                )
            )

    running_items = inbox.list_inbox(
        conn,
        company_id,
        agent_id=agent_id,
        states=("running", "batched"),
        limit=20,
    )
    has_running_members_shift = False
    for r in running_items:
        pl = r.get("payload") if isinstance(r.get("payload"), Mapping) else {}
        ev_pl = (
            pl.get("event_payload")
            if isinstance(pl.get("event_payload"), Mapping)
            else {}
        )
        sc_k, _sc_tk, _sc_ref = resolve_item_channel_scope(
            conn,
            company_id,
            topic=str(r.get("topic") or ""),
            resource_ref=str(r.get("resource_ref") or ""),
            payload=pl,
            bundled_events=(
                (
                    {
                        "topic": str(r.get("topic") or ""),
                        "resource_ref": str(r.get("resource_ref") or ""),
                        "payload": ev_pl,
                    },
                )
                if ev_pl
                else ()
            ),
        )
        if sc_k == "members":
            has_running_members_shift = True
            break

    files: list[dict[str, Any]] = []
    allowed_relpaths: set[str] = set()
    with desk_fs.desk_lock(desk_root):
        scoped_paths = frozenset(desk_fs.read_scope_manifest(desk_root).keys())
        active_guard = desk_fs.read_active_restricted_shift_guard(desk_root)
        guard_digests: Mapping[str, str] | None = None
        if active_guard is not None and isinstance(
            active_guard.get("pre_shift_digests"), Mapping
        ):
            guard_digests = active_guard["pre_shift_digests"]
        head_curated: dict[str, str] | None = None
        if guard_digests is None and has_running_members_shift:
            try:
                _head_sha, head_curated = git_helper.read_tree_curated_files(
                    desk_root, "HEAD", excluded_paths=scoped_paths
                )
            except DomainRefused:
                head_curated = {}

        agents_md = desk_root / "AGENTS.md"
        if agents_md.is_file() and not agents_md.is_symlink():
            files.append(
                {
                    "path": "AGENTS.md",
                    "bytes": int(agents_md.stat().st_size),
                    "kind": "instruction",
                }
            )
            allowed_relpaths.add("AGENTS.md")

        guarded_hidden_paths: set[str] = set()
        for rel, path, _st in desk_fs.iter_memory_files(desk_root):
            if rel in scoped_paths:
                continue
            if path.is_symlink() or not path.is_file():
                continue
            is_curated = rel == "MEMORY.md" or any(
                rel.startswith(f"memory/{sub}/")
                for sub in ("topics", "tasks", "procedures")
            )
            if is_curated and guard_digests is not None:
                try:
                    cur_sha = desk_fs.file_sha256(desk_root, rel)
                except (DomainRefused, OSError):
                    guarded_hidden_paths.add(rel)
                    continue
                if rel not in guard_digests or cur_sha != guard_digests.get(rel):
                    guarded_hidden_paths.add(rel)
                    continue
            elif is_curated and head_curated is not None:
                if rel not in head_curated:
                    guarded_hidden_paths.add(rel)
                    continue
                try:
                    live_txt = desk_fs.read_text_strict(desk_root, path, label=rel)
                except DomainRefused:
                    guarded_hidden_paths.add(rel)
                    continue
                if live_txt != head_curated[rel]:
                    guarded_hidden_paths.add(rel)
                    continue
            files.append(
                {
                    "path": rel,
                    "bytes": int(path.stat().st_size),
                    "kind": _classify_desk_file_kind(rel),
                }
            )
            allowed_relpaths.add(rel)

        skills_dir = desk_root / "skills"
        if skills_dir.is_dir() and not skills_dir.is_symlink():
            for sdir in sorted(skills_dir.iterdir(), key=lambda p: p.name):
                if sdir.is_symlink() or not sdir.is_dir():
                    continue
                sfile = sdir / "SKILL.md"
                if sfile.is_file() and not sfile.is_symlink():
                    rel = f"skills/{sdir.name}/SKILL.md"
                    files.append(
                        {
                            "path": rel,
                            "bytes": int(sfile.stat().st_size),
                            "kind": "skill",
                        }
                    )
                    allowed_relpaths.add(rel)

        # Prioritize MEMORY.md first, then curated memory/, daily logs, AGENTS.md, skills/.
        kind_order = {
            "memory_index": 0,
            "memory": 1,
            "episode": 2,
            "instruction": 3,
            "skill": 4,
        }
        files.sort(key=lambda f: (kind_order.get(str(f["kind"]), 9), str(f["path"])))

        target_path = (file_path or "").strip()
        if target_path:
            if target_path not in allowed_relpaths:
                raise DomainRefused(f"Desk file not accessible: {target_path!r}")
        elif "MEMORY.md" in allowed_relpaths:
            target_path = "MEMORY.md"
        elif files:
            target_path = str(files[0]["path"])

        selected_file: dict[str, Any] | None = None
        if target_path:
            abs_target = desk_fs.resolve_contained_path(desk_root, target_path)
            raw_content = desk_fs.read_text_strict(
                desk_root, abs_target, label=target_path
            )
            if (
                target_path.startswith("memory/")
                and target_path.count("/") == 1
                and target_path.endswith(".md")
            ):
                raw_content = desk_fs.redact_restricted_daily_episodes(
                    raw_content,
                    restricted_resource_refs=frozenset(restricted_refs),
                    restricted_thread_keys=frozenset(restricted_tks),
                )
            scrubbed = _scrub(raw_content)
            encoded = scrubbed.encode("utf-8", errors="replace")
            truncated = len(encoded) > 65_536
            if truncated:
                scrubbed = (
                    encoded[:65_536].decode("utf-8", errors="ignore")
                    + "\n... [file truncated]\n"
                )
            selected_file = {
                "path": target_path,
                "kind": _classify_desk_file_kind(target_path),
                "content": scrubbed,
                "bytes": len(encoded),
                "line_count": desk_fs.count_lines(scrubbed),
                "truncated": truncated,
            }

        commits = git_helper.list_desk_commits(desk_root, limit=30)
        for c in commits:
            c["subject"] = _scrub(str(c.get("subject") or ""))
        rollback_versions = desk_fs.list_memory_version_ids(desk_root, limit=20)

        selected_commit: dict[str, Any] | None = None
        clean_commit = (commit_sha or "").strip()
        if clean_commit:
            resolved_sha = git_helper.resolve_desk_git_ref(desk_root, clean_commit)
            if resolved_sha is None:
                raise DomainRefused(f"Unknown Desk Git commit: {clean_commit!r}")
            # Exclude current & historically members-scoped paths, unfinalized restricted-shift paths,
            # AND daily logs containing members-only episodes from raw Git diffs.
            diff_excluded = (
                set(scoped_paths)
                | desk_fs.read_redacted_history_paths(desk_root)
                | guarded_hidden_paths
            )
            for rel_f in allowed_relpaths:
                if (
                    rel_f.startswith("memory/")
                    and rel_f.count("/") == 1
                    and rel_f.endswith(".md")
                ):
                    try:
                        daily_txt = desk_fs.read_text_strict(
                            desk_root,
                            desk_fs.resolve_contained_path(desk_root, rel_f),
                            label=rel_f,
                        )
                        if any(
                            desk_fs.is_restricted_daily_section(
                                sec,
                                restricted_resource_refs=frozenset(restricted_refs),
                                restricted_thread_keys=frozenset(restricted_tks),
                            )
                            for _s, _e, sec in desk_fs.split_daily_log_sections(
                                daily_txt
                            )
                        ):
                            diff_excluded.add(rel_f)
                    except DomainRefused:
                        diff_excluded.add(rel_f)
            names_res = git_helper.run_git(
                desk_root,
                "show",
                "--no-renames",
                "--name-only",
                "--format=",
                resolved_sha,
                check=False,
            )
            if names_res.returncode == 0:
                for rel_c in (ln.strip() for ln in names_res.stdout.splitlines()):
                    if (
                        not rel_c
                        or rel_c in diff_excluded
                        or not (
                            rel_c.startswith("memory/")
                            and rel_c.count("/") == 1
                            and rel_c.endswith(".md")
                        )
                    ):
                        continue
                    for rev_spec in (
                        f"{resolved_sha}:{rel_c}",
                        f"{resolved_sha}^:{rel_c}",
                    ):
                        blob = git_helper.run_git(
                            desk_root, "show", rev_spec, check=False
                        )
                        if blob.returncode != 0 or not blob.stdout:
                            continue
                        if any(
                            desk_fs.is_restricted_daily_section(
                                sec,
                                restricted_resource_refs=frozenset(restricted_refs),
                                restricted_thread_keys=frozenset(restricted_tks),
                            )
                            for _s, _e, sec in desk_fs.split_daily_log_sections(
                                blob.stdout
                            )
                        ):
                            diff_excluded.add(rel_c)
                            break
            diff_obj = git_helper.show_desk_commit_diff(
                desk_root,
                resolved_sha,
                excluded_paths=diff_excluded,
                scrub_fn=_scrub,
            )
            selected_commit = diff_obj

    return {
        "projection": "agent-desk-v1",
        "company_id": company_id,
        "agent_id": agent_id,
        "as_of_ns": now,
        "event_seq": ev_seq,
        "files": files,
        "selected_file": selected_file,
        "commits": commits,
        "selected_commit": selected_commit,
        "rollback_versions": rollback_versions,
    }


def build_messages_projection(
    conn: sqlite3.Connection, company_id: str
) -> dict[str, Any]:
    now = time_ns()
    seq = _latest_event_seq(conn, company_id)
    principals = {
        str(p["principal_id"]): p for p in access.list_principals(conn, company_id)
    }
    agents = [p for p in principals.values() if p["kind"] == "agent"]
    founder = agents[0] if agents else None
    founder_id = str(founder["principal_id"]) if founder else "agent-founder"
    channels = interactions.list_channels(conn, company_id)
    all_messages = interactions.list_messages(conn, company_id, limit=300)

    by_channel: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for m in all_messages:
        by_channel[str(m["channel_id"])].append(m)

    board_msgs = []
    for m in by_channel.get("board", []):
        sender = principals.get(str(m["sender_id"]))
        sender_kind = "board" if sender and sender["kind"] == "board" else "ceo"
        board_msgs.append(
            {
                "message_id": str(m["message_id"]),
                "sender_kind": sender_kind,
                "sender_id": str(m["sender_id"]),
                "sender_name": str(sender["display_name"])
                if sender
                else str(m["sender_id"]),
                "body": str(m["body"]),
                "context_ref": None,
                "command_id": None,
                "delivery_state": "delivered",
                "recorded_at_ns": int(m["created_at_ns"]),
            }
        )

    internal_channels = []
    for ch in channels:
        if ch["channel_id"] == "board":
            continue
        ch_msgs = []
        for m in by_channel.get(str(ch["channel_id"]), []):
            sender = principals.get(str(m["sender_id"]))
            ch_msgs.append(
                {
                    "message_id": str(m["message_id"]),
                    "sender_id": str(m["sender_id"]),
                    "sender_name": str(sender["display_name"])
                    if sender
                    else str(m["sender_id"]),
                    "sender_role": str(sender["title"]) if sender else "",
                    "avatar_variant": _avatar_for_agent(str(m["sender_id"]), 0),
                    "body": str(m["body"]),
                    "asset_id": m.get("artifact_id"),
                    "audience": [str(ch["channel_id"])],
                    "delivery_count": 1,
                    "read_count": 1,
                }
            )
        internal_channels.append(
            {
                "channel_id": str(ch["channel_id"]),
                "name": str(ch["name"]),
                "revision": "1",
                "read_only": True,
                "members": [
                    {
                        "agent_id": str(a["principal_id"]),
                        "display_name": str(a["display_name"]),
                        "role_label": str(a["title"] or "Employee"),
                        "avatar_variant": _avatar_for_agent(
                            str(a["principal_id"]), idx
                        ),
                    }
                    for idx, a in enumerate(agents)
                ],
                "message_count": len(ch_msgs),
                "messages": ch_msgs,
            }
        )

    ceo_live_status = "ready"
    ceo_avatar_state = "ready"
    if founder is not None:
        pauses = access.list_active_pauses(conn, company_id)
        company_paused = any(p["scope_ref"] == "company:all" for p in pauses)
        founder_paused = any(p["scope_ref"] == f"agent:{founder_id}" for p in pauses)
        founder_running = next(
            iter(
                inbox.list_inbox(
                    conn,
                    company_id,
                    agent_id=founder_id,
                    states=("running",),
                    limit=1,
                )
            ),
            None,
        )
        founder_waiting = (
            None
            if founder_running is not None
            else next(
                iter(
                    inbox.list_inbox(
                        conn,
                        company_id,
                        agent_id=founder_id,
                        states=("waiting",),
                        limit=1,
                    )
                ),
                None,
            )
        )
        ceo_live_status, ceo_avatar_state = _agent_live_status(
            founder,
            company_paused=company_paused,
            agent_paused=founder_paused,
            running_row=founder_running,
            waiting_row=founder_waiting,
        )

    return {
        "projection": "messages-v1",
        "company_id": company_id,
        "charter_revision": "1",
        "as_of_ns": now,
        "event_seq": seq,
        "ceo_thread": {
            "channel_id": "board",
            "ceo_agent_id": founder_id,
            "ceo_display_name": str(founder["display_name"]) if founder else "Founder",
            "ceo_role_label": str(founder["title"]) if founder else "Founder & CEO",
            "ceo_avatar_variant": _avatar_for_agent(founder_id, 0),
            "ceo_avatar_state": ceo_avatar_state,
            "ceo_live_status": ceo_live_status,
            "writable": True,
            "advisory_notice": "Messages to #board wake subscribers with priority tier 0; free-text messages never approve pending Approvals.",
            "messages": board_msgs,
        },
        "internal_channels": internal_channels,
    }


def build_approvals_projection(
    conn: sqlite3.Connection, company_id: str
) -> dict[str, Any]:
    now = time_ns()
    seq = _latest_event_seq(conn, company_id)
    principals = {
        str(p["principal_id"]): p for p in access.list_principals(conn, company_id)
    }
    open_approvals = interactions.list_approvals(
        conn, company_id, status="open", limit=500
    )
    recent_approvals = interactions.list_approvals(conn, company_id, limit=200)
    seen_apr_ids: set[str] = set()
    all_approvals: list[dict[str, Any]] = []
    for apr_row in (*open_approvals, *recent_approvals):
        aid = str(apr_row["approval_id"])
        if aid not in seen_apr_ids:
            seen_apr_ids.add(aid)
            all_approvals.append(apr_row)

    def _to_item(a: Mapping[str, Any]) -> dict[str, Any]:
        author = principals.get(str(a["requester_id"]))
        payload = a["payload"]
        is_permission_grant = payload.get("_grant_origin") == "permission_request"
        action_pat = payload.get("action_pattern")
        res_pat = str(payload.get("resource_pattern") or "*").strip() or "*"
        impact = {
            k: v
            for k, v in payload.items()
            if k not in ("_grant_origin", "_correlation_id", "_origin_thread_key")
        }
        if is_permission_grant and action_pat:
            ttl_raw = payload.get("ttl_seconds")
            ttl_int = (
                ttl_raw
                if isinstance(ttl_raw, int)
                and not isinstance(ttl_raw, bool)
                and ttl_raw > 0
                else None
            )
            ttl_desc = f"TTL {ttl_int}s" if ttl_int is not None else "Non-expiring"
            grant_rows = [
                {"label": "Granted Action Pattern", "value": str(action_pat)},
                {"label": "Granted Resource Pattern", "value": res_pat},
                {"label": "Grant Expiration", "value": ttl_desc},
            ]
            existing_rows = impact.get("what_changes")
            if isinstance(existing_rows, list):
                impact["what_changes"] = [*grant_rows, *existing_rows]
            else:
                impact["what_changes"] = grant_rows
            title = f"Permission Grant: {action_pat} ({res_pat})"
        else:
            title = str(
                payload.get("title") or a["approval_kind"].replace("_", " ").title()
            )
        summary = str(
            payload.get("justification")
            or payload.get("summary")
            or f"Approval {a['approval_id']} ({a['approval_kind']})"
        )
        status = str(a["status"])
        mapped_state = (
            "open"
            if status == "open"
            else ("applied" if status == "approved" else "declined")
        )
        return {
            "approval_id": str(a["approval_id"]),
            "question_id": str(a["approval_id"]),
            "kind": str(a["approval_kind"]),
            "title": title,
            "summary": summary,
            "impact": impact,
            "options": ["approve", "decline"],
            "revision": int(a["revision"]),
            "payload_hash": str(a["revision"]),
            "state": mapped_state,
            "respond_by_ns": None,
            "created_by_agent_id": str(a["requester_id"]),
            "created_by_name": str(author["display_name"])
            if author
            else str(a["requester_id"]),
            "created_by_role": str(author["title"]) if author else "",
            "created_at_ns": int(a["created_at_ns"]),
            "resolved_at_ns": int(a["updated_at_ns"]) if status != "open" else None,
            "resolved_command_id": None,
            "resolution_choice": status if status != "open" else None,
            "resolution_reason": None,
            "application_status": status,
            "delivery_status": "delivered",
        }

    items = [_to_item(a) for a in all_approvals]
    pending = [i for i in items if i["state"] == "open"]
    history = [i for i in items if i["state"] != "open"]
    return {
        "projection": "approvals-v1",
        "company_id": company_id,
        "charter_revision": "1",
        "as_of_ns": now,
        "event_seq": seq,
        "pending_count": len(pending),
        "pending": pending,
        "history": history,
        "promote_candidates": [],
    }


def build_finance_projection(
    conn: sqlite3.Connection, company_id: str
) -> dict[str, Any]:
    now = time_ns()
    seq = _latest_event_seq(conn, company_id)
    balances = ledger.read_account_balances(conn, company_id)
    tx_groups = ledger.list_journal_transactions(conn, company_id, limit=100)

    journals = []
    for legs_sorted in tx_groups:
        first = legs_sorted[0]
        tx_id = str(first["tx_id"])
        dt = datetime.fromtimestamp(
            int(first["occurred_at_ns"]) / 1e9, tz=timezone.utc
        ).strftime("%Y-%m-%d")
        journals.append(
            {
                "entry_id": tx_id,
                "source": str(first["entry_kind"]),
                "source_event": str(first["idempotency_key"]),
                "effective_date": dt,
                "currency": str(first["currency"]),
                "units_per_whole": 100,
                "lines": [
                    {
                        "ordinal": int(leg["leg_index"]),
                        "account": str(leg["account"]),
                        "amount_minor": int(leg["amount_minor"]),
                    }
                    for leg in legs_sorted
                ],
            }
        )

    return {
        "projection": "finance-v1",
        "company_id": company_id,
        "as_of_ns": now,
        "event_seq": seq,
        "account_balances": [
            {
                "account": str(b["account"]),
                "currency": str(b["currency"]),
                "units_per_whole": 100,
                "balance_minor": int(b["balance_minor"]),
            }
            for b in balances
        ],
        "journals": journals,
        "accounting_closes": [],
        "open_close_issues": [],
        "funding_settlements": [],
        "retained_statements": [],
    }


def build_org_projection(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    artifact_dir: Path | None = None,
    store_dir: Path | None = None,
) -> dict[str, Any]:
    effective_store_dir = (
        store_dir.absolute()
        if store_dir is not None
        else (
            artifact_dir.absolute().parent
            if artifact_dir is not None
            else store_dir_from_connection(conn)
        )
    )
    graph = build_agents_graph_projection(
        conn, company_id, store_dir=effective_store_dir
    )
    principals = {
        str(p["principal_id"]): p for p in access.list_principals(conn, company_id)
    }
    artifacts = interactions.list_artifacts(conn, company_id)
    shared_skills = interactions.list_shared_skills_summary(conn, company_id)
    charter_text = interactions.read_company_charter(
        conn, company_id, artifact_dir=artifact_dir
    )
    retired = [
        p
        for p in principals.values()
        if p["kind"] == "agent" and p["status"] == "retired"
    ]
    return {
        "projection": "org-v1",
        "company_id": company_id,
        "as_of_ns": graph["as_of_ns"],
        "event_seq": graph["event_seq"],
        "charter_text": charter_text,
        "roster": [
            node
            | {
                "execution_profile": str(
                    (node.get("runtime_binding") or {}).get("adapter") or "default"
                ),
            }
            for node in graph["nodes"]
        ],
        "publications": [
            {
                "asset_id": str(a["artifact_id"]),
                "project_id": str(a.get("channel_id") or "general"),
                "author_id": str(a["author_id"]),
                "author_name": str(
                    principals.get(str(a["author_id"]), {}).get("display_name")
                    or a["author_id"]
                ),
                "author_role": str(
                    principals.get(str(a["author_id"]), {}).get("title") or ""
                ),
                "work_item_id": str(a["artifact_id"]),
                "audience": [str(a["visibility"])],
                "content": str(a["title"]),
            }
            for a in artifacts
        ],
        "shared_skills": shared_skills,
        "delegated_hr_custody": {
            "board_can_retire": False,
            "policy_notice": "Retired employee artifacts remain safely under transferred custodian_id custody.",
            "archived_employees": [
                {
                    "cutoff": int(p.get("retired_at_ns") or 0),
                    "agent_id": str(p["principal_id"]),
                    "agent_name": str(p["display_name"]),
                    "manager_id": str(p.get("manager_id") or ""),
                    "manager_name": str(
                        principals.get(str(p.get("manager_id") or ""), {}).get(
                            "display_name"
                        )
                        or ""
                    ),
                    "employment_revision": "1",
                    "reason": "retired",
                    "previous_scope": "revoked",
                }
                for p in retired
            ],
        },
    }


def build_pauses_projection(
    conn: sqlite3.Connection, company_id: str
) -> dict[str, Any]:
    now = time_ns()
    seq = _latest_event_seq(conn, company_id)
    active = [
        _pause_to_restriction(p) for p in access.list_active_pauses(conn, company_id)
    ]
    history = [_pause_to_restriction(p) for p in access.list_pauses(conn, company_id)]
    return {
        "projection": "pauses-v1",
        "company_id": company_id,
        "charter_revision": "1",
        "as_of_ns": now,
        "event_seq": seq,
        "operational_status": "paused"
        if any(p["scope_ref"] == "company:all" for p in active)
        else "live",
        "active_causes": active,
        "active_pauses": active,
        "history": history,
    }


def build_audit_projection(conn: sqlite3.Connection, company_id: str) -> dict[str, Any]:
    now = time_ns()
    seq = _latest_event_seq(conn, company_id)
    ev_rows = events.list_recent_events(conn, company_id, limit=200)
    gw_rows = conn.execute(
        """SELECT seq, call_id, actor_id, run_id, action, resource_ref, decision,
                  effect_state, error_code, created_at_ns
             FROM gateway_call
            WHERE company_id = ?
            ORDER BY seq DESC
            LIMIT 200""",
        (company_id,),
    ).fetchall()
    all_timers = timers.list_timers(conn, company_id)
    all_subs = events.list_subscriptions(conn, company_id)
    running = inbox.list_inbox(conn, company_id, states=("running",))
    boards = access.list_principals(conn, company_id, kind="board")

    return {
        "projection": "system-audit-v1",
        "company_id": company_id,
        "as_of_ns": now,
        "event_seq": seq,
        "events": [
            {
                "event_seq": int(e["seq"]),
                "company_id": company_id,
                "domain": str(e["producer_domain"]),
                "entity_type": str(e["topic"]).split(":", 1)[0],
                "entity_id": str(e["resource_ref"] or e["event_id"]),
                "event_type": str(e["topic"]),
                "recorded_at_ns": int(e["occurred_at_ns"]),
            }
            for e in ev_rows
        ],
        "gateway_calls": [dict(r) for r in gw_rows],
        "timers": all_timers,
        "subscriptions": all_subs,
        "active_fences": [
            {
                "run_id": str(r["run_id"] or ""),
                "agent_id": str(r["agent_id"]),
                "item_id": str(r["item_id"]),
                "topic": str(r["topic"]),
                "status": str(r["state"]),
                "fencing_token": int(r["fencing_token"] or 0),
                "lease_owner": "company-dispatcher",
                "lease_expires_at_ns": r.get("lease_expires_at_ns"),
            }
            for r in running
        ],
        "board_bindings": [
            {
                "principal_id": str(b["principal_id"]),
                "role_name": "board_control",
                "scope_ref": "company:all",
                "binding_revision": 1,
                "active": b["status"] == "active",
            }
            for b in boards
        ],
    }


def build_safety_projection(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    store_path: Path | None = None,
) -> dict[str, Any]:
    """Build the system-safety-v1 projection expected by the Backups & Custody view."""
    now = time_ns()
    seq = _latest_event_seq(conn, company_id)
    active_restrictions = [
        _pause_to_restriction(p) for p in access.list_active_pauses(conn, company_id)
    ]
    checkpoints: list[dict[str, Any]] = []
    if store_path is not None:
        cp_dir = store_path.parent / "checkpoints"
        if cp_dir.is_dir():
            for entry in cp_dir.iterdir():
                if not entry.is_file() or entry.suffix.lower() != ".zip":
                    continue
                try:
                    st = entry.stat()
                except OSError:
                    continue
                checkpoints.append(
                    {
                        "archive_name": entry.name,
                        "size_bytes": int(st.st_size),
                        "modified_ns": int(st.st_mtime_ns),
                    }
                )
            checkpoints.sort(key=lambda item: item["modified_ns"], reverse=True)

    has_active_quarantine = any(
        str(r.get("cause_category") or "") in ("safety_hold", "emergency_shutdown")
        for r in active_restrictions
    )
    return {
        "projection": "system-safety-v1",
        "company_id": company_id,
        "charter_revision": "1",
        "as_of_ns": now,
        "event_seq": seq,
        "checkpoints": checkpoints,
        "checkpoint_count": len(checkpoints),
        "latest_checkpoint_ns": (
            checkpoints[0]["modified_ns"] if checkpoints else None
        ),
        "restore_receipts": [],
        "store_retired": None,
        "has_active_quarantine": has_active_quarantine,
        "safe_custody_hold": [
            {
                "id": "writer-lease",
                "label": "Single-writer SQLite lease active",
                "status": "done",
            },
            {
                "id": "checkpoint-archive",
                "label": "Verified backup checkpoint archive recorded",
                "status": "done" if checkpoints else "pending",
            },
            {
                "id": "custody-pause",
                "label": "Safe Custody Hold / Pause controls ready",
                "status": "active" if active_restrictions else "done",
            },
        ],
        "active_restrictions": active_restrictions,
    }


def build_extension_projection(
    gateway: CompanyGateway,
    company_id: str,
    domain_name: str,
    projection_id: str,
    params: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    data = gateway.read_domain_projection(
        company_id, domain_name, projection_id, params
    )
    return {
        "projection": f"extension:{domain_name}/{projection_id}",
        "company_id": company_id,
        "domain_name": domain_name,
        "projection_id": projection_id,
        "as_of_ns": time_ns(),
        "data": dict(data),
    }


__all__ = [
    "build_agent_detail_projection",
    "build_agents_graph_projection",
    "build_approvals_projection",
    "build_audit_projection",
    "build_extension_projection",
    "build_finance_projection",
    "build_messages_projection",
    "build_meta_payload",
    "build_org_projection",
    "build_pauses_projection",
    "build_safety_projection",
]
