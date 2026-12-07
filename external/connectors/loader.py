"""Declarative connector manifest auto-discovery loader for external/connectors/*/manifest.json."""

from __future__ import annotations

import functools
import json
import pathlib
from collections.abc import Sequence
from typing import Any

from sourdough.foundation.contracts.connector import (
    ConnectorAdapter,
    ConnectorPresetManifest,
    CredentialFieldSpec,
    PermissionPresetSpec,
)

_CONNECTORS_DIR = pathlib.Path(__file__).resolve().parent


def _parse_manifest(raw: dict[str, Any]) -> tuple[int, ConnectorPresetManifest]:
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
    sort_order = int(raw.get("sort_order", 100))
    manifest = ConnectorPresetManifest(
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
    return sort_order, manifest


@functools.lru_cache(maxsize=1)
def discover_declarative_presets() -> tuple[ConnectorPresetManifest, ...]:
    """Scan external/connectors/*/manifest.json and return deterministically sorted manifests."""
    loaded: list[tuple[int, str, ConnectorPresetManifest]] = []
    for manifest_path in sorted(_CONNECTORS_DIR.glob("*/manifest.json")):
        raw: dict[str, Any] = json.loads(manifest_path.read_text(encoding="utf-8"))
        order, manifest = _parse_manifest(raw)
        loaded.append((order, manifest.preset_id, manifest))
    loaded.sort(key=lambda item: (item[0], item[1]))
    return tuple(item[2] for item in loaded)


class DeclarativeManifestsPlugin:
    """ConnectorPlugin exporting every declarative manifest under external/connectors/."""

    def get_adapters(self) -> Sequence[ConnectorAdapter]:
        return ()

    def get_presets(self) -> Sequence[ConnectorPresetManifest]:
        return discover_declarative_presets()


__all__ = ["DeclarativeManifestsPlugin", "discover_declarative_presets"]
