"""Pure read-only Control Plane projections over the 15 Core SQLite tables and registered Domains.

Zero direct writes, zero hardcoded domain names, and zero private Desk draft content leaks.
"""

from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from collections.abc import Mapping
from datetime import datetime, timezone
from time import time_ns
from typing import Any

from .. import access, interactions, ledger, queue, triggers
from ..gateway import CompanyGateway
from .protocol import CONTROL_PLANE_VERSION

_AVATAR_VARIANTS = ("cobalt", "amber", "emerald", "plum", "coral", "teal")


def _avatar_for_agent(agent_id: str, index: int) -> str:
    return _AVATAR_VARIANTS[
        (sum(ord(c) for c in agent_id) + index) % len(_AVATAR_VARIANTS)
    ]


def _latest_event_seq(conn: sqlite3.Connection, company_id: str) -> int:
    row = conn.execute(
        "SELECT COALESCE(MAX(seq), 0) AS max_seq FROM event WHERE company_id = ?",
        (company_id,),
    ).fetchone()
    return int(row["max_seq"]) if row else 0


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


def _agent_live_status(
    agent: Mapping[str, Any],
    *,
    company_paused: bool,
    running_row: Mapping[str, Any] | None,
    waiting_row: Mapping[str, Any] | None,
) -> tuple[str, str]:
    if agent["status"] == "retired":
        return ("archived", "sleeping")
    if company_paused:
        return ("paused", "sleeping")
    if running_row is not None:
        return ("working", "working")
    if waiting_row is not None:
        return ("waiting", "thinking")
    return ("ready", "idle")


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
) -> dict[str, Any]:
    company = access.get_principal(conn, company_id, company_id)
    boards = access.list_principals(conn, company_id, kind="board", status="active")
    agents = access.list_principals(conn, company_id, kind="agent", status="active")
    founder_id = str(agents[0]["principal_id"]) if agents else None
    active_pauses = access.list_active_pauses(conn, company_id)
    company_paused = any(p["scope_ref"] == "company:all" for p in active_pauses)
    open_board_reqs = interactions.list_requests(
        conn, company_id, status="open", request_kind="board_approval"
    )
    domains = _active_domains(conn, company_id)
    resolved_board = principal_id or (
        str(boards[0]["principal_id"]) if boards else "board-owner"
    )

    return {
        "control_plane_version": CONTROL_PLANE_VERSION,
        "company_id": company_id,
        "company_name": str(company["display_name"]),
        "charter_revision": "1",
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
        "pending_approvals_count": len(open_board_reqs),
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
            "request.decide": ["1"],
            "principal.hire": ["1"],
            "principal.role_change": ["1"],
            "principal.retire": ["1"],
            "principal.update_runtime_binding": ["1"],
            "grant.issue": ["1"],
            "grant.revoke": ["1"],
            "role.create": ["1"],
        },
        "resident_health": dict(resident_health) if resident_health else None,
    }


