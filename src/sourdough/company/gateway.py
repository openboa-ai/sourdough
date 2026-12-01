"""Primitive 2: CompanyGateway — Single 5-stage choke point for internal & external actions.

Owns gateway_call, connector, and domain_plugin tables. Enforces:
1. Authentication, principal active status, active run fencing, and (company_id, call_id) idempotency.
2. Unconditional fail-closed Pause (FORBID for ALL AgentPrincipal calls under company:all).
3. Default-deny single-Grant RBAC (zero cross-grant splicing).
4. Vault secret scrubbing, Desk memory quotas/CAS, and connector budget checks.
5. Atomic Core / local Domain / two-phase Boundary A-B-C External Connector + Vault dispatch.
"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from time import time_ns
from typing import Any
from uuid import uuid4

from ..errors import (
    AuthorizationRefused,
    ConflictRefused,
    DomainRefused,
    RunFenced,
)
from ..foundation import desk_fs
from ..foundation.contracts import (
    ActionHints,
    CallerPrincipal,
    CapabilityCatalog,
    CapabilitySpec,
    Connector,
    ConnectorResult,
    Domain,
    DomainActionSpec,
    DomainProjectionSpec,
    GatewayErrorCode,
    GatewayResponse,
    VerifiedCallContext,
)
from ..foundation.storage.db import write_tx
from ..foundation.storage.schema import install_domain_schema_pack
from . import access, events, inbox, interactions, ledger, timers, workplace
from .memory_index import MemoryIndexStore
from .vault import CompanyVault

_SQL_IDENT_RE = re.compile(
    r"\b(?:FROM|JOIN|INTO|UPDATE|TABLE)\s+\"?([a-zA-Z_][a-zA-Z0-9_]*)\"?",
    re.I,
)


def _filter_approvals_for_actor(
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


class _ScopedDomainContext:
    """DomainContext enforcing strict table-prefix scoping inside Company's transaction."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        *,
        company_id: str,
        domain_name: str,
    ) -> None:
        self._conn = conn
        self.company_id = company_id
        self._prefix = f"{domain_name}_"

    def _assert_scoped_sql(self, sql: str) -> None:
        for match in _SQL_IDENT_RE.finditer(sql):
            table = match.group(1)
            if not table.startswith(self._prefix):
                raise AuthorizationRefused(
                    f"DomainContext for '{self._prefix[:-1]}' cannot access table '{table}'"
                )

    def execute(self, sql: str, params: Sequence[Any] = ()) -> Any:
        self._assert_scoped_sql(sql)
        return self._conn.execute(sql, tuple(params))

    def query_all(
        self, sql: str, params: Sequence[Any] = ()
    ) -> Sequence[Mapping[str, Any]]:
        self._assert_scoped_sql(sql)
        rows = self._conn.execute(sql, tuple(params)).fetchall()
        return [dict(r) for r in rows]

    def outbox_state(self, idempotency_key: str) -> str | None:
        """Read-only lookup of a Gateway outbox call's effect_state for this domain's own action."""
        clean_key = (idempotency_key or "").strip()
        if not clean_key:
            return None
        row = self._conn.execute(
            """SELECT effect_state
                 FROM gateway_call
                WHERE company_id = ?
                  AND idempotency_key = ?
                  AND action LIKE ?""",
            (self.company_id, clean_key, f"{self._prefix[:-1]}.%"),
        ).fetchone()
        return str(row["effect_state"]) if row is not None else None

    def account_balance(self, account: str, currency: str = "USD") -> int:
        """Read-only lookup of the company's current ledger balance for an account inside the active tx."""
        row = self._conn.execute(
            """SELECT COALESCE(SUM(amount_minor), 0) AS bal
                 FROM journal
                WHERE company_id = ?
                  AND account = ?
                  AND currency = ?""",
            (self.company_id, str(account), str(currency)),
        ).fetchone()
        return int(row["bal"]) if row is not None else 0


@dataclass(frozen=True)
class _CoreActionDef:
    spec: CapabilitySpec
    is_external_write_sink: bool = False


