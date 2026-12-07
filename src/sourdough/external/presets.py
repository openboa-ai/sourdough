"""Prebuilt Connector Preset Catalog loader (Tier 1D external/, zero raw net imports)."""

from __future__ import annotations

import functools
import json
import pathlib
from typing import Any

from sourdough.foundation.contracts.connector import (
    ConnectorPresetManifest,
    CredentialFieldSpec,
    PermissionPresetSpec,
)

_PRESETS_PATH = pathlib.Path(__file__).with_name("presets_data.json")


def _parse_preset(raw: dict[str, Any]) -> ConnectorPresetManifest:
    auth_fields = tuple(
        CredentialFieldSpec(
            field_id=str(f["field_id"]),
            label=str(f["label"]),
            kind=f["kind"],
            required=bool(f.get("required", False)),
            description=str(f.get("description", "")),
            target=f.get("target", "secret_ref"),
            suggested_key=str(f.get("suggested_key", "")),
        )
        for f in raw.get("auth_fields", ())
    )
    perm_presets = tuple(
        PermissionPresetSpec(
            preset_id=str(p["preset_id"]),
            label=str(p["label"]),
            description=str(p.get("description", "")),
            action_patterns=tuple(str(a) for a in p.get("action_patterns", ())),
        )
        for p in raw.get("permission_presets", ())
    )
    return ConnectorPresetManifest(
        preset_id=str(raw["preset_id"]),
        adapter_type=str(raw["adapter_type"]),
        display_name=str(raw["display_name"]),
        category=str(raw["category"]),
        description=str(raw["description"]),
        default_environment=raw.get("default_environment", "sandbox"),
        default_auth_kind=raw.get("default_auth_kind", "none"),
        default_inbound_mode=raw.get("default_inbound_mode", "none"),
        default_config=dict(raw.get("default_config", {})),
        default_call_policy=dict(raw.get("default_call_policy", {})),
        auth_fields=auth_fields,
        permission_presets=perm_presets,
        default_views_hint=tuple(str(v) for v in raw.get("default_views_hint", ())),
    )


@functools.lru_cache(maxsize=1)
def discover_connector_presets() -> tuple[ConnectorPresetManifest, ...]:
    """Return built-in prebuilt connector presets for Board catalog discovery."""
    raw_list: list[dict[str, Any]] = json.loads(_PRESETS_PATH.read_text(encoding="utf-8"))
    return tuple(_parse_preset(item) for item in raw_list)


__all__ = ["discover_connector_presets"]
