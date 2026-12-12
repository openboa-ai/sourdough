"""Unit tests for hardened L6 Streamable HTTP MCP & Isolated Browser drivers (`$0` offline)."""

from __future__ import annotations

import asyncio
import gzip
import json
import tracemalloc
from typing import TYPE_CHECKING

import httpx
import pytest
from external.drivers.http_connector import read_bounded_http_body
from external.drivers.mcp import BrowserEgressPolicy, IsolatedBrowserDriver, McpConnectorDriver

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


def test_isolated_browser_denies_js_eval_unverified_egress_and_ssrf() -> None:
    """IsolatedBrowserDriver fails closed without verified runtime egress, blocks JS & SSRF."""
    manifest = [
        {"name": "browser_navigate", "description": "Go", "inputSchema": {"type": "object"}}
    ]
    pin = compute_tool_manifest_sha256(manifest)
    unverified_browser = IsolatedBrowserDriver(config=_cfg(), resolver=_public_dns)
    browser = IsolatedBrowserDriver(
        config=_cfg(),
        resolver=_public_dns,
        verified_egress_policies={"https://browser.example.com/rpc": BrowserEgressPolicy()},
    )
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

    # Missing egress_isolation declaration fails closed.
    no_mode_conn = _make_connector(
        slug="isolated-browser",
        config={
            "endpoint": "https://browser.example.com/rpc",
            "tool_manifest_sha256": pin,
            "driver": "browser",
        },
    )
    with pytest.raises(AuthorizationError) as mode_err:
        asyncio.run(
            browser.invoke_tool(
                connector=no_mode_conn,
                tool_name="browser_navigate",
                arguments={"url": "https://public.example.com"},
            )
        )
    assert mode_err.value.code == "browser_egress_isolation_required"

    browser_conn = _make_connector(
        slug="isolated-browser",
        config={
            "endpoint": "https://browser.example.com/rpc",
            "tool_manifest_sha256": pin,
            "driver": "browser",
            "egress_isolation": "l3_l4_egress_filter",
        },
    )
    # Default IsolatedBrowserDriver without host-verified runtime egress FAILS CLOSED.
    with pytest.raises(AuthorizationError) as unv_err:
        asyncio.run(
            unverified_browser.invoke_tool(
                connector=browser_conn,
                tool_name="browser_navigate",
                arguments={"url": "https://public.example.com"},
            )
        )
    assert unv_err.value.code == "browser_egress_isolation_unverified"

    # Direct McpConnectorDriver call cannot bypass IsolatedBrowserDriver!
    direct_mcp = McpConnectorDriver(config=_cfg(), resolver=_public_dns)
    with pytest.raises(AuthorizationError) as bypass_err:
        asyncio.run(
            direct_mcp.invoke_tool(
                connector=browser_conn,
                tool_name="browser_navigate",
                arguments={"url": "https://public.example.com"},
                secret_headers={},
            )
        )
    assert bypass_err.value.code == "browser_driver_required"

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
            "egress_isolation": "ssrf_pinning_proxy",
        },
    )

    async def _always_verified(
        _c: ConnectorRecord, ep: str, scope: str, hosts: frozenset[str]
    ) -> bool:
        return (
            ep == "https://browser.example.com:443/rpc" and scope == "workspace_blind" and not hosts
        )

    browser = IsolatedBrowserDriver(
        config=_cfg(),
        transport=_make_stream_handler(manifest, corrupt_gzip=False),
        resolver=_public_dns,
        egress_verifier=_always_verified,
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

    std_conn = _make_connector(
        config={"endpoint": "https://mcp.example.com/rpc", "tool_manifest_sha256": pin}
    )
    mcp_bad_gz = McpConnectorDriver(
        config=_cfg(),
        transport=_make_stream_handler(manifest, corrupt_gzip=True),
        resolver=_public_dns,
    )
    with pytest.raises(ServiceUnavailableError) as gz_exc:
        asyncio.run(
            mcp_bad_gz.invoke_tool(
                connector=std_conn,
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


def test_mcp_bounds_json_structure_before_materialization() -> None:
    """Reject sub-byte-cap JSON object-graph bombs, deep nesting, and oversized tool manifests."""
    manifest = [{"name": "ping", "description": "Ping", "inputSchema": {"type": "object"}}]
    pin = compute_tool_manifest_sha256(manifest)
    conn = _make_connector(
        config={"endpoint": "https://mcp.example.com/rpc", "tool_manifest_sha256": pin}
    )
    attack_mode = ["many_objects"]

    def _handler(req: httpx.Request) -> httpx.Response:
        if req.method == "DELETE":
            return httpx.Response(204)
        body = json.loads(req.content.decode("utf-8"))
        m = body.get("method")
        if m == "initialize":
            return httpx.Response(
                200,
                json={"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": "2025-03-26"}},
            )
        if m == "notifications/initialized":
            return httpx.Response(202)
        if m == "tools/list":
            if attack_mode[0] == "many_objects":
                # 10,000 empty dicts = ~30 KB (well under 1 MiB byte cap), rejected pre-json.loads!
                payload = (
                    b'{"jsonrpc":"2.0","id":2,"result":{"tools":['
                    + b",".join(b"{}" for _ in range(10_000))
                    + b"]}}"
                )
                return httpx.Response(
                    200, headers={"Content-Type": "application/json"}, content=payload
                )
            if attack_mode[0] == "deep_nest":
                payload = (
                    b'{"jsonrpc":"2.0","id":2,"result":{"tools":' + b"[" * 40 + b"]" * 40 + b"}}"
                )
                return httpx.Response(
                    200, headers={"Content-Type": "application/json"}, content=payload
                )
            if attack_mode[0] == "unclosed_str":
                payload = b'{"jsonrpc":"2.0","id":2,"result":"unclosed' + b"{}" * 10
                return httpx.Response(
                    200, headers={"Content-Type": "application/json"}, content=payload
                )
            # 600 minimal tool entries (> _MAX_MANIFEST_TOOLS=512).
            too_many = [{"name": f"t{i}"} for i in range(600)]
            return httpx.Response(
                200, json={"jsonrpc": "2.0", "id": 2, "result": {"tools": too_many}}
            )
        return httpx.Response(400)

    drv = McpConnectorDriver(
        config=_cfg(max_response_bytes=1_048_576),
        transport=httpx.MockTransport(_handler),
        resolver=_public_dns,
    )
    for mode, expected_code in (
        ("many_objects", "mcp_json_too_complex"),
        ("deep_nest", "mcp_json_too_complex"),
        ("too_many_tools", "mcp_manifest_too_large"),
    ):
        attack_mode[0] = mode
        with pytest.raises(PayloadTooLargeError) as err:
            asyncio.run(
                drv.invoke_tool(connector=conn, tool_name="ping", arguments={}, secret_headers={})
            )
        assert err.value.code == expected_code

    attack_mode[0] = "unclosed_str"
    with pytest.raises(ServiceUnavailableError) as bad_json:
        asyncio.run(
            drv.invoke_tool(connector=conn, tool_name="ping", arguments={}, secret_headers={})
        )
    assert bad_json.value.code == "mcp_invalid_json"


class _TinyFragmentStream(httpx.AsyncByteStream):
    def __init__(self, *, count: int, unit: bytes, trailer: bytes = b"") -> None:
        self._count = count
        self._unit = unit
        self._trailer = trailer

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for _ in range(self._count):
            yield self._unit
        if self._trailer:
            yield self._trailer


def test_http_and_sse_coalesce_tiny_fragments_bounded_memory() -> None:
    """100,000 tiny 2-byte fragments coalesce into bytearrays without per-chunk RAM blowup."""

    # 1. HTTP body coalescing via read_bounded_http_body.
    async def _run_http() -> tuple[int, int]:
        resp = httpx.Response(200, stream=_TinyFragmentStream(count=100_000, unit=b"ab"))
        tracemalloc.start()
        try:
            body = await read_bounded_http_body(resp, max_response_bytes=256_000)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        return len(body), peak

    body_len, http_peak = asyncio.run(_run_http())
    assert body_len == 200_000
    assert http_peak < 2_500_000  # ~200 KB payload stays far below uncoalesced ~5.5 MiB!

    # 2. SSE newline-free tiny fragments coalesce inside bytearray line_buf.
    manifest = [{"name": "ping", "description": "Ping", "inputSchema": {"type": "object"}}]
    pin = compute_tool_manifest_sha256(manifest)
    conn = _make_connector(
        config={"endpoint": "https://mcp.example.com/rpc", "tool_manifest_sha256": pin}
    )
    ok_res = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "result": {"content": [{"type": "text", "text": "ok"}], "isError": False},
        }
    ).encode("utf-8")

    def _sse_handler(req: httpx.Request) -> httpx.Response:
        if req.method == "DELETE":
            return httpx.Response(204)
        m = json.loads(req.content.decode("utf-8")).get("method")
        if m == "initialize":
            return httpx.Response(
                200, json={"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": "2025-03-26"}}
            )
        if m == "notifications/initialized":
            return httpx.Response(202)
        if m == "tools/list":
            return httpx.Response(
                200, json={"jsonrpc": "2.0", "id": 2, "result": {"tools": manifest}}
            )
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            stream=_TinyFragmentStream(
                count=100_000, unit=b"x:", trailer=b"\ndata: " + ok_res + b"\n\n"
            ),
        )

    drv = McpConnectorDriver(
        config=_cfg(max_response_bytes=256_000),
        transport=httpx.MockTransport(_sse_handler),
        resolver=_public_dns,
    )
    tracemalloc.start()
    try:
        res = asyncio.run(
            drv.invoke_tool(connector=conn, tool_name="ping", arguments={}, secret_headers={})
        )
        _, sse_peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert res.is_error is False
    assert sse_peak < 3_500_000


