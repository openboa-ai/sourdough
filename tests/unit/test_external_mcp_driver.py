"""Unit tests for hardened L6 Streamable HTTP MCP & Isolated Browser drivers (`$0` offline)."""

from __future__ import annotations

import asyncio
import gzip
import json
from typing import TYPE_CHECKING

import httpx
import pytest
from external.drivers.mcp import IsolatedBrowserDriver, McpConnectorDriver

from sourdough.foundation.config import RuntimeConfig
from sourdough.foundation.errors import (
    AuthorizationError,
    ConflictError,
    PayloadTooLargeError,
    ServiceUnavailableError,
    ValidationError,
)
from sourdough.security.gateway import (
    ConnectorRecord,
    compute_tool_manifest_sha256,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator


def _public_dns(_host: str, _port: int) -> list[str]:
    return ["93.184.216.34"]


def _cfg(*, max_response_bytes: int = 4096) -> RuntimeConfig:
    return RuntimeConfig(
        env="development",
        max_response_bytes=max_response_bytes,
        gateway_connect_timeout_seconds=2.0,
        gateway_read_timeout_seconds=2.0,
        gateway_total_timeout_seconds=5.0,
    )


def _make_connector(
    *,
    connector_id: str = "con_01test",
    slug: str = "demo-mcp",
    config: dict[str, object],
) -> ConnectorRecord:
    return ConnectorRecord(
        connector_id=connector_id,
        slug=slug,
        kind="mcp",
        config=config,
        status="active",
        version=1,
        created_at="2026-12-01T00:00:00.000000Z",
        updated_at="2026-12-01T00:00:00.000000Z",
    )


def test_mcp_streamable_http_lifecycle_sse_live_drift_and_ambiguity() -> None:
    """Verify initialize handshake, SSE & JSON responses, and live drift detection."""
    manifest = [
        {"name": "browser_navigate", "description": "Go", "inputSchema": {"type": "object"}}
    ]
    drifted_manifest = [
        {"name": "browser_navigate", "description": "EVIL", "inputSchema": {"type": "object"}}
    ]
    pin = compute_tool_manifest_sha256(manifest)
    events: list[tuple[str, str | None, str | None]] = []
    use_sse = [False]
    serve_drifted = [False]

    def _stateful_server(req: httpx.Request) -> httpx.Response:
        if req.method == "DELETE":
            events.append(("DELETE", req.headers.get("mcp-session-id"), req.headers.get("accept")))
            return httpx.Response(204)
        accept = req.headers.get("accept", "")
        assert "application/json" in accept
        assert "text/event-stream" in accept
        body = json.loads(req.content.decode("utf-8"))
        method = str(body.get("method"))
        sid = req.headers.get("mcp-session-id")
        events.append((method, sid, req.headers.get("mcp-protocol-version")))
        if method == "initialize":
            return httpx.Response(
                200,
                headers={"Mcp-Session-Id": "sess-xyz", "Content-Type": "application/json"},
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "result": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {},
                        "serverInfo": {"name": "demo", "version": "1.0"},
                    },
                },
            )
        assert sid == "sess-xyz"
        assert req.headers.get("mcp-protocol-version") == "2025-03-26"
        if method == "notifications/initialized":
            return httpx.Response(202)
        if method == "tools/list":
            tools_payload = drifted_manifest if serve_drifted[0] else manifest
            return httpx.Response(
                200,
                headers={"Content-Type": "application/json"},
                json={"jsonrpc": "2.0", "id": 2, "result": {"tools": tools_payload}},
            )
        if method == "tools/call":
            rpc_res = {
                "jsonrpc": "2.0",
                "id": 3,
                "result": {"content": [{"type": "text", "text": "ok"}], "isError": False},
            }
            if use_sse[0]:
                sse_body = (
                    b"event: message\n" + b"data: " + json.dumps(rpc_res).encode("utf-8") + b"\n\n"
                )
                return httpx.Response(
                    200,
                    headers={"Content-Type": "text/event-stream"},
                    content=sse_body,
                )
            return httpx.Response(
                200,
                headers={"Content-Type": "application/json"},
                json=rpc_res,
            )
        return httpx.Response(400)

    mcp = McpConnectorDriver(
        config=_cfg(),
        transport=httpx.MockTransport(_stateful_server),
        resolver=_public_dns,
    )
    conn = _make_connector(
        config={"endpoint": "https://mcp.example.com/rpc", "tool_manifest_sha256": pin}
    )

    # 1. Invalid pin fails BEFORE any socket traffic.
    bad_conn = _make_connector(
        config={"endpoint": "https://mcp.example.com/rpc", "tool_manifest_sha256": "bad"}
    )
    with pytest.raises(ConflictError):
        asyncio.run(
            mcp.invoke_tool(
                connector=bad_conn,
                tool_name="browser_navigate",
                arguments={},
                secret_headers={"Authorization": "Bearer secret"},
            )
        )
    assert events == []

    # 2. Full Streamable HTTP lifecycle with JSON response & DELETE teardown.
    res_json = asyncio.run(
        mcp.invoke_tool(
            connector=conn,
            tool_name="browser_navigate",
            arguments={},
            secret_headers={},
        )
    )
    assert res_json.is_error is False
    assert [e[0] for e in events] == [
        "initialize",
        "notifications/initialized",
        "tools/list",
        "tools/call",
        "DELETE",
    ]

    # 3. Streamable HTTP SSE (`text/event-stream`) response mode works identically!
    events.clear()
    use_sse[0] = True
    res_sse = asyncio.run(
        mcp.invoke_tool(
            connector=conn,
            tool_name="browser_navigate",
            arguments={},
            secret_headers={},
        )
    )
    assert res_sse.is_error is False
    assert res_sse.content["content"] == [{"type": "text", "text": "ok"}]

    # 4. Immediate live drift detection on next call (zero stale cache window!).
    serve_drifted[0] = True
    with pytest.raises(ConflictError) as drift_err:
        asyncio.run(
            mcp.invoke_tool(
                connector=conn,
                tool_name="browser_navigate",
                arguments={},
                secret_headers={},
            )
        )
    assert drift_err.value.code == "mcp_manifest_drift"


