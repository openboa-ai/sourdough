"""Entry-point plugin registering McpConnectorAdapter under sourdough.connectors."""

from __future__ import annotations

from collections.abc import Sequence

from external.drivers.mcp.adapter import McpConnectorAdapter
from sourdough.foundation.contracts.connector import ConnectorAdapter, ConnectorPresetManifest


class McpPlugin:
    """ConnectorPlugin exporting the Streamable HTTP Remote MCP driver."""

    def get_adapters(self) -> Sequence[ConnectorAdapter]:
        return (McpConnectorAdapter(),)

    def get_presets(self) -> Sequence[ConnectorPresetManifest]:
        return ()


__all__ = ["McpPlugin"]
