"""Core Gateway capability catalog, resource-pattern matching, and target resource resolution.

Pure read-only/declarative helper module for CompanyGateway (zero SQL write statements).
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from ..errors import DomainRefused
from ..foundation.contracts import (
    ActionHints,
    CallerPrincipal,
    CapabilitySpec,
    DomainActionSpec,
    DomainContext,
)
from . import access


@dataclass(frozen=True)
class CoreActionDef:
    spec: CapabilitySpec
    is_external_write_sink: bool = False


CORE_ACTIONS: dict[str, CoreActionDef] = {
    "company.status": CoreActionDef(
        CapabilitySpec(
            action="company.status",
            description="Inspect company operational status, active pauses, and principal counts.",
            hints=ActionHints(read_only=True, idempotent=True),
            input_schema={"type": "object", "properties": {}},
        )
    ),
    "principal.list": CoreActionDef(
        CapabilitySpec(
            action="principal.list",
            description="List company principals (board, agents, service).",
            hints=ActionHints(read_only=True, idempotent=True),
            input_schema={
                "type": "object",
                "properties": {
                    "kind": {"type": "string"},
                    "status": {"type": "string"},
                },
            },
        )
    ),
    "principal.hire": CoreActionDef(
        CapabilitySpec(
            action="principal.hire",
            description="Hire a new Agent employee with attenuated role/grant assignment, DM channel, and optional schedule Timer.",
            hints=ActionHints(read_only=False),
            input_schema={
                "type": "object",
                "properties": {
                    "display_name": {"type": "string"},
                    "title": {"type": "string"},
                    "role_names": {"type": "array", "items": {"type": "string"}},
                    "runtime_binding": {"type": "object"},
                    "manager_id": {"type": "string"},
                    "timer_interval_seconds": {"type": "integer"},
                },
                "required": ["display_name", "title", "runtime_binding"],
            },
        )
    ),
    "principal.role_change": CoreActionDef(
        CapabilitySpec(
            action="principal.role_change",
            description="Change an active employee's roles (revokes replaced role grants, issues new roles).",
            hints=ActionHints(read_only=False),
            input_schema={
                "type": "object",
                "properties": {
                    "principal_id": {"type": "string"},
                    "new_role_names": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["principal_id", "new_role_names"],
            },
        )
    ),
    "principal.retire": CoreActionDef(
        CapabilitySpec(
            action="principal.retire",
            description="Retire an employee: revoke grants, disable triggers, cancel work, preserve artifact custody.",
            hints=ActionHints(destructive=True),
            input_schema={
                "type": "object",
                "properties": {
                    "principal_id": {"type": "string"},
                    "custodian_fallback_id": {"type": "string"},
                },
                "required": ["principal_id"],
            },
        )
    ),
    "principal.update_runtime_binding": CoreActionDef(
        CapabilitySpec(
            action="principal.update_runtime_binding",
            description="Update an active employee's model/provider runtime_binding_json in place.",
            hints=ActionHints(read_only=False),
            input_schema={
                "type": "object",
                "properties": {
                    "principal_id": {"type": "string"},
                    "runtime_binding": {"type": "object"},
                },
                "required": ["principal_id", "runtime_binding"],
            },
        )
    ),
    "role.create": CoreActionDef(
        CapabilitySpec(
            action="role.create",
            description="Create a named RBAC role over action/resource patterns.",
            hints=ActionHints(read_only=False),
            input_schema={
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "action_patterns": {"type": "array"},
                },
                "required": ["name", "action_patterns"],
            },
        )
    ),
    "role.list": CoreActionDef(
        CapabilitySpec(
            action="role.list",
            description="List company RBAC roles.",
            hints=ActionHints(read_only=True, idempotent=True),
            input_schema={"type": "object", "properties": {}},
        )
    ),
    "grant.issue": CoreActionDef(
        CapabilitySpec(
            action="grant.issue",
            description="Issue a role or direct grant (subject to delegation attenuation).",
            hints=ActionHints(read_only=False),
            input_schema={
                "type": "object",
                "properties": {
                    "principal_id": {"type": "string"},
                    "role_id": {"type": "string"},
                    "action_pattern": {"type": "string"},
                    "resource_pattern": {"type": "string"},
                    "ttl_seconds": {"type": "integer"},
                },
                "required": ["principal_id"],
            },
        )
    ),
    "grant.revoke": CoreActionDef(
        CapabilitySpec(
            action="grant.revoke",
            description="Revoke an active grant immediately.",
            hints=ActionHints(destructive=True),
            input_schema={
                "type": "object",
                "properties": {"grant_id": {"type": "string"}},
                "required": ["grant_id"],
            },
        )
    ),
    "pause.activate": CoreActionDef(
        CapabilitySpec(
            action="pause.activate",
            description="Activate a company:all or scoped Pause (interrupts running shifts in scope).",
            hints=ActionHints(destructive=True),
            input_schema={
                "type": "object",
                "properties": {
                    "scope_ref": {"type": "string"},
                    "cause_category": {"type": "string"},
                    "reason": {"type": "string"},
                },
                "required": ["reason"],
            },
        )
    ),
    "pause.release": CoreActionDef(
        CapabilitySpec(
            action="pause.release",
            description="Release one active Pause cause using exact (pause_id, expected_revision) CAS.",
            hints=ActionHints(read_only=False),
            input_schema={
                "type": "object",
                "properties": {
                    "pause_id": {"type": "string"},
                    "expected_revision": {"type": "integer"},
                },
                "required": ["pause_id", "expected_revision"],
            },
        )
    ),
    "pause.list": CoreActionDef(
        CapabilitySpec(
            action="pause.list",
            description="List active and recent company Pauses.",
            hints=ActionHints(read_only=True, idempotent=True),
            input_schema={"type": "object", "properties": {}},
        )
    ),
    "channel.create": CoreActionDef(
        CapabilitySpec(
            action="channel.create",
            description="Create a project or direct company channel.",
            hints=ActionHints(read_only=False),
            input_schema={
                "type": "object",
                "properties": {
                    "channel_id": {"type": "string"},
                    "kind": {"type": "string"},
                    "name": {"type": "string"},
                    "visibility": {"type": "string"},
                },
                "required": ["channel_id", "kind", "name"],
            },
        )
    ),
    "channel.list": CoreActionDef(
        CapabilitySpec(
            action="channel.list",
            description="List company channels.",
            hints=ActionHints(read_only=True, idempotent=True),
            input_schema={"type": "object", "properties": {}},
        )
    ),
    "channel.post": CoreActionDef(
        CapabilitySpec(
            action="channel.post",
            description=(
                "Post a message to any channel (board, project, or direct). "
                "DM recipients and @principal_id mentions wake immediately in their Inbox."
            ),
            hints=ActionHints(read_only=False),
            input_schema={
                "type": "object",
                "properties": {
                    "channel_id": {"type": "string"},
                    "body": {"type": "string"},
                    "reply_to_id": {"type": "string"},
                    "artifact_id": {"type": "string"},
                    "mentions": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["channel_id", "body"],
            },
        )
    ),
    "channel.read": CoreActionDef(
        CapabilitySpec(
            action="channel.read",
            description="Read recent messages from a company channel.",
            hints=ActionHints(read_only=True, idempotent=True),
            input_schema={
                "type": "object",
                "properties": {
                    "channel_id": {"type": "string"},
                    "limit": {"type": "integer"},
                },
            },
        )
    ),
    "artifact.publish": CoreActionDef(
        CapabilitySpec(
            action="artifact.publish",
            description="Copy-on-Publish a shared company Artifact (scrubs secrets and host desk paths).",
            hints=ActionHints(read_only=False),
            input_schema={
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "kind": {"type": "string"},
                    "content": {"type": "string"},
                    "channel_id": {"type": "string"},
                    "visibility": {"type": "string"},
                },
                "required": ["title", "kind", "content"],
            },
        )
    ),
    "artifact.read": CoreActionDef(
        CapabilitySpec(
            action="artifact.read",
            description="Read a shared company Artifact by artifact_id.",
            hints=ActionHints(read_only=True, idempotent=True),
            input_schema={
                "type": "object",
                "properties": {"artifact_id": {"type": "string"}},
                "required": ["artifact_id"],
            },
        )
    ),
    "artifact.list": CoreActionDef(
        CapabilitySpec(
            action="artifact.list",
            description="List shared company Artifacts.",
            hints=ActionHints(read_only=True, idempotent=True),
            input_schema={"type": "object", "properties": {}},
        )
    ),
    "artifact.transfer": CoreActionDef(
        CapabilitySpec(
            action="artifact.transfer",
            description="Transfer shared Artifact custody with expected_owner_epoch CAS (never transfers Grants).",
            hints=ActionHints(read_only=False),
            input_schema={
                "type": "object",
                "properties": {
                    "artifact_id": {"type": "string"},
                    "new_custodian_id": {"type": "string"},
                    "expected_owner_epoch": {"type": "integer"},
                },
                "required": [
                    "artifact_id",
                    "new_custodian_id",
                    "expected_owner_epoch",
                ],
            },
        )
    ),
    "approval.create": CoreActionDef(
        CapabilitySpec(
            action="approval.create",
            description="Open a governance Approval (permission JIT grant or board_approval). Use channel.post for agent-to-agent messages.",
            hints=ActionHints(read_only=False),
            input_schema={
                "type": "object",
                "properties": {
                    "approval_kind": {
                        "type": "string",
                        "enum": ["permission", "board_approval"],
                    },
                    "payload": {"type": "object"},
                    "action_pattern": {"type": "string"},
                    "resource_pattern": {"type": "string"},
                    "ttl_seconds": {"type": "integer"},
                    "justification": {"type": "string"},
                },
                "required": ["approval_kind"],
            },
        )
    ),
    "approval.decide": CoreActionDef(
        CapabilitySpec(
            action="approval.decide",
            description="Decide an open governance Approval with exact expected_revision CAS.",
            hints=ActionHints(read_only=False),
            input_schema={
                "type": "object",
                "properties": {
                    "approval_id": {"type": "string"},
                    "expected_revision": {"type": "integer"},
                    "decision": {"type": "string"},
                    "ttl_seconds": {"type": "integer"},
                    "resolution": {"type": "object"},
                },
                "required": ["approval_id", "expected_revision", "decision"],
            },
        )
    ),
    "approval.list": CoreActionDef(
        CapabilitySpec(
            action="approval.list",
            description="List open or recent governance Approvals.",
            hints=ActionHints(read_only=True, idempotent=True),
            input_schema={
                "type": "object",
                "properties": {
                    "status": {"type": "string"},
                    "approval_kind": {"type": "string"},
                },
            },
        )
    ),
    "timer.create": CoreActionDef(
        CapabilitySpec(
            action="timer.create",
            description="Create a one-shot follow_up Timer (delay_seconds/due_at_ns) or upsert a recurring schedule Timer (interval_ns/interval_seconds) emitting timer:due Events.",
            hints=ActionHints(read_only=False),
            input_schema={
                "type": "object",
                "properties": {
                    "timer_id": {"type": "string"},
                    "owner_id": {"type": "string"},
                    "timer_kind": {
                        "type": "string",
                        "enum": ["follow_up", "schedule"],
                    },
                    "label": {"type": "string"},
                    "delay_seconds": {"type": "integer"},
                    "due_at_ns": {"type": "integer"},
                    "interval_seconds": {"type": "integer"},
                    "interval_ns": {"type": "integer"},
                    "note": {"type": "string"},
                    "payload": {"type": "object"},
                },
                "required": ["label"],
            },
        )
    ),
    "timer.cancel": CoreActionDef(
        CapabilitySpec(
            action="timer.cancel",
            description="Cancel an active follow_up or schedule Timer.",
            hints=ActionHints(read_only=False),
            input_schema={
                "type": "object",
                "properties": {"timer_id": {"type": "string"}},
                "required": ["timer_id"],
            },
        )
    ),
    "timer.list": CoreActionDef(
        CapabilitySpec(
            action="timer.list",
            description="List follow_up and schedule Timers.",
            hints=ActionHints(read_only=True, idempotent=True),
            input_schema={
                "type": "object",
                "properties": {
                    "owner_id": {"type": "string"},
                    "status": {"type": "string"},
                    "timer_kind": {"type": "string"},
                },
            },
        )
    ),
    "subscription.upsert": CoreActionDef(
        CapabilitySpec(
            action="subscription.upsert",
            description="Add or update a broadcast Event Subscription filter for your single Inbox (within your Grants).",
            hints=ActionHints(read_only=False),
            input_schema={
                "type": "object",
                "properties": {
                    "subscription_id": {"type": "string"},
                    "agent_id": {"type": "string"},
                    "label": {"type": "string"},
                    "topic_pattern": {"type": "string"},
                    "resource_filter": {"type": "string"},
                    "enabled": {"type": "boolean"},
                },
                "required": ["label", "topic_pattern"],
            },
        )
    ),
    "subscription.disable": CoreActionDef(
        CapabilitySpec(
            action="subscription.disable",
            description="Disable a broadcast Event Subscription filter.",
            hints=ActionHints(read_only=False),
            input_schema={
                "type": "object",
                "properties": {"subscription_id": {"type": "string"}},
                "required": ["subscription_id"],
            },
        )
    ),
    "subscription.list": CoreActionDef(
        CapabilitySpec(
            action="subscription.list",
            description="List broadcast Event Subscription filters.",
            hints=ActionHints(read_only=True, idempotent=True),
            input_schema={
                "type": "object",
                "properties": {"agent_id": {"type": "string"}},
            },
        )
    ),
    "desk.read": CoreActionDef(
        CapabilitySpec(
            action="desk.read",
            description=(
                "Read MEMORY.md, AGENTS.md, skills/<slug>/SKILL.md, memory/**, or "
                ".harness/logs/<run_id>/<call_id>.txt with line pagination."
            ),
            hints=ActionHints(read_only=True, idempotent=True),
            input_schema={
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "offset_line": {"type": "integer", "minimum": 1},
                    "max_lines": {"type": "integer", "minimum": 1, "maximum": 500},
                    "offset_char": {"type": "integer", "minimum": 0},
                    "max_chars": {"type": "integer", "minimum": 1, "maximum": 4096},
                },
                "required": ["path"],
            },
        )
    ),
    "desk.write": CoreActionDef(
        CapabilitySpec(
            action="desk.write",
            description=(
                "Write or append to MEMORY.md (<=200 lines / 24576 bytes) or memory/** "
                "(existing memory/YYYY-MM-DD.md daily logs require mode='append') "
                "with optional expected_sha256 CAS and automatic secret scrubbing."
            ),
            hints=ActionHints(read_only=False),
            input_schema={
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "content": {"type": "string"},
                    "mode": {"type": "string", "enum": ["replace", "append"]},
                    "expected_sha256": {"type": ["string", "null"]},
                },
                "required": ["path", "content"],
            },
        )
    ),
    "desk.list": CoreActionDef(
        CapabilitySpec(
            action="desk.list",
            description="List Desk memory files, projected skills, and offloaded logs filtered by prefix.",
            hints=ActionHints(read_only=True, idempotent=True),
            input_schema={
                "type": "object",
                "properties": {"prefix": {"type": "string"}},
            },
        )
    ),
    "desk.delete": CoreActionDef(
        CapabilitySpec(
            action="desk.delete",
            description="Delete a mutable Desk memory file under memory/{topics,tasks,procedures}/<slug>.md.",
            hints=ActionHints(read_only=False, destructive=True),
            input_schema={
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
            },
        )
    ),
    "desk.search": CoreActionDef(
        CapabilitySpec(
            action="desk.search",
            description="Search your Desk operational memory (MEMORY.md and memory/**) via BM25 full-text search.",
            hints=ActionHints(read_only=True, idempotent=True),
            input_schema={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "maxLength": 1024},
                    "prefix": {"type": "string", "maxLength": 256},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 50},
                },
                "required": ["query"],
            },
        )
    ),
    "desk.rollback_memory": CoreActionDef(
        CapabilitySpec(
            action="desk.rollback_memory",
            description=(
                "Board-only: atomically roll back an idle employee's company-scoped curated "
                "Desk memory to a prior Dream snapshot version without touching private scoped notes."
            ),
            hints=ActionHints(read_only=False, destructive=True),
            input_schema={
                "type": "object",
                "properties": {
                    "agent_id": {"type": "string"},
                    "version_id": {"type": "string"},
                    "reason": {"type": "string"},
                },
                "required": ["agent_id", "version_id", "reason"],
            },
        )
    ),
    "skill.propose": CoreActionDef(
        CapabilitySpec(
            action="skill.propose",
            description=(
                "Propose a shared company or project skill (ADD, PATCH, or DEPRECATE) "
                "for Board approval with redaction and canonical SKILL.md rendering."
            ),
            hints=ActionHints(read_only=False),
            input_schema={
                "type": "object",
                "properties": {
                    "slug": {"type": "string"},
                    "delta_kind": {
                        "type": "string",
                        "enum": ["ADD", "PATCH", "DEPRECATE"],
                    },
                    "audience_scope": {
                        "type": "string",
                        "enum": ["company", "project"],
                    },
                    "channel_id": {"type": "string"},
                    "title": {"type": "string"},
                    "description": {"type": "string"},
                    "instructions": {"type": "string"},
                    "source_episode_refs": {
                        "type": "array",
                        "items": {"type": "string"},
                    },
                    "negative_triggers": {
                        "type": "array",
                        "items": {"type": "string"},
                    },
                    "falsification_criteria": {
                        "type": "array",
                        "items": {"type": "string"},
                    },
                },
                "required": [
                    "slug",
                    "delta_kind",
                    "audience_scope",
                    "title",
                    "description",
                ],
            },
        )
    ),
    "skill.rollback": CoreActionDef(
        CapabilitySpec(
            action="skill.rollback",
            description=(
                "Roll back or quarantine a shared skill artifact using exact expected_revision CAS."
            ),
            hints=ActionHints(read_only=False, destructive=True),
            input_schema={
                "type": "object",
                "properties": {
                    "slug": {"type": "string"},
                    "expected_revision": {"type": "integer", "minimum": 1},
                    "reason": {"type": "string"},
                },
                "required": ["slug", "expected_revision", "reason"],
            },
        )
    ),
    "domain.projection.read": CoreActionDef(
        CapabilitySpec(
            action="domain.projection.read",
            description="Read a declarative Domain projection (read-only view).",
            hints=ActionHints(read_only=True, idempotent=True),
            input_schema={
                "type": "object",
                "properties": {
                    "domain_name": {"type": "string"},
                    "projection_id": {"type": "string"},
                    "params": {"type": "object"},
                },
                "required": ["domain_name", "projection_id"],
            },
        )
    ),
    "ledger.read": CoreActionDef(
        CapabilitySpec(
            action="ledger.read",
            description="Read company General Ledger account balances and recent entries.",
            hints=ActionHints(read_only=True, idempotent=True),
            input_schema={
                "type": "object",
                "properties": {"limit": {"type": "integer"}},
            },
        )
    ),
    "reconcile.outbox": CoreActionDef(
        CapabilitySpec(
            action="reconcile.outbox",
            description="Reconcile pending dispatch_started/outcome_unknown external gateway calls.",
            hints=ActionHints(idempotent=True),
            input_schema={"type": "object", "properties": {}},
        )
    ),
}


def filter_approvals_for_actor(
    actor: CallerPrincipal, approvals: Sequence[Mapping[str, Any]]
) -> list[dict[str, Any]]:
    """Scope approval listings for agents to rows they requested or are assigned to decide."""
    if actor.kind != "agent":
        return [dict(a) for a in approvals]
    return [
        dict(a)
        for a in approvals
        if str(a.get("requester_id") or "") == actor.principal_id
        or str(a.get("target_principal_id") or "") == actor.principal_id
    ]


def capability_resource_patterns(
    action: str,
    actor: CallerPrincipal,
    *,
    domain_name: str | None = None,
) -> tuple[str, ...]:
    if domain_name is not None:
        return (
            f"domain:{domain_name}",
            f"{domain_name}:*",
            f"connector:sandbox:{domain_name}",
            f"connector:external_test:{domain_name}",
            f"connector:live:{domain_name}",
            f"connector:internal:{domain_name}",
        )
    if action.startswith("timer."):
        return ("timer:*", "domain:timer")
    if action.startswith("subscription."):
        return ("subscription:*", "domain:subscription")
    if action == "desk.rollback_memory":
        return ("desk:*",)
    if action.startswith("desk."):
        return (f"desk:{actor.principal_id}",)
    if action.startswith("skill."):
        return ("skill:*", "domain:skill")
    if action.startswith("channel."):
        return ("channel:*", "domain:channel")
    if action.startswith("artifact."):
        return ("artifact:*", "domain:artifact")
    if action.startswith("approval."):
        return ("approval:*", "domain:approval")
    if action == "domain.projection.read":
        return ("domain:*",)
    if action.startswith("pause."):
        return ("company:all", "action:*")
    if "." in action:
        prefix = action.split(".", 1)[0]
        return (f"domain:{prefix}",)
    return ("*",)


def matched_capability_resource_patterns(
    action: str,
    actor: CallerPrincipal,
    effective_pairs: Sequence[tuple[str, str]],
    *,
    domain_name: str | None = None,
) -> tuple[str, ...]:
    if not effective_pairs:
        return ()
    matched: set[str] = set()
    if actor.kind == "agent":
        if action in ("timer.create", "timer.cancel"):
            self_res = f"timer:{actor.principal_id}"
            for ap, rp in effective_pairs:
                if access.match_pattern(
                    ap, "timer.manage.self"
                ) and access.match_pattern(rp, self_res):
                    matched.add(rp)
        elif action in ("subscription.upsert", "subscription.disable"):
            self_res = f"subscription:{actor.principal_id}"
            for ap, rp in effective_pairs:
                if access.match_pattern(
                    ap, "subscription.manage.self"
                ) and access.match_pattern(rp, self_res):
                    matched.add(rp)

    res_patterns = capability_resource_patterns(action, actor, domain_name=domain_name)
    for act_pat, res_pat in effective_pairs:
        if not access.match_pattern(act_pat, action):
            continue
        if action.startswith("desk."):
            if access.match_pattern(res_pat, f"desk:{actor.principal_id}"):
                matched.add(res_pat)
            continue
        if any(access.patterns_overlap(res_pat, target) for target in res_patterns):
            matched.add(res_pat)
            continue
        if (
            (action.startswith("pause.") or domain_name is not None)
            and act_pat == action
            and bool(res_pat.strip())
        ):
            matched.add(res_pat)
    return tuple(sorted(matched))


def resolve_resource_ref(
    conn: sqlite3.Connection,
    action: str,
    actor: CallerPrincipal,
    args: Mapping[str, Any],
    *,
    domain_entry: tuple[str, DomainActionSpec] | None = None,
    resolve_timer_owner: Callable[[str, CallerPrincipal, Mapping[str, Any]], str],
    resolve_subscription_agent: Callable[
        [str, CallerPrincipal, Mapping[str, Any]], str
    ],
    make_domain_ctx: Callable[[str, str], DomainContext],
) -> str:
    """Derive authorization resource strictly from authoritative target arguments and reject mismatches."""
    derived: str | None = None
    if domain_entry is not None:
        dname, dspec = domain_entry
        if dspec.resolve_resource is not None:
            dctx = make_domain_ctx(actor.company_id, dname)
            derived = str(dspec.resolve_resource(dctx, actor, args)).strip()
        else:
            if args.get("environment"):
                derived = f"connector:{args['environment']}:{dname}"
            else:
                derived = f"domain:{dname}"
    elif action.startswith("channel.") and args.get("channel_id"):
        derived = f"channel:{args['channel_id']}"
    elif action.startswith("artifact.") and args.get("artifact_id"):
        derived = f"artifact:{args['artifact_id']}"
    elif action.startswith("approval.") and args.get("approval_id"):
        derived = f"approval:{args['approval_id']}"
    elif action in ("timer.create", "timer.cancel"):
        owner = resolve_timer_owner(actor.company_id, actor, args)
        derived = f"timer:{owner}"
    elif action.startswith("timer."):
        owner = str(args.get("owner_id") or actor.principal_id)
        derived = f"timer:{owner}"
    elif action in ("subscription.upsert", "subscription.disable"):
        target = resolve_subscription_agent(actor.company_id, actor, args)
        derived = f"subscription:{target}"
    elif action.startswith("subscription."):
        target = str(args.get("agent_id") or actor.principal_id)
        derived = f"subscription:{target}"
    elif action == "pause.release" and args.get("pause_id"):
        prow = conn.execute(
            "SELECT scope_ref FROM pause WHERE company_id = ? AND pause_id = ?",
            (actor.company_id, str(args["pause_id"])),
        ).fetchone()
        if prow is None:
            raise DomainRefused(f"Pause not found: {args['pause_id']}")
        derived = str(prow["scope_ref"])
        supplied_scope = args.get("scope_ref")
        if (
            isinstance(supplied_scope, str)
            and supplied_scope.strip()
            and supplied_scope.strip() != derived
        ):
            raise DomainRefused(
                f"Caller-supplied scope_ref {supplied_scope.strip()!r} does not match "
                f"stored pause scope {derived!r}"
            )
    elif action.startswith("pause."):
        derived = str(args.get("scope_ref") or "company:all")
    elif action == "desk.rollback_memory" and args.get("agent_id"):
        derived = f"desk:{str(args['agent_id']).strip()}"
    elif action.startswith("desk."):
        derived = f"desk:{actor.principal_id}"
    elif action.startswith("skill.") and args.get("slug"):
        derived = f"skill:{args['slug']}"
    elif action == "domain.projection.read" and args.get("domain_name"):
        derived = f"domain:{args['domain_name']}"
    elif "." in action:
        prefix = action.split(".", 1)[0]
        if args.get("environment"):
            derived = f"connector:{args['environment']}:{prefix}"
        else:
            derived = f"domain:{prefix}"
    else:
        derived = "*"

    explicit = args.get("resource_ref")
    if isinstance(explicit, str) and explicit.strip():
        clean_explicit = explicit.strip()
        if derived and derived != "*" and clean_explicit != derived:
            raise DomainRefused(
                f"Caller-supplied resource_ref {clean_explicit!r} does not match "
                f"authoritative target resource {derived!r}"
            )
        if derived == "*":
            return clean_explicit
    return derived or "*"


__all__ = [
    "CORE_ACTIONS",
    "CoreActionDef",
    "capability_resource_patterns",
    "filter_approvals_for_actor",
    "matched_capability_resource_patterns",
    "resolve_resource_ref",
]
