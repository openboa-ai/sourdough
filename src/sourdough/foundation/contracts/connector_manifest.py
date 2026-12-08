"""Shared Tier-0 declarative connector manifest schema & plugin diagnostics."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from sourdough.foundation.contracts.connector import (
    MAX_AGENT_GUIDE_BYTES,
    ConnectorPresetManifest,
    CredentialFieldSpec,
    PermissionPresetSpec,
)
from sourdough.foundation.contracts.state_models import (
    ConnectorAuthKind,
    ConnectorEnv,
    ConnectorInboundMode,
)

MAX_CONNECTOR_MANIFEST_BYTES = 256 * 1024
SUPPORTED_MANIFEST_SCHEMA_VERSION = 2
SUPPORTED_MANIFEST_SCHEMA_VERSIONS: tuple[int, ...] = (1, 2)
SUPPORTED_PLUGIN_API_VERSION = 1


@dataclass(frozen=True, slots=True)
class PluginLoadIssue:
    """Structured non-fatal diagnostic recorded when a Tier-A or Tier-B plugin fails to load."""

    source: str
    name: str
    error: str


class CredentialFieldManifest(BaseModel):
    """Strict schema for one credential input declared in a connector manifest."""

    model_config = ConfigDict(extra="forbid")

    field_id: str = Field(min_length=1, max_length=80)
    label: str = Field(min_length=1, max_length=120)
    kind: Literal["token", "json_secret", "oauth2", "webhook_secret"]
    required: bool = False
    description: str = ""
    target: Literal["secret_ref", "webhook_secret_ref"] = "secret_ref"
    suggested_key: str = ""


class PermissionPresetManifest(BaseModel):
    """Strict schema for one role-scoped permission template in a connector manifest."""

    model_config = ConfigDict(extra="forbid")

    preset_id: str = Field(min_length=1, max_length=80)
    label: str = Field(min_length=1, max_length=120)
    description: str = ""
    action_patterns: list[str] = Field(default_factory=list)


class DeclarativePresetFile(BaseModel):
    """Strict Pydantic schema for declarative `*/manifest.json` connector presets (v1 & v2)."""

    model_config = ConfigDict(extra="forbid")

    manifest_schema_version: Literal[1, 2] = 1
    sort_order: int = 100
    preset_id: str = Field(min_length=1, max_length=80)
    adapter_type: str = Field(default="composite", min_length=1, max_length=80)
    display_name: str = Field(min_length=1, max_length=120)
    category: str = Field(min_length=1, max_length=80)
    description: str = Field(min_length=1, max_length=600)
    default_environment: ConnectorEnv = "sandbox"
    default_auth_kind: ConnectorAuthKind = "none"
    default_inbound_mode: ConnectorInboundMode = "none"
    default_config: dict[str, Any] = Field(default_factory=dict)
    default_call_policy: dict[str, Any] = Field(default_factory=dict)
    auth_fields: list[CredentialFieldManifest] = Field(default_factory=list)
    permission_presets: list[PermissionPresetManifest] = Field(default_factory=list)
    default_views_hint: list[str] = Field(default_factory=list)
    event_topics: list[str] = Field(default_factory=list)
    agent_guide: str = Field(default="", max_length=MAX_AGENT_GUIDE_BYTES)

    @field_validator("agent_guide")
    @classmethod
    def _check_guide_bytes(cls, value: str) -> str:
        if len(value.encode("utf-8")) > MAX_AGENT_GUIDE_BYTES:
            raise ValueError(f"agent_guide must be <= {MAX_AGENT_GUIDE_BYTES} UTF-8 bytes.")
        return value


def parse_connector_preset_manifest(
    raw: Mapping[str, Any],
) -> tuple[int, ConnectorPresetManifest]:
    """Validate a raw JSON manifest mapping and return `(sort_order, ConnectorPresetManifest)`."""
    parsed = DeclarativePresetFile.model_validate(dict(raw))
    auth_fields = tuple(
        CredentialFieldSpec(
            field_id=f.field_id,
            label=f.label,
            kind=f.kind,
            required=f.required,
            description=f.description,
            target=f.target,
            suggested_key=f.suggested_key,
        )
        for f in parsed.auth_fields
    )
    perm_presets = tuple(
        PermissionPresetSpec(
            preset_id=p.preset_id,
            label=p.label,
            description=p.description,
            action_patterns=tuple(p.action_patterns),
        )
        for p in parsed.permission_presets
    )
    manifest = ConnectorPresetManifest(
        preset_id=parsed.preset_id,
        adapter_type=parsed.adapter_type,
        display_name=parsed.display_name,
        category=parsed.category,
        description=parsed.description,
        default_environment=parsed.default_environment,
        default_auth_kind=parsed.default_auth_kind,
        default_inbound_mode=parsed.default_inbound_mode,
        default_config=dict(parsed.default_config),
        default_call_policy=dict(parsed.default_call_policy),
        auth_fields=auth_fields,
        permission_presets=perm_presets,
        default_views_hint=tuple(parsed.default_views_hint),
        event_topics=tuple(t.strip() for t in parsed.event_topics if t.strip()),
        agent_guide=parsed.agent_guide.strip(),
    )
    return parsed.sort_order, manifest


__all__ = [
    "MAX_CONNECTOR_MANIFEST_BYTES",
    "SUPPORTED_MANIFEST_SCHEMA_VERSION",
    "SUPPORTED_MANIFEST_SCHEMA_VERSIONS",
    "SUPPORTED_PLUGIN_API_VERSION",
    "CredentialFieldManifest",
    "DeclarativePresetFile",
    "PermissionPresetManifest",
    "PluginLoadIssue",
    "parse_connector_preset_manifest",
]
