"""Plugin discovery registry loading built-in adapters + entry_points('sourdough.connectors')."""

from __future__ import annotations

import importlib.metadata

from sourdough.external.http_webhook import HttpWebhookAdapter
from sourdough.external.mcp import McpConnectorAdapter
from sourdough.foundation.contracts.connector import ConnectorAdapter


def discover_connector_adapters() -> dict[str, ConnectorAdapter]:
    """Return built-in adapters merged with installed third-party entry_point plugins."""
    adapters: dict[str, ConnectorAdapter] = {
        "http_webhook": HttpWebhookAdapter(),
        "mcp": McpConnectorAdapter(),
    }
    eps = importlib.metadata.entry_points(group="sourdough.connectors")
    for ep in eps:
        loaded = ep.load()
        instance = loaded() if callable(loaded) else loaded
        adapters[str(instance.adapter_type)] = instance
    return adapters