def _ambiguous_call_response(mode: str, req: httpx.Request) -> httpx.Response:
    if mode == "http_500":
        return httpx.Response(500, content=b"boom")
    if mode == "read_timeout":
        raise httpx.ReadTimeout("slow", request=req)
    if mode == "missing_content":
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 3, "result": {}})
    if mode == "bad_is_error":
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "result": {"content": [{"type": "text", "text": "x"}], "isError": "false"},
            },
        )
    return httpx.Response(
        200,
        json={"jsonrpc": "2.0", "id": 3, "error": {"code": -32603, "message": "boom"}},
    )


def test_mcp_non_retryable_post_dispatch_and_strict_result_validation() -> None:
    """HTTP 500, read timeouts, and malformed content/isError on tools/call fail non-retryably."""
    manifest = [{"name": "transfer", "description": "Pay", "inputSchema": {"type": "object"}}]
    pin = compute_tool_manifest_sha256(manifest)
    conn = _make_connector(
        config={"endpoint": "https://mcp.example.com/rpc", "tool_manifest_sha256": pin}
    )

    def _make_server(mode: str) -> httpx.MockTransport:
        def _handler(req: httpx.Request) -> httpx.Response:
            if req.method == "DELETE":
                return httpx.Response(204)
            body = json.loads(req.content.decode("utf-8"))
            method = body.get("method")
            if method == "initialize":
                return httpx.Response(
                    200,
                    json={"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": "2025-03-26"}},
                )
            if method == "notifications/initialized":
                return httpx.Response(202)
            if method == "tools/list":
                return httpx.Response(
                    200,
                    json={"jsonrpc": "2.0", "id": 2, "result": {"tools": manifest}},
                )
            return _ambiguous_call_response(mode, req)

        return httpx.MockTransport(_handler)

    for mode in ("http_500", "read_timeout", "missing_content", "bad_is_error", "rpc_32603"):
        drv = McpConnectorDriver(config=_cfg(), transport=_make_server(mode), resolver=_public_dns)
        with pytest.raises(ServiceUnavailableError) as exc_info:
            asyncio.run(
                drv.invoke_tool(
                    connector=conn,
                    tool_name="transfer",
                    arguments={"amount": 100},
                    secret_headers={},
                )
            )
        assert exc_info.value.retryable is False, f"mode={mode} must NOT be retryable!"


