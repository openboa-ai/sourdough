"""Primitive 2: CompanyGateway — Single 5-stage choke point for internal & external actions.

Owns gateway_call, connector, and domain_plugin tables. Enforces:
1. Authentication, principal active status, active run fencing, and (company_id, call_id) idempotency.
2. Unconditional fail-closed Pause (FORBID for ALL AgentPrincipal calls under company:all or agent:<id>).
3. Default-deny single-Grant RBAC (zero cross-grant splicing).
4. Vault secret scrubbing, Desk memory quotas/CAS, and connector budget checks.
5. Atomic Core / local Domain / two-phase Boundary A-B-C External Connector + Vault dispatch.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import replace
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
from ..foundation import desk_fs, git_helper
from ..foundation.contracts import (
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
from ..foundation.logging_utils import get_logger, log_scrubbed
from ..foundation.storage.db import write_tx
from ..foundation.storage.schema import install_domain_schema_pack
from . import access, events, inbox, ledger
from .gateway_catalog import (
    CORE_ACTIONS as _CORE_ACTIONS,
    CoreActionDef as _CoreActionDef,
    capability_resource_patterns,
    filter_approvals_for_actor as _filter_approvals_for_actor,
    matched_capability_resource_patterns,
    resolve_resource_ref,
)
from .gateway_core_handlers import CORE_ACTION_HANDLERS, CoreDispatchContext
from .memory_index import MemoryIndexStore
from .vault import CompanyVault

_LOGGER = get_logger("company.gateway")

_SQL_IDENT_RE = re.compile(
    r"\b(?:FROM|JOIN|INTO|UPDATE|TABLE)\s+\"?([a-zA-Z_][a-zA-Z0-9_]*)\"?",
    re.I,
)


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
        self._in_flight_desk_calls: set[str] = set()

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
            if existing is not None:
                cid = str(existing["connector_id"])
                self._conn.execute(
                    """UPDATE connector
                          SET endpoint_allowlist_json = ?,
                              vault_key_ref = ?,
                              budget_limit_minor = ?,
                              status = 'active'
                        WHERE company_id = ? AND connector_id = ?""",
                    (
                        allowlist_json,
                        vault_key_ref,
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
                           endpoint_allowlist_json, vault_key_ref,
                           budget_limit_minor, status, created_at_ns
                       ) VALUES (?, ?, ?, ?, ?, ?, ?, 'active', ?)""",
                    (
                        cid,
                        company_id,
                        plugin_name,
                        environment,
                        allowlist_json,
                        vault_key_ref,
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

    def _audit_and_return_denied(
        self,
        *,
        actor: CallerPrincipal,
        action: str,
        call_id: str,
        resource_ref: str,
        decision: str,
        args: Mapping[str, Any],
        response: GatewayResponse,
        now_ns: int,
    ) -> GatewayResponse:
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
            response=response,
            now_ns=now_ns,
        )
        return response

    def _check_pause_blocked_locked(
        self,
        *,
        company_id: str,
        actor: CallerPrincipal,
        action: str,
        resource_ref: str,
    ) -> bool:
        company_paused = access.is_paused(self._conn, company_id, "company:all")
        agent_paused = actor.kind == "agent" and access.is_paused(
            self._conn, company_id, f"agent:{actor.principal_id}"
        )
        scope_paused = access.is_paused(self._conn, company_id, f"action:{action}") or (
            action != "pause.release"
            and bool(resource_ref)
            and access.is_paused(self._conn, company_id, resource_ref)
        )
        if company_paused:
            if actor.kind == "agent":
                return True
            if actor.kind == "service" and not action.startswith("reconcile."):
                return True
            return False
        if agent_paused:
            return True
        return bool(scope_paused and actor.kind not in ("board", "company"))

    def _check_agent_scoped_rbac_locked(
        self,
        *,
        company_id: str,
        actor: CallerPrincipal,
        clean_action: str,
        clean_call_id: str,
        arg_map: Mapping[str, Any],
        now_ns: int,
    ) -> tuple[GatewayResponse, str] | None:
        """Validate self-vs-delegated Timer and Subscription scopes for Agent callers."""
        if actor.kind != "agent":
            return None

        if clean_action in ("timer.create", "timer.cancel"):
            existing_owner = self._existing_timer_owner(
                company_id, arg_map.get("timer_id")
            )
            requested_owner = (
                str(arg_map["owner_id"]).strip()
                if arg_map.get("owner_id") is not None
                and str(arg_map.get("owner_id")).strip()
                else None
            )
            owners: list[str] = []
            for cand in (existing_owner, requested_owner):
                if cand is not None and cand not in owners:
                    owners.append(cand)
            if not owners:
                owners.append(actor.principal_id)
            for owner in owners:
                if owner != actor.principal_id and not access.evaluate_grant(
                    self._conn,
                    company_id,
                    actor.principal_id,
                    clean_action,
                    f"timer:{owner}",
                    now_ns=now_ns,
                ):
                    return (
                        GatewayResponse(
                            ok=False,
                            call_id=clean_call_id,
                            code="policy_denied",
                            missing_action=clean_action,
                            resource_ref=f"timer:{owner}",
                            requestable=True,
                            error_message="Agents may only manage their own Timers without delegated authority",
                        ),
                        f"timer:{owner}",
                    )

        if clean_action in ("subscription.upsert", "subscription.disable"):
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
            for cand in (existing_agent, requested_agent):
                if cand is not None and cand not in agents_to_check:
                    agents_to_check.append(cand)
            if not agents_to_check:
                agents_to_check.append(actor.principal_id)
            for sub_agent in agents_to_check:
                if sub_agent != actor.principal_id and not access.evaluate_grant(
                    self._conn,
                    company_id,
                    actor.principal_id,
                    clean_action,
                    f"subscription:{sub_agent}",
                    now_ns=now_ns,
                ):
                    return (
                        GatewayResponse(
                            ok=False,
                            call_id=clean_call_id,
                            code="policy_denied",
                            missing_action=clean_action,
                            resource_ref=f"subscription:{sub_agent}",
                            requestable=True,
                            error_message="Agents may only manage their own Subscriptions without delegated authority",
                        ),
                        f"subscription:{sub_agent}",
                    )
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
                        now_ns=now_ns,
                    ):
                        return (
                            GatewayResponse(
                                ok=False,
                                call_id=clean_call_id,
                                code="policy_denied",
                                missing_action="domain.projection.read",
                                resource_ref=f"domain:{dname}",
                                requestable=True,
                                error_message=f"No Grant covers domain '{dname}' for subscription '{topic_pat}'",
                            ),
                            f"domain:{dname}",
                        )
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
                        now_ns=now_ns,
                    ):
                        return (
                            GatewayResponse(
                                ok=False,
                                call_id=clean_call_id,
                                code="policy_denied",
                                missing_action="channel.read",
                                resource_ref=required_channel_scope,
                                requestable=True,
                                error_message=f"No Grant covers reading '{required_channel_scope}'",
                            ),
                            required_channel_scope,
                        )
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
                            return (
                                GatewayResponse(
                                    ok=False,
                                    call_id=clean_call_id,
                                    code="policy_denied",
                                    missing_action="channel.read",
                                    resource_ref=required_channel_scope,
                                    requestable=False,
                                    error_message=f"Agent is not a member of private channel '{cid}'",
                                ),
                                required_channel_scope,
                            )
        return None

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
                    return self._audit_and_return_denied(
                        actor=actor,
                        action=clean_action,
                        call_id=clean_call_id,
                        resource_ref="",
                        decision="forbid",
                        args=arg_map,
                        response=GatewayResponse(
                            ok=False,
                            call_id=clean_call_id,
                            code="run_fenced",
                            error_message=str(exc),
                        ),
                        now_ns=now,
                    )

            is_core = clean_action in _CORE_ACTIONS
            domain_entry = self._domain_actions.get(clean_action)
            if not is_core and domain_entry is None:
                return self._audit_and_return_denied(
                    actor=actor,
                    action=clean_action,
                    call_id=clean_call_id,
                    resource_ref="",
                    decision="error",
                    args=arg_map,
                    response=GatewayResponse(
                        ok=False,
                        call_id=clean_call_id,
                        code="invalid_args",
                        error_message=f"Unknown gateway action: {clean_action}",
                    ),
                    now_ns=now,
                )

            try:
                resource_ref = self._resolve_resource_ref(
                    clean_action, actor, arg_map, domain_entry=domain_entry
                )
            except DomainRefused as exc:
                return self._audit_and_return_denied(
                    actor=actor,
                    action=clean_action,
                    call_id=clean_call_id,
                    resource_ref="",
                    decision="deny",
                    args=arg_map,
                    response=GatewayResponse(
                        ok=False,
                        call_id=clean_call_id,
                        code="invalid_args",
                        error_message=str(exc),
                    ),
                    now_ns=now,
                )

            # Stage 2: Unconditional fail-closed Pause enforcement.
            if self._check_pause_blocked_locked(
                company_id=company_id,
                actor=actor,
                action=clean_action,
                resource_ref=resource_ref,
            ):
                return self._audit_and_return_denied(
                    actor=actor,
                    action=clean_action,
                    call_id=clean_call_id,
                    resource_ref=resource_ref,
                    decision="forbid",
                    args=arg_map,
                    response=GatewayResponse(
                        ok=False,
                        call_id=clean_call_id,
                        code="paused",
                        resource_ref=resource_ref,
                        error_message="Company is paused; execution is halted",
                    ),
                    now_ns=now,
                )

            # Stage 3: Default-deny single-Grant RBAC evaluation.
            rbac_action = self._effective_rbac_action(clean_action, actor, arg_map)
            scoped_denial = self._check_agent_scoped_rbac_locked(
                company_id=company_id,
                actor=actor,
                clean_action=clean_action,
                clean_call_id=clean_call_id,
                arg_map=arg_map,
                now_ns=now,
            )
            if scoped_denial is not None:
                denied_resp, denied_ref = scoped_denial
                return self._audit_and_return_denied(
                    actor=actor,
                    action=clean_action,
                    call_id=clean_call_id,
                    resource_ref=denied_ref,
                    decision="deny",
                    args=arg_map,
                    response=denied_resp,
                    now_ns=now,
                )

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
                return self._audit_and_return_denied(
                    actor=actor,
                    action=clean_action,
                    call_id=clean_call_id,
                    resource_ref=resource_ref,
                    decision="deny",
                    args=arg_map,
                    response=GatewayResponse(
                        ok=False,
                        call_id=clean_call_id,
                        code="policy_denied",
                        missing_action=clean_action,
                        resource_ref=resource_ref,
                        requestable=clean_action
                        not in ("pause.activate", "pause.release", "reconcile.outbox"),
                        error_message=f"No active Grant covers ({clean_action}, {resource_ref})",
                    ),
                    now_ns=now,
                )

            # Authenticated, fenced, unpaused, and authorized idempotent call_id replay check.
            replayed = self._check_existing_call_replay_locked(
                actor=actor,
                action=clean_action,
                args=arg_map,
                call_id=clean_call_id,
                resource_ref=resource_ref,
            )
            if replayed is not None:
                return replayed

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

        if self._check_pause_blocked_locked(
            company_id=company_id,
            actor=actor,
            action=action,
            resource_ref=resource_ref,
        ):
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

    def _revalidate_or_audit_denied_locked(
        self,
        *,
        actor: CallerPrincipal,
        action: str,
        rbac_action: str,
        call_id: str,
        resource_ref: str,
        args: Mapping[str, Any],
        now_ns: int,
    ) -> GatewayResponse | None:
        """Revalidate execution gate inside an active write_tx and record audit row if denied."""
        gate_denied = self._revalidate_execution_gate_locked(
            actor=actor,
            action=action,
            rbac_action=rbac_action,
            call_id=call_id,
            resource_ref=resource_ref,
            now_ns=now_ns,
        )
        if gate_denied is None:
            return None
        denied_resp, decision = gate_denied
        exists = self._conn.execute(
            "SELECT 1 FROM gateway_call WHERE company_id = ? AND call_id = ?",
            (actor.company_id, call_id),
        ).fetchone()
        if exists is None:
            self._insert_gateway_call_row(
                company_id=actor.company_id,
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
                now_ns=now_ns,
            )
        return denied_resp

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

    def _check_existing_call_replay_locked(
        self,
        *,
        actor: CallerPrincipal,
        action: str,
        args: Mapping[str, Any],
        call_id: str,
        resource_ref: str,
    ) -> GatewayResponse | None:
        existing = self._conn.execute(
            """SELECT * FROM gateway_call
                WHERE company_id = ? AND call_id = ?""",
            (actor.company_id, call_id),
        ).fetchone()
        if existing is None:
            return None
        expected_req = json.dumps(
            self._vault.scrub_value(dict(args)),
            sort_keys=True,
            separators=(",", ":"),
        )
        if str(existing["actor_id"]) != actor.principal_id:
            return GatewayResponse(
                ok=False,
                call_id=call_id,
                code="policy_denied",
                resource_ref=resource_ref,
                error_message="call_id belongs to a different principal",
            )
        if (
            str(existing["action"]) != action
            or str(existing["request_redacted_json"] or "") != expected_req
        ):
            return GatewayResponse(
                ok=False,
                call_id=call_id,
                code="conflict",
                resource_ref=resource_ref,
                error_message="call_id already used for a different action or arguments",
            )
        if existing["response_redacted_json"]:
            cached = self._decode_cached_response(existing)
            if (
                cached.ok
                and action == "approval.list"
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
            call_id=call_id,
            code="conflict",
            resource_ref=resource_ref,
            data={"effect_state": str(existing["effect_state"])},
            error_message="Call with this call_id is already in progress",
        )

    def _settle_reserved_desk_call(
        self,
        *,
        actor: CallerPrincipal,
        action: str,
        call_id: str,
        resource_ref: str,
        args: Mapping[str, Any],
        resp: GatewayResponse,
        decision: str,
        effect_state: str,
        reserved: bool,
    ) -> GatewayResponse:
        company_id = actor.company_id
        with self._write_tx():
            gate_now = time_ns()
            if reserved:
                self._conn.execute(
                    """UPDATE gateway_call
                          SET decision = ?,
                              effect_state = ?,
                              response_redacted_json = ?,
                              error_code = ?,
                              updated_at_ns = ?
                        WHERE company_id = ? AND call_id = ?""",
                    (
                        decision,
                        effect_state,
                        self._encode_response(resp),
                        (resp.code if not resp.ok else None),
                        gate_now,
                        company_id,
                        call_id,
                    ),
                )
            else:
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
                        effect_state=effect_state,
                        dispatch_count=0,
                        idempotency_key=None,
                        args=args,
                        response=resp,
                        now_ns=gate_now,
                    )
        return resp

    def _resolve_desk_channel_scope_in_tx(
        self, company_id: str, actor: CallerPrincipal
    ) -> tuple[str, str | None, frozenset[str], frozenset[str], frozenset[str]]:
        """Resolve active shift channel audience, allowed company keys, and restricted markers inside a DB tx."""
        from .memory_index import (
            collect_channel_visibility_scope,
            resolve_item_channel_scope,
        )

        allowed_tks, restricted_tks, restricted_refs = collect_channel_visibility_scope(
            self._conn, company_id
        )
        caller_scope = "internal"
        caller_tk: str | None = None
        caller_ref: str | None = None
        if actor.kind == "agent" and actor.run_id:
            run_ctx = inbox.get_active_run_context(self._conn, company_id, actor.run_id)
            if run_ctx is not None:
                caller_scope, caller_tk, caller_ref = resolve_item_channel_scope(
                    self._conn,
                    company_id,
                    topic=str(run_ctx["topic"]),
                    resource_ref=str(run_ctx["resource_ref"]),
                    payload=run_ctx["payload"],
                )
        filtered_tks = frozenset(
            tk
            for tk in restricted_tks
            if not (caller_scope == "members" and tk == caller_tk)
        )
        filtered_refs = frozenset(
            ref
            for ref in restricted_refs
            if not (caller_scope == "members" and ref == caller_ref)
        )
        return (
            caller_scope,
            caller_tk,
            frozenset(allowed_tks),
            filtered_tks,
            filtered_refs,
        )

    def _execute_desk_outside_tx(
        self,
        *,
        actor: CallerPrincipal,
        action: str,
        desk_root: Path,
        args: dict[str, Any],
        call_id: str,
        resource_ref: str,
        now_ns: int,
        reserved: bool = False,
        caller_scope: str = "internal",
        caller_thread_key: str | None = None,
        allowed_company_thread_keys: frozenset[str] = frozenset(),
        restricted_thread_keys: frozenset[str] = frozenset(),
        restricted_resource_refs: frozenset[str] = frozenset(),
    ) -> GatewayResponse:
        _ = now_ns
        company_id = actor.company_id
        memory_index_op: tuple[str, Path, str] | None = None
        scope_manifest = desk_fs.read_scope_manifest(desk_root)

        def _is_scoped_path_excluded(rel: str, owner_tk: str) -> bool:
            if rel.startswith(".harness/logs/"):
                parts = rel.split("/")
                if (
                    actor.kind == "agent"
                    and actor.run_id
                    and len(parts) >= 3
                    and parts[2] == actor.run_id
                ):
                    return False
                if owner_tk in allowed_company_thread_keys:
                    return False
            return not (caller_scope == "members" and caller_thread_key == owner_tk)

        excluded_scoped_paths = frozenset(
            p for p, tk in scope_manifest.items() if _is_scoped_path_excluded(p, tk)
        )
        allowed_daily_tk = caller_thread_key if caller_scope == "members" else None
        redact_daily = bool(
            caller_scope != "members"
            or restricted_thread_keys
            or restricted_resource_refs
        )
        try:
            if action == "desk.read":
                norm_read, _rk = desk_fs.validate_memory_relpath(
                    args["path"], mode="read"
                )
                if norm_read in excluded_scoped_paths:
                    raise AuthorizationRefused(
                        f"Desk file {norm_read} is scoped to a members-only channel and cannot be read in this scope"
                    )
                offset_line = (
                    1 if args.get("offset_line") is None else args["offset_line"]
                )
                max_lines = 200 if args.get("max_lines") is None else args["max_lines"]
                desk_data = desk_fs.read_private_file(
                    desk_root,
                    args["path"],
                    offset_line=offset_line,
                    max_lines=max_lines,
                    offset_char=args.get("offset_char"),
                    max_chars=args.get("max_chars"),
                    redact_restricted_episodes=redact_daily,
                    restricted_resource_refs=restricted_resource_refs,
                    restricted_thread_keys=restricted_thread_keys,
                    allowed_thread_key=allowed_daily_tk,
                )
            elif action == "desk.write":
                norm_write, write_kind = desk_fs.validate_memory_relpath(
                    args["path"], mode="write"
                )
                if caller_scope == "members" and write_kind in ("index", "episode"):
                    raise AuthorizationRefused(
                        f"Cannot write shared Desk file {norm_write} from a members-only channel shift; "
                        "store private channel notes under memory/topics/<slug>.md or memory/tasks/<slug>.md"
                    )
                mode = "replace" if args.get("mode") is None else str(args["mode"])
                with desk_fs.desk_lock(desk_root):
                    live_manifest = desk_fs.read_scope_manifest(desk_root)
                    owner_tk = live_manifest.get(norm_write)
                    if owner_tk is not None and not (
                        caller_scope == "members" and caller_thread_key == owner_tk
                    ):
                        raise AuthorizationRefused(
                            f"Desk file {norm_write} is scoped to a different members-only channel"
                        )
                    desk_data = desk_fs.write_private_file(
                        desk_root,
                        args["path"],
                        args["content"],
                        mode=mode,
                        expected_sha256=args.get("expected_sha256"),
                        scrub_fn=self._vault.scrub_text_with_count,
                    )
                    if (
                        caller_scope == "members"
                        and caller_thread_key
                        and write_kind in ("topic", "task", "procedure")
                    ):
                        desk_fs.record_file_scope(
                            desk_root, str(desk_data["path"]), caller_thread_key
                        )
                    try:
                        scoped_ex = frozenset(
                            desk_fs.read_scope_manifest(desk_root).keys()
                        )
                        git_helper.commit_desk_snapshot(
                            desk_root,
                            message=f"desk: write {desk_data['path']}",
                            author_name=actor.principal_id,
                            author_email=f"{actor.principal_id}@company.local",
                            paths=(str(desk_data["path"]),),
                            excluded_paths=scoped_ex,
                        )
                    except DomainRefused:
                        pass
                memory_index_op = ("sync", desk_root, str(desk_data["path"]))
            elif action == "desk.list":
                prefix = "" if args.get("prefix") is None else args["prefix"]
                desk_data = desk_fs.list_desk_tree(
                    desk_root,
                    prefix=prefix,
                    excluded_paths=excluded_scoped_paths,
                    redact_restricted_episodes=redact_daily,
                    restricted_resource_refs=restricted_resource_refs,
                    restricted_thread_keys=restricted_thread_keys,
                    allowed_thread_key=allowed_daily_tk,
                )
            elif action == "desk.delete":
                norm_del, _dk = desk_fs.validate_memory_relpath(
                    args["path"], mode="delete"
                )
                with desk_fs.desk_lock(desk_root):
                    live_manifest = desk_fs.read_scope_manifest(desk_root)
                    owner_tk = live_manifest.get(norm_del)
                    if owner_tk is not None and not (
                        caller_scope == "members" and caller_thread_key == owner_tk
                    ):
                        raise AuthorizationRefused(
                            f"Desk file {norm_del} is scoped to a members-only channel and cannot be deleted in this scope"
                        )
                    desk_data = desk_fs.delete_private_file(desk_root, args["path"])
                    desk_fs.remove_file_scope(desk_root, str(desk_data["path"]))
                    try:
                        scoped_ex = frozenset(
                            desk_fs.read_scope_manifest(desk_root).keys()
                        )
                        git_helper.commit_desk_snapshot(
                            desk_root,
                            message=f"desk: delete {desk_data['path']}",
                            author_name=actor.principal_id,
                            author_email=f"{actor.principal_id}@company.local",
                            paths=(str(desk_data["path"]),),
                            excluded_paths=scoped_ex,
                        )
                    except DomainRefused:
                        pass
                memory_index_op = ("remove", desk_root, str(desk_data["path"]))
            elif action == "desk.rollback_memory":
                target_agent_id = str(args["agent_id"]).strip()
                target_version_id = str(args["version_id"]).strip()
                try:
                    rb = desk_fs.rollback_memory_snapshot(
                        desk_root,
                        target_version_id,
                        call_id=call_id,
                        now_ns=now_ns,
                    )
                except DomainRefused as exc:
                    if str(exc).startswith("Unknown Dream memory snapshot version:"):
                        raise DomainRefused(
                            f"Unknown Dream memory snapshot version: {target_version_id!r}"
                        ) from None
                    raise DomainRefused(
                        "Desk memory rollback failed due to an invalid or unreadable snapshot file"
                    ) from None
                except OSError:
                    raise DomainRefused(
                        "Desk memory rollback failed due to a filesystem error"
                    ) from None
                desk_data = {
                    "agent_id": target_agent_id,
                    "version_id": rb["version_id"],
                    "pre_rollback_version_id": rb["pre_rollback_version_id"],
                    "restored_file_count": len(rb["restored_files"]),
                    "reason": str(args["reason"]).strip(),
                }
                memory_index_op = ("rebuild", desk_root, target_agent_id)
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
                    excluded_paths=excluded_scoped_paths,
                    filter_restricted_daily=redact_daily,
                    restricted_daily_refs=restricted_resource_refs,
                    restricted_daily_thread_keys=restricted_thread_keys,
                    allowed_daily_thread_key=allowed_daily_tk,
                )
        except AuthorizationRefused as exc:
            err_resp = GatewayResponse(
                ok=False,
                call_id=call_id,
                code="policy_denied",
                resource_ref=resource_ref,
                error_message=self._vault.scrub_text(str(exc)),
            )
            return self._settle_reserved_desk_call(
                actor=actor,
                action=action,
                call_id=call_id,
                resource_ref=resource_ref,
                args=args,
                resp=err_resp,
                decision="deny",
                effect_state="failed" if reserved else "none",
                reserved=reserved,
            )
        except ConflictRefused as exc:
            err_resp = GatewayResponse(
                ok=False,
                call_id=call_id,
                code="conflict",
                resource_ref=resource_ref,
                error_message=self._vault.scrub_text(str(exc)),
            )
            return self._settle_reserved_desk_call(
                actor=actor,
                action=action,
                call_id=call_id,
                resource_ref=resource_ref,
                args=args,
                resp=err_resp,
                decision="error",
                effect_state="failed" if reserved else "none",
                reserved=reserved,
            )
        except (DomainRefused, KeyError, TypeError, ValueError) as exc:
            err_resp = GatewayResponse(
                ok=False,
                call_id=call_id,
                code="invalid_args",
                resource_ref=resource_ref,
                error_message=self._vault.scrub_text(str(exc)),
            )
            return self._settle_reserved_desk_call(
                actor=actor,
                action=action,
                call_id=call_id,
                resource_ref=resource_ref,
                args=args,
                resp=err_resp,
                decision="error",
                effect_state="failed" if reserved else "none",
                reserved=reserved,
            )
        except BaseException as exc:
            if reserved:
                err_resp = GatewayResponse(
                    ok=False,
                    call_id=call_id,
                    code="internal_error",
                    resource_ref=resource_ref,
                    error_message=self._vault.scrub_text(str(exc)),
                )
                try:
                    self._settle_reserved_desk_call(
                        actor=actor,
                        action=action,
                        call_id=call_id,
                        resource_ref=resource_ref,
                        args=args,
                        resp=err_resp,
                        decision="error",
                        effect_state="failed",
                        reserved=True,
                    )
                except Exception:  # noqa: BLE001
                    pass
            raise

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
                elif op_kind == "rebuild":
                    self._memory_index.rebuild_agent_index(
                        company_id, op_relpath, op_desk_root
                    )
            except Exception as exc:  # noqa: BLE001
                log_scrubbed(
                    _LOGGER,
                    logging.WARNING,
                    "desk_post_commit_fts_sync_failed",
                    company_id=company_id,
                    actor_id=actor.principal_id,
                    op_kind=op_kind,
                    relpath=op_relpath,
                    error=str(exc),
                )

        redacted_desk_data = self._vault.scrub_value(desk_data)
        ok_resp = GatewayResponse(
            ok=True, call_id=call_id, code="ok", data=redacted_desk_data
        )
        settled_resp = self._settle_reserved_desk_call(
            actor=actor,
            action=action,
            call_id=call_id,
            resource_ref=resource_ref,
            args=args,
            resp=ok_resp,
            decision="allow",
            effect_state="settled",
            reserved=reserved,
        )
        if action == "desk.rollback_memory":
            desk_fs.clear_last_rollback_receipt(desk_root, call_id=call_id)
        return settled_resp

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
        handler = CORE_ACTION_HANDLERS.get(action)
        if handler is None:
            return self._fail_and_audit(
                actor,
                action,
                call_id,
                resource_ref,
                args,
                code="invalid_args",
                decision="error",
                message=f"Unhandled core action: {action}",
                now_ns=now_ns,
            )

        desk_reserved = False
        desk_scope_info: tuple[
            str, str | None, frozenset[str], frozenset[str], frozenset[str]
        ] = (
            "internal",
            None,
            frozenset(),
            frozenset(),
            frozenset(),
        )
        try:
            with self._write_tx():
                gate_now = time_ns()
                denied = self._revalidate_or_audit_denied_locked(
                    actor=actor,
                    action=action,
                    rbac_action=rbac_action,
                    call_id=call_id,
                    resource_ref=resource_ref,
                    args=args,
                    now_ns=gate_now,
                )
                if denied is not None:
                    return denied

                replayed = self._check_existing_call_replay_locked(
                    actor=actor,
                    action=action,
                    args=args,
                    call_id=call_id,
                    resource_ref=resource_ref,
                )
                if replayed is not None:
                    return replayed

                ctx = CoreDispatchContext(
                    conn=self._conn,
                    company_id=company_id,
                    actor=actor,
                    principal=principal,
                    action=action,
                    args=args,
                    now_ns=now_ns,
                    store_dir=self._store_dir,
                    artifact_dir=self._artifact_dir,
                    vault=self._vault,
                    domain_names=tuple(sorted(self._domains.keys())),
                    resolve_timer_owner=self._resolve_timer_owner,
                    resolve_subscription_agent=self._resolve_subscription_agent,
                    can_read_artifact=self._can_read_artifact,
                )
                result = handler(ctx)
                resp: GatewayResponse | None = None
                if result.deferred_kind is None:
                    redacted_data = self._vault.scrub_value(result.data)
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
                elif result.deferred_kind == "desk":
                    desk_scope_info = self._resolve_desk_channel_scope_in_tx(
                        company_id, actor
                    )
                    if action in ("desk.write", "desk.delete", "desk.rollback_memory"):
                        self._insert_gateway_call_row(
                            company_id=company_id,
                            call_id=call_id,
                            actor=actor,
                            action=action,
                            resource_ref=resource_ref,
                            decision="allow",
                            effect_state="prepared",
                            dispatch_count=0,
                            idempotency_key=None,
                            args=args,
                            response=None,
                            now_ns=gate_now,
                        )
                        desk_reserved = True
                        self._in_flight_desk_calls.add(call_id)
        except AuthorizationRefused as exc:
            if desk_reserved:
                with self._db_lock:
                    self._in_flight_desk_calls.discard(call_id)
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
            if desk_reserved:
                with self._db_lock:
                    self._in_flight_desk_calls.discard(call_id)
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
            if desk_reserved:
                with self._db_lock:
                    self._in_flight_desk_calls.discard(call_id)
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
        except BaseException:
            if desk_reserved:
                with self._db_lock:
                    self._in_flight_desk_calls.discard(call_id)
            raise

        if result.deferred_kind == "desk":
            assert result.desk_root is not None
            c_scope, c_tk, a_tks, r_tks, r_refs = desk_scope_info
            try:
                return self._execute_desk_outside_tx(
                    actor=actor,
                    action=action,
                    desk_root=result.desk_root,
                    args=args,
                    call_id=call_id,
                    resource_ref=resource_ref,
                    now_ns=now_ns,
                    reserved=desk_reserved,
                    caller_scope=c_scope,
                    caller_thread_key=c_tk,
                    allowed_company_thread_keys=a_tks,
                    restricted_thread_keys=r_tks,
                    restricted_resource_refs=r_refs,
                )
            finally:
                if desk_reserved:
                    with self._db_lock:
                        self._in_flight_desk_calls.discard(call_id)

        if result.deferred_kind == "domain_projection":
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
            redacted_proj = self._vault.scrub_value(
                {
                    "domain_name": dname,
                    "projection_id": pid,
                    "projection": dict(proj_data),
                }
            )
            with self._write_tx():
                gate_now = time_ns()
                denied = self._revalidate_or_audit_denied_locked(
                    actor=actor,
                    action=action,
                    rbac_action=rbac_action,
                    call_id=call_id,
                    resource_ref=resource_ref,
                    args=args,
                    now_ns=gate_now,
                )
                if denied is not None:
                    return denied
                proj_resp = GatewayResponse(
                    ok=True, call_id=call_id, code="ok", data=redacted_proj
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
                    response=proj_resp,
                    now_ns=gate_now,
                )
            return proj_resp

        if result.deferred_kind == "reconcile_outbox":
            reconciled = self.reconcile_outbox(company_id)
            rec_resp = GatewayResponse(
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
                response=rec_resp,
                now_ns=now_ns,
            )
            return rec_resp

        # Post-commit hooks (strictly outside SQLite transaction!).
        if (
            result.pause_interrupt_payload is not None
            and self._on_pause_interrupt is not None
        ):
            self._on_pause_interrupt(*result.pause_interrupt_payload)
        if self._on_desk_sync is not None:
            for pid in result.sync_principals:
                self._on_desk_sync(company_id, pid)

        assert resp is not None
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
            handler_args = dict(args)
            if spec.observe is not None:
                observed = spec.observe(actor, args)
                if observed:
                    handler_args.update(observed)
            with self._write_tx():
                gate_now = time_ns()
                denied = self._revalidate_or_audit_denied_locked(
                    actor=actor,
                    action=spec.action,
                    rbac_action=rbac_action,
                    call_id=call_id,
                    resource_ref=resource_ref,
                    args=args,
                    now_ns=gate_now,
                )
                if denied is not None:
                    return denied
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

        external_in_flight = False
        try:
            try:
                observed_extra: dict[str, Any] = {}
                if spec.observe is not None:
                    obs = spec.observe(actor, args)
                    if obs:
                        observed_extra = dict(obs)
                with self._write_tx():
                    gate_now = time_ns()
                    denied = self._revalidate_or_audit_denied_locked(
                        actor=actor,
                        action=spec.action,
                        rbac_action=rbac_action,
                        call_id=call_id,
                        resource_ref=resource_ref,
                        args=args,
                        now_ns=gate_now,
                    )
                    if denied is not None:
                        return denied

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
                    if (
                        prepared.resource_ref != resource_ref
                        and not access.evaluate_grant(
                            self._conn,
                            company_id,
                            actor.principal_id,
                            spec.action,
                            prepared.resource_ref,
                            now_ns=now_ns,
                        )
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

                    dup = self._conn.execute(
                        """SELECT * FROM gateway_call
                            WHERE company_id = ? AND idempotency_key = ?""",
                        (company_id, eff_idemp),
                    ).fetchone()
                    if dup is not None:
                        return _handle_existing_idemp(dup, eff_idemp)

                    run_ctx = (
                        inbox.get_active_run_context(
                            self._conn, company_id, actor.run_id
                        )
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
                        args=args,
                        response=None,
                        now_ns=now_ns,
                    )
                    # Register in-flight atomically inside Boundary A's write_tx (under _db_lock)
                    # so concurrent reconcile_outbox() never snapshots this live prepared row
                    # without seeing call_id in _in_flight_external_calls.
                    self._in_flight_external_calls.add(call_id)
                    external_in_flight = True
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
                    "budget_exceeded"
                    if str(exc) == "budget_exceeded"
                    else "invalid_args"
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

            # Boundary B + C: call_id is already tracked in _in_flight_external_calls from
            # Boundary A until Boundary C (or outcome_unknown recording) completes.
            with self._write_tx():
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
            if external_in_flight:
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
            in_flight_desk = set(self._in_flight_desk_calls)
        results: list[dict[str, Any]] = []
        for row in rows:
            call_id_str = str(row["call_id"])
            action = str(row["action"])
            if (
                action == "desk.rollback_memory"
                and str(row["effect_state"]) == "prepared"
            ):
                if call_id_str in in_flight_desk:
                    continue
                res_ref = str(row["resource_ref"] or "")
                target_agent_id = (
                    res_ref.split(":", 1)[1].strip()
                    if res_ref.startswith("desk:")
                    else ""
                )
                desk_root: Path | None = None
                if target_agent_id:
                    with self._db_lock:
                        target_pr = access.find_principal(
                            self._conn, company_id, target_agent_id
                        )
                    raw_desk = (
                        str(target_pr.get("desk_path") or "").strip()
                        if target_pr is not None
                        else ""
                    )
                    if raw_desk:
                        try:
                            desk_root = desk_fs.resolve_desk_root(
                                self._store_dir,
                                raw_desk,
                                principal_id=target_agent_id,
                            )
                        except DomainRefused:
                            desk_root = None
                recovered_ver: str | None = None
                completed_receipt: dict[str, Any] | None = None
                if desk_root is not None:
                    try:
                        recovered_ver = desk_fs.recover_pending_memory_commit(desk_root)
                    except Exception:  # noqa: BLE001
                        results.append(
                            {
                                "call_id": call_id_str,
                                "action": action,
                                "status": "still_unknown",
                                "error": "pending_commit_recovery_failed",
                            }
                        )
                        continue
                    if recovered_ver is None:
                        disk_receipt = desk_fs.read_last_rollback_receipt(desk_root)
                        if (
                            disk_receipt is not None
                            and str(disk_receipt.get("call_id") or "") == call_id_str
                        ):
                            completed_receipt = disk_receipt
                    else:
                        desk_fs.clear_last_rollback_receipt(
                            desk_root, call_id=call_id_str
                        )
                    try:
                        self._memory_index.rebuild_agent_index(
                            company_id, target_agent_id, desk_root
                        )
                    except Exception as exc:  # noqa: BLE001
                        log_scrubbed(
                            _LOGGER,
                            logging.WARNING,
                            "rollback_reconcile_fts_rebuild_failed",
                            company_id=company_id,
                            agent_id=target_agent_id,
                            call_id=call_id_str,
                            error=str(exc),
                        )
                if completed_receipt is not None:
                    req_reason = ""
                    try:
                        req_obj = json.loads(str(row["request_redacted_json"] or "{}"))
                        if isinstance(req_obj, Mapping):
                            req_reason = str(req_obj.get("reason") or "").strip()
                    except json.JSONDecodeError:
                        req_reason = ""
                    settled_data = self._vault.scrub_value(
                        {
                            "agent_id": target_agent_id,
                            "version_id": str(
                                completed_receipt.get("version_id") or ""
                            ),
                            "pre_rollback_version_id": str(
                                completed_receipt.get("pre_rollback_version_id") or ""
                            ),
                            "restored_file_count": int(
                                completed_receipt.get("restored_file_count") or 0
                            ),
                            "reason": req_reason,
                        }
                    )
                    ok_payload = json.dumps(
                        {
                            "ok": True,
                            "call_id": call_id_str,
                            "code": "ok",
                            "data": settled_data,
                        },
                        sort_keys=True,
                        separators=(",", ":"),
                    )
                    with self._write_tx():
                        self._conn.execute(
                            """UPDATE gateway_call
                                  SET decision = 'allow',
                                      effect_state = 'settled',
                                      error_code = NULL,
                                      response_redacted_json = ?,
                                      updated_at_ns = ?
                                WHERE company_id = ? AND call_id = ? AND effect_state = 'prepared'""",
                            (ok_payload, time_ns(), company_id, call_id_str),
                        )
                    if desk_root is not None:
                        desk_fs.clear_last_rollback_receipt(
                            desk_root, call_id=call_id_str
                        )
                    results.append(
                        {
                            "call_id": call_id_str,
                            "action": action,
                            "status": "settled",
                        }
                    )
                    continue
                fail_payload = json.dumps(
                    {
                        "ok": False,
                        "call_id": call_id_str,
                        "code": "crash_during_rollback",
                        "resource_ref": res_ref,
                        "error_message": "Interrupted desk memory rollback recovered during reconciliation",
                    },
                    sort_keys=True,
                    separators=(",", ":"),
                )
                with self._write_tx():
                    self._conn.execute(
                        """UPDATE gateway_call
                              SET decision = 'error',
                                  effect_state = 'failed',
                                  error_code = 'crash_during_rollback',
                                  response_redacted_json = ?,
                                  updated_at_ns = ?
                            WHERE company_id = ? AND call_id = ? AND effect_state = 'prepared'""",
                        (fail_payload, time_ns(), company_id, call_id_str),
                    )
                results.append(
                    {
                        "call_id": call_id_str,
                        "action": action,
                        "status": "failed",
                    }
                )
                continue
            if call_id_str in in_flight_external:
                continue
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
        return capability_resource_patterns(action, actor, domain_name=domain_name)

    @classmethod
    def _matched_capability_resource_patterns(
        cls,
        action: str,
        actor: CallerPrincipal,
        effective_pairs: Sequence[tuple[str, str]],
        *,
        domain_name: str | None = None,
    ) -> tuple[str, ...]:
        return matched_capability_resource_patterns(
            action, actor, effective_pairs, domain_name=domain_name
        )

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
                action, actor, effective_pairs, domain_name=domain_name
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
        return resolve_resource_ref(
            self._conn,
            action,
            actor,
            args,
            domain_entry=domain_entry,
            resolve_timer_owner=self._resolve_timer_owner,
            resolve_subscription_agent=self._resolve_subscription_agent,
            make_domain_ctx=lambda cid, dname: _ScopedDomainContext(
                self._conn, company_id=cid, domain_name=dname
            ),
        )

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


__all__ = ["CompanyGateway", "_CORE_ACTIONS", "_CoreActionDef"]
