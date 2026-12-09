"""2-Tier fault-isolated connector plugin loader (Tier A entry_points & Tier B manifests)."""

from __future__ import annotations

import json
import os
import pathlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from importlib.metadata import entry_points

from pydantic import ValidationError

from sourdough.company.connectors.composite import CompositeConnectorAdapter, is_v2_channel_config
from sourdough.foundation.contracts.connector import (
    ChannelDriverPlugin,
    ConnectorAdapter,
    ConnectorPlugin,
    ConnectorPresetManifest,
    InboundDriver,
    OutboundDriver,
    ViewDriver,
)
from sourdough.foundation.contracts.connector_manifest import (
    MAX_CONNECTOR_MANIFEST_BYTES,
    SUPPORTED_PLUGIN_API_VERSION,
    PluginLoadIssue,
    parse_connector_preset_manifest,
)
from sourdough.foundation.errors import SourdoughError, ValidationFailedError
from sourdough.foundation.json_codec import JsonObject, json_dict, parse_json_value
from sourdough.foundation.telemetry import get_logger

CONNECTOR_ENTRY_POINT_GROUP = "sourdough.connectors"
MANIFEST_DIRS_ENV = "SOURDOUGH_CONNECTOR_MANIFESTS_DIRS"
_log = get_logger("sourdough.connectors.plugins")
_PLUGIN_LOAD_ERRORS = (
    ImportError,
    SyntaxError,
    AttributeError,
    TypeError,
    ValueError,
    RuntimeError,
    OSError,
    LookupError,
    SourdoughError,
)
_PLUGIN_INIT_ERRORS = (
    SourdoughError,
    AttributeError,
    TypeError,
    ValueError,
    RuntimeError,
    OSError,
    LookupError,
)
_MANIFEST_LOAD_ERRORS = (
    SourdoughError,
    OSError,
    UnicodeDecodeError,
    json.JSONDecodeError,
    ValidationError,
    ValueError,
    TypeError,
    KeyError,
    RuntimeError,
)


@dataclass(frozen=True, slots=True)
class _DriverEntry[T]:
    target: dict[str, T]
    key: str
    item: T
    kind: str


@dataclass(frozen=True, slots=True)
class LoadedConnectorPlugins:
    """Result of Tier-A (entry_points) + Tier-B (drop-in manifest dirs) connector discovery."""

    adapters: dict[str, ConnectorAdapter]
    presets: tuple[ConnectorPresetManifest, ...]
    issues: tuple[PluginLoadIssue, ...] = ()
    outbound_drivers: dict[str, OutboundDriver] = field(default_factory=dict)
    inbound_drivers: dict[str, InboundDriver] = field(default_factory=dict)
    view_drivers: dict[str, ViewDriver] = field(default_factory=dict)


@dataclass
class _DriverRegistries:
    adapters: dict[str, ConnectorAdapter] = field(default_factory=dict)
    outbound: dict[str, OutboundDriver] = field(default_factory=dict)
    inbound: dict[str, InboundDriver] = field(default_factory=dict)
    views: dict[str, ViewDriver] = field(default_factory=dict)
    presets_by_id: dict[str, ConnectorPresetManifest] = field(default_factory=dict)
    preset_order: list[str] = field(default_factory=list)
    issues: list[PluginLoadIssue] = field(default_factory=list)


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
    if callable(loaded) and not isinstance(
        loaded,
        (
            ConnectorPlugin,
            ChannelDriverPlugin,
            ConnectorAdapter,
            OutboundDriver,
            InboundDriver,
            ViewDriver,
        ),
    ):
        return loaded()
    return loaded


def _register_unique[T](
    reg: _DriverRegistries,
    entry: _DriverEntry[T],
    *,
    source: str,
) -> None:
    if entry.key in entry.target:
        reg.issues.append(
            PluginLoadIssue(
                source=source,
                name=entry.key,
                error=f"Duplicate {entry.kind} '{entry.key}' ignored (fail-closed).",
            )
        )
        _log.warning(
            "connector_driver_duplicate_rejected",
            kind=entry.kind,
            source=source,
            key=entry.key,
        )
        return
    entry.target[entry.key] = entry.item


