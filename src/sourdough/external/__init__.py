"""Tier 1D external/ package: stateless, secret-less ConnectorAdapter implementations."""

from sourdough.external.http_webhook import (
    HttpWebhookAdapter,
    HttpWebhookConfig,
    OutboundJsonAction,
)
from sourdough.external.mcp import McpConnectorAdapter, McpConnectorConfig, compute_tool_schema_hash
from sourdough.external.presets import discover_connector_presets
from sourdough.external.registry import discover_connector_adapters

__all__ = [
    "HttpWebhookAdapter",
    "HttpWebhookConfig",
    "McpConnectorAdapter",
    "McpConnectorConfig",
    "OutboundJsonAction",
    "compute_tool_schema_hash",
    "discover_connector_adapters",
    "discover_connector_presets",
]
