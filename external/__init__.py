"""Top-level independent external connector workspace for Sourdough."""

from __future__ import annotations

from external.connectors.loader import DeclarativeManifestsPlugin, discover_declarative_presets
from external.drivers.http_webhook import (
    HttpViewConfig,
    HttpWebhookAdapter,
    HttpWebhookConfig,
    HttpWebhookPlugin,
    OutboundJsonAction,
)
from external.drivers.mcp import (
    McpConnectorAdapter,
    McpConnectorConfig,
    McpPlugin,
    compute_tool_schema_hash,
)

__all__ = [
    "DeclarativeManifestsPlugin",
    "HttpViewConfig",
    "HttpWebhookAdapter",
    "HttpWebhookConfig",
    "HttpWebhookPlugin",
    "McpConnectorAdapter",
    "McpConnectorConfig",
    "McpPlugin",
    "OutboundJsonAction",
    "compute_tool_schema_hash",
    "discover_declarative_presets",
]