def _register_preset(
    reg: _DriverRegistries,
    preset: ConnectorPresetManifest,
    *,
    source: str,
) -> None:
    pid = preset.preset_id
    if pid in reg.presets_by_id:
        reg.issues.append(
            PluginLoadIssue(
                source=source,
                name=pid,
                error=f"Duplicate preset_id '{pid}' ignored (fail-closed).",
            )
        )
        _log.warning("connector_preset_duplicate_rejected", source=source, preset_id=pid)
        return
    reg.preset_order.append(pid)
    reg.presets_by_id[pid] = preset


def _register_channel_drivers(
    reg: _DriverRegistries, plugin: ChannelDriverPlugin, *, source: str
) -> None:
    for drv in plugin.get_outbound_drivers():
        _register_unique(
            reg,
            _DriverEntry(reg.outbound, drv.driver_type, drv, "outbound_driver"),
            source=source,
        )
    for drv_in in plugin.get_inbound_drivers():
        _register_unique(
            reg,
            _DriverEntry(reg.inbound, drv_in.driver_type, drv_in, "inbound_driver"),
            source=source,
        )
    for drv_v in plugin.get_view_drivers():
        _register_unique(
            reg,
            _DriverEntry(reg.views, drv_v.driver_type, drv_v, "view_driver"),
            source=source,
        )


def _ingest_entry_point_instance(
    reg: _DriverRegistries, instance: object, *, ep_name: str, source: str
) -> None:
    recognized = False
    if isinstance(instance, ConnectorPlugin):
        recognized = True
        for adapter in tuple(instance.get_adapters()):
            _register_unique(
                reg,
                _DriverEntry(reg.adapters, adapter.adapter_type, adapter, "adapter_type"),
                source=source,
            )
        for preset in tuple(instance.get_presets()):
            _register_preset(reg, preset, source=source)
    if isinstance(instance, ChannelDriverPlugin):
        recognized = True
        _register_channel_drivers(reg, instance, source=source)
    if not recognized:
        if isinstance(instance, ConnectorAdapter):
            _register_unique(
                reg,
                _DriverEntry(reg.adapters, instance.adapter_type, instance, "adapter_type"),
                source=source,
            )
            return
        if isinstance(instance, OutboundDriver):
            _register_unique(
                reg,
                _DriverEntry(reg.outbound, instance.driver_type, instance, "outbound_driver"),
                source=source,
            )
            return
        if isinstance(instance, InboundDriver):
            _register_unique(
                reg,
                _DriverEntry(reg.inbound, instance.driver_type, instance, "inbound_driver"),
                source=source,
            )
            return
        if isinstance(instance, ViewDriver):
            _register_unique(
                reg,
                _DriverEntry(reg.views, instance.driver_type, instance, "view_driver"),
                source=source,
            )
            return
        reg.issues.append(
            PluginLoadIssue(
                source=source,
                name=ep_name,
                error=f"Unsupported plugin object type '{type(instance).__name__}'.",
            )
        )
        _log.warning(
            "connector_plugin_ignored", entry_point=ep_name, plugin_type=type(instance).__name__
        )


def _load_tier_a_entry_points(group: str, reg: _DriverRegistries) -> None:
    for ep in sorted(entry_points(group=group), key=lambda item: item.name):
        source = f"entry_point:{ep.name}"
        try:
            instance = _materialize_plugin(ep.load())
        except _PLUGIN_LOAD_ERRORS as exc:
            reg.issues.append(PluginLoadIssue(source=source, name=ep.name, error=str(exc)))
            _log.warning("connector_plugin_load_failed", entry_point=ep.name, error=str(exc))
            continue

        api_ver = getattr(instance, "plugin_api_version", SUPPORTED_PLUGIN_API_VERSION)
        if api_ver != SUPPORTED_PLUGIN_API_VERSION:
            err = (
                f"Unsupported plugin_api_version={api_ver} "
                f"(expected {SUPPORTED_PLUGIN_API_VERSION})."
            )
            reg.issues.append(PluginLoadIssue(source=source, name=ep.name, error=err))
            _log.warning("connector_plugin_version_mismatch", entry_point=ep.name, version=api_ver)
            continue

        try:
            _ingest_entry_point_instance(reg, instance, ep_name=ep.name, source=source)
        except _PLUGIN_INIT_ERRORS as exc:
            reg.issues.append(PluginLoadIssue(source=source, name=ep.name, error=str(exc)))
            _log.warning("connector_plugin_init_failed", entry_point=ep.name, error=str(exc))


