"""2-Tier fault-isolated connector plugin loader (Tier A entry_points & Tier B manifests)."""

from __future__ import annotations

import json
import os
import pathlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from importlib.metadata import entry_points
from typing import Any

from sourdough.foundation.contracts.connector import (
    ConnectorAdapter,
    ConnectorPlugin,
    ConnectorPresetManifest,
)
from sourdough.foundation.contracts.connector_manifest import (
    MAX_CONNECTOR_MANIFEST_BYTES,
    SUPPORTED_PLUGIN_API_VERSION,
    PluginLoadIssue,
    parse_connector_preset_manifest,
)
from sourdough.foundation.telemetry import get_logger

CONNECTOR_ENTRY_POINT_GROUP = "sourdough.connectors"
MANIFEST_DIRS_ENV = "SOURDOUGH_CONNECTOR_MANIFESTS_DIRS"
_log = get_logger("sourdough.connectors.plugins")


@dataclass(frozen=True, slots=True)
class LoadedConnectorPlugins:
    """Result of Tier-A (entry_points) + Tier-B (drop-in manifest dirs) connector discovery."""

    adapters: dict[str, ConnectorAdapter]
    presets: tuple[ConnectorPresetManifest, ...]
    issues: tuple[PluginLoadIssue, ...] = ()


