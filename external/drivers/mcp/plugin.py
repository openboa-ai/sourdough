"""Entry-point plugin registering MCP adapter and composable Outbound/Inbound/View drivers."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any, Literal

from pydantic import BaseModel

from external.drivers.mcp.adapter import McpConnectorAdapter, McpOutboundDriver, _McpDriverBase
from external.drivers.mcp.protocol import (
    McpConnectorConfig,
    McpResourceViewConfig,
    McpRpcContext,
    mcp_rpc_with_session,
)
from sourdough.foundation.contracts.connector import (
    AuthContext,
    ConnectorAdapter,
    ConnectorPresetManifest,
    ConnectorViewSpec,
    HttpClient,
    InboundDriver,
    NormalizedInboundEvent,
    OutboundDriver,
    RawWebhookRequest,
    ViewDriver,
)
from sourdough.foundation.errors import NotFoundError, ValidationFailedError


class McpSseInboundDriver(_McpDriverBase):
    """Composable stream-mode InboundDriver for Streamable HTTP MCP SSE notifications."""

    driver_type = "mcp_sse"
    mode: Literal["webhook", "stream"] = "stream"

    async def parse_webhook(
        self, config: BaseModel, raw_request: RawWebhookRequest, *, webhook_auth: AuthContext | None
    ) -> Sequence[NormalizedInboundEvent]:
        del config, raw_request, webhook_auth
        raise ValidationFailedError(
            "McpSseInboundDriver operates in stream mode, not webhook mode."
        )


def _parse_resource_result(res: Mapping[str, Any], layout: str) -> Mapping[str, Any]:
    contents = res.get("contents")
    if not (isinstance(contents, list) and contents and isinstance(contents[0], Mapping)):
        return res
    text = contents[0].get("text")
    if not isinstance(text, str):
        return res
    if layout == "markdown":
        return {"markdown": text}
    try:
        parsed: Any = json.loads(text)
    except json.JSONDecodeError:
        return {"content": text}
    if isinstance(parsed, list):
        if layout == "table":
            sliced = parsed[:200]
            first = sliced[0] if sliced and isinstance(sliced[0], Mapping) else {}
            cols = [{"key": str(k), "label": str(k)} for k in first]
            return {"columns": cols, "rows": sliced}
        return {"items": parsed}
    return parsed if isinstance(parsed, dict) else {"value": parsed}


class McpResourceViewDriver:
    """Composable ViewDriver fetching read-through views via MCP resources/read."""

    driver_type = "mcp_resource_view"

    def config_schema(self) -> type[BaseModel]:
        return McpResourceViewConfig

    def list_views(self, config: BaseModel | None = None) -> Sequence[ConnectorViewSpec]:
        if not isinstance(config, McpResourceViewConfig):
            return ()
        return tuple(
            ConnectorViewSpec(
                view_id=vid,
                title=s.title,
                layout=s.layout,
                ttl_seconds=s.ttl_seconds,
                auth_mode=s.auth_mode,
            )
            for vid, s in sorted(config.views.items())
        )

    async def fetch_view(
        self,
        config: BaseModel,
        view_id: str,
        params: Mapping[str, Any],
        *,
        http: HttpClient,
        auth: AuthContext | None,
    ) -> Mapping[str, Any]:
        del params
        if not isinstance(config, McpResourceViewConfig):
            raise ValidationFailedError(
                f"Expected McpResourceViewConfig, got {type(config).__name__}."
            )
        spec = config.views.get(view_id)
        if spec is None:
            raise NotFoundError(f"McpResourceViewDriver has no view '{view_id}'.")
        eff_auth = auth if spec.auth_mode == "shared" else None
        rpc_cfg = McpConnectorConfig(
            server_url=config.server_url, protocol_version=config.protocol_version
        )
        res, _ = await mcp_rpc_with_session(
            McpRpcContext(cfg=rpc_cfg, http=http, auth=eff_auth, timeout_seconds=15.0),
            method="resources/read",
            params={"uri": spec.uri},
        )
        return _parse_resource_result(res, spec.layout)


class McpPlugin:
    """ConnectorPlugin & ChannelDriverPlugin exporting Streamable HTTP Remote MCP drivers."""

    def get_adapters(self) -> Sequence[ConnectorAdapter]:
        return (McpConnectorAdapter(),)

    def get_presets(self) -> Sequence[ConnectorPresetManifest]:
        return ()

    def get_outbound_drivers(self) -> Sequence[OutboundDriver]:
        return (McpOutboundDriver(),)

    def get_inbound_drivers(self) -> Sequence[InboundDriver]:
        return (McpSseInboundDriver(),)

    def get_view_drivers(self) -> Sequence[ViewDriver]:
        return (McpResourceViewDriver(),)


__all__ = ["McpPlugin", "McpResourceViewDriver", "McpSseInboundDriver"]
