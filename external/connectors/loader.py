"""Declarative connector manifest auto-discovery loader for external/connectors/*/manifest.json."""

from __future__ import annotations

import functools
import json
import pathlib
from collections.abc import Sequence
from typing import Any

from sourdough.foundation.contracts.connector import ConnectorAdapter, ConnectorPresetManifest
from sourdough.foundation.contracts.connector_manifest import parse_connector_preset_manifest

_CONNECTORS_DIR = pathlib.Path(__file__).resolve().parent


@functools.lru_cache(maxsize=1)
def discover_declarative_presets() -> tuple[ConnectorPresetManifest, ...]:
    """Scan external/connectors/*/manifest.json and return deterministically sorted manifests."""
    loaded: list[tuple[int, str, ConnectorPresetManifest]] = []
    for manifest_path in sorted(_CONNECTORS_DIR.glob("*/manifest.json")):
        raw: dict[str, Any] = json.loads(manifest_path.read_text(encoding="utf-8"))
        order, manifest = parse_connector_preset_manifest(raw)
        loaded.append((order, manifest.preset_id, manifest))
    loaded.sort(key=lambda item: (item[0], item[1]))
    return tuple(item[2] for item in loaded)


class DeclarativeManifestsPlugin:
    """ConnectorPlugin exporting every declarative manifest under external/connectors/."""

    plugin_api_version = 1

    def get_adapters(self) -> Sequence[ConnectorAdapter]:
        return ()

    def get_presets(self) -> Sequence[ConnectorPresetManifest]:
        return discover_declarative_presets()


__all__ = ["DeclarativeManifestsPlugin", "discover_declarative_presets"]