def _read_bounded_manifest(root: pathlib.Path, manifest_path: pathlib.Path) -> JsonObject:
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
    parsed = parse_json_value(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(parsed, dict):
        raise TypeError("Manifest root must be a JSON object.")
    return json_dict(parsed)


def _validate_manifest_drivers(
    manifest: ConnectorPresetManifest, reg: _DriverRegistries
) -> str | None:
    if manifest.adapter_type not in reg.adapters:
        return (
            f"Manifest preset '{manifest.preset_id}' references uninstalled "
            f"adapter_type '{manifest.adapter_type}'."
        )
    if is_v2_channel_config(manifest.default_config):
        composite = reg.adapters.get("composite")
        if not isinstance(composite, CompositeConnectorAdapter):
            return (
                f"Manifest preset '{manifest.preset_id}' requires composite channel drivers "
                "which are not installed."
            )
        try:
            composite.validate_raw_config(manifest.default_config)
        except ValidationFailedError as exc:
            return (
                f"Manifest preset '{manifest.preset_id}' invalid v2 channel config: {exc.message}"
            )
        return None
    return None


def _load_tier_b_manifest_dirs(
    manifest_dirs: Sequence[pathlib.Path], reg: _DriverRegistries
) -> None:
    pending: list[tuple[int, str, str, ConnectorPresetManifest]] = []
    for root in manifest_dirs:
        if not root.exists():
            continue
        if root.is_symlink() or not root.is_dir():
            reg.issues.append(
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
            except _MANIFEST_LOAD_ERRORS as exc:
                reg.issues.append(PluginLoadIssue(source=source, name=child.name, error=str(exc)))
                _log.warning(
                    "connector_manifest_load_failed", path=str(manifest_path), error=str(exc)
                )
                continue
            err = _validate_manifest_drivers(manifest, reg)
            if err is not None:
                reg.issues.append(
                    PluginLoadIssue(source=source, name=manifest.preset_id, error=err)
                )
                _log.warning(
                    "connector_manifest_unknown_adapter",
                    preset_id=manifest.preset_id,
                    adapter_type=manifest.adapter_type,
                )
                continue
            pending.append((order, manifest.preset_id, source, manifest))

    pending.sort(key=lambda item: (item[0], item[1]))
    for _order, _pid, source, manifest in pending:
        _register_preset(reg, manifest, source=source)


def discover_connector_plugins(
    group: str = CONNECTOR_ENTRY_POINT_GROUP,
    *,
    manifest_dirs: Sequence[pathlib.Path] = (),
) -> LoadedConnectorPlugins:
    """Discover Tier-A entry-point plugins/channel drivers and Tier-B drop-in manifests."""
    reg = _DriverRegistries()
    _load_tier_a_entry_points(group, reg)
    if (reg.outbound or reg.inbound or reg.views) and "composite" not in reg.adapters:
        reg.adapters["composite"] = CompositeConnectorAdapter(
            outbound_drivers=reg.outbound,
            inbound_drivers=reg.inbound,
            view_drivers=reg.views,
        )
    _load_tier_b_manifest_dirs(manifest_dirs, reg)
    presets = tuple(reg.presets_by_id[pid] for pid in reg.preset_order)
    return LoadedConnectorPlugins(
        adapters=reg.adapters,
        presets=presets,
        issues=tuple(reg.issues),
        outbound_drivers=reg.outbound,
        inbound_drivers=reg.inbound,
        view_drivers=reg.views,
    )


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
