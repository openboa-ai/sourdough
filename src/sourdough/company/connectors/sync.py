"""Cohesive connector registration, patching, sync & pin-approval helpers."""

from __future__ import annotations

import hashlib
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol, TypedDict, Unpack

import httpx
from pydantic import BaseModel

from sourdough.company.connectors.catalog import (
    build_patched_connector_record,
    reconcile_cached_actions_on_config_change,
    serialize_action_specs,
    validate_adapter_config,
)
from sourdough.company.connectors.composite import CompositeConnectorAdapter
from sourdough.company.connectors.http_client import (
    ConnectorCallPolicyConfig,
    DnsResolver,
    parse_call_policy,
)
from sourdough.company.governance import AuditEventInput, AuditService, PolicyService
from sourdough.foundation.config import RuntimeConfig
from sourdough.foundation.contracts.connector import (
    AuthContext,
    ConnectorActionSpec,
    ConnectorAdapter,
    ConnectorPresetManifest,
    HttpClient,
    InboundDriver,
    OutboundDriver,
    PinnableConnectorAdapter,
    ViewDriver,
)
from sourdough.foundation.contracts.connector_manifest import parse_target_binding
from sourdough.foundation.contracts.events import EventEnvelope, EventTransport
from sourdough.foundation.contracts.proxy import PauseGuard
from sourdough.foundation.contracts.repos import RepoStore
from sourdough.foundation.contracts.state import StateStore
from sourdough.foundation.contracts.state_models import (
    ConnectorAuthKind,
    ConnectorInboundMode,
    ConnectorRecord,
    LedgerAuthority,
)
from sourdough.foundation.contracts.types import CONNECTOR_NAME_RE, Clock, IdGenerator
from sourdough.foundation.errors import NotFoundError, SchemaDriftError, ValidationFailedError
from sourdough.foundation.json_codec import (
    JsonMapping,
    JsonObject,
    json_dict,
    parse_json_object,
)


class AuthoritativeReadinessGateOptions(TypedDict, total=False):
    """Optional prior-state, override, and actor inputs for L5 authoritative promotion."""

    previous_ledger_authority: str | None
    proposed_connector: ConnectorRecord | None
    override_readiness_gate: bool
    override_reason: str | None
    actor_id: str | None


class AuthoritativeReadinessGate(Protocol):
    """Hard Readiness L5 gate invoked before promoting to ledger_authority='authoritative'."""

    def __call__(
        self,
        *,
        connector_name: str,
        target_ledger_authority: str,
        **opts: Unpack[AuthoritativeReadinessGateOptions],
    ) -> None: ...


@dataclass(frozen=True, slots=True)
class RegisterConnectorInput:
    """Configuration for registering or updating a named external connector."""

    name: str
    adapter_type: str
    config: JsonMapping
    ledger_authority: LedgerAuthority = "none"
    target_binding: JsonMapping | None = None
    auth_kind: ConnectorAuthKind = "none"
    inbound_mode: ConnectorInboundMode = "none"
    secret_ref: str | None = None
    webhook_secret_ref: str | None = None
    call_policy: JsonMapping | None = None
    preset_id: str | None = None
    override_readiness_gate: bool = False
    override_reason: str | None = None
    actor_id: str | None = None


@dataclass(frozen=True, slots=True)
class ConnectorRegisterDeps:
    """Persistence, ID, clock, and L5 readiness gate collaborators for connector registration."""

    state: StateStore
    ids: IdGenerator
    now_ns: int
    authoritative_readiness_gate: AuthoritativeReadinessGate | None = None


@dataclass(frozen=True, slots=True)
class ConnectorPatchDeps:
    """Persistence, adapter lookup, clock, audit, and L5 gate collaborators for connector patch."""

    state: StateStore
    adapter_lookup: Callable[[str, JsonMapping | None], ConnectorAdapter]
    now_ns: int
    audit: AuditService | None = None
    authoritative_readiness_gate: AuthoritativeReadinessGate | None = None


