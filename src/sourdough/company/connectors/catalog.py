"""Connector adapter catalog introspection (JSON Schema, capabilities, OAuth & views)."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import asdict
from typing import Any

from pydantic import ValidationError

from sourdough.company.connectors.http_client import parse_call_policy
from sourdough.foundation.contracts.connector import ConnectorActionSpec, ConnectorAdapter
from sourdough.foundation.contracts.proxy import ActionDescriptor
from sourdough.foundation.contracts.state_models import (
    ConnectorAuthKind,
    ConnectorEnv,
    ConnectorInboundMode,
    ConnectorRecord,
    ConnectorStatus,
)
from sourdough.foundation.errors import ValidationFailedError


def describe_adapter_views(adapter: ConnectorAdapter) -> list[dict[str, str]]:
    """Serialize declared ADR-28 ConnectorViewSpecs for an adapter."""
    return [
        {
            "view_id": spec.view_id,
            "title": spec.title,
            "layout": spec.layout,
        }
        for spec in adapter.list_views()
    ]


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
                "oauth_config": (
                    {
                        "authorize_url": oauth.authorize_url,
                        "token_url": oauth.token_url,
                        "scopes": list(oauth.scopes),
                        "pkce_required": oauth.pkce_required,
                    }
                    if oauth is not None
                    else None
                ),
                "views": describe_adapter_views(adapter),
            }
        )
    return catalog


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
    }
)


def _patch_enum(
    payload: Mapping[str, Any], field: str, default: str, allowed: frozenset[str]
) -> str:
    if field not in payload:
        return default
    raw = payload[field]
    if not isinstance(raw, str) or raw.strip() not in allowed:
        raise ValidationFailedError(f"Invalid connector {field} '{raw}'.")
    return raw.strip()


def _patch_secret_ref(payload: Mapping[str, Any], field: str, default: str | None) -> str | None:
    if field not in payload:
        return default
    raw = payload[field]
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ValidationFailedError(f"Connector '{field}' must be a string or null.")
    return raw.strip() or None


def build_patched_connector_record(
    existing: ConnectorRecord,
    payload: Mapping[str, Any],
    *,
    adapter: ConnectorAdapter,
    now_ns: int,
) -> ConnectorRecord:
    """Validate and merge a partial connector patch into an updated ConnectorRecord."""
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
        payload, "inbound_mode", existing.inbound_mode, frozenset({"none", "webhook", "transport"})
    )
    status_raw = _patch_enum(payload, "status", existing.status, frozenset({"active", "disabled"}))
    raw_cfg = payload.get("config")
    if raw_cfg is not None and not isinstance(raw_cfg, Mapping):
        raise ValidationFailedError("Connector 'config' must be a JSON object.")
    merged_cfg = dict(raw_cfg) if raw_cfg is not None else json.loads(existing.config_json or "{}")
    raw_pol = payload.get("call_policy")
    if raw_pol is not None and not isinstance(raw_pol, Mapping):
        raise ValidationFailedError("Connector 'call_policy' must be a JSON object.")
    merged_pol = (
        dict(raw_pol) if raw_pol is not None else json.loads(existing.call_policy_json or "{}")
    )
    cfg_json = validate_adapter_config(adapter, merged_cfg)
    pol_json = parse_call_policy(merged_pol).model_dump_json()
    secret_ref = _patch_secret_ref(payload, "secret_ref", existing.secret_ref)
    wh_ref = _patch_secret_ref(payload, "webhook_secret_ref", existing.webhook_secret_ref)
    env: ConnectorEnv = (
        "sandbox" if env_raw == "sandbox" else ("test" if env_raw == "test" else "live")
    )
    auth: ConnectorAuthKind = (
        "none" if auth_raw == "none" else ("bearer" if auth_raw == "bearer" else "oauth2")
    )
    inb: ConnectorInboundMode = (
        "none" if in_raw == "none" else ("webhook" if in_raw == "webhook" else "transport")
    )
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
    )


def connector_list_descriptor() -> ActionDescriptor:
    """Canonical ActionDescriptor for the built-in connector.list discovery action."""
    return ActionDescriptor(
        name="connector.list",
        namespace="connector",
        summary="List registered external connectors and their environment/status.",
        input_schema={"type": "object"},
    )


def connector_action_descriptor(conn_name: str, spec: ConnectorActionSpec) -> ActionDescriptor:
    """Convert one ConnectorActionSpec into its gateway ActionDescriptor."""
    return ActionDescriptor(
        name=f"connector.{conn_name}.{spec.name}",
        namespace="connector",
        summary=spec.summary,
        input_schema=spec.input_schema,
        mutating=not spec.read_only_hint,
        supports_dry_run=not spec.read_only_hint,
    )


__all__ = [
    "build_patched_connector_record",
    "connector_action_descriptor",
    "connector_list_descriptor",
    "describe_adapter_catalog",
    "describe_adapter_views",
    "validate_adapter_config",
]