def build_agents_graph_projection(
    conn: sqlite3.Connection,
    company_id: str,
) -> dict[str, Any]:
    now = time_ns()
    seq = _latest_event_seq(conn, company_id)
    active_pauses = access.list_active_pauses(conn, company_id)
    company_paused = any(p["scope_ref"] == "company:all" for p in active_pauses)
    agents = access.list_principals(conn, company_id, kind="agent")
    all_queue = queue.list_agent_queue(conn, company_id, limit=300)
    all_triggers = triggers.list_trigger_rules(conn, company_id)
    all_artifacts = interactions.list_artifacts(conn, company_id)
    open_requests = interactions.list_requests(conn, company_id, status="open")
    roles = access.list_roles(conn, company_id)

    queue_by_agent: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in all_queue:
        queue_by_agent[str(item["agent_id"])].append(item)

    triggers_by_agent: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for trig in all_triggers:
        triggers_by_agent[str(trig["target_agent_id"])].append(trig)

    artifacts_by_author: dict[str, int] = defaultdict(int)
    for art in all_artifacts:
        artifacts_by_author[str(art["author_id"])] += 1

    nodes: list[dict[str, Any]] = []
    for idx, agent in enumerate(agents):
        aid = str(agent["principal_id"])
        agent_q = queue_by_agent.get(aid, [])
        running = next((q for q in agent_q if q["state"] == "running"), None)
        waiting = next((q for q in agent_q if q["state"] == "waiting"), None)
        queued_items = [q for q in agent_q if q["state"] == "queued"]
        agent_trigs = [
            t for t in triggers_by_agent.get(aid, []) if int(t["enabled"]) == 1
        ]
        agent_roles = _roles_for_agent(conn, company_id, aid)
        live_status, avatar_state = _agent_live_status(
            agent,
            company_paused=company_paused,
            running_row=running,
            waiting_row=waiting,
        )
        current_task = ""
        active_run = None
        if running is not None:
            current_task = (
                f"{running['source_kind']} ({running['resource_ref'] or 'company'})"
            )
            active_run = {
                "run_id": str(running["run_id"] or ""),
                "envelope_id": str(running["envelope_id"]),
                "work_item_id": str(running["envelope_id"]),
                "source_kind": str(running["source_kind"]),
                "duty_kind": str(running["source_kind"]),
                "status": "running",
                "fencing_token": int(running["fencing_token"] or 0),
                "budget_ceiling_minor": 0,
                "updated_at_ns": int(running["updated_at_ns"]),
            }
        elif queued_items:
            current_task = (
                f"{len(queued_items)} queued ({queued_items[0]['source_kind']})"
            )
        elif company_paused:
            current_task = "Paused (company:all)"
        else:
            current_task = (
                f"{len(agent_trigs)} armed trigger(s)" if agent_trigs else "Ready"
            )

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
                "queued_count": len(queued_items),
                "armed_triggers_count": len(agent_trigs),
                "queued_envelopes": queued_items[:10],
                "armed_triggers": agent_trigs,
                "monthly_budget_minor": 0,
                "private_draft_count": 0,
                "published_count": artifacts_by_author.get(aid, 0),
                "grant_scope": ", ".join(agent_roles) or "direct",
            }
        )

    edges: list[dict[str, Any]] = []
    for req in open_requests:
        if req["request_kind"] in ("peer_request", "handoff") and req.get(
            "target_principal_id"
        ):
            edges.append(
                {
                    "edge_id": str(req["request_id"]),
                    "source_agent_id": str(req["requester_id"]),
                    "target_agent_id": str(req["target_principal_id"]),
                    "kind": str(req["request_kind"]),
                    "state": str(req["status"]),
                    "active": True,
                    "label": str(req["request_kind"].replace("_", " ")),
                    "channel_id": str(req.get("channel_id") or "general"),
                    "updated_at_ns": int(req["updated_at_ns"]),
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
        "agent_queues": [
            q for q in all_queue if q["state"] in ("running", "queued", "waiting")
        ],
        "armed_triggers": [t for t in all_triggers if int(t["enabled"]) == 1],
        "nodes": nodes,
        "edges": edges,
    }


def build_agent_detail_projection(
    conn: sqlite3.Connection,
    company_id: str,
    agent_id: str,
) -> dict[str, Any]:
    now = time_ns()
    seq = _latest_event_seq(conn, company_id)
    agent = access.get_principal(conn, company_id, agent_id)
    active_pauses = access.list_active_pauses(conn, company_id)
    company_paused = any(p["scope_ref"] == "company:all" for p in active_pauses)
    agent_q = queue.list_agent_queue(conn, company_id, agent_id=agent_id, limit=100)
    agent_trigs = triggers.list_trigger_rules(
        conn, company_id, target_agent_id=agent_id
    )
    grants = access.list_active_grants(conn, company_id, agent_id, now_ns=now)
    role_names = sorted({str(g["role_name"]) for g in grants if g.get("role_name")})
    artifacts = [
        a
        for a in interactions.list_artifacts(conn, company_id)
        if a["author_id"] == agent_id or a["custodian_id"] == agent_id
    ]
    requests = [
        r
        for r in interactions.list_requests(conn, company_id, limit=100)
        if r["requester_id"] == agent_id or r["target_principal_id"] == agent_id
    ]
    messages = [
        m
        for m in interactions.list_messages(conn, company_id, limit=100)
        if m["sender_id"] == agent_id
    ]

    running = next((q for q in agent_q if q["state"] == "running"), None)
    waiting = next((q for q in agent_q if q["state"] == "waiting"), None)
    live_status, avatar_state = _agent_live_status(
        agent,
        company_paused=company_paused,
        running_row=running,
        waiting_row=waiting,
    )
    binding = agent.get("runtime_binding") or {}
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
            "current_task": (
                f"{running['source_kind']} ({running['resource_ref']})"
                if running
                else "Ready"
            ),
            "active_run": (
                {
                    "run_id": str(running["run_id"] or ""),
                    "work_item_id": str(running["envelope_id"]),
                    "duty_kind": str(running["source_kind"]),
                    "status": "running",
                    "fencing_token": int(running["fencing_token"] or 0),
                    "budget_ceiling_minor": 0,
                    "updated_at_ns": int(running["updated_at_ns"]),
                }
                if running
                else None
            ),
            "monthly_budget_minor": 0,
            "private_draft_count": 0,
            "published_count": len(artifacts),
            "grant_scope": ", ".join(role_names) or "direct",
            "execution_profile": str(binding.get("profile_id") or "default"),
            "grant_id": str(grants[0]["grant_id"]) if grants else None,
            "archive_reason": None,
            "onboarding_state": "done",
            "onboarding_purpose": None,
            "onboarding_attempts": 1,
            "allocated_turns": None,
        },
        "runtime_binding": {
            "provider": str(binding.get("provider") or ""),
            "model": str(binding.get("model") or ""),
            "adapter": str(binding.get("adapter") or ""),
            "profile_id": str(binding.get("profile_id") or "default"),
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
        "agent_queue": agent_q,
        "armed_triggers": [t for t in agent_trigs if int(t["enabled"]) == 1],
        "armed_conditions": [
            {
                "condition_id": str(t["trigger_id"]),
                "trigger_kind": str(t["trigger_kind"]),
                "label": str(t["label"]),
                "topic_pattern": t.get("topic_pattern"),
                "due_at_ns": t.get("next_fire_at_ns"),
                "interval_ns": t.get("interval_ns"),
                "source_identity": t.get("topic_pattern") or str(t["label"]),
                "status": "armed" if int(t["enabled"]) == 1 else "disabled",
                "condition_revision": int(t["rule_revision"]),
                "cooldown_ns": t.get("cooldown_ns") or 0,
                "max_fires": t.get("max_fires"),
                "fire_count": int(t["fire_count"]),
                "misfire_policy": str(t["misfire_policy"]),
                "overlap_policy": str(t["overlap_policy"]),
            }
            for t in agent_trigs
        ],
        "desk_workspace": {
            "execution_profile": str(binding.get("profile_id") or "default"),
            "desk_manifest_revision": "v1",
            "private_draft_count": 0,
            "private_draft_notice": "Private .desk/drafts/ are isolated from the Board Client; only explicitly published Artifacts appear here.",
            "published_count": len(artifacts),
            "work_run_count": len(agent_q),
        },
        "authority_budget": {
            "grant_id": str(grants[0]["grant_id"]) if grants else None,
            "grant_scope": ", ".join(role_names) or "direct",
            "can_hire": any("founder" == r for r in role_names),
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
            "work_activity": [
                {
                    "run_id": str(q["run_id"] or q["envelope_id"]),
                    "work_item_id": str(q["envelope_id"]),
                    "duty_kind": str(q["source_kind"]),
                    "status": str(q["state"]),
                    "fencing_token": int(q["fencing_token"] or 0),
                    "budget_ceiling_minor": 0,
                    "outcome": {"last_error": q.get("last_error")},
                    "created_at_ns": int(q["created_at_ns"]),
                    "updated_at_ns": int(q["updated_at_ns"]),
                }
                for q in agent_q
            ],
            "work_items": [
                {
                    "work_item_id": str(q["envelope_id"]),
                    "duty_kind": str(q["source_kind"]),
                    "state": str(q["state"]),
                    "source_kind": str(q["source_kind"]),
                    "source_id": str(q.get("trigger_id") or q["correlation_id"]),
                    "payload": q["payload"],
                    "attempt_count": int(q["attempt_count"]),
                    "next_retry_at_ns": int(q["next_attempt_at_ns"]),
                    "updated_at_ns": int(q["updated_at_ns"]),
                }
                for q in agent_q
            ],
            "conditions": [
                {
                    "condition_id": str(t["trigger_id"]),
                    "trigger_kind": str(t["trigger_kind"]),
                    "due_at_ns": t.get("next_fire_at_ns"),
                    "source_identity": t.get("topic_pattern") or str(t["label"]),
                    "status": "armed" if int(t["enabled"]) == 1 else "disabled",
                    "condition_revision": int(t["rule_revision"]),
                    "cooldown_ns": t.get("cooldown_ns") or 0,
                    "max_fires": t.get("max_fires"),
                    "fire_count": int(t["fire_count"]),
                }
                for t in agent_trigs
            ],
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
            "peer_requests": [
                {
                    "request_id": str(r["request_id"]),
                    "direction": "outbound"
                    if r["requester_id"] == agent_id
                    else "inbound",
                    "requester_agent_id": str(r["requester_id"]),
                    "requester_name": principals_by_id.get(
                        str(r["requester_id"]), str(r["requester_id"])
                    ),
                    "recipient_agent_id": str(r["target_principal_id"] or ""),
                    "recipient_name": principals_by_id.get(
                        str(r["target_principal_id"] or ""), ""
                    ),
                    "project_id": r.get("channel_id"),
                    "question": str(r["payload"].get("summary") or r["payload"]),
                    "expected_decision": str(r["request_kind"]),
                    "state": str(r["status"]),
                    "response": r.get("resolution"),
                    "created_at_ns": int(r["created_at_ns"]),
                    "hop_count": int(r["hop_count"]),
                }
                for r in requests
                if r["request_kind"] == "peer_request"
            ],
            "handoffs": [
                {
                    "offer_id": str(r["request_id"]),
                    "direction": "outbound"
                    if r["requester_id"] == agent_id
                    else "inbound",
                    "sender_id": str(r["requester_id"]),
                    "sender_name": principals_by_id.get(
                        str(r["requester_id"]), str(r["requester_id"])
                    ),
                    "recipient_id": str(r["target_principal_id"] or ""),
                    "recipient_name": principals_by_id.get(
                        str(r["target_principal_id"] or ""), ""
                    ),
                    "asset_id": str(r.get("artifact_id") or ""),
                    "expected_result": str(
                        r["payload"].get("summary") or "custody handoff"
                    ),
                    "state": str(r["status"]),
                    "accepted": str(r["status"]) == "accepted",
                    "expires_at": int(r.get("expires_at_ns") or 0),
                    "successor_work_item_id": None,
                }
                for r in requests
                if r["request_kind"] == "handoff"
            ],
        },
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

    return {
        "projection": "messages-v1",
        "company_id": company_id,
        "charter_revision": "1",
        "as_of_ns": now,
        "event_seq": seq,
        "ceo_thread": {
            "channel_id": "ceo-direct",
            "ceo_agent_id": founder_id,
            "ceo_display_name": str(founder["display_name"]) if founder else "Founder",
            "ceo_role_label": str(founder["title"]) if founder else "Founder & CEO",
            "ceo_avatar_variant": _avatar_for_agent(founder_id, 0),
            "ceo_avatar_state": "idle",
            "ceo_live_status": "ready",
            "writable": True,
            "advisory_notice": "Messages to #board wake the Founder with priority tier 0; free-text messages never approve pending Requests.",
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
    all_reqs = interactions.list_requests(conn, company_id, limit=200)

    def _to_item(r: Mapping[str, Any]) -> dict[str, Any]:
        author = principals.get(str(r["requester_id"]))
        payload = r["payload"]
        action_pat = payload.get("action_pattern")
        title = str(
            payload.get("title")
            or (
                f"Permission: {action_pat}"
                if action_pat
                else r["request_kind"].replace("_", " ").title()
            )
        )
        summary = str(
            payload.get("justification")
            or payload.get("summary")
            or f"Request {r['request_id']} ({r['request_kind']})"
        )
        status = str(r["status"])
        mapped_state = (
            "open"
            if status == "open"
            else ("applied" if status in ("accepted", "answered") else "declined")
        )
        return {
            "question_id": str(r["request_id"]),
            "request_id": str(r["request_id"]),
            "kind": str(r["request_kind"]),
            "title": title,
            "summary": summary,
            "impact": dict(payload),
            "options": ["accept", "decline"],
            "revision": int(r["revision"]),
            "payload_hash": str(r["revision"]),
            "state": mapped_state,
            "respond_by_ns": r.get("expires_at_ns"),
            "created_by_agent_id": str(r["requester_id"]),
            "created_by_name": str(author["display_name"])
            if author
            else str(r["requester_id"]),
            "created_by_role": str(author["title"]) if author else "",
            "created_at_ns": int(r["created_at_ns"]),
            "resolved_at_ns": int(r["updated_at_ns"]) if status != "open" else None,
            "resolved_command_id": None,
            "resolution_choice": status if status != "open" else None,
            "resolution_reason": None,
            "application_status": status,
            "delivery_status": "delivered",
        }

    board_reqs = [
        _to_item(r)
        for r in all_reqs
        if r["request_kind"] in ("board_approval", "permission")
    ]
    pending = [i for i in board_reqs if i["state"] == "open"]
    history = [i for i in board_reqs if i["state"] != "open"]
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
    entries = ledger.list_journal_entries(conn, company_id, limit=250)

    by_tx: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for e in entries:
        by_tx[str(e["tx_id"])].append(e)

    journals = []
    for tx_id, legs in by_tx.items():
        legs_sorted = sorted(legs, key=lambda x: int(x["leg_index"]))
        first = legs_sorted[0]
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


def build_org_projection(conn: sqlite3.Connection, company_id: str) -> dict[str, Any]:
    graph = build_agents_graph_projection(conn, company_id)
    principals = {
        str(p["principal_id"]): p for p in access.list_principals(conn, company_id)
    }
    artifacts = interactions.list_artifacts(conn, company_id)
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
        "roster": [
            node
            | {
                "execution_profile": str(
                    (node.get("runtime_binding") or {}).get("profile_id") or "default"
                ),
                "onboarding_state": "done",
                "onboarding_attempts": 1,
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
    ev_rows = triggers.list_events_after(conn, company_id, after_seq=0, limit=200)
    gw_rows = conn.execute(
        """SELECT seq, call_id, actor_id, run_id, action, resource_ref, decision,
                  effect_state, error_code, created_at_ns
             FROM gateway_call
            WHERE company_id = ?
            ORDER BY seq DESC
            LIMIT 200""",
        (company_id,),
    ).fetchall()
    trigs = triggers.list_trigger_rules(conn, company_id)
    running = queue.list_agent_queue(conn, company_id, states=("running",))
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
            for e in reversed(ev_rows)
        ],
        "gateway_calls": [dict(r) for r in gw_rows],
        "conditions": [
            {
                "condition_id": str(t["trigger_id"]),
                "owner_agent_id": str(t["target_agent_id"]),
                "trigger_kind": str(t["trigger_kind"]),
                "due_at_ns": t.get("next_fire_at_ns"),
                "source_identity": t.get("topic_pattern") or str(t["label"]),
                "status": "armed" if int(t["enabled"]) == 1 else "disabled",
            }
            for t in trigs
        ],
        "active_fences": [
            {
                "run_id": str(r["run_id"] or ""),
                "agent_id": str(r["agent_id"]),
                "duty_kind": str(r["source_kind"]),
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
]
