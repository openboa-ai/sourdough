"""Autonomous connector discovery (connector.list detail=true) & read-only connector.view."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel

from sourdough.company.connectors.catalog import (
    connector_list_descriptor,
    connector_view_descriptor,
    describe_adapter_views,
    resolve_effective_read_only,
)
from sourdough.company.connectors.http_client import parse_call_policy
from sourdough.company.connectors.outbox import (
    MAX_CONNECTOR_RESPONSE_BYTES,
    frame_untrusted_result,
)
from sourdough.foundation.contracts.connector import (
    MAX_AGENT_GUIDE_BYTES,
    ConnectorActionSpec,
    ConnectorAdapter,
    ConnectorCapabilityGuide,
    ConnectorPresetManifest,
    SelfDescribingConnectorAdapter,
)
from sourdough.foundation.contracts.proxy import ActionCallRequest
from sourdough.foundation.contracts.state_models import ConnectorRecord
from sourdough.foundation.errors import PreconditionFailedError, ValidationFailedError
from sourdough.foundation.scrubbing import scrub_text


@dataclass(frozen=True, slots=True)
class ConnectorDiscoveryDeps:
    """Read-only lookup collaborators for building detailed connector capability payloads."""

    adapters: Mapping[str, ConnectorAdapter]
    presets: Sequence[ConnectorPresetManifest]
    hydrate_actions: Callable[[ConnectorRecord], Sequence[ConnectorActionSpec]]
    parse_config: Callable[[ConnectorRecord, ConnectorAdapter], BaseModel]


def _truncate_utf8(text: str, max_bytes: int) -> str:
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    return raw[:max_bytes].decode("utf-8", errors="ignore")


def _extract_adapter_guide(
    rec: ConnectorRecord,
    adapter: ConnectorAdapter | None,
    parse_config: Callable[[ConnectorRecord, ConnectorAdapter], BaseModel],
) -> ConnectorCapabilityGuide:
    if adapter is None:
        return ConnectorCapabilityGuide()
    if isinstance(adapter, SelfDescribingConnectorAdapter):
        try:
            cfg = parse_config(rec, adapter)
            return adapter.describe_capabilities(cfg)
        except Exception:
            return ConnectorCapabilityGuide()
    return ConnectorCapabilityGuide()


def _merge_event_topics(
    adapter: ConnectorAdapter | None,
    preset: ConnectorPresetManifest | None,
    instance_guide: ConnectorCapabilityGuide,
) -> list[str]:
    topics: set[str] = set()
    if adapter is not None:
        topics.update(t.strip() for t in adapter.capabilities.event_topics if t.strip())
    if preset is not None:
        topics.update(t.strip() for t in preset.event_topics if t.strip())
    topics.update(t.strip() for t in instance_guide.event_topics if t.strip())
    return sorted(topics)


def _resolve_agent_guide(
    adapter: ConnectorAdapter | None,
    preset: ConnectorPresetManifest | None,
    instance_guide: ConnectorCapabilityGuide,
) -> str:
    candidates = [
        instance_guide.agent_guide,
        preset.agent_guide if preset is not None else "",
        adapter.capabilities.agent_guide if adapter is not None else "",
    ]
    chosen = next((c.strip() for c in candidates if c and c.strip()), "")
    if not chosen:
        return ""
    return _truncate_utf8(scrub_text(chosen), MAX_AGENT_GUIDE_BYTES)


def _format_detail_entry(rec: ConnectorRecord, deps: ConnectorDiscoveryDeps) -> dict[str, Any]:
    adapter = deps.adapters.get(rec.adapter_type)
    preset = next((p for p in deps.presets if rec.preset_id and p.preset_id == rec.preset_id), None)
    pol = parse_call_policy(json.loads(rec.call_policy_json or "{}"))
    req_ro = (
        bool(adapter.capabilities.requires_explicit_read_only_policy)
        if adapter is not None
        else True
    )
    actions = [
        {
            "action": f"connector.{rec.name}.{spec.name}",
            "name": spec.name,
            "summary": spec.summary,
            "read_only": resolve_effective_read_only(
                spec, requires_explicit_read_only=req_ro, call_policy=pol
            ),
            "input_schema": dict(spec.input_schema),
        }
        for spec in deps.hydrate_actions(rec)
    ]
    views: list[dict[str, str]] = []
    if adapter is not None:
        try:
            views = describe_adapter_views(adapter, deps.parse_config(rec, adapter))
        except Exception:
            views = describe_adapter_views(adapter)
    inst_guide = _extract_adapter_guide(rec, adapter, deps.parse_config)
    guide_text = _resolve_agent_guide(adapter, preset, inst_guide)
    presets_out = (
        [
            {
                "preset_id": pp.preset_id,
                "label": pp.label,
                "description": pp.description,
                "action_patterns": [pat.replace("{name}", rec.name) for pat in pp.action_patterns],
            }
            for pp in preset.permission_presets
        ]
        if preset is not None
        else []
    )
    entry: dict[str, Any] = {
        "name": rec.name,
        "adapter_type": rec.adapter_type,
        "environment": rec.environment,
        "status": rec.status,
        "preset_id": rec.preset_id,
        "inbound_mode": rec.inbound_mode,
        "actions": actions,
        "views": views,
        "event_topics": _merge_event_topics(adapter, preset, inst_guide),
        "permission_presets": presets_out,
        "agent_guide": guide_text,
    }
    if guide_text:
        entry["guide_trust"] = "untrusted_external"
    return entry


def build_connector_list_payload(
    connectors: Sequence[ConnectorRecord],
    *,
    detail: bool = False,
    deps: ConnectorDiscoveryDeps | None = None,
) -> dict[str, Any]:
    """Serialize connectors for connector.list (compact default or rich detail=True)."""
    if not detail or deps is None:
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
    return {"connectors": [_format_detail_entry(c, deps) for c in connectors]}


async def invoke_connector_view_action(
    request: ActionCallRequest,
    *,
    get_connector: Callable[[str], ConnectorRecord],
    fetch_view: Callable[..., Awaitable[Mapping[str, Any]]],
) -> dict[str, Any]:
    """Validate connector.view arguments, enforce active status, fetch & frame untrusted output."""
    raw_name = request.args.get("connector_name")
    raw_view = request.args.get("view_id")
    if not isinstance(raw_name, str) or not raw_name.strip():
        raise ValidationFailedError("connector.view requires non-empty string 'connector_name'.")
    if not isinstance(raw_view, str) or not raw_view.strip():
        raise ValidationFailedError("connector.view requires non-empty string 'view_id'.")
    raw_params = request.args.get("params", {})
    if raw_params is None:
        raw_params = {}
    if not isinstance(raw_params, Mapping):
        raise ValidationFailedError("connector.view 'params' must be a JSON object.")
    raw_refresh = request.args.get("refresh", False)
    if not isinstance(raw_refresh, bool):
        raise ValidationFailedError("connector.view 'refresh' must be a boolean.")
    conn_name = raw_name.strip()
    rec = get_connector(conn_name)
    if rec.status != "active":
        raise PreconditionFailedError(f"Connector '{conn_name}' is disabled.")
    payload = await fetch_view(
        conn_name,
        raw_view.strip(),
        params=dict(raw_params),
        refresh=raw_refresh,
    )
    return frame_untrusted_result(conn_name, payload, max_bytes=MAX_CONNECTOR_RESPONSE_BYTES)


__all__ = [
    "ConnectorDiscoveryDeps",
    "build_connector_list_payload",
    "connector_list_descriptor",
    "connector_view_descriptor",
    "invoke_connector_view_action",
]