@dataclass(frozen=True, slots=True)
class SyncResult:
    """Normalized sync outcome supporting preview, approve-and-pin, and strict verify modes."""

    actions: list[ConnectorActionSpec]
    pending_pins: list[JsonObject]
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


def pin_verify_ttl_seconds(adapter: ConnectorAdapter, cfg: BaseModel) -> int:
    """Resolve optional pin-verification TTL (seconds) for v1 or composite connectors."""
    if isinstance(adapter, CompositeConnectorAdapter):
        ttl = adapter.pin_verify_ttl_for_config(cfg)
        return 0 if ttl is None else ttl
    val = getattr(cfg, "pin_verify_ttl_seconds", None)
    return int(val) if isinstance(val, int) and not isinstance(val, bool) else 0


def validate_connector_name(name: str) -> str:
    """Validate connector slug strictly against CONNECTOR_NAME_RE (^[a-z][a-z0-9_-]{0,63}$)."""
    if not isinstance(name, str) or not CONNECTOR_NAME_RE.fullmatch(name):
        raise ValidationFailedError(
            f"Invalid connector name '{name}'.",
            hint="Use lowercase letters, digits, '_' or '-', starting with a letter (1-64 chars).",
        )
    return name


_FORBIDDEN_CONFIG_OVERRIDE_KEYS = frozenset({"override_readiness_gate", "override_reason"})


def _reject_override_keys_in_config(raw_cfg: JsonMapping | None) -> None:
    if not raw_cfg:
        return
    leaked = sorted(k for k in raw_cfg if k in _FORBIDDEN_CONFIG_OVERRIDE_KEYS)
    if leaked:
        raise ValidationFailedError(
            f"Override field(s) {leaked} must be top-level request fields, not inside 'config'."
        )


def persist_registered_connector(
    deps: ConnectorRegisterDeps,
    req: RegisterConnectorInput,
    *,
    adapter: ConnectorAdapter,
) -> ConnectorRecord:
    """Validate, enforce L5 gate when promoting to authoritative, and upsert a connector record."""
    clean_name = validate_connector_name(req.name)
    _reject_override_keys_in_config(req.config)
    cfg_json = validate_adapter_config(adapter, req.config)
    pol_json = parse_call_policy(req.call_policy).model_dump_json()
    tb_json = parse_target_binding(req.target_binding).model_dump_json()
    if deps.authoritative_readiness_gate is not None and req.ledger_authority == "authoritative":
        with deps.state.begin_read() as ro:
            prev = ro.connectors.get_connector(clean_name)
        preview_preset = (
            req.preset_id if req.preset_id is not None else (prev.preset_id if prev else None)
        )
        preview_rec = ConnectorRecord(
            connector_id=prev.connector_id if prev else "conn_preview",
            name=clean_name,
            adapter_type=req.adapter_type,
            ledger_authority=req.ledger_authority,
            target_binding_json=tb_json,
            config_json=cfg_json,
            auth_kind=req.auth_kind,
            inbound_mode=req.inbound_mode,
            call_policy_json=pol_json,
            status="active",
            created_at_ns=prev.created_at_ns if prev else deps.now_ns,
            updated_at_ns=deps.now_ns,
            secret_ref=req.secret_ref,
            webhook_secret_ref=req.webhook_secret_ref,
            cached_actions_json=prev.cached_actions_json if prev else "[]",
            preset_id=preview_preset,
        )
        deps.authoritative_readiness_gate(
            connector_name=clean_name,
            target_ledger_authority=req.ledger_authority,
            previous_ledger_authority=prev.ledger_authority if prev is not None else None,
            proposed_connector=preview_rec,
            override_readiness_gate=req.override_readiness_gate,
            override_reason=req.override_reason,
            actor_id=req.actor_id,
        )
    with deps.state.begin_write() as uow:
        existing = uow.connectors.get_connector(clean_name)
        preset_id = (
            req.preset_id
            if req.preset_id is not None
            else (existing.preset_id if existing else None)
        )
        next_cached = reconcile_cached_actions_on_config_change(
            existing.cached_actions_json if existing else "[]",
            adapter,
            parse_json_object(cfg_json),
        )
        rec = ConnectorRecord(
            connector_id=existing.connector_id if existing else deps.ids.new_id("conn"),
            name=clean_name,
            adapter_type=req.adapter_type,
            ledger_authority=req.ledger_authority,
            target_binding_json=tb_json,
            config_json=cfg_json,
            auth_kind=req.auth_kind,
            inbound_mode=req.inbound_mode,
            call_policy_json=pol_json,
            status="active",
            created_at_ns=existing.created_at_ns if existing else deps.now_ns,
            updated_at_ns=deps.now_ns,
            secret_ref=req.secret_ref,
            webhook_secret_ref=req.webhook_secret_ref,
            cached_actions_json=next_cached,
            preset_id=preset_id,
        )
        uow.connectors.upsert_connector(rec)
        uow.commit()
    return rec


