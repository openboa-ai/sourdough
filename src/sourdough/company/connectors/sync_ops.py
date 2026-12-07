"""Cohesive connector registration, patching, sync & MCP pin-approval helpers."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel

from sourdough.company.audit import AuditEventInput, AuditService
from sourdough.company.connectors.catalog import (
    build_patched_connector_record,
    serialize_action_specs,
    validate_adapter_config,
)
from sourdough.company.connectors.http_client import parse_call_policy
from sourdough.foundation.contracts.connector import (
    AuthContext,
    ConnectorActionSpec,
    ConnectorAdapter,
    HttpClient,
)
from sourdough.foundation.contracts.events import EventEnvelope, EventTransport
from sourdough.foundation.contracts.state import StateStore
from sourdough.foundation.contracts.state_models import (
    ConnectorAuthKind,
    ConnectorEnv,
    ConnectorInboundMode,
    ConnectorRecord,
)
from sourdough.foundation.contracts.types import IdGenerator
from sourdough.foundation.errors import NotFoundError, SchemaDriftError


@dataclass(frozen=True, slots=True)
class RegisterConnectorInput:
    """Configuration for registering or updating a named external connector."""

    name: str
    adapter_type: str
    environment: ConnectorEnv
    config: Mapping[str, Any]
    auth_kind: ConnectorAuthKind = "none"
    inbound_mode: ConnectorInboundMode = "none"
    secret_ref: str | None = None
    webhook_secret_ref: str | None = None
    call_policy: Mapping[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class SyncResult:
    """Normalized sync outcome supporting preview, approve-and-pin, and strict verify modes."""

    actions: list[ConnectorActionSpec]
    pending_pins: list[dict[str, Any]]
    approved: bool = False


@dataclass(frozen=True, slots=True)
class ConnectorSyncContext:
    """Bundled target & collaborator inputs for connector sync and schema-drift recording."""

    rec: ConnectorRecord
    adapter: ConnectorAdapter
    cfg: BaseModel
    http: HttpClient
    auth: AuthContext | None
    state: StateStore
    now_ns: int
    actor_id: str
    audit: AuditService | None
    on_schema_drift: Callable[[ConnectorRecord, str, str], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class DriftAuditDeps:
    """Collaborators for persisting audit_log denial & emitting schema_drift events."""

    now_ns: int
    ids: IdGenerator
    transport: EventTransport
    audit: AuditService | None


def persist_registered_connector(
    state: StateStore,
    req: RegisterConnectorInput,
    *,
    adapter: ConnectorAdapter,
    ids: IdGenerator,
    now_ns: int,
) -> ConnectorRecord:
    """Validate and upsert a connector record inside a single write UoW."""
    cfg_json = validate_adapter_config(adapter, req.config)
    pol_json = parse_call_policy(req.call_policy).model_dump_json()
    with state.begin_write() as uow:
        existing = uow.connectors.get_connector(req.name)
        rec = ConnectorRecord(
            connector_id=existing.connector_id if existing else ids.new_id("conn"),
            name=req.name,
            adapter_type=req.adapter_type,
            environment=req.environment,
            config_json=cfg_json,
            auth_kind=req.auth_kind,
            inbound_mode=req.inbound_mode,
            call_policy_json=pol_json,
            status="active",
            created_at_ns=existing.created_at_ns if existing else now_ns,
            updated_at_ns=now_ns,
            secret_ref=req.secret_ref,
            webhook_secret_ref=req.webhook_secret_ref,
            cached_actions_json=existing.cached_actions_json if existing else "[]",
        )
        uow.connectors.upsert_connector(rec)
        uow.commit()
    return rec


def persist_patched_connector(
    state: StateStore,
    name: str,
    payload: Mapping[str, Any],
    *,
    adapter_lookup: Callable[[str], ConnectorAdapter],
    now_ns: int,
    audit_actor: tuple[AuditService | None, str | None],
) -> ConnectorRecord:
    """Atomically validate, patch, and audit a connector record inside one UoW."""
    audit, actor_id = audit_actor
    with state.begin_write() as uow:
        existing = uow.connectors.get_connector(name)
        if existing is None:
            raise NotFoundError(f"Connector '{name}' not found.")
        adapter = adapter_lookup(existing.adapter_type)
        updated = build_patched_connector_record(existing, payload, adapter=adapter, now_ns=now_ns)
        uow.connectors.upsert_connector(updated)
        if audit is not None and actor_id is not None:
            audit.record_in_uow(
                uow,
                AuditEventInput(
                    actor_id=actor_id,
                    action="connector.patch",
                    resource=f"connector:{name}",
                    outcome="allowed",
                    reason_code="connector_updated",
                    metadata={"fields": sorted(str(k) for k in payload)},
                ),
                now_ns=now_ns,
            )
        uow.commit()
    return updated


async def record_schema_drift_event(
    rec: ConnectorRecord, *, actor_id: str, detail: str, deps: DriftAuditDeps
) -> None:
    """Write audit_log denial and publish schema_drift notification event."""
    if deps.audit is not None:
        deps.audit.record(
            AuditEventInput(
                actor_id=actor_id,
                action=f"connector.{rec.name}.sync",
                resource=f"connector:{rec.name}",
                outcome="denied",
                reason_code="schema_drift",
                metadata={"detail": detail},
            )
        )
    digest = hashlib.sha256(detail.encode()).hexdigest()[:16]
    await deps.transport.publish(
        EventEnvelope(
            event_id=deps.ids.new_id("ev"),
            topic=f"connector.{rec.name}.schema_drift",
            source=f"connector.{rec.name}",
            actor_id="system",
            resource_ref=f"connector:{rec.name}",
            dedupe_key=f"schema-drift:{rec.name}:{digest}",
            occurred_at_ns=deps.now_ns,
            payload={"connector": rec.name, "detail": detail},
        )
    )


async def run_connector_sync(
    ctx: ConnectorSyncContext, *, preview: bool = False, approve: bool = False
) -> SyncResult:
    """Execute connector action discovery, 2-step MCP pin approval, or fail-closed sync."""
    preview_fn = getattr(ctx.adapter, "preview_tools", None)
    if (preview or approve) and callable(preview_fn):
        pairs: list[tuple[ConnectorActionSpec, str]] = list(
            await preview_fn(ctx.cfg, http=ctx.http, auth=ctx.auth)
        )
        pending = [
            {
                "name": spec.name,
                "summary": spec.summary,
                "sha256": digest,
                "input_schema": dict(spec.input_schema),
            }
            for spec, digest in pairs
        ]
        specs = [spec for spec, _ in pairs]
        if preview and not approve:
            return SyncResult(actions=[], pending_pins=pending, approved=False)
        raw_cfg = json.loads(ctx.rec.config_json or "{}")
        raw_cfg["pinned_tool_hashes"] = {spec.name: digest for spec, digest in pairs}
        validated_cfg = ctx.adapter.config_schema().model_validate(raw_cfg).model_dump_json()
        _persist_sync_state(
            ctx,
            config_json=validated_cfg,
            cached_actions_json=serialize_action_specs(specs),
            approved_pins=len(pairs),
        )
        return SyncResult(actions=specs, pending_pins=pending, approved=True)

    try:
        specs = list(await ctx.adapter.list_actions(ctx.cfg, http=ctx.http, auth=ctx.auth))
    except SchemaDriftError as exc:
        await ctx.on_schema_drift(ctx.rec, ctx.actor_id, exc.message)
        raise
    _persist_sync_state(
        ctx,
        config_json=ctx.rec.config_json,
        cached_actions_json=serialize_action_specs(specs),
        approved_pins=0,
    )
    return SyncResult(actions=specs, pending_pins=[], approved=False)


def _persist_sync_state(
    ctx: ConnectorSyncContext,
    *,
    config_json: str,
    cached_actions_json: str,
    approved_pins: int,
) -> None:
    rec = ctx.rec
    updated = ConnectorRecord(
        connector_id=rec.connector_id,
        name=rec.name,
        adapter_type=rec.adapter_type,
        environment=rec.environment,
        config_json=config_json,
        auth_kind=rec.auth_kind,
        inbound_mode=rec.inbound_mode,
        call_policy_json=rec.call_policy_json,
        status=rec.status,
        created_at_ns=rec.created_at_ns,
        updated_at_ns=ctx.now_ns,
        secret_ref=rec.secret_ref,
        webhook_secret_ref=rec.webhook_secret_ref,
        cached_actions_json=cached_actions_json,
    )
    with ctx.state.begin_write() as uow:
        uow.connectors.upsert_connector(updated)
        if ctx.audit is not None and approved_pins > 0:
            ctx.audit.record_in_uow(
                uow,
                AuditEventInput(
                    actor_id=ctx.actor_id,
                    action="connector.sync_approve",
                    resource=f"connector:{rec.name}",
                    outcome="allowed",
                    reason_code="mcp_pins_approved",
                    metadata={"pinned_count": approved_pins},
                ),
                now_ns=ctx.now_ns,
            )
        uow.commit()


__all__ = [
    "ConnectorSyncContext",
    "DriftAuditDeps",
    "RegisterConnectorInput",
    "SyncResult",
    "persist_patched_connector",
    "persist_registered_connector",
    "record_schema_drift_event",
    "run_connector_sync",
]
