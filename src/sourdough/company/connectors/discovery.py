"""Autonomous connector discovery (connector.list detail=true) & read-only connector.view."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import TypedDict, Unpack

from pydantic import BaseModel, ValidationError

from sourdough.company.connectors.app_views import (
    AppViewRegistry,
    app_view_list_to_dict,
    app_view_render_to_dict,
)
from sourdough.company.connectors.catalog import (
    connector_action_descriptor,
    connector_list_descriptor,
    connector_view_descriptor,
    describe_adapter_views,
    requires_explicit_read_only_for_record,
    resolve_effective_adapter,
    resolve_effective_effect_class,
    resolve_effective_read_only,
    view_list_descriptor,
    view_render_descriptor,
)
from sourdough.company.connectors.http_client import parse_call_policy
from sourdough.company.connectors.outbox import frame_untrusted_result
from sourdough.company.governance import ActionCandidate, PolicyService
from sourdough.company.handlers.common import paginate_items
from sourdough.foundation.contracts.connector import (
    MAX_AGENT_GUIDE_BYTES,
    ConnectorActionSpec,
    ConnectorAdapter,
    ConnectorCapabilityGuide,
    ConnectorPresetManifest,
    SelfDescribingConnectorAdapter,
)
from sourdough.foundation.contracts.connector_manifest import parse_target_binding
from sourdough.foundation.contracts.proxy import ActionCallRequest, ActionDescriptor
from sourdough.foundation.contracts.state_models import ConnectorRecord
from sourdough.foundation.errors import (
    PreconditionFailedError,
    SourdoughError,
    teaching_refusal,
)
from sourdough.foundation.json_codec import JsonMapping, JsonObject, parse_json_object
from sourdough.foundation.scrubbing import scrub_text, scrub_value

_ALLOWED_CONNECTOR_LIST_KEYS = frozenset({"name", "detail", "limit", "cursor"})
_DISCOVERY_INTROSPECTION_ERRORS = (
    SourdoughError,
    ValidationError,
    ValueError,
    TypeError,
    AttributeError,
    KeyError,
    RuntimeError,
)


class ConnectorListPayloadOptions(TypedDict, total=False):
    """Optional detail, visibility, filtering, and pagination args for connector.list."""

    detail: bool
    deps: ConnectorDiscoveryDeps | None
    visibility: Mapping[str, ConnectorVisibility] | None
    name: str | None
    limit: int | None
    cursor: str | None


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
        except _DISCOVERY_INTROSPECTION_ERRORS:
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


@dataclass(frozen=True, slots=True)
class ConnectorVisibility:
    """Per-connector authorized action names and connector.view visibility for non-Board actors."""

    allowed_actions: frozenset[str]
    can_view: bool


def build_connector_action_candidates(
    connectors: Sequence[ConnectorRecord],
    *,
    hydrate_actions: Callable[[ConnectorRecord], Sequence[ConnectorActionSpec]],
    adapters: Mapping[str, ConnectorAdapter] | None = None,
    app_views_enabled: bool = False,
) -> list[tuple[ActionDescriptor, str | None, JsonMapping]]:
    """Assemble (descriptor, resource, context) candidates for partial IAM evaluation."""
    items: list[tuple[ActionDescriptor, str | None, JsonMapping]] = [
        (connector_list_descriptor(), "connector:*", {})
    ]
    if app_views_enabled:
        items.append((view_list_descriptor(), "view:*", {}))
        items.append((view_render_descriptor(), None, {}))
    active = [rec for rec in connectors if rec.status == "active"]
    view_desc = connector_view_descriptor()
    if not active:
        items.append((view_desc, None, {}))
        return items
    for rec in active:
        res = f"connector:{rec.name}"
        view_ctx: JsonMapping = {
            "effect_class": "read",
            "ledger_authority": rec.ledger_authority,
        }
        items.append((view_desc, res, view_ctx))
        pol = parse_call_policy(parse_json_object(rec.call_policy_json))
        req_ro = requires_explicit_read_only_for_record(adapters, rec)
        for spec in hydrate_actions(rec):
            eff_class = resolve_effective_effect_class(
                spec, requires_explicit_read_only=req_ro, call_policy=pol
            )
            items.append(
                (
                    connector_action_descriptor(
                        rec.name,
                        spec,
                        requires_explicit_read_only=req_ro,
                        call_policy=pol,
                    ),
                    res,
                    {
                        "effect_class": eff_class,
                        "ledger_authority": rec.ledger_authority,
                        "connector_name": rec.name,
                    },
                )
            )
    return items


def filter_connectors_for_actor(
    connectors: Sequence[ConnectorRecord],
    *,
    actor_id: str,
    policies: PolicyService | None,
    hydrate_actions: Callable[[ConnectorRecord], Sequence[ConnectorActionSpec]],
    adapters: Mapping[str, ConnectorAdapter] | None = None,
) -> tuple[list[ConnectorRecord], dict[str, ConnectorVisibility] | None]:
    """Filter connectors for non-Board actors to those with >=1 authorized action or view."""
    if policies is None or policies.is_board_actor(actor_id):
        return list(connectors), None
    candidates: list[ActionCandidate] = []
    action_names_by_conn: dict[str, list[str]] = {}
    for rec in connectors:
        res = f"connector:{rec.name}"
        view_ctx = {
            "effect_class": "read",
            "ledger_authority": rec.ledger_authority,
            "connector_name": rec.name,
        }
        candidates.append(ActionCandidate(action="connector.view", resource=res, context=view_ctx))
        pol = parse_call_policy(parse_json_object(rec.call_policy_json))
        req_ro = requires_explicit_read_only_for_record(adapters, rec)
        names: list[str] = []
        for spec in hydrate_actions(rec):
            full = f"connector.{rec.name}.{spec.name}"
            eff_class = resolve_effective_effect_class(
                spec, requires_explicit_read_only=req_ro, call_policy=pol
            )
            names.append(full)
            candidates.append(
                ActionCandidate(
                    action=full,
                    resource=res,
                    context={
                        "effect_class": eff_class,
                        "ledger_authority": rec.ledger_authority,
                        "connector_name": rec.name,
                    },
                )
            )
        action_names_by_conn[rec.name] = names
    allowed = {
        (c.action, c.resource) for c in policies.filter_authorized_candidates(actor_id, candidates)
    }
    visible: list[ConnectorRecord] = []
    visibility: dict[str, ConnectorVisibility] = {}
    for rec in connectors:
        res = f"connector:{rec.name}"
        can_view = ("connector.view", res) in allowed
        allowed_acts = frozenset(
            name for name in action_names_by_conn[rec.name] if (name, res) in allowed
        )
        if can_view or allowed_acts:
            visible.append(rec)
            visibility[rec.name] = ConnectorVisibility(
                allowed_actions=allowed_acts, can_view=can_view
            )
    return visible, visibility


def _format_detail_entry_parts(
    rec: ConnectorRecord,
    deps: ConnectorDiscoveryDeps,
    *,
    visibility: ConnectorVisibility | None = None,
) -> tuple[JsonObject, list[JsonObject]]:
    raw_cfg = parse_json_object(rec.config_json)
    adapter = resolve_effective_adapter(deps.adapters, rec.adapter_type, raw_cfg)
    preset = next((p for p in deps.presets if rec.preset_id and p.preset_id == rec.preset_id), None)
    pol = parse_call_policy(parse_json_object(rec.call_policy_json))
    req_ro = requires_explicit_read_only_for_record(deps.adapters, rec)
    actions: list[JsonObject] = [
        {
            "action": f"connector.{rec.name}.{spec.name}",
            "name": spec.name,
            "summary": spec.summary,
            "read_only": resolve_effective_read_only(
                spec, requires_explicit_read_only=req_ro, call_policy=pol
            ),
            "effect_class": resolve_effective_effect_class(
                spec, requires_explicit_read_only=req_ro, call_policy=pol
            ),
            "input_schema": dict(spec.input_schema),
        }
        for spec in deps.hydrate_actions(rec)
        if visibility is None or f"connector.{rec.name}.{spec.name}" in visibility.allowed_actions
    ]
    views: list[dict[str, str]] = []
    if adapter is not None and (visibility is None or visibility.can_view):
        try:
            views = describe_adapter_views(adapter, deps.parse_config(rec, adapter))
        except _DISCOVERY_INTROSPECTION_ERRORS:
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
    entry: JsonObject = {
        "name": rec.name,
        "adapter_type": rec.adapter_type,
        "ledger_authority": rec.ledger_authority,
        "target_binding": parse_target_binding(rec.target_binding_json).model_dump(mode="json"),
        "status": rec.status,
        "preset_id": rec.preset_id,
        "inbound_mode": rec.inbound_mode,
        "action_prefix": f"connector.{rec.name}.*",
        "action_count": len(actions),
        "actions": actions,
        "views": views,
        "event_topics": _merge_event_topics(adapter, preset, inst_guide),
        "permission_presets": presets_out,
        "agent_guide": guide_text,
    }
    if guide_text:
        entry["guide_trust"] = "untrusted_external"
    return entry, actions


def _format_detail_entry(
    rec: ConnectorRecord,
    deps: ConnectorDiscoveryDeps,
    *,
    visibility: ConnectorVisibility | None = None,
) -> JsonObject:
    entry, _ = _format_detail_entry_parts(rec, deps, visibility=visibility)
    return entry


def _summary_action_count(
    rec: ConnectorRecord,
    deps: ConnectorDiscoveryDeps | None,
    vis: ConnectorVisibility | None,
) -> int:
    if vis is not None:
        return len(vis.allowed_actions)
    if deps is not None:
        return len(deps.hydrate_actions(rec))
    return 0


def _parse_connector_list_args(
    args: JsonMapping,
) -> tuple[str | None, bool, int | None, str | None]:
    unknown = sorted(set(args.keys()) - _ALLOWED_CONNECTOR_LIST_KEYS)
    if unknown:
        raise teaching_refusal(
            f"connector.list.{unknown[0]}",
            "strict schema constraint",
            "only name, detail, limit, or cursor",
        )
    raw_name = args.get("name")
    name: str | None = None
    if raw_name is not None:
        if not isinstance(raw_name, str) or not raw_name.strip():
            raise teaching_refusal("connector.list.name", "type constraint", "a non-empty string")
        name = raw_name.strip()
    raw_detail = args.get("detail", False)
    if not isinstance(raw_detail, bool):
        raise teaching_refusal("connector.list.detail", "type constraint", "a boolean")
    raw_limit = args.get("limit")
    limit: int | None = None
    if raw_limit is not None:
        if isinstance(raw_limit, bool) or not isinstance(raw_limit, int):
            raise teaching_refusal(
                "connector.list.limit", "type constraint", "an integer between 1 and 100"
            )
        limit = max(1, min(raw_limit, 100))
    raw_cursor = args.get("cursor")
    cursor: str | None = None
    if raw_cursor is not None:
        if not isinstance(raw_cursor, str):
            raise teaching_refusal("connector.list.cursor", "type constraint", "a cursor string")
        cursor = raw_cursor.strip() or None
    return name, raw_detail, limit, cursor


def _build_single_connector_detail_payload(
    filtered: Sequence[ConnectorRecord],
    deps: ConnectorDiscoveryDeps,
    *,
    visibility: Mapping[str, ConnectorVisibility] | None,
    limit: int | None,
    cursor: str | None,
) -> JsonObject:
    if not filtered:
        return {
            "connectors": [],
            "items": [],
            "total_count": 0,
            "has_more": False,
            "next_cursor": None,
        }
    empty_vis = ConnectorVisibility(allowed_actions=frozenset(), can_view=False)
    rec = filtered[0]
    vis = visibility.get(rec.name, empty_vis) if visibility is not None else None
    entry, all_actions = _format_detail_entry_parts(rec, deps, visibility=vis)
    paged_actions, next_cursor = paginate_items(all_actions, cursor=cursor, limit=limit)
    entry["actions"] = paged_actions
    entry["actions_total_count"] = len(all_actions)
    entry["actions_has_more"] = next_cursor is not None
    entry["actions_next_cursor"] = next_cursor
    return {
        "connectors": [entry],
        "items": paged_actions,
        "total_count": len(all_actions),
        "has_more": next_cursor is not None,
        "next_cursor": next_cursor,
    }


def build_connector_list_payload(
    connectors: Sequence[ConnectorRecord],
    **opts: Unpack[ConnectorListPayloadOptions],
) -> JsonObject:
    """Serialize connectors for connector.list with deterministic cursor pagination."""
    detail = opts.get("detail", False)
    deps = opts.get("deps")
    visibility = opts.get("visibility")
    name = opts.get("name")
    limit = opts.get("limit")
    cursor = opts.get("cursor")
    filtered = [c for c in connectors if name is None or c.name == name]
    empty_vis = ConnectorVisibility(allowed_actions=frozenset(), can_view=False)

    if detail and deps is not None and name is not None:
        return _build_single_connector_detail_payload(
            filtered, deps, visibility=visibility, limit=limit, cursor=cursor
        )

    page, next_cursor = paginate_items(filtered, cursor=cursor, limit=limit)
    if not detail or deps is None:
        entries: list[JsonObject] = [
            {
                "name": c.name,
                "adapter_type": c.adapter_type,
                "ledger_authority": c.ledger_authority,
                "target_binding": parse_target_binding(c.target_binding_json).model_dump(
                    mode="json"
                ),
                "status": c.status,
                "action_prefix": f"connector.{c.name}.*",
                "action_count": _summary_action_count(
                    c,
                    deps,
                    visibility.get(c.name, empty_vis) if visibility is not None else None,
                ),
            }
            for c in page
        ]
    else:
        entries = [
            _format_detail_entry(
                c,
                deps,
                visibility=visibility.get(c.name, empty_vis) if visibility is not None else None,
            )
            for c in page
        ]
    return {
        "connectors": entries,
        "items": entries,
        "total_count": len(filtered),
        "has_more": next_cursor is not None,
        "next_cursor": next_cursor,
    }


def invoke_connector_list_action(
    request: ActionCallRequest,
    *,
    connectors: Sequence[ConnectorRecord],
    policies: PolicyService | None,
    deps: ConnectorDiscoveryDeps,
) -> JsonObject:
    """Filter connectors by actor policy and serialize compact or detailed paginated payload."""
    name, detail, limit, cursor = _parse_connector_list_args(request.args)
    visible, visibility = filter_connectors_for_actor(
        connectors,
        actor_id=request.actor_id,
        policies=policies,
        hydrate_actions=deps.hydrate_actions,
        adapters=deps.adapters,
    )
    return build_connector_list_payload(
        visible,
        detail=detail,
        deps=deps,
        visibility=visibility,
        name=name,
        limit=limit,
        cursor=cursor,
    )


async def invoke_connector_view_action(
    request: ActionCallRequest,
    *,
    get_connector: Callable[[str], ConnectorRecord],
    fetch_view: Callable[..., Awaitable[JsonMapping]],
) -> JsonObject:
    """Validate connector.view arguments, enforce active status, fetch & frame untrusted output."""
    raw_name = request.args.get("connector_name")
    raw_view = request.args.get("view_id")
    if not isinstance(raw_name, str) or not raw_name.strip():
        raise teaching_refusal(
            "connector.view.connector_name", "required field constraint", "a non-empty string"
        )
    if not isinstance(raw_view, str) or not raw_view.strip():
        raise teaching_refusal(
            "connector.view.view_id", "required field constraint", "a non-empty string"
        )
    raw_params = request.args.get("params", {})
    if raw_params is None:
        raw_params = {}
    if not isinstance(raw_params, Mapping):
        raise teaching_refusal("connector.view.params", "type constraint", "a JSON object")
    raw_refresh = request.args.get("refresh", False)
    if not isinstance(raw_refresh, bool):
        raise teaching_refusal(
            "connector.view.refresh", "type constraint", "a boolean (true or false)"
        )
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
    return frame_untrusted_result(conn_name, payload)


async def invoke_app_view_action(
    request: ActionCallRequest, *, app_views: AppViewRegistry | None
) -> JsonMapping:
    """Dispatch built-in read-only view.list and view.render actions on Plane 1."""
    if app_views is None:
        raise PreconditionFailedError("Plane 1 AppViewRegistry is not configured.")
    if request.action == "view.list":
        return app_view_list_to_dict(app_views.list_views())
    raw_vid = request.args.get("view_id")
    if not isinstance(raw_vid, str) or not raw_vid.strip():
        raise teaching_refusal(
            "view.render.view_id", "required field constraint", "a non-empty string"
        )
    raw_refresh = request.args.get("refresh", False)
    if not isinstance(raw_refresh, bool):
        raise teaching_refusal(
            "view.render.refresh", "type constraint", "a boolean (true or false)"
        )
    rendered = await app_views.render_view(
        raw_vid.strip(), actor_id=request.actor_id, refresh=raw_refresh
    )
    payload = app_view_render_to_dict(rendered)
    ext_connectors = sorted(
        {b.connector for b in rendered.blocks if b.source_kind == "connector_view" and b.connector}
    )
    if ext_connectors:
        if len(ext_connectors) == 1:
            framed = frame_untrusted_result(ext_connectors[0], payload)
        else:
            framed = {
                "trust": "untrusted_external",
                "source": f"view:{rendered.id}",
                "truncated": False,
                "result": scrub_value(dict(payload)),
            }
        framed["sources"] = [f"connector:{name}" for name in ext_connectors]
        return framed
    return payload


__all__ = [
    "ConnectorDiscoveryDeps",
    "ConnectorListPayloadOptions",
    "ConnectorVisibility",
    "build_connector_action_candidates",
    "build_connector_list_payload",
    "connector_list_descriptor",
    "connector_view_descriptor",
    "filter_connectors_for_actor",
    "invoke_app_view_action",
    "invoke_connector_list_action",
    "invoke_connector_view_action",
]
