"""Entry-point loader for installed external connector drivers and declarative manifests."""

from __future__ import annotations

from importlib.metadata import entry_points

from sourdough.foundation.contracts.connector import (
    ConnectorAdapter,
    ConnectorPlugin,
    ConnectorPresetManifest,
)
from sourdough.foundation.telemetry import get_logger

CONNECTOR_ENTRY_POINT_GROUP = "sourdough.connectors"
_log = get_logger("sourdough.connectors.plugins")


def _materialize_plugin(loaded: object) -> object:
    if isinstance(loaded, type):
        return loaded()
    if callable(loaded) and not isinstance(loaded, (ConnectorPlugin, ConnectorAdapter)):
        return loaded()
    return loaded


def load_connector_plugins(
    group: str = CONNECTOR_ENTRY_POINT_GROUP,
) -> tuple[dict[str, ConnectorAdapter], tuple[ConnectorPresetManifest, ...]]:
    """Discover all installed connector adapters and preset manifests via entry_points."""
    adapters: dict[str, ConnectorAdapter] = {}
    presets_by_id: dict[str, ConnectorPresetManifest] = {}
    preset_order: list[str] = []

    for ep in sorted(entry_points(group=group), key=lambda item: item.name):
        instance = _materialize_plugin(ep.load())
        if isinstance(instance, ConnectorPlugin):
            for adapter in instance.get_adapters():
                adapters[adapter.adapter_type] = adapter
            for preset in instance.get_presets():
                if preset.preset_id not in presets_by_id:
                    preset_order.append(preset.preset_id)
                presets_by_id[preset.preset_id] = preset
            continue
        if isinstance(instance, ConnectorAdapter):
            adapters[instance.adapter_type] = instance
            continue
        _log.warning(
            "connector_plugin_ignored",
            entry_point=ep.name,
            plugin_type=type(instance).__name__,
        )

    presets = tuple(presets_by_id[pid] for pid in preset_order)
    return adapters, presets


__all__ = [
    "CONNECTOR_ENTRY_POINT_GROUP",
    "load_connector_plugins",
]