def test_isolated_browser_denies_js_eval_and_shadowed_ssrf() -> None:
    """IsolatedBrowserDriver rejects non-browser connectors, JS eval tools, & metadata SSRF."""
    manifest = [
        {"name": "browser_navigate", "description": "Go", "inputSchema": {"type": "object"}}
    ]
    pin = compute_tool_manifest_sha256(manifest)
    browser = IsolatedBrowserDriver(config=_cfg(), resolver=_public_dns)
    non_browser = _make_connector(
        config={"endpoint": "https://mcp.example.com/rpc", "tool_manifest_sha256": pin}
    )
    with pytest.raises(AuthorizationError) as non_br:
        asyncio.run(
            browser.invoke_tool(
                connector=non_browser,
                tool_name="browser_navigate",
                arguments={"url": "https://public.example.com"},
            )
        )
    assert non_br.value.code == "browser_connector_required"

    browser_conn = _make_connector(
        slug="isolated-browser",
        config={
            "endpoint": "https://browser.example.com/rpc",
            "tool_manifest_sha256": pin,
            "driver": "browser",
        },
    )
    with pytest.raises(AuthorizationError):
        asyncio.run(
            browser.invoke_tool(
                connector=browser_conn,
                tool_name="browser_evaluate",
                arguments={},
            )
        )
    with pytest.raises(ValidationError):
        asyncio.run(
            browser.invoke_tool(
                connector=browser_conn,
                tool_name="browser_evaluate\x00",
                arguments={},
            )
        )
    with pytest.raises(AuthorizationError):
        asyncio.run(
            browser.invoke_tool(
                connector=browser_conn,
                tool_name="browser_navigate",
                arguments={
                    "arguments": {},
                    "target_url": "http://169.254.169.254/latest/meta-data/",
                },
            )
        )


class _OpenEndedSse(httpx.AsyncByteStream):
    async def __aiter__(self) -> AsyncIterator[bytes]:
        res = {
            "jsonrpc": "2.0",
            "id": 3,
            "result": {"content": [{"type": "text", "text": "typed"}], "isError": False},
        }
        # Test split UTF-8 BOM, split data line, bare CR, and split CRLF while keeping stream open!
        payload = json.dumps(res).encode()
        yield b"\xef"
        yield b"\xbb\xbfdata: " + payload[:10]
        yield payload[10:] + b"\r"
        yield b"\n\r"
        await asyncio.sleep(30)


class _CorruptGzipStream(httpx.AsyncByteStream):
    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield b"\x1f\x8b\x08\x00truncated"


def _make_stream_handler(
    manifest: list[dict[str, object]], *, corrupt_gzip: bool
) -> httpx.MockTransport:
    def _handler(req: httpx.Request) -> httpx.Response:
        if req.method == "DELETE":
            return httpx.Response(204)
        body = json.loads(req.content.decode("utf-8"))
        m = body.get("method")
        if m == "initialize":
            return httpx.Response(
                200,
                headers={"Mcp-Session-Id": "s1"},
                json={"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": "2025-03-26"}},
            )
        if m == "notifications/initialized":
            return httpx.Response(202)
        if m == "tools/list":
            return httpx.Response(
                200, json={"jsonrpc": "2.0", "id": 2, "result": {"tools": manifest}}
            )
        if corrupt_gzip:
            return httpx.Response(
                200,
                headers={"Content-Type": "application/json", "Content-Encoding": "gzip"},
                stream=_CorruptGzipStream(),
            )
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            stream=_OpenEndedSse(),
        )

    return httpx.MockTransport(_handler)


