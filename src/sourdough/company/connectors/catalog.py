"""Connector adapter/preset catalog introspection, action serialization & patching."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import asdict
from typing import Any

from pydantic import BaseModel, ValidationError

from sourdough.company.connectors.http_client import (
    ConnectorCallPolicyConfig,
    parse_call_policy,
)
from sourdough.company.connectors.oauth_tokens import oauth_config_to_dict
from sourdough.foundation.contracts.connector import (
    ConnectorActionSpec,
    ConnectorAdapter,
    ConnectorPresetManifest,
    PinnableConnectorAdapter,
    StaticActionAdapter,
)
from sourdough.foundation.contracts.proxy import ActionDescriptor
from sourdough.foundation.contracts.state_models import (
    ConnectorAuthKind,
    ConnectorEnv,
    ConnectorInboundMode,
    ConnectorRecord,
    ConnectorStatus,
)
from sourdough.foundation.errors import ValidationFailedError


def describe_adapter_views(
    adapter: ConnectorAdapter, config: BaseModel | None = None
) -> list[dict[str, str]]:
    """Serialize declared ADR-28 ConnectorViewSpecs for an adapter (instance-aware)."""
    try:
        specs = adapter.list_views(config)
    except TypeError:
        specs = adapter.list_views()
    return [{"view_id": spec.view_id, "title": spec.title, "layout": spec.layout} for spec in specs]


def describe_adapter_catalog(adapters: Mapping[str, ConnectorAdapter]) -> list[dict[str, Any]]:
    """Return sorted discovery metadata for every installed ConnectorAdapter (ADR-34)."""
    catalog: list[dict[str, Any]] = []
    for adapter_type in sorted(adapters):
        adapter = adapters[adapter_type]
        oauth = adapter.oauth_config()
        catalog.append(
            {
                "adapter_type": adapter.adapter_type,
                "capabilities": asdict(adapter.capabilities),
                "config_schema": adapter.config_schema().model_json_schema(),
                "oauth_config": oauth_config_to_dict(oauth),
                "views": describe_adapter_views(adapter),
            }
        )
    return catalog


def describe_preset_catalog(presets: Sequence[ConnectorPresetManifest]) -> list[dict[str, Any]]:
    """Serialize static prebuilt ConnectorPresetManifests for Board Connect UI."""
    return [
        {
            "preset_id": p.preset_id,
            "adapter_type": p.adapter_type,
            "display_name": p.display_name,
            "category": p.category,
            "description": p.description,
            "default_environment": p.default_environment,
            "default_auth_kind": p.default_auth_kind,
            "default_inbound_mode": p.default_inbound_mode,
            "default_config": dict(p.default_config),
            "default_call_policy": dict(p.default_call_policy),
            "auth_fields": [asdict(f) for f in p.auth_fields],
            "permission_presets": [
                {
                    "preset_id": pp.preset_id,
                    "label": pp.label,
                    "description": pp.description,
                    "action_patterns": list(pp.action_patterns),
                }
                for pp in p.permission_presets
            ],
            "default_views_hint": list(p.default_views_hint),
            "event_topics": list(p.event_topics),
            "agent_guide": p.agent_guide,
        }
        for p in presets
    ]


def serialize_action_specs(specs: Sequence[ConnectorActionSpec]) -> str:
    """Serialize verified ConnectorActionSpecs for durable restart hydration (mig 0006)."""
    return json.dumps(
        [
            {
                "name": s.name,
                "summary": s.summary,
                "input_schema": dict(s.input_schema),
                "read_only_hint": s.read_only_hint,
                "destructive_hint": s.destructive_hint,
                "idempotent_hint": s.idempotent_hint,
            }
            for s in specs
        ],
        sort_keys=True,
    )


def deserialize_action_specs(raw_json: str | None) -> list[ConnectorActionSpec]:
    """Hydrate persisted ConnectorActionSpecs from ConnectorRecord.cached_actions_json."""
    if not raw_json:
        return []
    try:
        items: Any = json.loads(raw_json)
    except json.JSONDecodeError:
        return []
    if not isinstance(items, list):
        return []
    specs: list[ConnectorActionSpec] = []
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("name"), str):
            continue
        schema = item.get("input_schema")
        specs.append(
            ConnectorActionSpec(
                name=item["name"],
                summary=str(item.get("summary", "")),
                input_schema=schema if isinstance(schema, Mapping) else {"type": "object"},
                read_only_hint=bool(item.get("read_only_hint", False)),
                destructive_hint=bool(item.get("destructive_hint", True)),
                idempotent_hint=bool(item.get("idempotent_hint", False)),
            )
        )
    return specs


def resolve_effective_read_only(
    spec: ConnectorActionSpec,
    *,
    requires_explicit_read_only: bool = False,
    call_policy: ConnectorCallPolicyConfig | None,
) -> bool:
    """Resolve OS-owned read-only classification; fail closed when explicit policy is required."""
    if call_policy is not None:
        override = call_policy.action_policies.get(spec.name)
        if override is not None:
            if override.outbox_required is True:
                return False
            if override.read_only is not None:
                return bool(override.read_only)
            if override.outbox_required is False:
                return True
    if requires_explicit_read_only:
        return False
    return bool(spec.read_only_hint)


def validate_adapter_config(adapter: ConnectorAdapter, raw_config: Mapping[str, Any]) -> str:
    """Validate connector config against adapter Pydantic schema, returning canonical JSON."""
    try:
        validated = adapter.config_schema().model_validate(dict(raw_config))
    except ValidationError as exc:
        raise ValidationFailedError(f"Invalid connector config: {exc}") from exc
    return validated.model_dump_json()


_ALLOWED_PATCH_KEYS = frozenset(
    {
        "environment",
        "auth_kind",
        "inbound_mode",
        "status",
        "config",
        "call_policy",
        "secret_ref",
        "webhook_secret_ref",
        "preset_id",
    }
)


def _deep_merge_mapping(base: Mapping[str, Any], patch: Mapping[str, Any]) -> dict[str, Any]:
    """Recursively merge partial mapping patches; an explicit empty dict clears that sub-map."""
    merged: dict[str, Any] = dict(base)
    for key, patch_val in patch.items():
        base_val = merged.get(key)
        if isinstance(base_val, Mapping) and isinstance(patch_val, Mapping):
            merged[key] = {} if not patch_val else _deep_merge_mapping(base_val, patch_val)
        else:
            merged[key] = patch_val
    return merged


def _patch_enum(
    payload: Mapping[str, Any], field: str, default: str, allowed: frozenset[str]
) -> str:
    if field not in payload:
        return default
    raw = payload[field]
    if not isinstance(raw, str) or raw.strip() not in allowed:
        raise ValidationFailedError(f"Invalid connector {field} '{raw}'.")
    return raw.strip()


def _patch_optional_str(payload: Mapping[str, Any], field: str, default: str | None) -> str | None:
    if field not in payload:
        return default
    raw = payload[field]
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ValidationFailedError(f"Connector '{field}' must be a string or null.")
    return raw.strip() or None


def reconcile_cached_actions_on_config_change(
    existing_cached: str,
    adapter: ConnectorAdapter,
    merged_cfg: Mapping[str, Any],
) -> str:
    """Keep cached_actions_json aligned whenever config changes outbound actions or pins."""
    if isinstance(adapter, StaticActionAdapter):
        validated = adapter.config_schema().model_validate(dict(merged_cfg))
        return serialize_action_specs(adapter.static_actions(validated))
    if isinstance(adapter, PinnableConnectorAdapter):
        pinned = adapter.extract_pinned_hashes(merged_cfg)
        specs = [s for s in deserialize_action_specs(existing_cached) if s.name in pinned]
        return serialize_action_specs(specs)
    return existing_cached


def build_patched_connector_record(
    existing: ConnectorRecord,
    payload: Mapping[str, Any],
    *,
    adapter: ConnectorAdapter,
    now_ns: int,
) -> ConnectorRecord:
    """Validate and deep-merge a partial connector patch into an updated ConnectorRecord."""
    unknown = sorted(set(payload.keys()) - _ALLOWED_PATCH_KEYS)
    if unknown:
        raise ValidationFailedError(
            f"Unknown connector patch field(s): {', '.join(unknown)}.",
            hint=f"Allowed fields: {', '.join(sorted(_ALLOWED_PATCH_KEYS))}.",
        )
    env_raw = _patch_enum(
        payload, "environment", existing.environment, frozenset({"sandbox", "test", "live"})
    )
    auth_raw = _patch_enum(
        payload, "auth_kind", existing.auth_kind, frozenset({"none", "bearer", "oauth2"})
    )
    in_raw = _patch_enum(
        payload,
        "inbound_mode",
        existing.inbound_mode,
        frozenset({"none", "webhook", "transport", "stream"}),
    )
    status_raw = _patch_enum(payload, "status", existing.status, frozenset({"active", "disabled"}))
    raw_cfg = payload.get("config")
    if raw_cfg is not None and not isinstance(raw_cfg, Mapping):
        raise ValidationFailedError("Connector 'config' must be a JSON object.")
    existing_cfg = json.loads(existing.config_json or "{}")
    merged_cfg = (
        _deep_merge_mapping(existing_cfg, raw_cfg) if raw_cfg is not None else dict(existing_cfg)
    )
    raw_pol = payload.get("call_policy")
    if raw_pol is not None and not isinstance(raw_pol, Mapping):
        raise ValidationFailedError("Connector 'call_policy' must be a JSON object.")
    existing_pol = json.loads(existing.call_policy_json or "{}")
    merged_pol = (
        _deep_merge_mapping(existing_pol, raw_pol) if raw_pol is not None else dict(existing_pol)
    )
    cfg_json = validate_adapter_config(adapter, merged_cfg)
    pol_json = parse_call_policy(merged_pol).model_dump_json()
    next_cached_actions = (
        reconcile_cached_actions_on_config_change(
            existing.cached_actions_json, adapter, json.loads(cfg_json)
        )
        if raw_cfg is not None
        else existing.cached_actions_json
    )
    secret_ref = _patch_optional_str(payload, "secret_ref", existing.secret_ref)
    wh_ref = _patch_optional_str(payload, "webhook_secret_ref", existing.webhook_secret_ref)
    preset_id = _patch_optional_str(payload, "preset_id", existing.preset_id)
    env: ConnectorEnv = env_raw  # type: ignore[assignment]
    auth: ConnectorAuthKind = auth_raw  # type: ignore[assignment]
    inb: ConnectorInboundMode = in_raw  # type: ignore[assignment]
    st: ConnectorStatus = "disabled" if status_raw == "disabled" else "active"
    return ConnectorRecord(
        connector_id=existing.connector_id,
        name=existing.name,
        adapter_type=existing.adapter_type,
        environment=env,
        config_json=cfg_json,
        auth_kind=auth,
        inbound_mode=inb,
        call_policy_json=pol_json,
        status=st,
        created_at_ns=existing.created_at_ns,
        updated_at_ns=now_ns,
        secret_ref=secret_ref,
        webhook_secret_ref=wh_ref,
        cached_actions_json=next_cached_actions,
        preset_id=preset_id,
        stream_cursor=existing.stream_cursor,
        stream_cursor_updated_at_ns=existing.stream_cursor_updated_at_ns,
    )


def connector_list_descriptor() -> ActionDescriptor:
    """Canonical ActionDescriptor for the built-in connector.list discovery action."""
    return ActionDescriptor(
        name="connector.list",
        namespace="connector",
        summary=(
            "List registered external connectors; pass detail=true for actions, views, "
            "event_topics, permission_presets, and scrubbed agent_guide."
        ),
        input_schema={
            "type": "object",
            "properties": {"detail": {"type": "boolean", "default": False}},
            "additionalProperties": False,
        },
    )


def connector_view_descriptor() -> ActionDescriptor:
    """Canonical ActionDescriptor for read-only connector.view (REQ-CW2-01)."""
    return ActionDescriptor(
        name="connector.view",
        namespace="connector",
        summary="Read a cached read-only view declared by a registered external connector.",
        input_schema={
            "type": "object",
            "properties": {
                "connector_name": {"type": "string", "minLength": 1},
                "view_id": {"type": "string", "minLength": 1},
                "params": {"type": "object", "default": {}},
                "refresh": {"type": "boolean", "default": False},
            },
            "required": ["connector_name", "view_id"],
            "additionalProperties": False,
        },
        mutating=False,
        supports_dry_run=False,
    )


def connector_action_descriptor(
    conn_name: str,
    spec: ConnectorActionSpec,
    *,
    requires_explicit_read_only: bool = False,
    call_policy: ConnectorCallPolicyConfig | None = None,
) -> ActionDescriptor:
    """Convert one ConnectorActionSpec into its gateway ActionDescriptor."""
    ro = resolve_effective_read_only(
        spec,
        requires_explicit_read_only=requires_explicit_read_only,
        call_policy=call_policy,
    )
    return ActionDescriptor(
        name=f"connector.{conn_name}.{spec.name}",
        namespace="connector",
        summary=spec.summary,
        input_schema=spec.input_schema,
        mutating=not ro,
        supports_dry_run=not ro,
    )


def format_connector_list_payload(connectors: Sequence[ConnectorRecord]) -> dict[str, Any]:
    """Serialize active/disabled connectors for the built-in connector.list action."""
    return {
        "connectors": [
            {
                "name": c.name,
                "adapter_type": c.adapter_type,
                "environment": c.environment,
                "status": c.status,
            }
            for c in connectors
        ]
    }


def _requires_explicit_ro(
    adapters: Mapping[str, ConnectorAdapter] | None, adapter_type: str
) -> bool:
    if adapters is None:
        return False
    adapter = adapters.get(adapter_type)
    if adapter is None:
        return True
    return bool(adapter.capabilities.requires_explicit_read_only_policy)


def resolve_connector_action_spec(
    connectors: Sequence[ConnectorRecord],
    *,
    hydrate_actions: Any,
    action: str,
    adapters: Mapping[str, ConnectorAdapter] | None = None,
    args: Mapping[str, Any] | None = None,
) -> tuple[ActionDescriptor, str, Mapping[str, Any]] | None:
    """Resolve connector.list, connector.view, or connector.<name>.<action>."""
    if action == "connector.list":
        return connector_list_descriptor(), "connector:*", {}
    if action == "connector.view":
        raw_name = args.get("connector_name") if isinstance(args, Mapping) else None
        if isinstance(raw_name, str) and raw_name.strip():
            cname = raw_name.strip()
            rec = next((c for c in connectors if c.name == cname), None)
            ctx: Mapping[str, Any] = {"env": rec.environment} if rec is not None else {}
            return connector_view_descriptor(), f"connector:{cname}", ctx
        return connector_view_descriptor(), "connector:*", {}
    if not action.startswith("connector."):
        return None
    parts = action.split(".", 2)
    if len(parts) != 3:
        return None
    _, conn_name, act_name = parts
    rec = next((c for c in connectors if c.name == conn_name and c.status == "active"), None)
    if rec is None:
        return None
    spec = next((s for s in hydrate_actions(rec) if s.name == act_name), None)
    if spec is None:
        return None
    pol = parse_call_policy(json.loads(rec.call_policy_json or "{}"))
    return (
        connector_action_descriptor(
            rec.name,
            spec,
            requires_explicit_read_only=_requires_explicit_ro(adapters, rec.adapter_type),
            call_policy=pol,
        ),
        f"connector:{rec.name}",
        {"env": rec.environment},
    )


def build_all_connector_descriptors(
    connectors: Sequence[ConnectorRecord],
    *,
    hydrate_actions: Any,
    adapters: Mapping[str, ConnectorAdapter] | None = None,
) -> list[ActionDescriptor]:
    """Assemble full ActionDescriptor catalog across all active connectors."""
    descs: list[ActionDescriptor] = [connector_list_descriptor(), connector_view_descriptor()]
    for rec in connectors:
        if rec.status != "active":
            continue
        pol = parse_call_policy(json.loads(rec.call_policy_json or "{}"))
        req_ro = _requires_explicit_ro(adapters, rec.adapter_type)
        descs.extend(
            connector_action_descriptor(
                rec.name,
                spec,
                requires_explicit_read_only=req_ro,
                call_policy=pol,
            )
            for spec in hydrate_actions(rec)
        )
    return descs


__all__ = [
    "build_all_connector_descriptors",
    "build_patched_connector_record",
    "connector_action_descriptor",
    "connector_list_descriptor",
    "connector_view_descriptor",
    "describe_adapter_catalog",
    "describe_adapter_views",
    "describe_preset_catalog",
    "deserialize_action_specs",
    "format_connector_list_payload",
    "reconcile_cached_actions_on_config_change",
    "resolve_connector_action_spec",
    "resolve_effective_read_only",
    "serialize_action_specs",
    "validate_adapter_config",
]
