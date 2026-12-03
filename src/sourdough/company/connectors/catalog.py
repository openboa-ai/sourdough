"""Connector adapter catalog introspection (JSON Schema, capabilities, OAuth & views)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict
from typing import Any

from sourdough.foundation.contracts.connector import ConnectorAdapter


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


__all__ = ["describe_adapter_catalog", "describe_adapter_views"]