_CORE_ACTIONS: dict[str, _CoreActionDef] = {
    "company.status": _CoreActionDef(
        CapabilitySpec(
            action="company.status",
            description="Inspect company operational status, active pauses, and principal counts.",
            hints=ActionHints(read_only=True, idempotent=True),
            input_schema={"type": "object", "properties": {}},
        )
    ),
    "principal.list": _CoreActionDef(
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
    "principal.hire": _CoreActionDef(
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
    "principal.role_change": _CoreActionDef(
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
    "principal.retire": _CoreActionDef(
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
    "principal.update_runtime_binding": _CoreActionDef(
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
    "role.create": _CoreActionDef(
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
    "role.list": _CoreActionDef(
        CapabilitySpec(
            action="role.list",
            description="List company RBAC roles.",
            hints=ActionHints(read_only=True, idempotent=True),
            input_schema={"type": "object", "properties": {}},
        )
    ),
    "grant.issue": _CoreActionDef(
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
    "grant.revoke": _CoreActionDef(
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
    "pause.activate": _CoreActionDef(
        CapabilitySpec(
            action="pause.activate",
            description="Activate a company:all or scoped Pause (interrupts all running shifts).",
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
    "pause.release": _CoreActionDef(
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
    "pause.list": _CoreActionDef(
        CapabilitySpec(
            action="pause.list",
            description="List active and recent company Pauses.",
            hints=ActionHints(read_only=True, idempotent=True),
            input_schema={"type": "object", "properties": {}},
        )
    ),
    "channel.create": _CoreActionDef(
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
    "channel.list": _CoreActionDef(
        CapabilitySpec(
            action="channel.list",
            description="List company channels.",
            hints=ActionHints(read_only=True, idempotent=True),
            input_schema={"type": "object", "properties": {}},
        )
    ),
    "channel.post": _CoreActionDef(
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
    "channel.read": _CoreActionDef(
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
    "artifact.publish": _CoreActionDef(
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
    "artifact.read": _CoreActionDef(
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
    "artifact.list": _CoreActionDef(
        CapabilitySpec(
            action="artifact.list",
            description="List shared company Artifacts.",
            hints=ActionHints(read_only=True, idempotent=True),
            input_schema={"type": "object", "properties": {}},
        )
    ),
    "artifact.transfer": _CoreActionDef(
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
    "approval.create": _CoreActionDef(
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
    "approval.decide": _CoreActionDef(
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
    "approval.list": _CoreActionDef(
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
    "timer.create": _CoreActionDef(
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
    "timer.cancel": _CoreActionDef(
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
    "timer.list": _CoreActionDef(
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
    "subscription.upsert": _CoreActionDef(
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
    "subscription.disable": _CoreActionDef(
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
    "subscription.list": _CoreActionDef(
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
    "desk.read": _CoreActionDef(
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
                },
                "required": ["path"],
            },
        )
    ),
    "desk.write": _CoreActionDef(
        CapabilitySpec(
            action="desk.write",
            description=(
                "Write or append to MEMORY.md (<=200 lines / 24576 bytes) or memory/** "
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
    "desk.list": _CoreActionDef(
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
    "desk.delete": _CoreActionDef(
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
    "desk.search": _CoreActionDef(
        CapabilitySpec(
            action="desk.search",
            description="Search your Desk operational memory (MEMORY.md and memory/**) via BM25 full-text search.",
            hints=ActionHints(read_only=True, idempotent=True),
            input_schema={
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "prefix": {"type": "string"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 50},
                },
                "required": ["query"],
            },
        )
    ),
    "skill.propose": _CoreActionDef(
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
    "skill.rollback": _CoreActionDef(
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
    "domain.projection.read": _CoreActionDef(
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
    "ledger.read": _CoreActionDef(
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
    "reconcile.outbox": _CoreActionDef(
        CapabilitySpec(
            action="reconcile.outbox",
            description="Reconcile pending dispatch_started/outcome_unknown external gateway calls.",
            hints=ActionHints(idempotent=True),
            input_schema={"type": "object", "properties": {}},
        )
    ),
}


class CompanyGateway:
    """Single Company choke point mediating all internal, Desk memory, Domain, and Connector calls."""

    def __init__(
        self,
        *,
        conn: sqlite3.Connection,
        store_dir: Path,
        vault: CompanyVault,
        on_pause_interrupt: Callable[[str, list[str], str], None] | None = None,
        on_desk_sync: Callable[[str, str], None] | None = None,
        db_lock: threading.RLock | None = None,
    ) -> None:
        self._conn = conn
        self._store_dir = store_dir.absolute()
        self._artifact_dir = self._store_dir / "artifacts"
        self._vault = vault
        self._memory_index = MemoryIndexStore(self._store_dir)
        self._on_pause_interrupt = on_pause_interrupt
        self._on_desk_sync = on_desk_sync
        self._db_lock = db_lock or threading.RLock()
        self._connectors_by_id: dict[str, Connector] = {}
        self._connectors_by_env: dict[tuple[str, str, str], Connector] = {}
        self._domains: dict[str, Domain] = {}
        self._domain_actions: dict[str, tuple[str, DomainActionSpec]] = {}
        self._domain_projections: dict[tuple[str, str], DomainProjectionSpec] = {}
        self._in_flight_external_calls: set[str] = set()

    @contextmanager
    def _write_tx(self) -> Iterator[sqlite3.Connection]:
        with self._db_lock, write_tx(self._conn):
            yield self._conn

    @property
    def vault(self) -> CompanyVault:
        return self._vault

    @property
    def domains(self) -> Mapping[str, Domain]:
        return self._domains

    def set_callbacks(
        self,
        *,
        on_pause_interrupt: Callable[[str, list[str], str], None] | None = None,
        on_desk_sync: Callable[[str, str], None] | None = None,
    ) -> None:
        if on_pause_interrupt is not None:
            self._on_pause_interrupt = on_pause_interrupt
        if on_desk_sync is not None:
            self._on_desk_sync = on_desk_sync

    # ------------------------------------------------------------------
    # PLUGIN REGISTRATION (Connector + Domain)
    # ------------------------------------------------------------------

    def register_connector(
        self,
        connector: Connector,
        *,
        company_id: str,
        environment: str = "sandbox",
        endpoint_allowlist: Sequence[str] = (),
        vault_key_ref: str | None = None,
        budget_limit_minor: int | None = None,
        rate_limit: Mapping[str, Any] | None = None,
        now_ns: int | None = None,
    ) -> dict[str, Any]:
        if environment not in ("sandbox", "external_test", "live", "internal"):
            raise DomainRefused(f"Unsupported connector environment: {environment!r}")
        plugin_name = (connector.plugin_name or "").strip()
        if not plugin_name:
            raise DomainRefused("Connector plugin_name must be non-empty")
        ts = now_ns if now_ns is not None else time_ns()
        with self._write_tx():
            existing = self._conn.execute(
                """SELECT * FROM connector
                    WHERE company_id = ? AND plugin_name = ? AND environment = ?""",
                (company_id, plugin_name, environment),
            ).fetchone()
            allowlist_json = json.dumps(list(endpoint_allowlist), separators=(",", ":"))
            rate_json = json.dumps(
                dict(rate_limit or {}), sort_keys=True, separators=(",", ":")
            )
            if existing is not None:
                cid = str(existing["connector_id"])
                self._conn.execute(
                    """UPDATE connector
                          SET endpoint_allowlist_json = ?,
                              vault_key_ref = ?,
                              rate_limit_json = ?,
                              budget_limit_minor = ?,
                              status = 'active'
                        WHERE company_id = ? AND connector_id = ?""",
                    (
                        allowlist_json,
                        vault_key_ref,
                        rate_json,
                        budget_limit_minor,
                        company_id,
                        cid,
                    ),
                )
            else:
                cid = f"conn-{uuid4().hex[:12]}"
                self._conn.execute(
                    """INSERT INTO connector (
                           connector_id, company_id, plugin_name, environment,
                           endpoint_allowlist_json, vault_key_ref, rate_limit_json,
                           budget_limit_minor, status, created_at_ns
                       ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active', ?)""",
                    (
                        cid,
                        company_id,
                        plugin_name,
                        environment,
                        allowlist_json,
                        vault_key_ref,
                        rate_json,
                        budget_limit_minor,
                        ts,
                    ),
                )
            self._connectors_by_id[cid] = connector
            self._connectors_by_env[(company_id, plugin_name, environment)] = connector
            row = self._conn.execute(
                "SELECT * FROM connector WHERE company_id = ? AND connector_id = ?",
                (company_id, cid),
            ).fetchone()
        return dict(row)

    def register_domain(
        self,
        domain: Domain,
        *,
        company_id: str,
        emit_event: bool = True,
        now_ns: int | None = None,
    ) -> dict[str, Any]:
        dname = (domain.domain_name or "").strip()
        if not dname:
            raise DomainRefused("Domain domain_name must be non-empty")
        actions = list(domain.actions())
        projections = list(domain.projections())
        skills = dict(domain.skills())
        topics = list(domain.event_topics())

        for spec in actions:
            if not spec.action.startswith(f"{dname}."):
                raise DomainRefused(
                    f"Domain '{dname}' action '{spec.action}' must start with '{dname}.'"
                )
            has_local = spec.handler is not None
            has_two_phase = (
                spec.connector_plugin is not None
                and spec.connector_operation is not None
                and spec.prepare is not None
                and spec.settle is not None
            )
            if has_local == has_two_phase:
                raise DomainRefused(
                    f"DomainActionSpec '{spec.action}' must define either handler or two-phase prepare/settle"
                )

        ts = now_ns if now_ns is not None else time_ns()
        manifest = {
            "domain_name": dname,
            "version": domain.version,
            "actions": [a.action for a in actions],
            "skills": sorted(skills.keys()),
            "event_topics": topics,
            "projections": [
                {"projection_id": p.projection_id, "title": p.title}
                for p in projections
            ],
        }
        with self._write_tx():
            prior = self._conn.execute(
                "SELECT status FROM domain_plugin WHERE company_id = ? AND domain_name = ?",
                (company_id, dname),
            ).fetchone()
            was_active = prior is not None and str(prior["status"]) == "active"
            install_domain_schema_pack(
                self._conn, domain_name=dname, statements=domain.schema_pack()
            )
            self._conn.execute(
                """INSERT INTO domain_plugin (
                       domain_name, company_id, version, status, manifest_json, installed_at_ns
                   ) VALUES (?, ?, ?, 'active', ?, ?)
                   ON CONFLICT (company_id, domain_name) DO UPDATE SET
                       version = excluded.version,
                       status = 'active',
                       manifest_json = excluded.manifest_json""",
                (
                    dname,
                    company_id,
                    domain.version,
                    json.dumps(manifest, sort_keys=True, separators=(",", ":")),
                    ts,
                ),
            )
            if emit_event and not was_active:
                events.publish_event(
                    self._conn,
                    company_id,
                    topic="domain:installed",
                    producer_domain="company",
                    actor_id=company_id,
                    resource_ref=f"domain:{dname}",
                    payload={
                        "domain_name": dname,
                        "version": domain.version,
                        "actions": [a.action for a in actions],
                        "skills": sorted(skills.keys()),
                    },
                    occurred_at_ns=ts,
                )
            row = self._conn.execute(
                "SELECT * FROM domain_plugin WHERE company_id = ? AND domain_name = ?",
                (company_id, dname),
            ).fetchone()

        self._domains[dname] = domain
        for spec in actions:
            self._domain_actions[spec.action] = (dname, spec)
        for proj in projections:
            self._domain_projections[(dname, proj.projection_id)] = proj
        return dict(row)

    def collect_domain_skills(self) -> dict[str, str]:
        merged: dict[str, str] = {}
        for dname in sorted(self._domains):
            for slug, body in self._domains[dname].skills().items():
                merged[slug] = body
        return merged

    def read_domain_projection(
        self,
        company_id: str,
        domain_name: str,
        projection_id: str,
        params: Mapping[str, Any] | None = None,
    ) -> Mapping[str, Any]:
        spec = self._domain_projections.get((domain_name, projection_id))
        if spec is None:
            raise DomainRefused(
                f"Unknown domain projection: {domain_name}/{projection_id}"
            )
        return spec.reader(company_id, dict(params or {}))

    # ------------------------------------------------------------------
    # GATEWAY PROTOCOL METHODS
    # ------------------------------------------------------------------

    def is_paused(self, company_id: str, scope_ref: str = "company:all") -> bool:
        with self._db_lock:
            return access.is_paused(self._conn, company_id, scope_ref)

    def list_capabilities(self, actor: CallerPrincipal) -> CapabilityCatalog:
        now = time_ns()
        with self._db_lock:
            principal = access.find_principal(
                self._conn, actor.company_id, actor.principal_id
            )
            if principal is None or principal["status"] != "active":
                return CapabilityCatalog(authorized=(), requestable_actions=())

            effective_pairs = access.list_effective_grant_pairs(
                self._conn,
                actor.company_id,
                actor.principal_id,
                now_ns=now,
            )

            authorized: list[CapabilitySpec] = []
            requestable: list[str] = []

            all_specs: list[tuple[str, CapabilitySpec, str | None]] = [
                (name, entry.spec, None)
                for name, entry in sorted(_CORE_ACTIONS.items())
            ]
            for act_name, (dname, dspec) in sorted(self._domain_actions.items()):
                all_specs.append(
                    (
                        act_name,
                        CapabilitySpec(
                            action=dspec.action,
                            description=dspec.description,
                            hints=dspec.hints,
                            input_schema=dspec.input_schema,
                        ),
                        dname,
                    )
                )

            for act_name, cap_spec, domain_name in all_specs:
                matched_patterns = self._matched_capability_resource_patterns(
                    act_name,
                    actor,
                    effective_pairs,
                    domain_name=domain_name,
                )
                if matched_patterns:
                    authorized.append(
                        replace(cap_spec, resource_patterns=matched_patterns)
                    )
                elif act_name not in (
                    "pause.activate",
                    "pause.release",
                    "reconcile.outbox",
                ):
                    requestable.append(act_name)

        return CapabilityCatalog(
            authorized=tuple(authorized),
            requestable_actions=tuple(requestable),
        )

    def call(
        self,
        actor: CallerPrincipal,
        action: str,
        args: Mapping[str, Any],
        *,
        call_id: str,
        idempotency_key: str | None = None,
    ) -> GatewayResponse:
        clean_action = (action or "").strip()
        clean_call_id = (call_id or "").strip()
        if not clean_call_id:
            return GatewayResponse(
                ok=False,
                call_id="",
                code="invalid_args",
                error_message="call_id must be non-empty",
            )
        arg_map = dict(args or {})
        now = time_ns()
        company_id = actor.company_id

        with self._db_lock:
            # Stage 1: Authenticate CallerPrincipal & verify active run fencing
            # (must run BEFORE any cached response replay or resource lookup).
            principal = access.find_principal(
                self._conn, company_id, actor.principal_id
            )
            if (
                principal is None
                or principal["status"] != "active"
                or principal["kind"] != actor.kind
            ):
                return GatewayResponse(
                    ok=False,
                    call_id=clean_call_id,
                    code="unauthenticated",
                    error_message="CallerPrincipal is unknown, inactive, or kind-mismatched",
                )

            if actor.kind == "agent":
                try:
                    inbox.verify_active_run(
                        self._conn,
                        company_id,
                        principal_id=actor.principal_id,
                        run_id=actor.run_id,
                        fencing_token=actor.fencing_token,
                        now_ns=now,
                    )
                except RunFenced as exc:
                    self._record_audit(
                        company_id=company_id,
                        call_id=clean_call_id,
                        actor=actor,
                        action=clean_action,
                        resource_ref="",
                        decision="forbid",
                        effect_state="none",
                        idempotency_key=None,
                        args=arg_map,
                        response=GatewayResponse(
                            ok=False,
                            call_id=clean_call_id,
                            code="run_fenced",
                            error_message=str(exc),
                        ),
                        now_ns=now,
                    )
                    return GatewayResponse(
                        ok=False,
                        call_id=clean_call_id,
                        code="run_fenced",
                        error_message=str(exc),
                    )

            # Verify action exists.
            is_core = clean_action in _CORE_ACTIONS
            domain_entry = self._domain_actions.get(clean_action)
            if not is_core and domain_entry is None:
                resp = GatewayResponse(
                    ok=False,
                    call_id=clean_call_id,
                    code="invalid_args",
                    error_message=f"Unknown gateway action: {clean_action}",
                )
                self._record_audit(
                    company_id=company_id,
                    call_id=clean_call_id,
                    actor=actor,
                    action=clean_action,
                    resource_ref="",
                    decision="error",
                    effect_state="none",
                    idempotency_key=None,
                    args=arg_map,
                    response=resp,
                    now_ns=now,
                )
                return resp

            try:
                resource_ref = self._resolve_resource_ref(
                    clean_action, actor, arg_map, domain_entry=domain_entry
                )
            except DomainRefused as exc:
                resp = GatewayResponse(
                    ok=False,
                    call_id=clean_call_id,
                    code="invalid_args",
                    error_message=str(exc),
                )
                self._record_audit(
                    company_id=company_id,
                    call_id=clean_call_id,
                    actor=actor,
                    action=clean_action,
                    resource_ref="",
                    decision="deny",
                    effect_state="none",
                    idempotency_key=None,
                    args=arg_map,
                    response=resp,
                    now_ns=now,
                )
                return resp

            # Stage 2: Unconditional fail-closed Pause enforcement.
            company_paused = access.is_paused(self._conn, company_id, "company:all")
            agent_paused = actor.kind == "agent" and access.is_paused(
                self._conn, company_id, f"agent:{actor.principal_id}"
            )
            scope_paused = access.is_paused(
                self._conn, company_id, f"action:{clean_action}"
            ) or (
                clean_action != "pause.release"
                and bool(resource_ref)
                and access.is_paused(self._conn, company_id, resource_ref)
            )

            pause_blocked = False
            if company_paused:
                if actor.kind == "agent":
                    pause_blocked = True
                elif actor.kind == "service" and not clean_action.startswith(
                    "reconcile."
                ):
                    pause_blocked = True
            elif agent_paused:
                pause_blocked = True
            elif scope_paused and actor.kind not in ("board", "company"):
                pause_blocked = True

            if pause_blocked:
                resp = GatewayResponse(
                    ok=False,
                    call_id=clean_call_id,
                    code="paused",
                    resource_ref=resource_ref,
                    error_message="Company is paused; execution is halted",
                )
                self._record_audit(
                    company_id=company_id,
                    call_id=clean_call_id,
                    actor=actor,
                    action=clean_action,
                    resource_ref=resource_ref,
                    decision="forbid",
                    effect_state="none",
                    idempotency_key=None,
                    args=arg_map,
                    response=resp,
                    now_ns=now,
                )
                return resp

            # Stage 3: Default-deny single-Grant RBAC evaluation.
            rbac_action = self._effective_rbac_action(clean_action, actor, arg_map)
            if (
                clean_action in ("timer.create", "timer.cancel")
                and actor.kind == "agent"
            ):
                existing_owner = self._existing_timer_owner(
                    company_id, arg_map.get("timer_id")
                )
                requested_owner = (
                    str(arg_map["owner_id"]).strip()
                    if arg_map.get("owner_id") is not None
                    and str(arg_map.get("owner_id")).strip()
                    else None
                )
                owners_to_check: list[str] = []
                if existing_owner is not None:
                    owners_to_check.append(existing_owner)
                if (
                    requested_owner is not None
                    and requested_owner not in owners_to_check
                ):
                    owners_to_check.append(requested_owner)
                if not owners_to_check:
                    owners_to_check.append(actor.principal_id)
                for owner in owners_to_check:
                    if owner != actor.principal_id and not access.evaluate_grant(
                        self._conn,
                        company_id,
                        actor.principal_id,
                        clean_action,
                        f"timer:{owner}",
                        now_ns=now,
                    ):
                        resp = GatewayResponse(
                            ok=False,
                            call_id=clean_call_id,
                            code="policy_denied",
                            missing_action=clean_action,
                            resource_ref=f"timer:{owner}",
                            requestable=True,
                            error_message="Agents may only manage their own Timers without delegated authority",
                        )
                        self._record_audit(
                            company_id=company_id,
                            call_id=clean_call_id,
                            actor=actor,
                            action=clean_action,
                            resource_ref=f"timer:{owner}",
                            decision="deny",
                            effect_state="none",
                            idempotency_key=None,
                            args=arg_map,
                            response=resp,
                            now_ns=now,
                        )
                        return resp

            if (
                clean_action in ("subscription.upsert", "subscription.disable")
                and actor.kind == "agent"
            ):
                existing_agent = self._existing_subscription_agent(
                    company_id, arg_map.get("subscription_id")
                )
                requested_agent = (
                    str(arg_map["agent_id"]).strip()
                    if arg_map.get("agent_id") is not None
                    and str(arg_map.get("agent_id")).strip()
                    else None
                )
                agents_to_check: list[str] = []
                if existing_agent is not None:
                    agents_to_check.append(existing_agent)
                if (
                    requested_agent is not None
                    and requested_agent not in agents_to_check
                ):
                    agents_to_check.append(requested_agent)
                if not agents_to_check:
                    agents_to_check.append(actor.principal_id)
                for sub_agent in agents_to_check:
                    if sub_agent != actor.principal_id and not access.evaluate_grant(
                        self._conn,
                        company_id,
                        actor.principal_id,
                        clean_action,
                        f"subscription:{sub_agent}",
                        now_ns=now,
                    ):
                        resp = GatewayResponse(
                            ok=False,
                            call_id=clean_call_id,
                            code="policy_denied",
                            missing_action=clean_action,
                            resource_ref=f"subscription:{sub_agent}",
                            requestable=True,
                            error_message="Agents may only manage their own Subscriptions without delegated authority",
                        )
                        self._record_audit(
                            company_id=company_id,
                            call_id=clean_call_id,
                            actor=actor,
                            action=clean_action,
                            resource_ref=f"subscription:{sub_agent}",
                            decision="deny",
                            effect_state="none",
                            idempotency_key=None,
                            args=arg_map,
                            response=resp,
                            now_ns=now,
                        )
                        return resp
                # Subscription topic/channel scope check using existing Grants.
                if clean_action == "subscription.upsert":
                    topic_pat = str(arg_map.get("topic_pattern") or "").strip()
                    res_flt = str(arg_map.get("resource_filter") or "").strip()
                    domain_candidates: dict[str, set[str]] = {}
                    for dname, dom in self._domains.items():
                        domain_candidates.setdefault(dname, {f"{dname}:*"}).update(
                            str(t).strip() for t in dom.event_topics() if str(t).strip()
                        )
                    for prow in self._conn.execute(
                        "SELECT domain_name, manifest_json FROM domain_plugin WHERE company_id = ?",
                        (company_id,),
                    ).fetchall():
                        dname = str(prow["domain_name"])
                        cands = domain_candidates.setdefault(dname, {f"{dname}:*"})
                        try:
                            manifest = json.loads(prow["manifest_json"] or "{}")
                            for t in manifest.get("event_topics") or ():
                                if str(t).strip():
                                    cands.add(str(t).strip())
                        except Exception:  # noqa: BLE001
                            pass
                    for dname in sorted(domain_candidates):
                        if any(
                            access.patterns_overlap(topic_pat, cand)
                            for cand in domain_candidates[dname]
                        ) and not access.evaluate_grant(
                            self._conn,
                            company_id,
                            actor.principal_id,
                            "domain.projection.read",
                            f"domain:{dname}",
                            now_ns=now,
                        ):
                            resp = GatewayResponse(
                                ok=False,
                                call_id=clean_call_id,
                                code="policy_denied",
                                missing_action="domain.projection.read",
                                resource_ref=f"domain:{dname}",
                                requestable=True,
                                error_message=f"No Grant covers domain '{dname}' for subscription '{topic_pat}'",
                            )
                            self._record_audit(
                                company_id=company_id,
                                call_id=clean_call_id,
                                actor=actor,
                                action=clean_action,
                                resource_ref=f"domain:{dname}",
                                decision="deny",
                                effect_state="none",
                                idempotency_key=None,
                                args=arg_map,
                                response=resp,
                                now_ns=now,
                            )
                            return resp
                    matches_messages = access.patterns_overlap(topic_pat, "message:*")
                    if res_flt.startswith("channel:") or matches_messages:
                        required_channel_scope = (
                            res_flt if res_flt.startswith("channel:") else "channel:*"
                        )
                        if not access.evaluate_grant(
                            self._conn,
                            company_id,
                            actor.principal_id,
                            "channel.read",
                            required_channel_scope,
                            now_ns=now,
                        ):
                            resp = GatewayResponse(
                                ok=False,
                                call_id=clean_call_id,
                                code="policy_denied",
                                missing_action="channel.read",
                                resource_ref=required_channel_scope,
                                requestable=True,
                                error_message=f"No Grant covers reading '{required_channel_scope}'",
                            )
                            self._record_audit(
                                company_id=company_id,
                                call_id=clean_call_id,
                                actor=actor,
                                action=clean_action,
                                resource_ref=required_channel_scope,
                                decision="deny",
                                effect_state="none",
                                idempotency_key=None,
                                args=arg_map,
                                response=resp,
                                now_ns=now,
                            )
                            return resp
                        if (
                            required_channel_scope.startswith("channel:")
                            and "*" not in required_channel_scope
                        ):
                            cid = required_channel_scope.split(":", 1)[1]
                            ch_row = self._conn.execute(
                                "SELECT visibility, members_json FROM channel WHERE company_id = ? AND channel_id = ?",
                                (company_id, cid),
                            ).fetchone()
                            if (
                                ch_row is not None
                                and str(ch_row["visibility"]) == "members"
                                and actor.principal_id
                                not in json.loads(ch_row["members_json"] or "[]")
                            ):
                                resp = GatewayResponse(
                                    ok=False,
                                    call_id=clean_call_id,
                                    code="policy_denied",
                                    missing_action="channel.read",
                                    resource_ref=required_channel_scope,
                                    requestable=False,
                                    error_message=f"Agent is not a member of private channel '{cid}'",
                                )
                                self._record_audit(
                                    company_id=company_id,
                                    call_id=clean_call_id,
                                    actor=actor,
                                    action=clean_action,
                                    resource_ref=required_channel_scope,
                                    decision="deny",
                                    effect_state="none",
                                    idempotency_key=None,
                                    args=arg_map,
                                    response=resp,
                                    now_ns=now,
                                )
                                return resp

            allowed = access.evaluate_grant(
                self._conn,
                company_id,
                actor.principal_id,
                rbac_action,
                resource_ref,
                now_ns=now,
            ) or (
                rbac_action != clean_action
                and access.evaluate_grant(
                    self._conn,
                    company_id,
                    actor.principal_id,
                    clean_action,
                    resource_ref,
                    now_ns=now,
                )
            )
            if not allowed:
                resp = GatewayResponse(
                    ok=False,
                    call_id=clean_call_id,
                    code="policy_denied",
                    missing_action=clean_action,
                    resource_ref=resource_ref,
                    requestable=clean_action
                    not in ("pause.activate", "pause.release", "reconcile.outbox"),
                    error_message=f"No active Grant covers ({clean_action}, {resource_ref})",
                )
                self._record_audit(
                    company_id=company_id,
                    call_id=clean_call_id,
                    actor=actor,
                    action=clean_action,
                    resource_ref=resource_ref,
                    decision="deny",
                    effect_state="none",
                    idempotency_key=None,
                    args=arg_map,
                    response=resp,
                    now_ns=now,
                )
                return resp

            # Authenticated, fenced, unpaused, and authorized idempotent call_id replay check.
            existing = self._conn.execute(
                """SELECT * FROM gateway_call
                    WHERE company_id = ? AND call_id = ?""",
                (company_id, clean_call_id),
            ).fetchone()
            if existing is not None:
                expected_req = json.dumps(
                    self._vault.scrub_value(dict(arg_map)),
                    sort_keys=True,
                    separators=(",", ":"),
                )
                if str(existing["actor_id"]) != actor.principal_id:
                    return GatewayResponse(
                        ok=False,
                        call_id=clean_call_id,
                        code="policy_denied",
                        resource_ref=resource_ref,
                        error_message="call_id belongs to a different principal",
                    )
                if (
                    str(existing["action"]) != clean_action
                    or str(existing["request_redacted_json"] or "") != expected_req
                ):
                    return GatewayResponse(
                        ok=False,
                        call_id=clean_call_id,
                        code="conflict",
                        resource_ref=resource_ref,
                        error_message="call_id already used for a different action or arguments",
                    )
                if existing["response_redacted_json"]:
                    cached = self._decode_cached_response(existing)
                    if (
                        cached.ok
                        and clean_action == "approval.list"
                        and actor.kind == "agent"
                        and isinstance(cached.data, Mapping)
                        and isinstance(cached.data.get("approvals"), list)
                    ):
                        scoped_data = dict(cached.data)
                        scoped_data["approvals"] = _filter_approvals_for_actor(
                            actor, scoped_data["approvals"]
                        )
                        cached = replace(cached, data=scoped_data)
                    return cached
                return GatewayResponse(
                    ok=False,
                    call_id=clean_call_id,
                    code="conflict",
                    resource_ref=resource_ref,
                    data={"effect_state": str(existing["effect_state"])},
                    error_message="Call with this call_id is already in progress",
                )

        # Stage 5: Dispatch (Core / Local Domain / Two-Phase External Domain).
        if is_core:
            return self._dispatch_core(
                actor=actor,
                principal=principal,
                action=clean_action,
                rbac_action=rbac_action,
                args=arg_map,
                call_id=clean_call_id,
                resource_ref=resource_ref,
                now_ns=now,
            )

        assert domain_entry is not None
        dname, dspec = domain_entry
        if dspec.handler is not None:
            return self._dispatch_local_domain(
                actor=actor,
                domain_name=dname,
                spec=dspec,
                rbac_action=rbac_action,
                args=arg_map,
                call_id=clean_call_id,
                idempotency_key=idempotency_key,
                resource_ref=resource_ref,
                now_ns=now,
            )
        return self._dispatch_two_phase_domain(
            actor=actor,
            domain_name=dname,
            spec=dspec,
            rbac_action=rbac_action,
            args=arg_map,
            call_id=clean_call_id,
            idempotency_key=idempotency_key,
            resource_ref=resource_ref,
            now_ns=now,
        )

    def _revalidate_execution_gate_locked(
        self,
        *,
        actor: CallerPrincipal,
        action: str,
        rbac_action: str,
        call_id: str,
        resource_ref: str,
        now_ns: int,
    ) -> tuple[GatewayResponse, str] | None:
        """Atomically revalidate principal status, run fencing, pause state, and Grant inside a write tx."""
        company_id = actor.company_id
        principal = access.find_principal(self._conn, company_id, actor.principal_id)
        if (
            principal is None
            or principal["status"] != "active"
            or principal["kind"] != actor.kind
        ):
            return (
                GatewayResponse(
                    ok=False,
                    call_id=call_id,
                    code="unauthenticated",
                    resource_ref=resource_ref,
                    error_message="CallerPrincipal is unknown, inactive, or kind-mismatched",
                ),
                "forbid",
            )

        if actor.kind == "agent":
            try:
                inbox.verify_active_run(
                    self._conn,
                    company_id,
                    principal_id=actor.principal_id,
                    run_id=actor.run_id,
                    fencing_token=actor.fencing_token,
                    now_ns=now_ns,
                )
            except RunFenced as exc:
                return (
                    GatewayResponse(
                        ok=False,
                        call_id=call_id,
                        code="run_fenced",
                        resource_ref=resource_ref,
                        error_message=str(exc),
                    ),
                    "forbid",
                )

        company_paused = access.is_paused(self._conn, company_id, "company:all")
        agent_paused = actor.kind == "agent" and access.is_paused(
            self._conn, company_id, f"agent:{actor.principal_id}"
        )
        scope_paused = access.is_paused(self._conn, company_id, f"action:{action}") or (
            action != "pause.release"
            and bool(resource_ref)
            and access.is_paused(self._conn, company_id, resource_ref)
        )
        pause_blocked = False
        if company_paused:
            if actor.kind == "agent":
                pause_blocked = True
            elif actor.kind == "service" and not action.startswith("reconcile."):
                pause_blocked = True
        elif agent_paused:
            pause_blocked = True
        elif scope_paused and actor.kind not in ("board", "company"):
            pause_blocked = True
        if pause_blocked:
            return (
                GatewayResponse(
                    ok=False,
                    call_id=call_id,
                    code="paused",
                    resource_ref=resource_ref,
                    error_message="Company is paused; execution is halted",
                ),
                "forbid",
            )

        allowed = access.evaluate_grant(
            self._conn,
            company_id,
            actor.principal_id,
            rbac_action,
            resource_ref,
            now_ns=now_ns,
        ) or (
            rbac_action != action
            and access.evaluate_grant(
                self._conn,
                company_id,
                actor.principal_id,
                action,
                resource_ref,
                now_ns=now_ns,
            )
        )
        if not allowed:
            return (
                GatewayResponse(
                    ok=False,
                    call_id=call_id,
                    code="policy_denied",
                    missing_action=action,
                    resource_ref=resource_ref,
                    requestable=action
                    not in ("pause.activate", "pause.release", "reconcile.outbox"),
                    error_message=f"No active Grant covers ({action}, {resource_ref})",
                ),
                "deny",
            )

        return None

    # ------------------------------------------------------------------
    # STAGE 5A: CORE DISPATCH
    # ------------------------------------------------------------------

    def _can_read_artifact(
        self,
        company_id: str,
        actor: CallerPrincipal,
        artifact: Mapping[str, Any],
        now_ns: int,
    ) -> bool:
        """Enforce stored artifact visibility and associated channel read authority."""
        if actor.kind in ("board", "company"):
            return True
        visibility = str(artifact.get("visibility") or "project").strip()
        if visibility == "board":
            return False
        if visibility == "company":
            return True
        if visibility == "project":
            ch_id = artifact.get("channel_id")
            if ch_id is not None and str(ch_id).strip():
                clean_ch = str(ch_id).strip()
                ch_row = self._conn.execute(
                    "SELECT visibility, members_json FROM channel WHERE company_id = ? AND channel_id = ?",
                    (company_id, clean_ch),
                ).fetchone()
                if ch_row is None:
                    return False
                if str(
                    ch_row["visibility"]
                ) == "members" and actor.principal_id not in set(
                    json.loads(ch_row["members_json"] or "[]")
                ):
                    return False
                return access.evaluate_grant(
                    self._conn,
                    company_id,
                    actor.principal_id,
                    "channel.read",
                    f"channel:{clean_ch}",
                    now_ns=now_ns,
                )
            return actor.principal_id in (
                str(artifact.get("author_id") or ""),
                str(artifact.get("custodian_id") or ""),
            )
        return False

    def _dispatch_core(
        self,
        *,
        actor: CallerPrincipal,
        principal: Mapping[str, Any],
        action: str,
        rbac_action: str,
        args: dict[str, Any],
        call_id: str,
        resource_ref: str,
        now_ns: int,
    ) -> GatewayResponse:
        company_id = actor.company_id
        sync_principals: list[str] = []
        pause_interrupt_payload: tuple[str, list[str], str] | None = None
        memory_index_op: tuple[str, Path, str] | None = None
        desk_op_spec: tuple[str, Path] | None = None

        try:
            with self._write_tx():
                gate_now = time_ns()
                gate_denied = self._revalidate_execution_gate_locked(
                    actor=actor,
                    action=action,
                    rbac_action=rbac_action,
                    call_id=call_id,
                    resource_ref=resource_ref,
                    now_ns=gate_now,
                )
                if gate_denied is not None:
                    denied_resp, decision = gate_denied
                    exists = self._conn.execute(
                        "SELECT 1 FROM gateway_call WHERE company_id = ? AND call_id = ?",
                        (company_id, call_id),
                    ).fetchone()
                    if exists is None:
                        self._insert_gateway_call_row(
                            company_id=company_id,
                            call_id=call_id,
                            actor=actor,
                            action=action,
                            resource_ref=resource_ref,
                            decision=decision,
                            effect_state="none",
                            dispatch_count=0,
                            idempotency_key=None,
                            args=args,
                            response=denied_resp,
                            now_ns=gate_now,
                        )
                    return denied_resp
                data: dict[str, Any]
                if action == "company.status":
                    pauses = access.list_active_pauses(self._conn, company_id)
                    agents = access.list_principals(
                        self._conn, company_id, kind="agent"
                    )
                    data = {
                        "company_id": company_id,
                        "operational_status": "paused" if pauses else "live",
                        "active_pauses": pauses,
                        "active_agent_count": sum(
                            1 for a in agents if a["status"] == "active"
                        ),
                        "domains": sorted(self._domains.keys()),
                    }
                elif action == "principal.list":
                    data = {
                        "principals": access.list_principals(
                            self._conn,
                            company_id,
                            kind=args.get("kind"),
                            status=args.get("status"),
                        )
                    }
                elif action == "principal.hire":
                    result = workplace.hire_employee(
                        self._conn,
                        company_id,
                        hired_by=actor.principal_id,
                        display_name=str(args["display_name"]),
                        title=str(args["title"]),
                        runtime_binding=args["runtime_binding"],
                        store_dir=self._store_dir,
                        role_names=args.get("role_names") or ("employee",),
                        manager_id=args.get("manager_id"),
                        principal_id=args.get("principal_id"),
                        timer_interval_seconds=(
                            int(args["timer_interval_seconds"])
                            if args.get("timer_interval_seconds") is not None
                            else None
                        ),
                        now_ns=now_ns,
                    )
                    sync_principals.append(str(result["principal"]["principal_id"]))
                    data = result
                elif action == "principal.role_change":
                    pid = str(args["principal_id"])
                    data = workplace.change_employee_role(
                        self._conn,
                        company_id,
                        changed_by=actor.principal_id,
                        principal_id=pid,
                        new_role_names=args["new_role_names"],
                        now_ns=now_ns,
                    )
                    sync_principals.append(pid)
                elif action == "principal.retire":
                    pid = str(args["principal_id"])
                    result = workplace.retire_employee(
                        self._conn,
                        company_id,
                        retired_by=actor.principal_id,
                        principal_id=pid,
                        custodian_fallback_id=args.get("custodian_fallback_id"),
                        now_ns=now_ns,
                    )
                    if result["interrupted_runs"]:
                        pause_interrupt_payload = (
                            company_id,
                            list(result["interrupted_runs"]),
                            "retirement",
                        )
                    data = result
                elif action == "principal.update_runtime_binding":
                    pid = str(args["principal_id"])
                    updated = access.update_runtime_binding(
                        self._conn, company_id, pid, args["runtime_binding"]
                    )
                    data = {"principal": updated}
                elif action == "role.create":
                    role = access.create_role(
                        self._conn,
                        company_id,
                        name=str(args["name"]),
                        action_patterns=args["action_patterns"],
                        created_by=actor.principal_id,
                        now_ns=now_ns,
                    )
                    data = {"role": role}
                elif action == "role.list":
                    data = {"roles": access.list_roles(self._conn, company_id)}
                elif action == "grant.issue":
                    ttl = args.get("ttl_seconds")
                    exp = (
                        now_ns + int(ttl) * 10**9
                        if ttl is not None and int(ttl) > 0
                        else args.get("expires_at_ns")
                    )
                    grant = access.issue_grant(
                        self._conn,
                        company_id,
                        principal_id=str(args["principal_id"]),
                        granted_by=actor.principal_id,
                        role_id=args.get("role_id"),
                        action_pattern=args.get("action_pattern"),
                        resource_pattern=str(args.get("resource_pattern") or "*"),
                        expires_at_ns=exp,
                        enforce_attenuation=actor.kind not in ("board", "company"),
                        now_ns=now_ns,
                    )
                    sync_principals.append(str(args["principal_id"]))
                    data = {"grant": grant}
                elif action == "grant.revoke":
                    revoked = access.revoke_grant(
                        self._conn, company_id, str(args["grant_id"]), now_ns=now_ns
                    )
                    data = {"grant_id": str(args["grant_id"]), "revoked": revoked}
                elif action == "pause.activate":
                    cause = str(args.get("cause_category") or "board_pause")
                    scope = str(args.get("scope_ref") or "company:all")
                    pause_row = access.activate_pause(
                        self._conn,
                        company_id,
                        triggered_by=actor.principal_id,
                        reason=str(args["reason"]),
                        scope_ref=scope,
                        cause_category=cause,
                        pause_id=args.get("pause_id"),
                        now_ns=now_ns,
                    )
                    interrupted: list[str] = []
                    if scope == "company:all":
                        interrupted = inbox.interrupt_running_items(
                            self._conn,
                            company_id,
                            cause_category=cause,
                            now_ns=now_ns,
                        )
                        pause_interrupt_payload = (company_id, interrupted, cause)
                    elif scope.startswith("agent:"):
                        target_agent = scope.split(":", 1)[1].strip()
                        if target_agent:
                            interrupted = inbox.interrupt_running_items(
                                self._conn,
                                company_id,
                                cause_category=cause,
                                agent_id=target_agent,
                                now_ns=now_ns,
                            )
                            # Only signal runner when this specific agent has active run_id(s);
                            # passing [] would invoke request_interrupt(None) on unrelated agents.
                            if interrupted:
                                pause_interrupt_payload = (
                                    company_id,
                                    interrupted,
                                    cause,
                                )
                    events.publish_event(
                        self._conn,
                        company_id,
                        topic="company:pause_activated",
                        producer_domain="core",
                        actor_id=actor.principal_id,
                        resource_ref=f"pause:{pause_row['pause_id']}",
                        payload={
                            "pause_id": pause_row["pause_id"],
                            "scope_ref": scope,
                            "cause_category": cause,
                            "reason": pause_row["reason"],
                            "interrupted_runs": interrupted,
                        },
                        occurred_at_ns=now_ns,
                    )
                    data = {"pause": pause_row, "interrupted_runs": interrupted}
                elif action == "pause.release":
                    released = access.release_pause(
                        self._conn,
                        company_id,
                        pause_id=str(args["pause_id"]),
                        expected_revision=int(args["expected_revision"]),
                        released_by=actor.principal_id,
                        now_ns=now_ns,
                    )
                    remaining = access.list_active_pauses(self._conn, company_id)
                    events.publish_event(
                        self._conn,
                        company_id,
                        topic="company:pause_released",
                        producer_domain="core",
                        actor_id=actor.principal_id,
                        resource_ref=f"pause:{released['pause_id']}",
                        payload={
                            "pause_id": released["pause_id"],
                            "remaining_active_pauses": len(remaining),
                        },
                        occurred_at_ns=now_ns,
                    )
                    data = {
                        "pause": released,
                        "remaining_active_pauses": len(remaining),
                    }
                elif action == "pause.list":
                    data = {
                        "active": access.list_active_pauses(self._conn, company_id),
                        "history": access.list_pauses(self._conn, company_id),
                    }
                elif action == "channel.create":
                    ch = interactions.ensure_channel(
                        self._conn,
                        company_id,
                        channel_id=str(args["channel_id"]),
                        kind=str(args["kind"]),
                        name=str(args["name"]),
                        created_by=actor.principal_id,
                        visibility=str(args.get("visibility") or "company"),
                        members=args.get("members") or (),
                        now_ns=now_ns,
                    )
                    data = {"channel": ch}
                elif action == "channel.list":
                    channels = interactions.list_channels(self._conn, company_id)
                    if actor.kind == "agent":
                        channels = [
                            c
                            for c in channels
                            if str(c["visibility"]) != "members"
                            or actor.principal_id in (c.get("members") or ())
                        ]
                    data = {"channels": channels}
                elif action == "channel.post":
                    ch_id = str(args["channel_id"])
                    if actor.kind == "agent":
                        ch_row = self._conn.execute(
                            "SELECT visibility, members_json FROM channel WHERE company_id = ? AND channel_id = ?",
                            (company_id, ch_id),
                        ).fetchone()
                        if (
                            ch_row is not None
                            and str(ch_row["visibility"]) == "members"
                            and actor.principal_id
                            not in json.loads(ch_row["members_json"] or "[]")
                        ):
                            raise AuthorizationRefused(
                                f"Agent is not a member of private channel '{ch_id}'"
                            )
                    run_ctx = (
                        inbox.get_active_run_context(
                            self._conn, company_id, actor.run_id
                        )
                        if actor.kind == "agent" and actor.run_id
                        else None
                    )
                    msg = interactions.post_message(
                        self._conn,
                        company_id,
                        channel_id=ch_id,
                        sender_id=actor.principal_id,
                        body=str(args["body"]),
                        reply_to_id=args.get("reply_to_id"),
                        artifact_id=args.get("artifact_id"),
                        mentions=args.get("mentions") or (),
                        correlation_id=(
                            str(run_ctx["correlation_id"])
                            if run_ctx is not None
                            else None
                        ),
                        causation_id=(
                            str(run_ctx["event_id"]) if run_ctx is not None else None
                        ),
                        loop_depth=(
                            int(run_ctx["loop_depth"]) if run_ctx is not None else 0
                        ),
                        now_ns=now_ns,
                    )
                    data = {"message": msg}
                elif action == "channel.read":
                    ch_id = args.get("channel_id")
                    allowed_channel_ids: list[str] | None = None
                    if actor.kind == "agent" and ch_id:
                        ch_row = self._conn.execute(
                            "SELECT visibility, members_json FROM channel WHERE company_id = ? AND channel_id = ?",
                            (company_id, str(ch_id)),
                        ).fetchone()
                        if (
                            ch_row is not None
                            and str(ch_row["visibility"]) == "members"
                            and actor.principal_id
                            not in json.loads(ch_row["members_json"] or "[]")
                        ):
                            raise AuthorizationRefused(
                                f"Agent is not a member of private channel '{ch_id}'"
                            )
                    elif actor.kind == "agent" and not ch_id:
                        allowed_channel_ids = [
                            str(c["channel_id"])
                            for c in interactions.list_channels(self._conn, company_id)
                            if str(c["visibility"]) != "members"
                            or actor.principal_id in (c.get("members") or ())
                        ]
                    msgs = interactions.list_messages(
                        self._conn,
                        company_id,
                        channel_id=ch_id,
                        allowed_channel_ids=allowed_channel_ids,
                        limit=int(args.get("limit") or 50),
                    )
                    data = {"messages": msgs}
                elif action == "artifact.publish":
                    art_kind = str(args["kind"]).strip().lower()
                    if art_kind == "skill":
                        raise DomainRefused(
                            "Shared skills must be proposed via skill.propose rather than artifact.publish"
                        )
                    art = interactions.publish_artifact(
                        self._conn,
                        company_id,
                        author_id=actor.principal_id,
                        title=str(args["title"]),
                        kind=art_kind,
                        content=str(args["content"]),
                        channel_id=args.get("channel_id"),
                        visibility=str(args.get("visibility") or "project"),
                        published_from_desk_hash=args.get("published_from_desk_hash"),
                        artifact_dir=self._artifact_dir,
                        scrub_fn=self._vault.scrub_text,
                        now_ns=now_ns,
                    )
                    data = {"artifact": art}
                elif action == "artifact.read":
                    art = interactions.get_artifact(
                        self._conn,
                        company_id,
                        str(args["artifact_id"]),
                        artifact_dir=self._artifact_dir,
                    )
                    if not self._can_read_artifact(company_id, actor, art, now_ns):
                        raise AuthorizationRefused(
                            f"Principal '{actor.principal_id}' is not authorized to read artifact '{art['artifact_id']}'"
                        )
                    data = {"artifact": art}
                elif action == "artifact.list":
                    all_arts = interactions.list_artifacts(self._conn, company_id)
                    visible_arts = [
                        art
                        for art in all_arts
                        if self._can_read_artifact(company_id, actor, art, now_ns)
                    ]
                    data = {"artifacts": visible_arts}
                elif action == "artifact.transfer":
                    art = interactions.transfer_artifact(
                        self._conn,
                        company_id,
                        artifact_id=str(args["artifact_id"]),
                        actor_id=actor.principal_id,
                        new_custodian_id=str(args["new_custodian_id"]),
                        expected_owner_epoch=int(args["expected_owner_epoch"]),
                        now_ns=now_ns,
                    )
                    data = {"artifact": art}
                elif action == "approval.create":
                    payload = dict(args.get("payload") or {})
                    for key in (
                        "action_pattern",
                        "resource_pattern",
                        "ttl_seconds",
                        "justification",
                        "summary",
                        "deferred_action",
                        "deferred_args",
                    ):
                        if key in args and key not in payload:
                            payload[key] = args[key]
                    run_ctx = (
                        inbox.get_active_run_context(
                            self._conn, company_id, actor.run_id
                        )
                        if actor.kind == "agent" and actor.run_id
                        else None
                    )
                    if (
                        run_ctx is not None
                        and actor.run_id
                        and "_origin_thread_key" not in payload
                    ):
                        payload["_origin_thread_key"] = desk_fs.derive_thread_key(
                            topic=str(run_ctx["topic"]),
                            resource_ref=str(run_ctx["resource_ref"]),
                            payload=run_ctx["payload"],
                            run_id=actor.run_id,
                        )
                    apr = interactions.create_approval(
                        self._conn,
                        company_id,
                        approval_kind=str(args["approval_kind"]),
                        requester_id=actor.principal_id,
                        payload=payload,
                        correlation_id=(
                            str(run_ctx["correlation_id"])
                            if run_ctx is not None
                            else None
                        ),
                        causation_id=(
                            str(run_ctx["event_id"]) if run_ctx is not None else None
                        ),
                        loop_depth=(
                            int(run_ctx["loop_depth"]) if run_ctx is not None else 0
                        ),
                        now_ns=now_ns,
                    )
                    data = {"approval": apr}
                elif action == "approval.decide":
                    apr = interactions.decide_approval(
                        self._conn,
                        company_id,
                        approval_id=str(args["approval_id"]),
                        expected_revision=int(args["expected_revision"]),
                        decider_id=actor.principal_id,
                        decision=str(args["decision"]),
                        resolution=args.get("resolution"),
                        ttl_seconds=args.get("ttl_seconds"),
                        artifact_dir=self._artifact_dir,
                        now_ns=now_ns,
                    )
                    if apr.get("resolution") and apr["resolution"].get("grant_id"):
                        sync_principals.append(str(apr["requester_id"]))
                    if (
                        apr.get("resolution")
                        and isinstance(apr["resolution"].get("artifact_id"), str)
                        and str(apr["resolution"]["artifact_id"]).startswith("skill:")
                    ):
                        for ag in access.list_principals(
                            self._conn, company_id, kind="agent", status="active"
                        ):
                            pid = str(ag["principal_id"])
                            if pid not in sync_principals:
                                sync_principals.append(pid)
                    data = {"approval": apr}
                elif action == "approval.list":
                    all_approvals = interactions.list_approvals(
                        self._conn,
                        company_id,
                        status=args.get("status"),
                        approval_kind=args.get("approval_kind"),
                    )
                    data = {
                        "approvals": _filter_approvals_for_actor(actor, all_approvals)
                    }
                elif action == "timer.create":
                    owner_id = (
                        str(args["owner_id"]).strip()
                        if args.get("owner_id") is not None
                        and str(args.get("owner_id")).strip()
                        else self._resolve_timer_owner(company_id, actor, args)
                    )
                    raw_iv_ns = args.get("interval_ns")
                    raw_iv_sec = args.get("interval_seconds")
                    resolved_iv: int | None = None
                    if raw_iv_ns is not None:
                        resolved_iv = int(raw_iv_ns)
                    elif raw_iv_sec is not None:
                        resolved_iv = int(raw_iv_sec) * 1_000_000_000
                    inferred_kind = str(
                        args.get("timer_kind")
                        or ("schedule" if resolved_iv is not None else "follow_up")
                    )
                    tmr = timers.create_timer(
                        self._conn,
                        company_id,
                        owner_id=owner_id,
                        timer_kind=inferred_kind,
                        label=str(args["label"]),
                        created_by=actor.principal_id,
                        due_at_ns=(
                            int(args["due_at_ns"])
                            if args.get("due_at_ns") is not None
                            else None
                        ),
                        delay_seconds=(
                            int(args["delay_seconds"])
                            if args.get("delay_seconds") is not None
                            else None
                        ),
                        interval_ns=resolved_iv,
                        payload=args.get("payload"),
                        note=args.get("note"),
                        timer_id=args.get("timer_id"),
                        now_ns=now_ns,
                    )
                    data = {"timer": tmr}
                elif action == "timer.cancel":
                    tmr = timers.cancel_timer(
                        self._conn,
                        company_id,
                        str(args["timer_id"]),
                        now_ns=now_ns,
                    )
                    data = {"timer": tmr}
                elif action == "timer.list":
                    req_owner = str(args.get("owner_id") or "").strip() or None
                    if actor.kind == "agent":
                        can_manage_all = access.evaluate_grant(
                            self._conn,
                            company_id,
                            actor.principal_id,
                            "timer.create",
                            "timer:*",
                            now_ns=now_ns,
                        )
                        if req_owner and req_owner != actor.principal_id:
                            if not (
                                can_manage_all
                                or access.evaluate_grant(
                                    self._conn,
                                    company_id,
                                    actor.principal_id,
                                    "timer.create",
                                    f"timer:{req_owner}",
                                    now_ns=now_ns,
                                )
                            ):
                                raise AuthorizationRefused(
                                    f"Principal '{actor.principal_id}' is not authorized to list timers for '{req_owner}'"
                                )
                            list_owner: str | None = req_owner
                        elif req_owner:
                            list_owner = req_owner
                        elif can_manage_all:
                            list_owner = None
                        else:
                            list_owner = actor.principal_id
                    else:
                        list_owner = req_owner
                    data = {
                        "timers": timers.list_timers(
                            self._conn,
                            company_id,
                            owner_id=list_owner,
                            status=args.get("status"),
                            timer_kind=args.get("timer_kind"),
                        )
                    }
                elif action == "subscription.upsert":
                    sub_agent = (
                        str(args["agent_id"]).strip()
                        if args.get("agent_id") is not None
                        and str(args.get("agent_id")).strip()
                        else self._resolve_subscription_agent(company_id, actor, args)
                    )
                    sub = events.upsert_subscription(
                        self._conn,
                        company_id,
                        agent_id=sub_agent,
                        label=str(args["label"]),
                        topic_pattern=str(args["topic_pattern"]),
                        created_by=actor.principal_id,
                        subscription_id=args.get("subscription_id"),
                        resource_filter=args.get("resource_filter"),
                        enabled=bool(args.get("enabled", True)),
                        now_ns=now_ns,
                    )
                    data = {"subscription": sub}
                elif action == "subscription.disable":
                    sub = events.disable_subscription(
                        self._conn,
                        company_id,
                        str(args["subscription_id"]),
                        now_ns=now_ns,
                    )
                    data = {"subscription": sub}
                elif action == "subscription.list":
                    req_agent = str(args.get("agent_id") or "").strip() or None
                    if actor.kind == "agent":
                        can_manage_all_subs = access.evaluate_grant(
                            self._conn,
                            company_id,
                            actor.principal_id,
                            "subscription.upsert",
                            "subscription:*",
                            now_ns=now_ns,
                        )
                        if req_agent and req_agent != actor.principal_id:
                            if not (
                                can_manage_all_subs
                                or access.evaluate_grant(
                                    self._conn,
                                    company_id,
                                    actor.principal_id,
                                    "subscription.upsert",
                                    f"subscription:{req_agent}",
                                    now_ns=now_ns,
                                )
                            ):
                                raise AuthorizationRefused(
                                    f"Principal '{actor.principal_id}' is not authorized to list subscriptions for '{req_agent}'"
                                )
                            list_agent: str | None = req_agent
                        elif req_agent:
                            list_agent = req_agent
                        elif can_manage_all_subs:
                            list_agent = None
                        else:
                            list_agent = actor.principal_id
                    else:
                        list_agent = req_agent
                    data = {
                        "subscriptions": events.list_subscriptions(
                            self._conn,
                            company_id,
                            agent_id=list_agent,
                        )
                    }
                elif action in (
                    "desk.read",
                    "desk.write",
                    "desk.list",
                    "desk.delete",
                    "desk.search",
                ):
                    # Validate principal Desk assignment & argument shape inside tx; execute
                    # Desk FS / sidecar FTS5 I/O strictly outside _write_tx() / _db_lock below
                    # to obey L1 -> L2 -> L3 lock discipline and keep Pause/Shutdown instant.
                    desk_raw = principal.get("desk_path")
                    if not desk_raw:
                        raise DomainRefused(
                            "Caller principal has no assigned private Desk"
                        )
                    desk_root = Path(str(desk_raw)).absolute()
                    if action == "desk.read":
                        if "path" not in args or not isinstance(args["path"], str):
                            raise DomainRefused("desk.read requires string path")
                    elif action == "desk.write":
                        if "path" not in args or not isinstance(args["path"], str):
                            raise DomainRefused("desk.write requires string path")
                        if "content" not in args or not isinstance(
                            args["content"], str
                        ):
                            raise DomainRefused("desk.write requires string content")
                    elif action == "desk.delete":
                        if "path" not in args or not isinstance(args["path"], str):
                            raise DomainRefused("desk.delete requires string path")
                    elif action == "desk.search":
                        if "query" not in args or not isinstance(args["query"], str):
                            raise DomainRefused("desk.search requires string query")
                    desk_op_spec = (action, desk_root)
                    data = {}
                elif action == "skill.propose":
                    desk_raw = principal.get("desk_path")
                    desk_root = Path(str(desk_raw)).absolute() if desk_raw else None
                    run_ctx = (
                        inbox.get_active_run_context(
                            self._conn, company_id, actor.run_id
                        )
                        if actor.kind == "agent" and actor.run_id
                        else None
                    )
                    apr = interactions.propose_skill_artifact(
                        self._conn,
                        company_id,
                        requester_id=actor.principal_id,
                        slug=str(args["slug"]),
                        delta_kind=str(args["delta_kind"]),
                        audience_scope=str(args["audience_scope"]),
                        title=str(args["title"]),
                        description=str(args["description"]),
                        instructions=str(args.get("instructions") or ""),
                        source_episode_refs=args.get("source_episode_refs") or (),
                        negative_triggers=args.get("negative_triggers") or (),
                        falsification_criteria=args.get("falsification_criteria") or (),
                        scrub_fn=self._vault.scrub_text,
                        desk_root=desk_root,
                        store_dir=self._store_dir,
                        correlation_id=(
                            str(run_ctx["correlation_id"])
                            if run_ctx is not None
                            else None
                        ),
                        causation_id=(
                            str(run_ctx["event_id"]) if run_ctx is not None else None
                        ),
                        loop_depth=(
                            int(run_ctx["loop_depth"]) if run_ctx is not None else 0
                        ),
                        now_ns=now_ns,
                    )
                    data = {"approval": apr}
                elif action == "skill.rollback":
                    rb = interactions.rollback_skill_artifact(
                        self._conn,
                        company_id,
                        slug=str(args["slug"]),
                        expected_revision=int(args["expected_revision"]),
                        actor_id=actor.principal_id,
                        reason=str(args["reason"]),
                        now_ns=now_ns,
                    )
                    for ag in access.list_principals(
                        self._conn, company_id, kind="agent", status="active"
                    ):
                        pid = str(ag["principal_id"])
                        if pid not in sync_principals:
                            sync_principals.append(pid)
                    data = rb
                elif action == "domain.projection.read":
                    # Validate required arguments inside tx; execute projection reader strictly
                    # outside _write_tx() / _db_lock below so outbound quote I/O never blocks Pause.
                    _ = str(args["domain_name"])
                    _ = str(args["projection_id"])
                    data = {}
                elif action == "ledger.read":
                    data = {
                        "balances": ledger.read_account_balances(
                            self._conn, company_id
                        ),
                        "entries": ledger.list_journal_entries(
                            self._conn, company_id, limit=int(args.get("limit") or 100)
                        ),
                    }
                elif action == "reconcile.outbox":
                    # Reconcile runs outside this write tx below.
                    data = {}
                else:
                    raise DomainRefused(f"Unhandled core action: {action}")

                if (
                    action not in ("reconcile.outbox", "domain.projection.read")
                    and desk_op_spec is None
                ):
                    redacted_data = self._vault.scrub_value(data)
                    resp = GatewayResponse(
                        ok=True, call_id=call_id, code="ok", data=redacted_data
                    )
                    self._insert_gateway_call_row(
                        company_id=company_id,
                        call_id=call_id,
                        actor=actor,
                        action=action,
                        resource_ref=resource_ref,
                        decision="allow",
                        effect_state="settled",
                        dispatch_count=0,
                        idempotency_key=None,
                        args=args,
                        response=resp,
                        now_ns=now_ns,
                    )
        except AuthorizationRefused as exc:
            return self._fail_and_audit(
                actor,
                action,
                call_id,
                resource_ref,
                args,
                code="policy_denied",
                decision="deny",
                message=str(exc),
                now_ns=now_ns,
            )
        except ConflictRefused as exc:
            return self._fail_and_audit(
                actor,
                action,
                call_id,
                resource_ref,
                args,
                code="conflict",
                decision="error",
                message=str(exc),
                now_ns=now_ns,
            )
        except (DomainRefused, KeyError, TypeError, ValueError) as exc:
            return self._fail_and_audit(
                actor,
                action,
                call_id,
                resource_ref,
                args,
                code="invalid_args",
                decision="error",
                message=str(exc),
                now_ns=now_ns,
            )

        if desk_op_spec is not None:
            desk_action, desk_root = desk_op_spec
            try:
                if desk_action == "desk.read":
                    offset_line = (
                        1 if args.get("offset_line") is None else args["offset_line"]
                    )
                    max_lines = (
                        200 if args.get("max_lines") is None else args["max_lines"]
                    )
                    desk_data = desk_fs.read_private_file(
                        desk_root,
                        args["path"],
                        offset_line=offset_line,
                        max_lines=max_lines,
                    )
                elif desk_action == "desk.write":
                    mode = "replace" if args.get("mode") is None else str(args["mode"])
                    expected_sha = args.get("expected_sha256")
                    desk_data = desk_fs.write_private_file(
                        desk_root,
                        args["path"],
                        args["content"],
                        mode=mode,
                        expected_sha256=expected_sha,
                        scrub_fn=self._vault.scrub_text_with_count,
                    )
                    memory_index_op = ("sync", desk_root, str(desk_data["path"]))
                elif desk_action == "desk.list":
                    prefix = "" if args.get("prefix") is None else args["prefix"]
                    desk_data = desk_fs.list_desk_tree(desk_root, prefix=prefix)
                elif desk_action == "desk.delete":
                    desk_data = desk_fs.delete_private_file(desk_root, args["path"])
                    memory_index_op = ("remove", desk_root, str(desk_data["path"]))
                else:
                    prefix = "" if args.get("prefix") is None else args["prefix"]
                    limit = 10 if args.get("limit") is None else args["limit"]
                    desk_data = self._memory_index.search(
                        company_id,
                        actor.principal_id,
                        desk_root,
                        args["query"],
                        prefix=prefix,
                        limit=limit,
                    )
            except AuthorizationRefused as exc:
                return self._fail_and_audit(
                    actor,
                    action,
                    call_id,
                    resource_ref,
                    args,
                    code="policy_denied",
                    decision="deny",
                    message=str(exc),
                    now_ns=now_ns,
                )
            except ConflictRefused as exc:
                return self._fail_and_audit(
                    actor,
                    action,
                    call_id,
                    resource_ref,
                    args,
                    code="conflict",
                    decision="error",
                    message=str(exc),
                    now_ns=now_ns,
                )
            except (DomainRefused, KeyError, TypeError, ValueError) as exc:
                return self._fail_and_audit(
                    actor,
                    action,
                    call_id,
                    resource_ref,
                    args,
                    code="invalid_args",
                    decision="error",
                    message=str(exc),
                    now_ns=now_ns,
                )

            if memory_index_op is not None:
                op_kind, op_desk_root, op_relpath = memory_index_op
                try:
                    if op_kind == "sync":
                        self._memory_index.sync_file(
                            company_id, actor.principal_id, op_desk_root, op_relpath
                        )
                    elif op_kind == "remove":
                        self._memory_index.remove_file(
                            company_id, actor.principal_id, op_relpath
                        )
                except Exception:  # noqa: BLE001
                    pass

            redacted_desk_data = self._vault.scrub_value(desk_data)
            with self._write_tx():
                gate_now = time_ns()
                resp = GatewayResponse(
                    ok=True, call_id=call_id, code="ok", data=redacted_desk_data
                )
                exists = self._conn.execute(
                    "SELECT 1 FROM gateway_call WHERE company_id = ? AND call_id = ?",
                    (company_id, call_id),
                ).fetchone()
                if exists is None:
                    self._insert_gateway_call_row(
                        company_id=company_id,
                        call_id=call_id,
                        actor=actor,
                        action=action,
                        resource_ref=resource_ref,
                        decision="allow",
                        effect_state="settled",
                        dispatch_count=0,
                        idempotency_key=None,
                        args=args,
                        response=resp,
                        now_ns=gate_now,
                    )
            return resp

        if action == "domain.projection.read":
            dname = str(args["domain_name"])
            pid = str(args["projection_id"])
            params = args.get("params") or {}
            try:
                proj_data = self.read_domain_projection(company_id, dname, pid, params)
            except AuthorizationRefused as exc:
                return self._fail_and_audit(
                    actor,
                    action,
                    call_id,
                    resource_ref,
                    args,
                    code="policy_denied",
                    decision="deny",
                    message=str(exc),
                    now_ns=now_ns,
                )
            except ConflictRefused as exc:
                return self._fail_and_audit(
                    actor,
                    action,
                    call_id,
                    resource_ref,
                    args,
                    code="conflict",
                    decision="error",
                    message=str(exc),
                    now_ns=now_ns,
                )
            except (
                DomainRefused,
                KeyError,
                TypeError,
                ValueError,
            ) as exc:
                return self._fail_and_audit(
                    actor,
                    action,
                    call_id,
                    resource_ref,
                    args,
                    code="invalid_args",
                    decision="error",
                    message=str(exc),
                    now_ns=now_ns,
                )
            redacted_data = self._vault.scrub_value(
                {
                    "domain_name": dname,
                    "projection_id": pid,
                    "projection": dict(proj_data),
                }
            )
            with self._write_tx():
                gate_now = time_ns()
                gate_denied = self._revalidate_execution_gate_locked(
                    actor=actor,
                    action=action,
                    rbac_action=rbac_action,
                    call_id=call_id,
                    resource_ref=resource_ref,
                    now_ns=gate_now,
                )
                if gate_denied is not None:
                    denied_resp, decision = gate_denied
                    exists = self._conn.execute(
                        "SELECT 1 FROM gateway_call WHERE company_id = ? AND call_id = ?",
                        (company_id, call_id),
                    ).fetchone()
                    if exists is None:
                        self._insert_gateway_call_row(
                            company_id=company_id,
                            call_id=call_id,
                            actor=actor,
                            action=action,
                            resource_ref=resource_ref,
                            decision=decision,
                            effect_state="none",
                            dispatch_count=0,
                            idempotency_key=None,
                            args=args,
                            response=denied_resp,
                            now_ns=gate_now,
                        )
                    return denied_resp
                resp = GatewayResponse(
                    ok=True, call_id=call_id, code="ok", data=redacted_data
                )
                self._insert_gateway_call_row(
                    company_id=company_id,
                    call_id=call_id,
                    actor=actor,
                    action=action,
                    resource_ref=resource_ref,
                    decision="allow",
                    effect_state="settled",
                    dispatch_count=0,
                    idempotency_key=None,
                    args=args,
                    response=resp,
                    now_ns=gate_now,
                )
            return resp

        if action == "reconcile.outbox":
            reconciled = self.reconcile_outbox(company_id)
            resp = GatewayResponse(
                ok=True, call_id=call_id, code="ok", data={"reconciled": reconciled}
            )
            self._record_audit(
                company_id=company_id,
                call_id=call_id,
                actor=actor,
                action=action,
                resource_ref=resource_ref,
                decision="allow",
                effect_state="settled",
                idempotency_key=None,
                args=args,
                response=resp,
                now_ns=now_ns,
            )
            return resp

        # Post-commit hooks (strictly outside SQLite transaction!).
        if pause_interrupt_payload is not None and self._on_pause_interrupt is not None:
            self._on_pause_interrupt(*pause_interrupt_payload)
        if self._on_desk_sync is not None:
            for pid in sync_principals:
                self._on_desk_sync(company_id, pid)

        return resp

    # ------------------------------------------------------------------
    # STAGE 5B: LOCAL PURE DOMAIN DISPATCH
    # ------------------------------------------------------------------

    def _dispatch_local_domain(
        self,
        *,
        actor: CallerPrincipal,
        domain_name: str,
        spec: DomainActionSpec,
        rbac_action: str,
        args: dict[str, Any],
        call_id: str,
        idempotency_key: str | None,
        resource_ref: str,
        now_ns: int,
    ) -> GatewayResponse:
        assert spec.handler is not None
        company_id = actor.company_id
        effective_key = idempotency_key or f"call:{call_id}"
        try:
            # Perform any external read-only observation strictly OUTSIDE _db_lock / write_tx.
            handler_args = dict(args)
            if spec.observe is not None:
                observed = spec.observe(actor, args)
                if observed:
                    handler_args.update(observed)
            with self._write_tx():
                gate_now = time_ns()
                gate_denied = self._revalidate_execution_gate_locked(
                    actor=actor,
                    action=spec.action,
                    rbac_action=rbac_action,
                    call_id=call_id,
                    resource_ref=resource_ref,
                    now_ns=gate_now,
                )
                if gate_denied is not None:
                    denied_resp, decision = gate_denied
                    exists = self._conn.execute(
                        "SELECT 1 FROM gateway_call WHERE company_id = ? AND call_id = ?",
                        (company_id, call_id),
                    ).fetchone()
                    if exists is None:
                        self._insert_gateway_call_row(
                            company_id=company_id,
                            call_id=call_id,
                            actor=actor,
                            action=spec.action,
                            resource_ref=resource_ref,
                            decision=decision,
                            effect_state="none",
                            dispatch_count=0,
                            idempotency_key=None,
                            args=args,
                            response=denied_resp,
                            now_ns=gate_now,
                        )
                    return denied_resp
                dctx = _ScopedDomainContext(
                    self._conn, company_id=company_id, domain_name=domain_name
                )
                run_ctx = (
                    inbox.get_active_run_context(self._conn, company_id, actor.run_id)
                    if actor.kind == "agent" and actor.run_id
                    else None
                )
                settlement = spec.handler(dctx, actor, handler_args)
                if settlement.journal_intents:
                    ledger.post_balanced_journal(
                        self._conn,
                        company_id,
                        idempotency_key=f"dom:{domain_name}:{effective_key}",
                        legs=settlement.journal_intents,
                        actor_id=actor.principal_id,
                        run_id=actor.run_id,
                        occurred_at_ns=now_ns,
                        posted_at_ns=now_ns,
                    )
                for ev in settlement.event_intents:
                    events.publish_event(
                        self._conn,
                        company_id,
                        topic=ev.topic,
                        producer_domain=domain_name,
                        actor_id=actor.principal_id,
                        resource_ref=ev.resource_ref,
                        source_event_id=ev.source_event_id,
                        correlation_id=(
                            str(run_ctx["correlation_id"])
                            if run_ctx is not None
                            else None
                        ),
                        causation_id=(
                            str(run_ctx["event_id"]) if run_ctx is not None else None
                        ),
                        loop_depth=(
                            int(run_ctx["loop_depth"]) if run_ctx is not None else 0
                        ),
                        payload=ev.payload,
                        occurred_at_ns=now_ns,
                    )
                redacted = self._vault.scrub_value(dict(settlement.output))
                resp = GatewayResponse(
                    ok=True, call_id=call_id, code="ok", data=redacted
                )
                self._insert_gateway_call_row(
                    company_id=company_id,
                    call_id=call_id,
                    actor=actor,
                    action=spec.action,
                    resource_ref=resource_ref,
                    decision="allow",
                    effect_state="settled",
                    dispatch_count=0,
                    idempotency_key=idempotency_key,
                    correlation_id=(
                        str(run_ctx["correlation_id"]) if run_ctx is not None else None
                    ),
                    causation_id=(
                        str(run_ctx["event_id"]) if run_ctx is not None else None
                    ),
                    loop_depth=(
                        int(run_ctx["loop_depth"]) if run_ctx is not None else 0
                    ),
                    args=args,
                    response=resp,
                    now_ns=now_ns,
                )
                return resp
        except AuthorizationRefused as exc:
            return self._fail_and_audit(
                actor,
                spec.action,
                call_id,
                resource_ref,
                args,
                code="policy_denied",
                decision="deny",
                message=str(exc),
                now_ns=now_ns,
            )
        except ConflictRefused as exc:
            return self._fail_and_audit(
                actor,
                spec.action,
                call_id,
                resource_ref,
                args,
                code="conflict",
                decision="error",
                message=str(exc),
                now_ns=now_ns,
            )
        except (DomainRefused, KeyError, ValueError) as exc:
            return self._fail_and_audit(
                actor,
                spec.action,
                call_id,
                resource_ref,
                args,
                code="invalid_args",
                decision="error",
                message=str(exc),
                now_ns=now_ns,
            )

    # ------------------------------------------------------------------
    # STAGE 5C: TWO-PHASE BOUNDARY A / B / C EXTERNAL CONNECTOR DISPATCH
    # ------------------------------------------------------------------

    def _resolve_connector_instance(
        self,
        *,
        company_id: str,
        connector_id: str | None,
        plugin_name: str,
        environment: str,
    ) -> Connector | None:
        if connector_id:
            by_id = self._connectors_by_id.get(connector_id)
            if by_id is not None:
                return by_id
        return self._connectors_by_env.get((company_id, plugin_name, environment))

    def _dispatch_two_phase_domain(
        self,
        *,
        actor: CallerPrincipal,
        domain_name: str,
        spec: DomainActionSpec,
        rbac_action: str,
        args: dict[str, Any],
        call_id: str,
        idempotency_key: str | None,
        resource_ref: str,
        now_ns: int,
    ) -> GatewayResponse:
        assert spec.prepare is not None
        assert spec.settle is not None
        assert spec.connector_plugin is not None
        assert spec.connector_operation is not None
        company_id = actor.company_id
        connector: Connector | None = None

        # Boundary A: Check external idempotency BEFORE domain prepare mutates state,
        # then prepare & record effect_state='prepared' atomically.
        candidate_idemp = (
            idempotency_key or str(args.get("idempotency_key") or "")
        ).strip() or None
        normalized_terms = {
            k: v
            for k, v in self._vault.scrub_value(dict(args)).items()
            if k != "idempotency_key"
        }

        def _handle_existing_idemp(dup: sqlite3.Row, key: str) -> GatewayResponse:
            if str(dup["actor_id"]) != actor.principal_id:
                return GatewayResponse(
                    ok=False,
                    call_id=call_id,
                    code="policy_denied",
                    resource_ref=resource_ref,
                    error_message="idempotency_key belongs to a different principal",
                )
            stored_raw = json.loads(str(dup["request_redacted_json"] or "{}"))
            stored_terms = {
                k: v for k, v in stored_raw.items() if k != "idempotency_key"
            }
            if str(dup["action"]) != spec.action or stored_terms != normalized_terms:
                return GatewayResponse(
                    ok=False,
                    call_id=call_id,
                    code="conflict",
                    resource_ref=resource_ref,
                    error_message="idempotency_key already used with different action or arguments",
                )
            if dup["response_redacted_json"]:
                return self._decode_cached_response(dup)
            return GatewayResponse(
                ok=False,
                call_id=call_id,
                code="conflict",
                resource_ref=str(dup["resource_ref"] or resource_ref),
                data={
                    "effect_state": str(dup["effect_state"]),
                    "idempotency_key": key,
                },
                error_message="External call with this idempotency_key is already in progress",
            )

        try:
            # Fetch any external observations (e.g. market quotes) strictly OUTSIDE _db_lock / write_tx
            # so slow network lookups never block concurrent Board Pause or emergency-shutdown commands.
            observed_extra: dict[str, Any] = {}
            if spec.observe is not None:
                obs = spec.observe(actor, args)
                if obs:
                    observed_extra = dict(obs)
            with self._write_tx():
                gate_now = time_ns()
                gate_denied = self._revalidate_execution_gate_locked(
                    actor=actor,
                    action=spec.action,
                    rbac_action=rbac_action,
                    call_id=call_id,
                    resource_ref=resource_ref,
                    now_ns=gate_now,
                )
                if gate_denied is not None:
                    denied_resp, decision = gate_denied
                    exists = self._conn.execute(
                        "SELECT 1 FROM gateway_call WHERE company_id = ? AND call_id = ?",
                        (company_id, call_id),
                    ).fetchone()
                    if exists is None:
                        self._insert_gateway_call_row(
                            company_id=company_id,
                            call_id=call_id,
                            actor=actor,
                            action=spec.action,
                            resource_ref=resource_ref,
                            decision=decision,
                            effect_state="none",
                            dispatch_count=0,
                            idempotency_key=None,
                            args=args,
                            response=denied_resp,
                            now_ns=gate_now,
                        )
                    return denied_resp

                if candidate_idemp:
                    pre_dup = self._conn.execute(
                        """SELECT * FROM gateway_call
                            WHERE company_id = ? AND idempotency_key = ?""",
                        (company_id, candidate_idemp),
                    ).fetchone()
                    if pre_dup is not None:
                        return _handle_existing_idemp(pre_dup, candidate_idemp)

                dctx = _ScopedDomainContext(
                    self._conn, company_id=company_id, domain_name=domain_name
                )
                prepare_args = dict(args)
                if observed_extra:
                    prepare_args.update(observed_extra)
                if candidate_idemp and not prepare_args.get("idempotency_key"):
                    prepare_args["idempotency_key"] = candidate_idemp
                prepared = spec.prepare(dctx, actor, prepare_args)
                if prepared.resource_ref != resource_ref and not access.evaluate_grant(
                    self._conn,
                    company_id,
                    actor.principal_id,
                    spec.action,
                    prepared.resource_ref,
                    now_ns=now_ns,
                ):
                    raise AuthorizationRefused(
                        f"No active Grant covers ({spec.action}, {prepared.resource_ref})"
                    )
                eff_idemp = candidate_idemp or prepared.idempotency_key
                conn_row = self._conn.execute(
                    """SELECT * FROM connector
                        WHERE company_id = ? AND plugin_name = ? AND environment = ? AND status = 'active'""",
                    (company_id, spec.connector_plugin, prepared.environment),
                ).fetchone()
                if conn_row is None:
                    raise DomainRefused(
                        f"No active connector for ({spec.connector_plugin}, {prepared.environment})"
                    )
                connector = self._resolve_connector_instance(
                    company_id=company_id,
                    connector_id=str(conn_row["connector_id"]),
                    plugin_name=spec.connector_plugin,
                    environment=prepared.environment,
                )
                if connector is None:
                    raise DomainRefused(
                        f"Connector plugin not registered for ({spec.connector_plugin}, {prepared.environment})"
                    )
                budget_limit = conn_row["budget_limit_minor"]
                if budget_limit is not None:
                    spend_row = self._conn.execute(
                        """SELECT COALESCE(SUM(ABS(amount_minor)), 0) AS used
                             FROM journal
                            WHERE company_id = ?
                              AND entry_kind = 'connector_fee'
                              AND amount_minor > 0
                              AND json_extract(metadata_json, '$.connector_id') = ?""",
                        (company_id, str(conn_row["connector_id"])),
                    ).fetchone()
                    if spend_row and int(spend_row["used"]) >= int(budget_limit):
                        raise DomainRefused("budget_exceeded")

                # Check idempotency key deduplication on gateway_call when derived by prepare().
                dup = self._conn.execute(
                    """SELECT * FROM gateway_call
                        WHERE company_id = ? AND idempotency_key = ?""",
                    (company_id, eff_idemp),
                ).fetchone()
                if dup is not None:
                    return _handle_existing_idemp(dup, eff_idemp)

                run_ctx = (
                    inbox.get_active_run_context(self._conn, company_id, actor.run_id)
                    if actor.kind == "agent" and actor.run_id
                    else None
                )
                self._insert_gateway_call_row(
                    company_id=company_id,
                    call_id=call_id,
                    actor=actor,
                    action=spec.action,
                    resource_ref=prepared.resource_ref,
                    decision="allow",
                    effect_state="prepared",
                    dispatch_count=0,
                    idempotency_key=eff_idemp,
                    connector_id=str(conn_row["connector_id"]),
                    correlation_id=(
                        str(run_ctx["correlation_id"]) if run_ctx is not None else None
                    ),
                    causation_id=(
                        str(run_ctx["event_id"]) if run_ctx is not None else None
                    ),
                    loop_depth=(
                        int(run_ctx["loop_depth"]) if run_ctx is not None else 0
                    ),
                    args=args,
                    response=None,
                    now_ns=now_ns,
                )
                connector_cfg = dict(conn_row)
        except AuthorizationRefused as exc:
            return self._fail_and_audit(
                actor,
                spec.action,
                call_id,
                resource_ref,
                args,
                code="policy_denied",
                decision="deny",
                message=str(exc),
                now_ns=now_ns,
            )
        except (ConflictRefused, sqlite3.IntegrityError) as exc:
            return self._fail_and_audit(
                actor,
                spec.action,
                call_id,
                resource_ref,
                args,
                code="conflict",
                decision="error",
                message=str(exc),
                now_ns=now_ns,
            )
        except DomainRefused as exc:
            code: GatewayErrorCode = (
                "budget_exceeded" if str(exc) == "budget_exceeded" else "invalid_args"
            )
            return self._fail_and_audit(
                actor,
                spec.action,
                call_id,
                resource_ref,
                args,
                code=code,
                decision="forbid" if code == "budget_exceeded" else "error",
                message=str(exc),
                now_ns=now_ns,
            )

        # Boundary B + C: Keep call_id tracked in _in_flight_external_calls until Boundary C
        # (or outcome_unknown recording) completes so concurrent reconcile_outbox never races
        # a live in-process connector.execute().
        try:
            with self._write_tx():
                self._in_flight_external_calls.add(call_id)
                gate_now = time_ns()
                gate_denied = self._revalidate_execution_gate_locked(
                    actor=actor,
                    action=spec.action,
                    rbac_action=rbac_action,
                    call_id=call_id,
                    resource_ref=prepared.resource_ref,
                    now_ns=gate_now,
                )
                if gate_denied is not None:
                    denied_resp, decision = gate_denied
                    dctx = _ScopedDomainContext(
                        self._conn, company_id=company_id, domain_name=domain_name
                    )
                    spec.settle(
                        dctx,
                        ConnectorResult(
                            status="failed",
                            external_ref=None,
                            payload={"idempotency_key": eff_idemp},
                            error_code=denied_resp.code,
                        ),
                    )
                    self._conn.execute(
                        """UPDATE gateway_call
                              SET decision = ?,
                                  effect_state = 'failed',
                                  response_redacted_json = ?,
                                  error_code = ?,
                                  updated_at_ns = ?
                            WHERE company_id = ? AND call_id = ? AND effect_state = 'prepared'""",
                        (
                            decision,
                            self._encode_response(denied_resp),
                            denied_resp.code,
                            gate_now,
                            company_id,
                            call_id,
                        ),
                    )
                    return denied_resp
                cur = self._conn.execute(
                    """UPDATE gateway_call
                          SET effect_state = 'dispatch_started',
                              dispatch_count = dispatch_count + 1,
                              updated_at_ns = ?
                        WHERE company_id = ? AND call_id = ? AND effect_state = 'prepared'""",
                    (gate_now, company_id, call_id),
                )
                if cur.rowcount != 1:
                    raise ConflictRefused(
                        f"Concurrent dispatch conflict for call_id={call_id}"
                    )

            vault_ref = connector_cfg.get("vault_key_ref")
            try:
                secret = (
                    self._vault.resolve_secret(str(vault_ref)) if vault_ref else None
                )
            except (AuthorizationRefused, DomainRefused) as exc:
                ext_result = ConnectorResult(
                    status="failed",
                    external_ref=None,
                    payload={"error": self._vault.scrub_text(str(exc))},
                    error_code="vault_secret_unavailable",
                )
                return self._settle_external_call(
                    company_id=company_id,
                    call_id=call_id,
                    actor=actor,
                    domain_name=domain_name,
                    spec=spec,
                    idempotency_key=eff_idemp,
                    resource_ref=prepared.resource_ref,
                    ext_result=ext_result,
                )
            allowlist = tuple(
                json.loads(connector_cfg.get("endpoint_allowlist_json") or "[]")
            )
            verified_ctx = VerifiedCallContext(
                company_id=company_id,
                actor_id=actor.principal_id,
                connector_id=str(connector_cfg["connector_id"]),
                environment=connector_cfg["environment"],
                endpoint_allowlist=allowlist,
                correlation_id=call_id,
            )

            try:
                ext_result = connector.execute(
                    verified_ctx,
                    spec.connector_operation,
                    prepared.connector_payload,
                    secret,
                    eff_idemp,
                )
            except Exception as exc:  # noqa: BLE001
                ext_result = ConnectorResult(
                    status="outcome_unknown",
                    external_ref=None,
                    payload={"error": self._vault.scrub_text(str(exc))},
                    error_code=type(exc).__name__,
                )

            if ext_result.status == "outcome_unknown":
                unknown_resp = GatewayResponse(
                    ok=False,
                    call_id=call_id,
                    code="internal_error",
                    resource_ref=prepared.resource_ref,
                    data={
                        "effect_state": "outcome_unknown",
                        "idempotency_key": eff_idemp,
                        "error_code": ext_result.error_code,
                    },
                    error_message="External call outcome unknown; queued for outbox reconciliation",
                )
                with self._write_tx():
                    cur = self._conn.execute(
                        """UPDATE gateway_call
                              SET effect_state = 'outcome_unknown',
                                  response_redacted_json = ?,
                                  error_code = ?,
                                  updated_at_ns = ?
                            WHERE company_id = ? AND call_id = ? AND effect_state = 'dispatch_started'""",
                        (
                            self._encode_response(unknown_resp),
                            ext_result.error_code or "outcome_unknown",
                            time_ns(),
                            company_id,
                            call_id,
                        ),
                    )
                    if cur.rowcount != 1:
                        existing_terminal = self._conn.execute(
                            "SELECT * FROM gateway_call WHERE company_id = ? AND call_id = ?",
                            (company_id, call_id),
                        ).fetchone()
                        if (
                            existing_terminal is not None
                            and existing_terminal["response_redacted_json"]
                        ):
                            return self._decode_cached_response(existing_terminal)
                return unknown_resp

            # Boundary C: Settle Domain tables + balanced Ledger + Event + gateway_call atomically.
            return self._settle_external_call(
                company_id=company_id,
                call_id=call_id,
                actor=actor,
                domain_name=domain_name,
                spec=spec,
                idempotency_key=eff_idemp,
                resource_ref=prepared.resource_ref,
                ext_result=ext_result,
            )
        finally:
            with self._db_lock:
                self._in_flight_external_calls.discard(call_id)

    def _settle_external_call(
        self,
        *,
        company_id: str,
        call_id: str,
        actor: CallerPrincipal,
        domain_name: str,
        spec: DomainActionSpec,
        idempotency_key: str,
        resource_ref: str,
        ext_result: ConnectorResult,
    ) -> GatewayResponse:
        assert spec.settle is not None
        settle_ts = time_ns()
        final_state = "settled" if ext_result.status == "settled" else "failed"
        with self._write_tx():
            # Atomically check & transition gateway_call BEFORE invoking spec.settle so
            # concurrent execute() and reconcile_outbox() can never double-settle a fill.
            cur = self._conn.execute(
                """UPDATE gateway_call
                      SET effect_state = ?,
                          updated_at_ns = ?
                    WHERE company_id = ?
                      AND call_id = ?
                      AND effect_state IN ('prepared', 'dispatch_started', 'outcome_unknown')""",
                (final_state, settle_ts, company_id, call_id),
            )
            if cur.rowcount != 1:
                existing = self._conn.execute(
                    "SELECT * FROM gateway_call WHERE company_id = ? AND call_id = ?",
                    (company_id, call_id),
                ).fetchone()
                if existing is not None and existing["response_redacted_json"]:
                    return self._decode_cached_response(existing)
                raise ConflictRefused(
                    f"Concurrent settlement conflict for call_id={call_id}"
                )

            call_lineage = self._conn.execute(
                """SELECT connector_id, correlation_id, causation_id, loop_depth
                     FROM gateway_call
                    WHERE company_id = ? AND call_id = ?""",
                (company_id, call_id),
            ).fetchone()
            call_connector_id = (
                str(call_lineage["connector_id"])
                if call_lineage is not None and call_lineage["connector_id"]
                else None
            )
            dctx = _ScopedDomainContext(
                self._conn, company_id=company_id, domain_name=domain_name
            )
            settlement = spec.settle(dctx, ext_result)
            if settlement.journal_intents:
                attributed_legs = [
                    (
                        replace(
                            leg,
                            metadata={
                                **dict(leg.metadata or {}),
                                "connector_id": call_connector_id,
                            },
                        )
                        if call_connector_id and leg.entry_kind == "connector_fee"
                        else leg
                    )
                    for leg in settlement.journal_intents
                ]
                ledger.post_balanced_journal(
                    self._conn,
                    company_id,
                    idempotency_key=f"ext:{domain_name}:{idempotency_key}",
                    legs=attributed_legs,
                    actor_id=actor.principal_id,
                    run_id=actor.run_id,
                    occurred_at_ns=settle_ts,
                    posted_at_ns=settle_ts,
                )
            ev_correlation_id = (
                str(call_lineage["correlation_id"])
                if call_lineage is not None and call_lineage["correlation_id"]
                else None
            )
            ev_causation_id = (
                str(call_lineage["causation_id"])
                if call_lineage is not None and call_lineage["causation_id"]
                else None
            )
            ev_loop_depth = (
                int(call_lineage["loop_depth"] or 0) if call_lineage is not None else 0
            )
            for ev in settlement.event_intents:
                events.publish_event(
                    self._conn,
                    company_id,
                    topic=ev.topic,
                    producer_domain=domain_name,
                    actor_id=actor.principal_id,
                    resource_ref=ev.resource_ref,
                    source_event_id=ev.source_event_id,
                    correlation_id=ev_correlation_id,
                    causation_id=ev_causation_id,
                    loop_depth=ev_loop_depth,
                    payload=ev.payload,
                    occurred_at_ns=settle_ts,
                )
            redacted = self._vault.scrub_value(dict(settlement.output))
            resp = GatewayResponse(
                ok=ext_result.status == "settled",
                call_id=call_id,
                code="ok" if ext_result.status == "settled" else "internal_error",
                resource_ref=resource_ref,
                data=redacted,
                error_message=None
                if ext_result.status == "settled"
                else (ext_result.error_code or "connector_failed"),
            )
            self._conn.execute(
                """UPDATE gateway_call
                      SET response_redacted_json = ?,
                          error_code = ?,
                          updated_at_ns = ?
                    WHERE company_id = ? AND call_id = ?""",
                (
                    self._encode_response(resp),
                    ext_result.error_code,
                    settle_ts,
                    company_id,
                    call_id,
                ),
            )
            return resp

    def reconcile_outbox(self, company_id: str) -> list[dict[str, Any]]:
        """Resolve stranded prepared (dispatch_count=0), dispatch_started, and outcome_unknown external calls."""
        with self._db_lock:
            rows = self._conn.execute(
                """SELECT * FROM gateway_call
                    WHERE company_id = ?
                      AND effect_state IN ('prepared', 'dispatch_started', 'outcome_unknown')
                    ORDER BY seq ASC""",
                (company_id,),
            ).fetchall()
            in_flight_external = set(self._in_flight_external_calls)
        results: list[dict[str, Any]] = []
        for row in rows:
            if str(row["call_id"]) in in_flight_external:
                continue
            action = str(row["action"])
            entry = self._domain_actions.get(action)
            if entry is None:
                continue
            dname, spec = entry
            if not spec.connector_plugin or spec.settle is None:
                continue
            idemp = str(row["idempotency_key"] or "")
            if not idemp:
                continue
            if str(row["effect_state"]) == "prepared":
                if int(row["dispatch_count"] or 0) == 0:
                    orig_actor = CallerPrincipal(
                        company_id=company_id,
                        principal_id=str(row["actor_id"]),
                        kind="service",
                        run_id=row["run_id"],
                    )
                    try:
                        settled_resp = self._settle_external_call(
                            company_id=company_id,
                            call_id=str(row["call_id"]),
                            actor=orig_actor,
                            domain_name=dname,
                            spec=spec,
                            idempotency_key=idemp,
                            resource_ref=str(row["resource_ref"]),
                            ext_result=ConnectorResult(
                                status="failed",
                                external_ref=None,
                                payload={"idempotency_key": idemp},
                                error_code="crash_before_dispatch",
                            ),
                        )
                    except Exception as exc:  # noqa: BLE001
                        results.append(
                            {
                                "call_id": str(row["call_id"]),
                                "status": "still_unknown",
                                "error": self._vault.scrub_text(str(exc))[:200],
                            }
                        )
                        continue
                    results.append(
                        {
                            "call_id": str(row["call_id"]),
                            "status": "settled" if settled_resp.ok else "failed",
                            "idempotency_key": idemp,
                        }
                    )
                    continue
            dispatched_connector_id = row["connector_id"]
            if not dispatched_connector_id:
                continue
            with self._db_lock:
                conn_row = self._conn.execute(
                    """SELECT * FROM connector
                        WHERE company_id = ? AND connector_id = ? AND status = 'active'""",
                    (company_id, str(dispatched_connector_id)),
                ).fetchone()
            if conn_row is None:
                continue
            connector = self._resolve_connector_instance(
                company_id=company_id,
                connector_id=str(conn_row["connector_id"]),
                plugin_name=spec.connector_plugin,
                environment=str(conn_row["environment"]),
            )
            if connector is None:
                continue
            vault_ref = conn_row["vault_key_ref"]
            try:
                secret = (
                    self._vault.resolve_secret(str(vault_ref)) if vault_ref else None
                )
                try:
                    stored_req = json.loads(str(row["request_redacted_json"] or "{}"))
                    reconcile_payload = (
                        stored_req if isinstance(stored_req, dict) else {}
                    )
                except json.JSONDecodeError:
                    reconcile_payload = {}
                verified_ctx = VerifiedCallContext(
                    company_id=company_id,
                    actor_id=str(row["actor_id"]),
                    connector_id=str(conn_row["connector_id"]),
                    environment=conn_row["environment"],
                    endpoint_allowlist=tuple(
                        json.loads(conn_row["endpoint_allowlist_json"] or "[]")
                    ),
                    correlation_id=str(row["call_id"]),
                    reconcile_payload=reconcile_payload,
                )
                rec = connector.reconcile(verified_ctx, idemp, secret)
            except Exception as exc:  # noqa: BLE001
                results.append(
                    {
                        "call_id": str(row["call_id"]),
                        "status": "still_unknown",
                        "error": self._vault.scrub_text(str(exc))[:200],
                    }
                )
                continue
            if rec.status == "outcome_unknown":
                results.append(
                    {"call_id": str(row["call_id"]), "status": "still_unknown"}
                )
                continue
            orig_actor = CallerPrincipal(
                company_id=company_id,
                principal_id=str(row["actor_id"]),
                kind="service",
                run_id=row["run_id"],
            )
            try:
                settled_resp = self._settle_external_call(
                    company_id=company_id,
                    call_id=str(row["call_id"]),
                    actor=orig_actor,
                    domain_name=dname,
                    spec=spec,
                    idempotency_key=idemp,
                    resource_ref=str(row["resource_ref"]),
                    ext_result=rec,
                )
            except Exception as exc:  # noqa: BLE001
                results.append(
                    {
                        "call_id": str(row["call_id"]),
                        "status": "still_unknown",
                        "error": self._vault.scrub_text(str(exc))[:200],
                    }
                )
                continue
            results.append(
                {
                    "call_id": str(row["call_id"]),
                    "status": "settled" if settled_resp.ok else "failed",
                    "idempotency_key": idemp,
                }
            )
        return results

    # ------------------------------------------------------------------
    # HELPERS & AUDIT RECORDING
    # ------------------------------------------------------------------

    def _existing_timer_owner(self, company_id: str, timer_id: Any) -> str | None:
        if not timer_id:
            return None
        trow = self._conn.execute(
            "SELECT owner_id FROM timer WHERE company_id = ? AND timer_id = ?",
            (company_id, str(timer_id)),
        ).fetchone()
        return str(trow["owner_id"]) if trow is not None else None

    def _existing_subscription_agent(
        self, company_id: str, subscription_id: Any
    ) -> str | None:
        if not subscription_id:
            return None
        srow = self._conn.execute(
            "SELECT agent_id FROM subscription WHERE company_id = ? AND subscription_id = ?",
            (company_id, str(subscription_id)),
        ).fetchone()
        return str(srow["agent_id"]) if srow is not None else None

    def _resolve_timer_owner(
        self, company_id: str, actor: CallerPrincipal, args: Mapping[str, Any]
    ) -> str:
        existing_owner = self._existing_timer_owner(company_id, args.get("timer_id"))
        if existing_owner is not None:
            return existing_owner
        return str(args.get("owner_id") or actor.principal_id)

    def _resolve_subscription_agent(
        self, company_id: str, actor: CallerPrincipal, args: Mapping[str, Any]
    ) -> str:
        existing_agent = self._existing_subscription_agent(
            company_id, args.get("subscription_id")
        )
        if existing_agent is not None:
            return existing_agent
        return str(args.get("agent_id") or actor.principal_id)

    def _effective_rbac_action(
        self, action: str, actor: CallerPrincipal, args: Mapping[str, Any]
    ) -> str:
        if action in ("timer.create", "timer.cancel") and actor.kind == "agent":
            existing_owner = self._existing_timer_owner(
                actor.company_id, args.get("timer_id")
            )
            requested_owner = (
                str(args["owner_id"]).strip()
                if args.get("owner_id") is not None
                and str(args.get("owner_id")).strip()
                else None
            )
            effective_owner = existing_owner or requested_owner or actor.principal_id
            if effective_owner == actor.principal_id and (
                requested_owner is None or requested_owner == actor.principal_id
            ):
                return "timer.manage.self"
        if (
            action in ("subscription.upsert", "subscription.disable")
            and actor.kind == "agent"
        ):
            existing_agent = self._existing_subscription_agent(
                actor.company_id, args.get("subscription_id")
            )
            requested_agent = (
                str(args["agent_id"]).strip()
                if args.get("agent_id") is not None
                and str(args.get("agent_id")).strip()
                else None
            )
            effective_agent = existing_agent or requested_agent or actor.principal_id
            if effective_agent == actor.principal_id and (
                requested_agent is None or requested_agent == actor.principal_id
            ):
                return "subscription.manage.self"
        return action

    @staticmethod
    def _capability_resource_patterns(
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

    @classmethod
    def _matched_capability_resource_patterns(
        cls,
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

        res_patterns = cls._capability_resource_patterns(
            action, actor, domain_name=domain_name
        )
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

    @classmethod
    def _is_capability_authorized(
        cls,
        action: str,
        actor: CallerPrincipal,
        effective_pairs: Sequence[tuple[str, str]],
        *,
        domain_name: str | None = None,
    ) -> bool:
        return bool(
            cls._matched_capability_resource_patterns(
                action,
                actor,
                effective_pairs,
                domain_name=domain_name,
            )
        )

    def _resolve_resource_ref(
        self,
        action: str,
        actor: CallerPrincipal,
        args: Mapping[str, Any],
        *,
        domain_entry: tuple[str, DomainActionSpec] | None = None,
    ) -> str:
        """Derive authorization resource strictly from authoritative target arguments and reject mismatches."""
        derived: str | None = None
        if domain_entry is not None:
            dname, dspec = domain_entry
            if dspec.resolve_resource is not None:
                dctx = _ScopedDomainContext(
                    self._conn, company_id=actor.company_id, domain_name=dname
                )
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
            owner = self._resolve_timer_owner(actor.company_id, actor, args)
            derived = f"timer:{owner}"
        elif action.startswith("timer."):
            owner = str(args.get("owner_id") or actor.principal_id)
            derived = f"timer:{owner}"
        elif action in ("subscription.upsert", "subscription.disable"):
            target = self._resolve_subscription_agent(actor.company_id, actor, args)
            derived = f"subscription:{target}"
        elif action.startswith("subscription."):
            target = str(args.get("agent_id") or actor.principal_id)
            derived = f"subscription:{target}"
        elif action == "pause.release" and args.get("pause_id"):
            prow = self._conn.execute(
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

    def _encode_response(self, response: GatewayResponse) -> str:
        payload = self._vault.scrub_value(
            {
                "ok": response.ok,
                "call_id": response.call_id,
                "code": response.code,
                "data": dict(response.data) if response.data is not None else None,
                "missing_action": response.missing_action,
                "resource_ref": response.resource_ref,
                "requestable": response.requestable,
                "error_message": response.error_message,
            }
        )
        return json.dumps(payload, sort_keys=True, separators=(",", ":"))

    @staticmethod
    def _decode_cached_response(row: sqlite3.Row) -> GatewayResponse:
        raw = json.loads(str(row["response_redacted_json"]))
        return GatewayResponse(
            ok=bool(raw["ok"]),
            call_id=str(raw["call_id"]),
            code=raw["code"],
            data=raw.get("data"),
            missing_action=raw.get("missing_action"),
            resource_ref=raw.get("resource_ref"),
            requestable=bool(raw.get("requestable", False)),
            error_message=raw.get("error_message"),
        )

    def _insert_gateway_call_row(
        self,
        *,
        company_id: str,
        call_id: str,
        actor: CallerPrincipal,
        action: str,
        resource_ref: str,
        decision: str,
        effect_state: str,
        dispatch_count: int,
        idempotency_key: str | None,
        args: Mapping[str, Any],
        response: GatewayResponse | None,
        now_ns: int,
        connector_id: str | None = None,
        correlation_id: str | None = None,
        causation_id: str | None = None,
        loop_depth: int = 0,
    ) -> None:
        req_redacted = json.dumps(
            self._vault.scrub_value(dict(args)), sort_keys=True, separators=(",", ":")
        )
        resp_redacted = (
            self._encode_response(response) if response is not None else None
        )
        err_code = response.code if (response is not None and not response.ok) else None
        self._conn.execute(
            """INSERT INTO gateway_call (
                   call_id, company_id, actor_id, run_id, action, resource_ref,
                   decision, effect_state, dispatch_count, idempotency_key,
                   connector_id, correlation_id, causation_id, loop_depth,
                   request_redacted_json, response_redacted_json, error_code,
                   created_at_ns, updated_at_ns
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                call_id,
                company_id,
                actor.principal_id,
                actor.run_id,
                action,
                resource_ref,
                decision,
                effect_state,
                dispatch_count,
                idempotency_key,
                connector_id,
                correlation_id,
                causation_id,
                max(0, int(loop_depth)),
                req_redacted,
                resp_redacted,
                err_code,
                now_ns,
                now_ns,
            ),
        )

    def _record_audit(
        self,
        *,
        company_id: str,
        call_id: str,
        actor: CallerPrincipal,
        action: str,
        resource_ref: str,
        decision: str,
        effect_state: str,
        idempotency_key: str | None,
        args: Mapping[str, Any],
        response: GatewayResponse,
        now_ns: int,
    ) -> None:
        with self._write_tx():
            # Never overwrite or fail with UNIQUE violation if another principal probes an existing call_id.
            exists = self._conn.execute(
                "SELECT 1 FROM gateway_call WHERE company_id = ? AND call_id = ?",
                (company_id, call_id),
            ).fetchone()
            if exists is not None:
                return
            self._insert_gateway_call_row(
                company_id=company_id,
                call_id=call_id,
                actor=actor,
                action=action,
                resource_ref=resource_ref,
                decision=decision,
                effect_state=effect_state,
                dispatch_count=0,
                idempotency_key=idempotency_key,
                args=args,
                response=response,
                now_ns=now_ns,
            )

    def _fail_and_audit(
        self,
        actor: CallerPrincipal,
        action: str,
        call_id: str,
        resource_ref: str,
        args: Mapping[str, Any],
        *,
        code: GatewayErrorCode,
        decision: str,
        message: str,
        now_ns: int,
    ) -> GatewayResponse:
        resp = GatewayResponse(
            ok=False,
            call_id=call_id,
            code=code,
            resource_ref=resource_ref,
            error_message=self._vault.scrub_text(message),
        )
        self._record_audit(
            company_id=actor.company_id,
            call_id=call_id,
            actor=actor,
            action=action,
            resource_ref=resource_ref,
            decision=decision,
            effect_state="none",
            idempotency_key=None,
            args=args,
            response=resp,
            now_ns=now_ns,
        )
        return resp


__all__ = ["CompanyGateway"]