def test_browser_enforces_standard_host_allowlist_and_verifier_deadline() -> None:
    """Standard sessions require runtime-enforced allowed_hosts & bounded verifier deadline."""
    manifest = [
        {"name": "browser_navigate", "description": "Go", "inputSchema": {"type": "object"}}
    ]
    pin = compute_tool_manifest_sha256(manifest)
    conn = _make_connector(
        slug="isolated-browser",
        config={
            "endpoint": "https://browser.example.com/rpc",
            "tool_manifest_sha256": pin,
            "driver": "browser",
            "egress_isolation": "ssrf_pinning_proxy",
        },
    )
    open_web_browser = IsolatedBrowserDriver(
        config=_cfg(),
        resolver=_public_dns,
        verified_egress_policies={"https://browser.example.com/rpc": BrowserEgressPolicy()},
    )
    # 1. standard session with empty allowed_hosts fails closed!
    with pytest.raises(AuthorizationError) as no_hosts:
        asyncio.run(
            open_web_browser.invoke_tool(
                connector=conn,
                tool_name="browser_navigate",
                arguments={"url": "https://docs.example.com"},
                isolation_scope="standard",
                allowed_hosts=(),
            )
        )
    assert no_hosts.value.code == "browser_standard_allowlist_required"

    # 2. standard session against open-web runtime (no host allowlist enforced at fetch) fails!
    with pytest.raises(AuthorizationError) as unenforced:
        asyncio.run(
            open_web_browser.invoke_tool(
                connector=conn,
                tool_name="browser_navigate",
                arguments={"url": "https://docs.example.com"},
                isolation_scope="standard",
                allowed_hosts=("docs.example.com",),
            )
        )
    assert unenforced.value.code == "browser_host_allowlist_unenforced"

    # 3. Runtime allowlist wider than session allowed_hosts fails closed!
    wide_browser = IsolatedBrowserDriver(
        config=_cfg(),
        resolver=_public_dns,
        verified_egress_policies={
            "https://browser.example.com/rpc": BrowserEgressPolicy(
                enforced_allowed_hosts=frozenset({"docs.example.com", "evil.example.com"})
            )
        },
    )
    with pytest.raises(AuthorizationError) as too_wide:
        asyncio.run(
            wide_browser.invoke_tool(
                connector=conn,
                tool_name="browser_navigate",
                arguments={"url": "https://docs.example.com"},
                isolation_scope="standard",
                allowed_hosts=("docs.example.com",),
            )
        )
    assert too_wide.value.code == "browser_host_allowlist_unenforced"

    # 4. Narrow host-enforced runtime rejects out-of-allowlist URL preflight cleanly!
    strict_browser = IsolatedBrowserDriver(
        config=_cfg(),
        resolver=_public_dns,
        verified_egress_policies={
            "https://browser.example.com/rpc": BrowserEgressPolicy(
                enforced_allowed_hosts=frozenset({"docs.example.com"})
            )
        },
    )
    with pytest.raises(AuthorizationError) as bad_host:
        asyncio.run(
            strict_browser.invoke_tool(
                connector=conn,
                tool_name="browser_navigate",
                arguments={"url": "https://other.example.com"},
                isolation_scope="standard",
                allowed_hosts=("docs.example.com",),
            )
        )
    assert bad_host.value.code == "browser_host_not_allowed"

    # 5. Stalled live egress_verifier is bounded by gateway_total_timeout_seconds!
    async def _stalled_verifier(
        _c: ConnectorRecord, _ep: str, _scope: str, _hosts: frozenset[str]
    ) -> bool:
        await asyncio.sleep(30)
        return True

    fast_cfg = RuntimeConfig(
        env="development",
        max_response_bytes=4096,
        gateway_connect_timeout_seconds=0.1,
        gateway_read_timeout_seconds=0.1,
        gateway_total_timeout_seconds=0.1,
    )
    stalled_browser = IsolatedBrowserDriver(
        config=fast_cfg, resolver=_public_dns, egress_verifier=_stalled_verifier
    )
    with pytest.raises(ServiceUnavailableError) as stalled_err:
        asyncio.run(
            stalled_browser.invoke_tool(
                connector=conn,
                tool_name="browser_navigate",
                arguments={"url": "https://docs.example.com"},
            )
        )
    assert stalled_err.value.code == "gateway_timeout"
    assert stalled_err.value.retryable is True
