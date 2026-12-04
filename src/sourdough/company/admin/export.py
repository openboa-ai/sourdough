"""Secret-free portable company bundle export (POST /v1/admin/export, REQ-API-09)."""

from __future__ import annotations

import base64
import json
import pathlib
from typing import Any

from sourdough.foundation.contracts.repos import RepoStore
from sourdough.foundation.contracts.state import StateStore


def build_portable_export(
    *,
    state: StateStore,
    repo: RepoStore,
    now_ns: int = 10**18,
) -> dict[str, Any]:
    """Export /repo files + live DB org/policies/channels/schedules/accounts with zero secrets."""
    with state.begin_read() as ro:
        accounts = [
            {
                "code": a.code,
                "name": a.name,
                "account_type": a.account_type,
                "currency": a.currency,
                "minor_exponent": a.minor_exponent,
            }
            for a in ro.ledger.list_accounts()
        ]
        channels = [
            {"name": c.name, "kind": c.kind, "topic": c.topic}
            for c in ro.collab.list_channels()
            if c.kind != "dm"
        ]
        pol_map: dict[str, str] = {}
        policies: list[dict[str, Any]] = []
        for p in ro.policies.list_policies():
            pol_map[p.policy_id] = p.name
            stmts = [
                {
                    "effect": s.effect,
                    "action_pattern": s.action_pattern,
                    "resource_pattern": s.resource_pattern,
                    "condition": json.loads(s.condition_json or "{}"),
                }
                for s in ro.policies.list_statements(p.policy_id)
            ]
            policies.append({"name": p.name, "description": p.description, "statements": stmts})

        all_timers = ro.scheduler.list_due_timers(now_ns=now_ns + 10**18, limit=500)
        agents: list[dict[str, Any]] = []
        for ag in ro.agents.list(status="active"):
            bindings = ro.policies.list_active_bindings(f"agent:{ag.agent_id}", now_ns=0)
            grants = sorted(
                {
                    pol_map[b.policy_id]
                    for b in bindings
                    if b.binding_kind == "grant" and b.policy_id in pol_map
                }
            )
            bounds = sorted(
                {
                    pol_map[b.policy_id]
                    for b in bindings
                    if b.binding_kind == "boundary" and b.policy_id in pol_map
                }
            )
            subs = [
                {
                    "label": s.label,
                    "topic_pattern": s.topic_pattern,
                    **({"resource_filter": s.resource_filter} if s.resource_filter else {}),
                }
                for s in ro.scheduler.list_subscriptions(agent_id=ag.agent_id, enabled_only=True)
            ]
            ag_timers = [
                {
                    "label": t.label,
                    "kind": t.kind,
                    **({"cron_expr": t.cron_expr} if t.cron_expr else {}),
                    **({"interval_ns": t.interval_ns} if t.interval_ns else {}),
                    "timezone": t.timezone,
                }
                for t in all_timers
                if t.agent_id == ag.agent_id and t.status == "active"
            ]
            agents.append(
                {
                    "agent_id": ag.agent_id,
                    "name": ag.name,
                    "role": ag.role,
                    "avatar": {"type": ag.avatar_type, "color": ag.avatar_color},
                    "execution_profile_ref": ag.execution_profile_ref,
                    "mission": ag.mission,
                    "grant_policies": grants,
                    "boundary_policies": bounds,
                    "subscriptions": subs,
                    "timers": ag_timers,
                }
            )

    team_spec = {
        "schema_version": 1,
        "ledger_accounts": accounts,
        "channels": channels,
        "policies": policies,
        "agents": agents,
    }
    repo_files_b64: dict[str, str] = {}
    for entry in repo.list_files():
        if entry.kind == "file" and entry.path != "team.yaml":
            raw = repo.read_file(entry.path)
            repo_files_b64[entry.path] = base64.b64encode(raw).decode("ascii")
    return {"team": team_spec, "repo_files_b64": repo_files_b64}


def write_export_bundle(out_dir: pathlib.Path, exported: dict[str, Any]) -> list[str]:
    """Materialize a portable export payload to disk consumable by sourdough init --template."""
    out_dir.mkdir(parents=True, exist_ok=True)
    written: list[str] = []
    team_path = out_dir / "team.yaml"
    team_path.write_text(
        json.dumps(exported["team"], indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    written.append("team.yaml")
    for rel, b64_content in sorted(exported.get("repo_files_b64", {}).items()):
        dest = out_dir / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(base64.b64decode(b64_content.encode("ascii")))
        written.append(rel)
    return written