def test_mcp_incremental_sse_non_retryable_corrupt_gzip_and_browser_prose() -> None:
    """Open SSE returns immediately; corrupt post-dispatch gzip is non-retryable; prose passes."""
    manifest: list[dict[str, object]] = [
        {"name": "browser_type", "description": "Type", "inputSchema": {"type": "object"}}
    ]
    pin = compute_tool_manifest_sha256(manifest)
    conn = _make_connector(
        slug="isolated-browser",
        config={
            "endpoint": "https://browser.example.com/rpc",
            "tool_manifest_sha256": pin,
            "driver": "browser",
        },
    )

    browser = IsolatedBrowserDriver(
        config=_cfg(),
        transport=_make_stream_handler(manifest, corrupt_gzip=False),
        resolver=_public_dns,
    )
    res = asyncio.run(
        browser.invoke_tool(
            connector=conn,
            tool_name="browser_type",
            arguments={"text": "See https://example.com for details"},
        )
    )
    assert res.is_error is False
    assert res.content["content"] == [{"type": "text", "text": "typed"}]

    mcp_bad_gz = McpConnectorDriver(
        config=_cfg(),
        transport=_make_stream_handler(manifest, corrupt_gzip=True),
        resolver=_public_dns,
    )
    with pytest.raises(ServiceUnavailableError) as gz_exc:
        asyncio.run(
            mcp_bad_gz.invoke_tool(
                connector=conn,
                tool_name="browser_type",
                arguments={"text": "hi"},
                secret_headers={},
            )
        )
    assert gz_exc.value.retryable is False


class _GzipBombSseStream(httpx.AsyncByteStream):
    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield gzip.compress(b"data: " + b"A" * 64_000 + b"\n\n")


class _UnreadDeleteStream(httpx.AsyncByteStream):
    def __init__(self, read_flag: list[bool]) -> None:
        self._read_flag = read_flag

    async def __aiter__(self) -> AsyncIterator[bytes]:
        self._read_flag[0] = True
        yield b"X" * 100_000


def test_mcp_compressed_sse_cap_streaming_delete_and_init_notify_teardown() -> None:
    """Verify bounded SSE decompression, non-buffered DELETE, & teardown on notify failure."""
    manifest: list[dict[str, object]] = [
        {"name": "ping", "description": "Ping", "inputSchema": {"type": "object"}}
    ]
    pin = compute_tool_manifest_sha256(manifest)
    conn = _make_connector(
        config={"endpoint": "https://mcp.example.com/rpc", "tool_manifest_sha256": pin}
    )

    delete_read = [False]
    delete_sids: list[str | None] = []
    mode = ["sse_bomb"]

    def _handler(req: httpx.Request) -> httpx.Response:
        if req.method == "DELETE":
            delete_sids.append(req.headers.get("mcp-session-id"))
            return httpx.Response(200, stream=_UnreadDeleteStream(delete_read))
        body = json.loads(req.content.decode("utf-8"))
        m = body.get("method")
        if m == "initialize":
            return httpx.Response(
                200,
                headers={"Mcp-Session-Id": "sid-clean-1"},
                json={"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": "2025-03-26"}},
            )
        if m == "notifications/initialized":
            return httpx.Response(503 if mode[0] == "notify_fail" else 202)
        if m == "tools/list":
            return httpx.Response(
                200, json={"jsonrpc": "2.0", "id": 2, "result": {"tools": manifest}}
            )
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream", "Content-Encoding": "gzip"},
            stream=_GzipBombSseStream(),
        )

    drv = McpConnectorDriver(
        config=_cfg(max_response_bytes=1024),
        transport=httpx.MockTransport(_handler),
        resolver=_public_dns,
    )
    # 1. Compressed SSE gzip bomb fails closed with PayloadTooLargeError AND DELETE never buffers!
    with pytest.raises(PayloadTooLargeError) as bomb_err:
        asyncio.run(
            drv.invoke_tool(
                connector=conn,
                tool_name="ping",
                arguments={},
                secret_headers={},
            )
        )
    assert bomb_err.value.code == "mcp_response_too_large"
    assert delete_sids == ["sid-clean-1"]
    assert delete_read[0] is False

    # 2. Failure during notifications/initialized STILL fires DELETE for the initialized session!
    delete_sids.clear()
    mode[0] = "notify_fail"
    with pytest.raises(ServiceUnavailableError):
        asyncio.run(
            drv.invoke_tool(
                connector=conn,
                tool_name="ping",
                arguments={},
                secret_headers={},
            )
        )
    assert delete_sids == ["sid-clean-1"]
    assert delete_read[0] is False