def resolve_manifest_dirs(
    data_dir: pathlib.Path | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> tuple[pathlib.Path, ...]:
    """Resolve Tier-B manifest scan directories from env + `<data_dir>/plugins/connectors`."""
    env = os.environ if environ is None else environ
    dirs: list[pathlib.Path] = []
    seen: set[str] = set()
    raw_env = (env.get(MANIFEST_DIRS_ENV) or "").strip()
    for part in raw_env.split(os.pathsep):
        cleaned = part.strip()
        if not cleaned:
            continue
        p = pathlib.Path(cleaned).expanduser()
        key = str(p)
        if key not in seen:
            seen.add(key)
            dirs.append(p)
    if data_dir is not None:
        default_dir = data_dir / "plugins" / "connectors"
        key = str(default_dir)
        if key not in seen:
            seen.add(key)
            dirs.append(default_dir)
    return tuple(dirs)


def _materialize_plugin(loaded: object) -> object:
    if isinstance(loaded, type):
        return loaded()
    if callable(loaded) and not isinstance(loaded, (ConnectorPlugin, ConnectorAdapter)):
        return loaded()
    return loaded


def _register_adapter(
    adapters: dict[str, ConnectorAdapter],
    adapter: ConnectorAdapter,
    *,
    source: str,
    issues: list[PluginLoadIssue],
) -> None:
    atype = adapter.adapter_type
    if atype in adapters:
        issues.append(
            PluginLoadIssue(
                source=source,
                name=atype,
                error=f"Duplicate adapter_type '{atype}' ignored (fail-closed).",
            )
        )
        _log.warning("connector_adapter_duplicate_rejected", source=source, adapter_type=atype)
        return
    adapters[atype] = adapter


def _register_preset(
    presets_by_id: dict[str, ConnectorPresetManifest],
    preset_order: list[str],
    preset: ConnectorPresetManifest,
    *,
    source: str,
    issues: list[PluginLoadIssue],
) -> None:
    pid = preset.preset_id
    if pid in presets_by_id:
        issues.append(
            PluginLoadIssue(
                source=source,
                name=pid,
                error=f"Duplicate preset_id '{pid}' ignored (fail-closed).",
            )
        )
        _log.warning("connector_preset_duplicate_rejected", source=source, preset_id=pid)
        return
    preset_order.append(pid)
    presets_by_id[pid] = preset


def _load_tier_a_entry_points(
    group: str,
    *,
    adapters: dict[str, ConnectorAdapter],
    presets_by_id: dict[str, ConnectorPresetManifest],
    preset_order: list[str],
    issues: list[PluginLoadIssue],
) -> None:
    for ep in sorted(entry_points(group=group), key=lambda item: item.name):
        source = f"entry_point:{ep.name}"
        try:
            instance = _materialize_plugin(ep.load())
        except Exception as exc:
            issues.append(PluginLoadIssue(source=source, name=ep.name, error=str(exc)))
            _log.warning("connector_plugin_load_failed", entry_point=ep.name, error=str(exc))
            continue

        api_ver = getattr(instance, "plugin_api_version", SUPPORTED_PLUGIN_API_VERSION)
        if api_ver != SUPPORTED_PLUGIN_API_VERSION:
            err = (
                f"Unsupported plugin_api_version={api_ver} "
                f"(expected {SUPPORTED_PLUGIN_API_VERSION})."
            )
            issues.append(PluginLoadIssue(source=source, name=ep.name, error=err))
            _log.warning("connector_plugin_version_mismatch", entry_point=ep.name, version=api_ver)
            continue

        if isinstance(instance, ConnectorPlugin):
            try:
                plugin_adapters = tuple(instance.get_adapters())
                plugin_presets = tuple(instance.get_presets())
            except Exception as exc:
                issues.append(PluginLoadIssue(source=source, name=ep.name, error=str(exc)))
                _log.warning("connector_plugin_init_failed", entry_point=ep.name, error=str(exc))
                continue
            for adapter in plugin_adapters:
                _register_adapter(adapters, adapter, source=source, issues=issues)
            for preset in plugin_presets:
                _register_preset(presets_by_id, preset_order, preset, source=source, issues=issues)
            continue
        if isinstance(instance, ConnectorAdapter):
            _register_adapter(adapters, instance, source=source, issues=issues)
            continue
        issues.append(
            PluginLoadIssue(
                source=source,
                name=ep.name,
                error=f"Unsupported plugin object type '{type(instance).__name__}'.",
            )
        )
        _log.warning(
            "connector_plugin_ignored",
            entry_point=ep.name,
            plugin_type=type(instance).__name__,
        )


def _read_bounded_manifest(root: pathlib.Path, manifest_path: pathlib.Path) -> dict[str, Any]:
    if manifest_path.is_symlink() or manifest_path.parent.is_symlink():
        raise ValueError("Symlink manifests are forbidden in Tier-B drop-in directories.")
    resolved_root = root.resolve()
    resolved_file = manifest_path.resolve()
    if not resolved_file.is_relative_to(resolved_root):
        raise ValueError("Manifest path escapes configured drop-in root directory.")
    stat = manifest_path.stat()
    if stat.st_size > MAX_CONNECTOR_MANIFEST_BYTES:
        raise ValueError(
            f"Manifest exceeds max size ({stat.st_size} > {MAX_CONNECTOR_MANIFEST_BYTES} bytes)."
        )
    parsed = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(parsed, dict):
        raise TypeError("Manifest root must be a JSON object.")
    return parsed


def _load_tier_b_manifest_dirs(
    manifest_dirs: Sequence[pathlib.Path],
    *,
    adapters: dict[str, ConnectorAdapter],
    presets_by_id: dict[str, ConnectorPresetManifest],
    preset_order: list[str],
    issues: list[PluginLoadIssue],
) -> None:
    pending: list[tuple[int, str, str, ConnectorPresetManifest]] = []
    for root in manifest_dirs:
        if not root.exists():
            continue
        if root.is_symlink() or not root.is_dir():
            issues.append(
                PluginLoadIssue(
                    source=f"manifest_dir:{root}",
                    name=root.name or str(root),
                    error="Drop-in manifest root must be a non-symlink directory.",
                )
            )
            continue
        for child in sorted(root.iterdir(), key=lambda p: p.name):
            manifest_path = child / "manifest.json"
            if not (child.is_dir() or child.is_symlink()):
                continue
            if not manifest_path.exists() and not manifest_path.is_symlink():
                continue
            source = f"manifest:{manifest_path}"
            try:
                raw = _read_bounded_manifest(root, manifest_path)
                order, manifest = parse_connector_preset_manifest(raw)
            except Exception as exc:
                issues.append(PluginLoadIssue(source=source, name=child.name, error=str(exc)))
                _log.warning(
                    "connector_manifest_load_failed", path=str(manifest_path), error=str(exc)
                )
                continue
            if manifest.adapter_type not in adapters:
                err = (
                    f"Manifest preset '{manifest.preset_id}' references uninstalled "
                    f"adapter_type '{manifest.adapter_type}'."
                )
                issues.append(PluginLoadIssue(source=source, name=manifest.preset_id, error=err))
                _log.warning(
                    "connector_manifest_unknown_adapter",
                    preset_id=manifest.preset_id,
                    adapter_type=manifest.adapter_type,
                )
                continue
            pending.append((order, manifest.preset_id, source, manifest))

    pending.sort(key=lambda item: (item[0], item[1]))
    for _order, _pid, source, manifest in pending:
        _register_preset(presets_by_id, preset_order, manifest, source=source, issues=issues)


def discover_connector_plugins(
    group: str = CONNECTOR_ENTRY_POINT_GROUP,
    *,
    manifest_dirs: Sequence[pathlib.Path] = (),
) -> LoadedConnectorPlugins:
    """Discover Tier-A entry-point plugins and Tier-B drop-in manifests with fault isolation."""
    adapters: dict[str, ConnectorAdapter] = {}
    presets_by_id: dict[str, ConnectorPresetManifest] = {}
    preset_order: list[str] = []
    issues: list[PluginLoadIssue] = []

    _load_tier_a_entry_points(
        group,
        adapters=adapters,
        presets_by_id=presets_by_id,
        preset_order=preset_order,
        issues=issues,
    )
    _load_tier_b_manifest_dirs(
        manifest_dirs,
        adapters=adapters,
        presets_by_id=presets_by_id,
        preset_order=preset_order,
        issues=issues,
    )
    presets = tuple(presets_by_id[pid] for pid in preset_order)
    return LoadedConnectorPlugins(adapters=adapters, presets=presets, issues=tuple(issues))


def load_connector_plugins(
    group: str = CONNECTOR_ENTRY_POINT_GROUP,
    *,
    manifest_dirs: Sequence[pathlib.Path] = (),
) -> tuple[dict[str, ConnectorAdapter], tuple[ConnectorPresetManifest, ...]]:
    """Backward-compatible wrapper returning `(adapters, presets)`."""
    loaded = discover_connector_plugins(group=group, manifest_dirs=manifest_dirs)
    return loaded.adapters, loaded.presets


__all__ = [
    "CONNECTOR_ENTRY_POINT_GROUP",
    "MANIFEST_DIRS_ENV",
    "LoadedConnectorPlugins",
    "discover_connector_plugins",
    "load_connector_plugins",
    "resolve_manifest_dirs",
]