def _extract_override_fields(payload: JsonMapping) -> tuple[JsonObject, bool, str | None]:
    clean: JsonObject = dict(payload)
    raw_flag = clean.pop("override_readiness_gate", False)
    if raw_flag is None:
        raw_flag = False
    if not isinstance(raw_flag, bool):
        raise ValidationFailedError("Field 'override_readiness_gate' must be a boolean.")
    raw_reason = clean.pop("override_reason", None)
    if raw_reason is not None and not isinstance(raw_reason, str):
        raise ValidationFailedError("Field 'override_reason' must be a string or null.")
    return clean, raw_flag, raw_reason


def persist_patched_connector(
    deps: ConnectorPatchDeps,
    name: str,
    payload: JsonMapping,
    *,
    actor_id: str | None = None,
) -> ConnectorRecord:
    """Atomically validate, enforce L5 authoritative gate, patch, and audit a connector record."""
    clean_payload, override_gate, override_reason = _extract_override_fields(payload)
    raw_cfg_check = clean_payload.get("config")
    if isinstance(raw_cfg_check, Mapping):
        _reject_override_keys_in_config(json_dict(raw_cfg_check))
    with deps.state.begin_read() as ro:
        preview_existing = ro.connectors.get_connector(name)
    if preview_existing is None:
        raise NotFoundError(f"Connector '{name}' not found.")
    raw_cfg_preview = clean_payload.get("config")
    eff_cfg_preview: JsonMapping = (
        json_dict(raw_cfg_preview)
        if isinstance(raw_cfg_preview, Mapping) and "channels" in raw_cfg_preview
        else parse_json_object(preview_existing.config_json)
    )
    preview_adapter = deps.adapter_lookup(preview_existing.adapter_type, eff_cfg_preview)
    preview_updated = build_patched_connector_record(
        preview_existing, clean_payload, adapter=preview_adapter, now_ns=deps.now_ns
    )
    if (
        deps.authoritative_readiness_gate is not None
        and preview_updated.ledger_authority == "authoritative"
    ):
        deps.authoritative_readiness_gate(
            connector_name=name,
            target_ledger_authority=preview_updated.ledger_authority,
            previous_ledger_authority=preview_existing.ledger_authority,
            proposed_connector=preview_updated,
            override_readiness_gate=override_gate,
            override_reason=override_reason,
            actor_id=actor_id,
        )
    with deps.state.begin_write() as uow:
        existing = uow.connectors.get_connector(name)
        if existing is None:
            raise NotFoundError(f"Connector '{name}' not found.")
        raw_cfg = clean_payload.get("config")
        effective_cfg: JsonMapping = (
            json_dict(raw_cfg)
            if isinstance(raw_cfg, Mapping) and "channels" in raw_cfg
            else parse_json_object(existing.config_json)
        )
        adapter = deps.adapter_lookup(existing.adapter_type, effective_cfg)
        updated = build_patched_connector_record(
            existing, clean_payload, adapter=adapter, now_ns=deps.now_ns
        )
        uow.connectors.upsert_connector(updated)
        if deps.audit is not None and actor_id is not None:
            deps.audit.record_in_uow(
                uow,
                AuditEventInput(
                    actor_id=actor_id,
                    action="connector.patch",
                    resource=f"connector:{name}",
                    outcome="allowed",
                    reason_code="connector_updated",
                    metadata={"fields": sorted(str(k) for k in clean_payload)},
                ),
                now_ns=deps.now_ns,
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


def _validate_expected_pins(expected_pins: Mapping[str, str] | None) -> dict[str, str]:
    if expected_pins is None:
        raise ValidationFailedError(
            "Approving connector pins requires 'expected_pins' from a prior preview.",
            hint="Run sync with preview=true first, then pass expected_pins={tool: sha256}.",
        )
    normalized: dict[str, str] = {}
    for k, v in expected_pins.items():
        if not isinstance(k, str) or not k.strip() or not isinstance(v, str) or not v.strip():
            raise ValidationFailedError("'expected_pins' must map non-empty tool names to hashes.")
        normalized[k] = v
    return normalized


def _describe_pin_mismatch(expected: Mapping[str, str], live: Mapping[str, str]) -> str:
    removed = sorted(set(expected) - set(live))
    changed = sorted(k for k in expected if k in live and live[k] != expected[k])
    parts: list[str] = []
    if removed:
        parts.append(f"removed={removed}")
    if changed:
        parts.append(f"changed={changed}")
    return f"Pin approval TOCTOU drift detected ({', '.join(parts)})."


def _adapter_supports_pinning_for_record(adapter: ConnectorAdapter, rec: ConnectorRecord) -> bool:
    if isinstance(adapter, CompositeConnectorAdapter):
        raw = parse_json_object(rec.config_json)
        return adapter.supports_pinning_for_raw(raw)
    return isinstance(adapter, PinnableConnectorAdapter)


async def run_connector_sync(
    ctx: ConnectorSyncContext,
    *,
    preview: bool = False,
    approve: bool = False,
    expected_pins: Mapping[str, str] | None = None,
) -> SyncResult:
    """Execute connector action discovery, 2-step TOCTOU-safe pin approval, or strict verify."""
    if (
        (preview or approve)
        and isinstance(ctx.adapter, PinnableConnectorAdapter)
        and _adapter_supports_pinning_for_record(ctx.adapter, ctx.rec)
    ):
        pairs: list[tuple[ConnectorActionSpec, str]] = list(
            await ctx.adapter.preview_tools(ctx.cfg, http=ctx.http, auth=ctx.auth)
        )
        pending: list[JsonObject] = [
            {
                "name": spec.name,
                "summary": spec.summary,
                "sha256": digest,
                "input_schema": dict(spec.input_schema),
            }
            for spec, digest in pairs
        ]
        if preview and not approve:
            return SyncResult(actions=[], pending_pins=pending, approved=False)
        expected = _validate_expected_pins(expected_pins)
        live_pins = {spec.name: digest for spec, digest in pairs}
        if any(live_pins.get(name) != sha for name, sha in expected.items()):
            detail = _describe_pin_mismatch(expected, live_pins)
            await ctx.on_schema_drift(ctx.rec, ctx.actor_id, detail)
            raise SchemaDriftError(detail)
        approved_specs = [spec for spec, _ in pairs if spec.name in expected]
        _persist_sync_state(
            ctx,
            cached_actions_json=serialize_action_specs(approved_specs),
            approved_pins=expected,
        )
        return SyncResult(actions=approved_specs, pending_pins=pending, approved=True)

    try:
        specs = list(await ctx.adapter.list_actions(ctx.cfg, http=ctx.http, auth=ctx.auth))
    except SchemaDriftError as exc:
        await ctx.on_schema_drift(ctx.rec, ctx.actor_id, exc.message)
        raise
    _persist_sync_state(
        ctx,
        cached_actions_json=serialize_action_specs(specs),
        approved_pins=None,
    )
    return SyncResult(actions=specs, pending_pins=[], approved=False)


def _persist_sync_state(
    ctx: ConnectorSyncContext,
    *,
    cached_actions_json: str,
    approved_pins: Mapping[str, str] | None,
) -> None:
    """Atomically re-read fresh connector state inside write UoW so PATCH/DELETE is never lost."""
    with ctx.state.begin_write() as uow:
        fresh = uow.connectors.get_connector(ctx.rec.name)
        if fresh is None:
            raise NotFoundError(f"Connector '{ctx.rec.name}' was deleted during sync.")
        next_cfg_json = fresh.config_json
        if approved_pins is not None and isinstance(ctx.adapter, PinnableConnectorAdapter):
            merged_cfg = ctx.adapter.apply_approved_pins(
                parse_json_object(fresh.config_json), approved_pins
            )
            next_cfg_json = validate_adapter_config(ctx.adapter, merged_cfg)
        updated = ConnectorRecord(
            connector_id=fresh.connector_id,
            name=fresh.name,
            adapter_type=fresh.adapter_type,
            ledger_authority=fresh.ledger_authority,
            target_binding_json=fresh.target_binding_json,
            config_json=next_cfg_json,
            auth_kind=fresh.auth_kind,
            inbound_mode=fresh.inbound_mode,
            call_policy_json=fresh.call_policy_json,
            status=fresh.status,
            created_at_ns=fresh.created_at_ns,
            updated_at_ns=ctx.now_ns,
            secret_ref=fresh.secret_ref,
            webhook_secret_ref=fresh.webhook_secret_ref,
            cached_actions_json=cached_actions_json,
            preset_id=fresh.preset_id,
            stream_cursor=fresh.stream_cursor,
            stream_cursor_updated_at_ns=fresh.stream_cursor_updated_at_ns,
        )
        uow.connectors.upsert_connector(updated)
        if ctx.audit is not None and approved_pins is not None:
            ctx.audit.record_in_uow(
                uow,
                AuditEventInput(
                    actor_id=ctx.actor_id,
                    action="connector.sync_approve",
                    resource=f"connector:{fresh.name}",
                    outcome="allowed",
                    reason_code="connector_pins_approved",
                    metadata={"pinned_count": len(approved_pins)},
                ),
                now_ns=ctx.now_ns,
            )
        uow.commit()


@dataclass(frozen=True, slots=True)
class ConnectorServiceHooks:
    """Optional hooks for testing, audit, pause, DNS, drivers, views, presets & transport."""

    audit: AuditService | None = None
    clock: Clock | None = None
    ids: IdGenerator | None = None
    dns_resolver: DnsResolver | None = None
    http_transport: httpx.AsyncBaseTransport | None = None
    pause_guard: PauseGuard | None = None
    policies: PolicyService | None = None
    presets: Sequence[ConnectorPresetManifest] = ()
    outbound_drivers: Mapping[str, OutboundDriver] | None = None
    inbound_drivers: Mapping[str, InboundDriver] | None = None
    view_drivers: Mapping[str, ViewDriver] | None = None
    repo: RepoStore | None = None
    config_provider: Callable[[], RuntimeConfig] | None = None
    budget_status_provider: Callable[[], object] | None = None
    authoritative_readiness_gate: AuthoritativeReadinessGate | None = None


def call_policy_from_record(rec: ConnectorRecord) -> ConnectorCallPolicyConfig:
    """Parse ConnectorCallPolicyConfig from ConnectorRecord.call_policy_json."""
    return parse_call_policy(parse_json_object(rec.call_policy_json))


def _parse_optional_mapping(payload: JsonMapping, field: str) -> JsonObject:
    raw = payload.get(field)
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise ValidationFailedError(f"Field '{field}' must be a JSON object.")
    return json_dict(raw)


_REGISTER_LEDGER_AUTHORITIES: Mapping[str, LedgerAuthority] = {
    "none": "none",
    "simulated": "simulated",
    "authoritative": "authoritative",
}
_REGISTER_AUTH_KINDS: Mapping[str, ConnectorAuthKind] = {
    "none": "none",
    "bearer": "bearer",
    "oauth2": "oauth2",
}
_REGISTER_INBOUND_MODES: Mapping[str, ConnectorInboundMode] = {
    "none": "none",
    "webhook": "webhook",
    "transport": "transport",
    "stream": "stream",
}


def _parse_register_enum[T](
    payload: JsonMapping,
    field: str,
    default: str,
    allowed: Mapping[str, T],
    hint: str = "",
) -> T:
    val = str(payload.get(field) or default).strip()
    if val not in allowed:
        raise ValidationFailedError(f"Invalid connector {field} '{val}'.", hint=hint)
    return allowed[val]


def parse_register_connector_payload(
    payload: JsonMapping,
    *,
    supports_pinning: Callable[[str, JsonMapping | None], bool],
) -> tuple[RegisterConnectorInput, bool]:
    """Validate Board connector registration JSON into (RegisterConnectorInput, auto_sync)."""
    name = str(payload.get("name") or "").strip()
    adapter_type = str(payload.get("adapter_type") or "").strip()
    if not name or not adapter_type:
        raise ValidationFailedError("Connector registration requires 'name' and 'adapter_type'.")
    ledge = _parse_register_enum(payload, "ledger_authority", "none", _REGISTER_LEDGER_AUTHORITIES)
    auth_kind = _parse_register_enum(
        payload,
        "auth_kind",
        "none",
        _REGISTER_AUTH_KINDS,
        hint="Use 'none', 'bearer', or 'oauth2' (store HMAC keys in a 'bearer' JSON secret).",
    )
    inbound_mode = _parse_register_enum(
        payload,
        "inbound_mode",
        "none",
        _REGISTER_INBOUND_MODES,
        hint="Use 'none', 'webhook', 'transport', or 'stream'.",
    )
    cfg_dict = _parse_optional_mapping(payload, "config")
    pol_dict = _parse_optional_mapping(payload, "call_policy")
    tb_dict = _parse_optional_mapping(payload, "target_binding")
    raw_preset = payload.get("preset_id")
    if raw_preset is not None and not isinstance(raw_preset, str):
        raise ValidationFailedError("Field 'preset_id' must be a string or null.")
    if "auto_sync" in payload:
        raw_auto = payload["auto_sync"]
        if not isinstance(raw_auto, bool):
            raise ValidationFailedError("Field 'auto_sync' must be a boolean.")
        auto_sync = raw_auto
    else:
        auto_sync = not supports_pinning(adapter_type, cfg_dict)
    _, override_gate, override_reason = _extract_override_fields(payload)
    req = RegisterConnectorInput(
        name=name,
        adapter_type=adapter_type,
        ledger_authority=ledge,
        target_binding=tb_dict,
        config=cfg_dict,
        auth_kind=auth_kind,
        inbound_mode=inbound_mode,
        secret_ref=str(payload["secret_ref"]) if payload.get("secret_ref") else None,
        webhook_secret_ref=(
            str(payload["webhook_secret_ref"]) if payload.get("webhook_secret_ref") else None
        ),
        call_policy=pol_dict,
        preset_id=raw_preset.strip() or None if isinstance(raw_preset, str) else None,
        override_readiness_gate=override_gate,
        override_reason=override_reason,
    )
    return req, auto_sync


__all__ = [
    "AuthoritativeReadinessGate",
    "AuthoritativeReadinessGateOptions",
    "ConnectorPatchDeps",
    "ConnectorRegisterDeps",
    "ConnectorServiceHooks",
    "ConnectorSyncContext",
    "DriftAuditDeps",
    "RegisterConnectorInput",
    "SyncResult",
    "call_policy_from_record",
    "parse_register_connector_payload",
    "persist_patched_connector",
    "persist_registered_connector",
    "pin_verify_ttl_seconds",
    "record_schema_drift_event",
    "run_connector_sync",
    "validate_connector_name",
]
