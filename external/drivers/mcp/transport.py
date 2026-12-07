"""Streamable HTTP JSON-RPC transport & Mcp-Session-Id lifecycle for McpConnectorAdapter."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from external.drivers.mcp.protocol import (
    MCP_PROTOCOL_VERSION,
    McpConnectorConfig,
    McpRpcContext,
    McpSessionExpiredError,
    build_mcp_headers,
    header_ci,
    parse_mcp_rpc_result,
)
from sourdough.foundation.contracts.connector import AuthContext, HttpClient
from sourdough.foundation.errors import (
    ExternalTransportError,
    RateLimitedError,
    UnauthorizedError,
    ValidationFailedError,
)


async def mcp_rpc_once(
    ctx: McpRpcContext, *, method: str, params: Mapping[str, Any]
) -> tuple[dict[str, Any], str | None]:
    """Execute one Streamable HTTP JSON-RPC POST and normalize HTTP error semantics."""
    headers = build_mcp_headers(
        ctx.cfg, ctx.auth, ctx.session_id, idempotency_key=ctx.idempotency_key
    )
    resp = await ctx.http.request(
        "POST",
        ctx.cfg.server_url,
        headers=headers,
        json_body={"jsonrpc": "2.0", "id": 1, "method": method, "params": dict(params)},
        timeout_seconds=ctx.timeout_seconds,
    )
    if resp.status_code in {401, 403}:
        raise UnauthorizedError(f"MCP upstream HTTP {resp.status_code}.")
    if resp.status_code == 429:
        raise RateLimitedError("MCP upstream HTTP 429 rate limited.")
    if resp.status_code == 404 and ctx.session_id is not None:
        raise McpSessionExpiredError("MCP session expired (HTTP 404).")
    if resp.status_code >= 500:
        raise ExternalTransportError(f"MCP upstream HTTP {resp.status_code}.")
    if resp.status_code >= 400:
        raise ValidationFailedError(f"MCP HTTP {resp.status_code}.")
    next_sid = header_ci(resp.headers, "mcp-session-id") or ctx.session_id
    res = parse_mcp_rpc_result(header_ci(resp.headers, "content-type"), resp.body)
    return res, next_sid


async def initialize_mcp_session(
    cfg: McpConnectorConfig, *, http: HttpClient, auth: AuthContext | None
) -> str | None:
    """Perform Streamable HTTP initialize handshake; fall back cleanly on stateless servers."""
    try:
        _res, sid = await mcp_rpc_once(
            McpRpcContext(cfg=cfg, http=http, auth=auth, timeout_seconds=15.0),
            method="initialize",
            params={
                "protocolVersion": cfg.protocol_version or MCP_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "sourdough", "version": "0.1.0"},
            },
        )
    except ValidationFailedError:
        return None
    if sid:
        await http.request(
            "POST",
            cfg.server_url,
            headers=build_mcp_headers(cfg, auth, sid),
            json_body={"jsonrpc": "2.0", "method": "notifications/initialized"},
            timeout_seconds=10.0,
        )
    return sid


async def mcp_rpc_with_session(
    ctx: McpRpcContext, *, method: str, params: Mapping[str, Any]
) -> tuple[dict[str, Any], str | None]:
    """Run MCP RPC with lazy session init and single 404 Mcp-Session-Id renegotiation."""
    try:
        return await mcp_rpc_once(ctx, method=method, params=params)
    except McpSessionExpiredError:
        sid = await initialize_mcp_session(ctx.cfg, http=ctx.http, auth=ctx.auth)
        if not sid:
            raise
    except ValidationFailedError:
        if ctx.session_id is not None:
            raise
        sid = await initialize_mcp_session(ctx.cfg, http=ctx.http, auth=ctx.auth)
        if not sid:
            raise
    retry_ctx = McpRpcContext(
        cfg=ctx.cfg,
        http=ctx.http,
        auth=ctx.auth,
        session_id=sid,
        timeout_seconds=ctx.timeout_seconds,
        idempotency_key=ctx.idempotency_key,
    )
    return await mcp_rpc_once(retry_ctx, method=method, params=params)


async def fetch_mcp_raw_tools(
    cfg: McpConnectorConfig,
    *,
    http: HttpClient,
    auth: AuthContext | None,
    session_id: str | None = None,
) -> tuple[list[dict[str, Any]], str | None]:
    """Fetch raw tools/list entries and active session_id from a Streamable HTTP MCP server."""
    ctx = McpRpcContext(cfg=cfg, http=http, auth=auth, session_id=session_id)
    res, next_sid = await mcp_rpc_with_session(ctx, method="tools/list", params={})
    tools = res.get("tools", [])
    valid = [t for t in tools if isinstance(t, dict) and isinstance(t.get("name"), str)]
    return valid, next_sid


__all__ = [
    "fetch_mcp_raw_tools",
    "initialize_mcp_session",
    "mcp_rpc_once",
    "mcp_rpc_with_session",
]
