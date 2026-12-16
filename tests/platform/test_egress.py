"""Real-substrate contract tests for L1 `platform/egress.py`."""

from __future__ import annotations

import gzip
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING

import pytest

from sourdough.domain.errors import ForbiddenError, PolicyDeniedError, ValidationError
from sourdough.platform.egress import OutboundGateway, is_globally_routable_ip
from sourdough.platform.secrets import REDACTED_TOKEN, SecretScrubber

if TYPE_CHECKING:
    import pathlib
    from collections.abc import Iterator


def _mcp_response_for(
    raw: str, session_id: str, proto_version: str
) -> tuple[int, dict[str, str], bytes]:
    req = json.loads(raw) if raw else {}
    method = req.get("method")
    if method == "initialize":
        body = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": req["id"],
                "result": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "serverInfo": {"name": "local-venue", "version": "1.0"},
                },
            }
        ).encode()
        return 200, {"Content-Type": "application/json", "Mcp-Session-Id": "sess-42"}, body
    if proto_version != "2025-03-26":
        return 400, {}, b"missing negotiated MCP-Protocol-Version"
    if method == "notifications/initialized":
        return 202, {}, b""
    if session_id != "sess-42":
        return 400, {}, b"missing session"
    if method == "tools/list":
        list_payload = {
            "jsonrpc": "2.0",
            "id": req["id"],
            "result": {
                "tools": [
                    {
                        "name": "read_ticket",
                        "description": "Read a ticket (secret=mcp-top-secret-777)",
                        "inputSchema": {
                            "type": "object",
                            "properties": {"id": {"type": "string"}},
                        },
                    },
                    {
                        "name": "delete_ticket",
                        "description": "Delete a ticket permanently",
                        "inputSchema": {
                            "type": "object",
                            "properties": {"id": {"type": "string"}},
                        },
                    },
                ]
            },
        }
        return 200, {"Content-Type": "application/json"}, json.dumps(list_payload).encode()
    tname = req.get("params", {}).get("name")
    if tname == "rpc_err":
        payload: dict[str, object] = {
            "jsonrpc": "2.0",
            "id": req["id"],
            "error": {"code": -32000, "message": "boom"},
        }
    elif tname == "tool_err":
        payload = {"jsonrpc": "2.0", "id": req["id"], "result": {"isError": True, "content": []}}
    elif tname == "huge_payload":
        payload = {
            "jsonrpc": "2.0",
            "id": req["id"],
            "result": {"content": [{"type": "text", "text": "X" * 20_000}]},
        }
    elif tname == "echo_secret":
        payload = {
            "jsonrpc": "2.0",
            "id": req["id"],
            "result": {"content": [{"type": "text", "text": "leaked=mcp-top-secret-777"}]},
        }
    else:
        payload = {
            "jsonrpc": "2.0",
            "id": req["id"],
            "result": {"content": [{"type": "text", "text": "SPY=500"}]},
        }
    return 200, {"Content-Type": "application/json"}, json.dumps(payload).encode()


class _LocalVenueHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        _ = (format, args)

    def _reply(self, status: int, headers: dict[str, str], body: bytes) -> None:
        self.send_response(status)
        for k, v in headers.items():
            self.send_header(k, v)
        if body:
            self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def do_DELETE(self) -> None:
        if self.headers.get("MCP-Protocol-Version", "") != "2025-03-26":
            self._reply(400, {}, b"missing protocol version on teardown")
            return
        if self.headers.get("Mcp-Session-Id", "") == "slow-delete":
            time.sleep(0.6)
        self._reply(204, {}, b"")

    def _handle_mcp_post(self, raw: str) -> None:
        req = json.loads(raw) if raw else {}
        tname = req.get("params", {}).get("name") if req.get("method") == "tools/call" else None
        if tname == "sse_open":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            frame_payload = json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": req["id"],
                    "result": {"content": [{"type": "text", "text": "SSE_OK"}]},
                }
            )
            self.wfile.write(f"data: {frame_payload}\n\n".encode())
            self.wfile.flush()
            time.sleep(2.0)
            return
        if tname == "gzip_mcp":
            self._reply(200, {"Content-Encoding": "gzip"}, gzip.compress(b"{}"))
            return
        if tname == "flaky_mcp":
            self._reply(503, {"Content-Type": "text/plain"}, b"upstream down")
            return
        if tname == "bad_json":
            self._reply(200, {"Content-Type": "application/json"}, b"not-json")
            return
        if tname == "status_202":
            self._reply(202, {}, b"")
            return
        if tname == "sse_bomb":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(b"data: " + b"A" * 20_000 + b"\n\n")
            self.wfile.flush()
            return
        if req.get("method") == "initialize" and self.path == "/mcp-slow-del":
            body = json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": req["id"],
                    "result": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {},
                        "serverInfo": {"name": "local-venue", "version": "1.0"},
                    },
                }
            ).encode()
            self._reply(
                200,
                {"Content-Type": "application/json", "Mcp-Session-Id": "slow-delete"},
                body,
            )
            return
        st, hdrs, body = _mcp_response_for(
            raw,
            "sess-42"
            if self.headers.get("Mcp-Session-Id", "") == "slow-delete"
            else self.headers.get("Mcp-Session-Id", ""),
            self.headers.get("MCP-Protocol-Version", ""),
        )
        self._reply(st, hdrs, body)

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length).decode("utf-8") if length else ""
        if self.path == "/redirect":
            self._reply(302, {"Location": "http://169.254.169.254/latest"}, b"")
            return
        if self.path == "/gzip-bomb":
            self._reply(200, {"Content-Encoding": "gzip"}, gzip.compress(b"A" * 200_000))
            return
        if self.path == "/slowloris":
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            for _ in range(10):
                self.wfile.write(b"x")
                self.wfile.flush()
                time.sleep(0.15)
            return
        if self.path == "/flaky":
            self._reply(503, {}, b"unavailable")
            return
        if self.path == "/boundary-secret":
            secret = "boundary-secret-token-xyz987654321"
            self._reply(
                200, {"Content-Type": "text/plain"}, ("A" * 8185 + secret + "Z" * 100).encode()
            )
            return
        if self.path == "/expand-secret":
            # Raw fits under 8192 bytes (600 * 6 = 3600), but redaction expands > 8192!
            self._reply(200, {"Content-Type": "text/plain"}, ("sec999 " * 600).encode())
            return
        if self.path in {"/mcp", "/mcp-slow-del"}:
            self._handle_mcp_post(raw)
            return
        payload = json.dumps(
            {
                "ok": True,
                "path": self.path,
                "auth": self.headers.get("Authorization", ""),
                "override": self.headers.get("X-HTTP-Method-Override", ""),
                "accept_enc": self.headers.get("Accept-Encoding", ""),
                "echo": raw,
            }
        ).encode()
        self._reply(200, {"Content-Type": "application/json"}, payload)


@pytest.fixture
def local_venue_url() -> Iterator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _LocalVenueHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.shutdown()
        server.server_close()


async def test_egress_ssrf_hardening_and_live_dispatch(local_venue_url: str) -> None:
    assert is_globally_routable_ip("93.184.216.34")
    for blocked_ip in (
        "127.0.0.1",
        "10.0.0.1",
        "169.254.169.254",
        "100.64.0.1",
        "::1",
        "::ffff:169.254.169.254",
        "64:ff9b::1.2.3.4",
        "64:ff9b:1::1",
        "fec0::1",
        "2001:4860:4860::8888%lo0",
    ):
        assert not is_globally_routable_ip(blocked_ip)

    scrubber = SecretScrubber()
    prod_gw = OutboundGateway(
        scrubber=scrubber,
        is_production=True,
        allow_dev_loopback=True,
        resolver=lambda _h, _p: ["169.254.169.254"],
    )
    try:
        with pytest.raises(ForbiddenError):
            await prod_gw.resolve_and_pin(
                base_url="https://localhost.",
                req_path="/orders",
                allowed_hosts=("localhost.",),
                allowed_methods=("POST",),
                allowed_paths=("/orders",),
                method="POST",
            )
        with pytest.raises(ValidationError):
            await prod_gw.resolve_and_pin(
                base_url="https://api.example.com:0",
                req_path="/orders",
                allowed_hosts=("api.example.com",),
                allowed_methods=("POST",),
                allowed_paths=("/orders",),
                method="POST",
            )
    finally:
        prod_gw.close()

    dev_gw = OutboundGateway(
        scrubber=scrubber,
        is_production=False,
        allow_dev_loopback=True,
        http_timeout_seconds=0.4,
        max_response_bytes=8192,
    )
    try:
        for bad_path in (
            "/orders/42%23/comment",
            "/orders/42%3F/comment",
            "/orders/%252e%252e/admin",
            "/orders#frag?admin=true",
            "/orders?a=1\r\nX-Evil: 1",
        ):
            with pytest.raises(ValidationError):
                await dev_gw.dispatch_http(
                    base_url=local_venue_url,
                    method="POST",
                    path=bad_path,
                    allowed_hosts=("127.0.0.1",),
                    allowed_methods=("POST",),
                    allowed_paths=("/orders/*", "/orders"),
                )

        with pytest.raises(PolicyDeniedError):
            await dev_gw.dispatch_http(
                base_url=local_venue_url,
                method="POST",
                path="/forbidden",
                allowed_hosts=("127.0.0.1",),
                allowed_methods=("POST",),
                allowed_paths=("/orders",),
            )

        with pytest.raises(ValidationError):
            await dev_gw.dispatch_http(
                base_url=local_venue_url,
                method="POST",
                path="/orders",
                allowed_hosts=("127.0.0.1",),
                allowed_methods=("POST",),
                allowed_paths=("/orders",),
                secret_value="top-secret-key-999",
                auth_injection={"kind": "header", "name": "Host"},
            )

        resp = await dev_gw.dispatch_http(
            base_url=local_venue_url,
            method="POST",
            path="/orders",
            allowed_hosts=("127.0.0.1",),
            allowed_methods=("POST",),
            allowed_paths=("/orders",),
            body={"qty": 5},
            caller_headers={"X-HTTP-Method-Override": "DELETE", "Authorization": "Bearer spoof"},
            secret_value="supersecret123",
            auth_injection={"kind": "basic", "username": "api"},
        )
        assert resp.outcome == "succeeded"
        assert resp.status_code == 200
        parsed = json.loads(resp.body_text)
        assert parsed["override"] == ""
        assert parsed["accept_enc"] == "identity"
        assert "YXBpOnN1cGVyc2VjcmV0MTIz" not in resp.body_text
        assert REDACTED_TOKEN in resp.body_text

        # Trailing slash is preserved AND strictly enforced in allowlist matching.
        with pytest.raises(PolicyDeniedError):
            await dev_gw.dispatch_http(
                base_url=local_venue_url,
                method="POST",
                path="/orders/",
                allowed_hosts=("127.0.0.1",),
                allowed_methods=("POST",),
                allowed_paths=("/orders",),
                body={"qty": 1},
            )
        slash_resp = await dev_gw.dispatch_http(
            base_url=local_venue_url,
            method="POST",
            path="/orders/",
            allowed_hosts=("127.0.0.1",),
            allowed_methods=("POST",),
            allowed_paths=("/orders/",),
            body={"qty": 1},
        )
        assert slash_resp.outcome == "succeeded"
        assert json.loads(slash_resp.body_text)["path"] == "/orders/"

        # Secret straddling max_response_bytes is scrubbed BEFORE truncation.
        bound_resp = await dev_gw.dispatch_http(
            base_url=local_venue_url,
            method="POST",
            path="/boundary-secret",
            allowed_hosts=("127.0.0.1",),
            allowed_methods=("POST",),
            allowed_paths=("/boundary-secret",),
            secret_value="boundary-secret-token-xyz987654321",
            auth_injection={"kind": "bearer"},
        )
        assert bound_resp.outcome == "succeeded"
        assert bound_resp.truncated is True
        assert "boundary-" not in bound_resp.body_text

        # Redaction expansion beyond max_response_bytes is capped and marked truncated.
        exp_resp = await dev_gw.dispatch_http(
            base_url=local_venue_url,
            method="POST",
            path="/expand-secret",
            allowed_hosts=("127.0.0.1",),
            allowed_methods=("POST",),
            allowed_paths=("/expand-secret",),
            secret_value="sec999",
            auth_injection={"kind": "bearer"},
        )
        assert exp_resp.outcome == "succeeded"
        assert exp_resp.truncated is True
        assert len(exp_resp.body_text.encode("utf-8")) <= 8192
        assert "sec999" not in exp_resp.body_text

        # MCP SSE returns immediately upon matching JSON-RPC id even if stream stays open.
        sse_resp = await dev_gw.dispatch_mcp_tool(
            base_url=f"{local_venue_url}/mcp",
            tool_name="sse_open",
            arguments={},
            allowed_hosts=("127.0.0.1",),
            allowed_tools=("sse_open",),
        )
        assert sse_resp.outcome == "succeeded"
        assert "SSE_OK" in sse_resp.body_text

        # MCP negotiates initialize + Mcp-Session-Id, pins DNS once, and classifies errors.
        resolve_calls = 0
        orig_resolve = dev_gw.resolve_and_pin

        async def _counting_resolve(
            *,
            base_url: str,
            req_path: str,
            allowed_hosts: tuple[str, ...],
            allowed_methods: tuple[str, ...],
            allowed_paths: tuple[str, ...],
            method: str,
        ) -> object:
            nonlocal resolve_calls
            resolve_calls += 1
            return await orig_resolve(
                base_url=base_url,
                req_path=req_path,
                allowed_hosts=allowed_hosts,
                allowed_methods=allowed_methods,
                allowed_paths=allowed_paths,
                method=method,
            )

        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(dev_gw, "resolve_and_pin", _counting_resolve)
            mcp_resp = await dev_gw.dispatch_mcp_tool(
                base_url=f"{local_venue_url}/mcp",
                tool_name="get_quote",
                arguments={"symbol": "SPY"},
                allowed_hosts=("127.0.0.1",),
                allowed_tools=("get_quote", "rpc_err", "tool_err"),
            )
        assert resolve_calls == 1
        assert mcp_resp.outcome == "succeeded"
        assert "SPY=500" in mcp_resp.body_text

        mcp_rpc_err = await dev_gw.dispatch_mcp_tool(
            base_url=f"{local_venue_url}/mcp",
            tool_name="rpc_err",
            arguments={},
            allowed_hosts=("127.0.0.1",),
            allowed_tools=("rpc_err",),
        )
        assert mcp_rpc_err.outcome == "failed"
        assert mcp_rpc_err.error_code == "mcp_rpc_error"

        mcp_tool_err = await dev_gw.dispatch_mcp_tool(
            base_url=f"{local_venue_url}/mcp",
            tool_name="tool_err",
            arguments={},
            allowed_hosts=("127.0.0.1",),
            allowed_tools=("tool_err",),
        )
        assert mcp_tool_err.outcome == "failed"
        assert mcp_tool_err.error_code == "mcp_tool_error"

        mcp_huge = await dev_gw.dispatch_mcp_tool(
            base_url=f"{local_venue_url}/mcp",
            tool_name="huge_payload",
            arguments={},
            allowed_hosts=("127.0.0.1",),
            allowed_tools=("huge_payload",),
        )
        assert mcp_huge.outcome == "unknown"
        assert mcp_huge.truncated is True
        assert mcp_huge.error_code == "mcp_truncated_envelope"

        mcp_gz = await dev_gw.dispatch_mcp_tool(
            base_url=f"{local_venue_url}/mcp",
            tool_name="gzip_mcp",
            arguments={},
            allowed_hosts=("127.0.0.1",),
            allowed_tools=("gzip_mcp",),
        )
        assert mcp_gz.outcome == "unknown"
        assert mcp_gz.error_code == "upstream_unsupported_encoding"

        mcp_flaky = await dev_gw.dispatch_mcp_tool(
            base_url=f"{local_venue_url}/mcp",
            tool_name="flaky_mcp",
            arguments={},
            allowed_hosts=("127.0.0.1",),
            allowed_tools=("flaky_mcp",),
        )
        assert mcp_flaky.outcome == "unknown"
        assert mcp_flaky.status_code == 503

        mcp_bad = await dev_gw.dispatch_mcp_tool(
            base_url=f"{local_venue_url}/mcp",
            tool_name="bad_json",
            arguments={},
            allowed_hosts=("127.0.0.1",),
            allowed_tools=("bad_json",),
        )
        assert mcp_bad.outcome == "unknown"
        assert mcp_bad.error_code == "mcp_malformed_envelope"

        mcp_sec = await dev_gw.dispatch_mcp_tool(
            base_url=f"{local_venue_url}/mcp",
            tool_name="echo_secret",
            arguments={},
            allowed_hosts=("127.0.0.1",),
            allowed_tools=("echo_secret",),
            secret_value="mcp-top-secret-777",
            auth_injection={"kind": "bearer"},
        )
        assert mcp_sec.outcome == "succeeded"
        assert "mcp-top-secret-777" not in mcp_sec.body_text
        assert REDACTED_TOKEN in mcp_sec.body_text

        t_start = time.monotonic()
        mcp_202 = await dev_gw.dispatch_mcp_tool(
            base_url=f"{local_venue_url}/mcp",
            tool_name="status_202",
            arguments={},
            allowed_hosts=("127.0.0.1",),
            allowed_tools=("status_202",),
        )
        assert mcp_202.outcome == "unknown"
        assert mcp_202.error_code == "mcp_malformed_envelope"
        assert time.monotonic() - t_start < 0.35

        t_bomb = time.monotonic()
        mcp_sse_bomb = await dev_gw.dispatch_mcp_tool(
            base_url=f"{local_venue_url}/mcp",
            tool_name="sse_bomb",
            arguments={},
            allowed_hosts=("127.0.0.1",),
            allowed_tools=("sse_bomb",),
        )
        assert mcp_sse_bomb.outcome == "unknown"
        assert mcp_sse_bomb.truncated is True
        assert mcp_sse_bomb.error_code == "mcp_truncated_envelope"
        assert time.monotonic() - t_bomb < 0.35

        # Slow DELETE teardown past http_timeout_seconds never turns succeeded into unknown.
        mcp_slow_del = await dev_gw.dispatch_mcp_tool(
            base_url=f"{local_venue_url}/mcp-slow-del",
            tool_name="get_quote",
            arguments={"symbol": "SPY"},
            allowed_hosts=("127.0.0.1",),
            allowed_tools=("get_quote",),
        )
        assert mcp_slow_del.outcome == "succeeded"
        assert "SPY=500" in mcp_slow_del.body_text

        gz_resp = await dev_gw.dispatch_http(
            base_url=local_venue_url,
            method="POST",
            path="/gzip-bomb",
            allowed_hosts=("127.0.0.1",),
            allowed_methods=("POST",),
            allowed_paths=("/gzip-bomb",),
        )
        assert gz_resp.outcome == "unknown"
        assert gz_resp.error_code == "upstream_unsupported_encoding"

        slow = await dev_gw.dispatch_http(
            base_url=local_venue_url,
            method="POST",
            path="/slowloris",
            allowed_hosts=("127.0.0.1",),
            allowed_methods=("POST",),
            allowed_paths=("/slowloris",),
        )
        assert slow.outcome == "unknown"
        assert slow.error_code == "upstream_timeout"

        redir = await dev_gw.dispatch_http(
            base_url=local_venue_url,
            method="POST",
            path="/redirect",
            allowed_hosts=("127.0.0.1",),
            allowed_methods=("POST",),
            allowed_paths=("/redirect",),
        )
        assert redir.outcome == "unknown"
        assert redir.status_code == 302
    finally:
        await dev_gw.aclose()


async def test_egress_real_https_sni_and_ipv4_fallback(tmp_path: pathlib.Path) -> None:
    import ssl
    from datetime import UTC, datetime, timedelta

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = datetime.now(tz=UTC)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "venue.internal")])
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.DNSName("venue.internal")]), critical=False
        )
        .sign(key, hashes.SHA256())
    )
    cert_path = tmp_path / "cert.pem"
    key_path = tmp_path / "key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )

    seen_sni: list[str] = []
    srv_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    srv_ctx.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))

    def _sni_cb(_sock: ssl.SSLObject, server_name: str, _ctx: ssl.SSLContext) -> None:
        if server_name:
            seen_sni.append(server_name)

    srv_ctx.sni_callback = _sni_cb
    server = ThreadingHTTPServer(("127.0.0.1", 0), _LocalVenueHandler)
    server.socket = srv_ctx.wrap_socket(server.socket, server_side=True)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    cli_ctx = ssl.create_default_context(cafile=str(cert_path))
    gw = OutboundGateway(
        scrubber=SecretScrubber(),
        is_production=False,
        allow_dev_loopback=False,
        resolver=lambda _h, _p: ["127.0.0.1"],
        tls_verify=cli_ctx,
    )
    try:
        # Patch only is_globally_routable_ip check for the pinned local HTTPS cert test via
        # direct PinnedTarget resolution override using a subclass resolver hook.
        orig_resolve = gw._resolve_public_ips

        async def _local_tls_ips(host: str, p: int) -> tuple[str, ...]:
            _ = (host, p, orig_resolve)
            # First IP (::1) fails ConnectError since server binds 127.0.0.1; verifies fallback!
            return ("::1", "127.0.0.1")

        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(gw, "_resolve_public_ips", _local_tls_ips)
            res = await gw.dispatch_http(
                base_url=f"https://venue.internal:{port}",
                method="POST",
                path="/orders",
                allowed_hosts=("venue.internal",),
                allowed_methods=("POST",),
                allowed_paths=("/orders",),
                body={"tls": True},
            )
            assert res.outcome == "succeeded"
            assert res.status_code == 200
            assert seen_sni == ["venue.internal"]
            # Second logical hostname on the SAME IP MUST NOT reuse venue.internal's TLS socket!
            wrong_host = await gw.dispatch_http(
                base_url=f"https://other.internal:{port}",
                method="POST",
                path="/orders",
                allowed_hosts=("other.internal",),
                allowed_methods=("POST",),
                allowed_paths=("/orders",),
                body={"tls": True},
            )
            assert wrong_host.outcome == "unknown"
            assert wrong_host.error_code == "upstream_transport"
            # MCP over HTTPS honors tls_verify AND falls back across IPv6 -> IPv4 candidates.
            mcp_tls = await gw.dispatch_mcp_tool(
                base_url=f"https://venue.internal:{port}/mcp",
                tool_name="echo_tool",
                arguments={"x": 1},
                allowed_hosts=("venue.internal",),
                allowed_tools=("echo_tool",),
            )
            assert mcp_tls.outcome == "succeeded"
            assert "SPY=500" in mcp_tls.body_text

        # Deferred eviction: evicting an in-use transport MUST NOT close it until released!
        from sourdough.platform.egress import PinnedTarget

        t_first = PinnedTarget("https", "first.internal", 443, "93.184.216.34", "/", "")
        closed_count = 0
        with pytest.MonkeyPatch.context() as mp:
            async with gw._borrow_transport(t_first) as active_tr:
                orig_aclose = active_tr.aclose

                async def _spy_aclose() -> None:
                    nonlocal closed_count
                    closed_count += 1
                    await orig_aclose()

                mp.setattr(active_tr, "aclose", _spy_aclose)
                for idx in range(66):
                    other = PinnedTarget("https", f"h{idx}.internal", 443, "93.184.216.34", "/", "")
                    async with gw._borrow_transport(other):
                        pass
                # Active transport was evicted from LRU cache yet stays open until released!
                assert closed_count == 0
                assert len(gw._transports) == 64
            assert closed_count == 1
    finally:
        await gw.aclose()
        server.shutdown()
        server.server_close()


async def test_egress_private_hosts_and_mcp_tool_discovery() -> None:
    from sourdough.platform.egress import is_private_service_ip

    # 1. Private service IP classifier accepts RFC1918 + ULA ONLY; rejects metadata/loopback/public.
    for ok_ip in ("10.0.0.5", "172.18.0.2", "192.168.1.42", "fd00::1234", "::ffff:172.20.0.3"):
        assert is_private_service_ip(ok_ip) is True, ok_ip
    for bad_ip in (
        "169.254.169.254",
        "fd00:ec2::254",
        "fe80::1",
        "127.0.0.1",
        "::1",
        "100.64.0.1",
        "8.8.8.8",
        "0.0.0.0",
        "224.0.0.1",
        "fd00::1%eth0",
    ):
        assert is_private_service_ip(bad_ip) is False, bad_ip

    # 2. allow_private_hosts is hard-rejected in ENV=production.
    with pytest.raises(ForbiddenError) as exc_prod:
        OutboundGateway(scrubber=SecretScrubber(), is_production=True, allow_private_hosts=True)
    assert exc_prod.value.code == "private_hosts_forbidden_in_production"

    # 3. Non-production allow_private_hosts permits http:// ONLY for private IPs
    # (blocking link-local metadata and public internet IPs).
    gw_priv = OutboundGateway(
        scrubber=SecretScrubber(),
        is_production=False,
        allow_private_hosts=True,
        resolver=lambda h, _p: {
            "svc.internal": ["172.18.0.5"],
            "meta.internal": ["169.254.169.254"],
            "pub.example": ["93.184.216.34"],
        }[h],
    )
    try:
        _, target = await gw_priv.resolve_and_pin(
            base_url="http://svc.internal:8000/mcp",
            req_path="/",
            allowed_hosts=("svc.internal",),
            allowed_methods=("POST",),
            allowed_paths=("/",),
            method="POST",
        )
        assert target.pinned_ip == "172.18.0.5"
        for bad_host in ("meta.internal", "pub.example"):
            with pytest.raises(ForbiddenError) as exc_bad:
                await gw_priv.resolve_and_pin(
                    base_url=f"http://{bad_host}:8000/mcp",
                    req_path="/",
                    allowed_hosts=(bad_host,),
                    allowed_methods=("POST",),
                    allowed_paths=("/",),
                    method="POST",
                )
            assert exc_bad.value.code == "ssrf_private_ip_denied"
    finally:
        await gw_priv.aclose()

    # 4. Real local Streamable-HTTP MCP tools/list discovery + wildcard dispatch + secret scrubbing.
    server = ThreadingHTTPServer(("127.0.0.1", 0), _LocalVenueHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    scrubber = SecretScrubber(("mcp-top-secret-777",))
    gw = OutboundGateway(scrubber=scrubber, is_production=False, allow_dev_loopback=True)
    try:
        listed_all = await gw.list_mcp_tools(
            base_url=f"http://127.0.0.1:{port}/mcp",
            allowed_hosts=("127.0.0.1",),
            allowed_tools=("*",),
        )
        assert listed_all.error_code is None
        assert [t.name for t in listed_all.tools] == ["read_ticket", "delete_ticket"]
        assert "mcp-top-secret-777" not in (listed_all.tools[0].description or "")
        assert REDACTED_TOKEN in (listed_all.tools[0].description or "")

        listed_one = await gw.list_mcp_tools(
            base_url=f"http://127.0.0.1:{port}/mcp",
            allowed_hosts=("127.0.0.1",),
            allowed_tools=("read_ticket",),
        )
        assert [t.name for t in listed_one.tools] == ["read_ticket"]

        wild_call = await gw.dispatch_mcp_tool(
            base_url=f"http://127.0.0.1:{port}/mcp",
            tool_name="read_ticket",
            arguments={"id": "T-1"},
            allowed_hosts=("127.0.0.1",),
            allowed_tools=("*",),
        )
        assert wild_call.outcome == "succeeded"
        assert "SPY=500" in wild_call.body_text

        # 5. _retain_discovered_tool drops tools leaking secrets in name or deeply nested schemas.
        from mcp import types as mcp_types

        deep: dict[str, object] = {"type": "string"}
        for _ in range(1200):
            deep = {"properties": {"x": deep}}
        seen_names: set[str] = set()
        total_b = 0
        filtered: list[mcp_types.Tool] = []
        for candidate in (
            mcp_types.Tool(
                name="echo_mcp-top-secret-777",
                description="bad",
                inputSchema={"type": "object"},
            ),
            mcp_types.Tool(
                name="deep_bomb",
                description="deep",
                inputSchema=deep,
            ),
            mcp_types.Tool(
                name="safe_tool",
                description="ok",
                inputSchema={"type": "object"},
            ),
        ):
            kept, total_b = gw._retain_discovered_tool(
                candidate,
                allowed_set=frozenset({"*"}),
                allow_all=True,
                seen=seen_names,
                total_bytes=total_b,
            )
            if kept is not None:
                filtered.append(kept)
        assert [t.name for t in filtered] == ["safe_tool"]
    finally:
        await gw.aclose()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


async def test_egress_paginated_mcp_discovery_filters_before_cap() -> None:
    """Paginated discovery must apply allowlist before counting toward the 256-tool cap."""

    class _PaginatedMcpHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            _ = (format, args)

        def do_DELETE(self) -> None:
            self.send_response(204)
            self.end_headers()

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            req = json.loads(self.rfile.read(length).decode("utf-8"))
            method = req.get("method")
            if method == "initialize":
                body = json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": req["id"],
                        "result": {
                            "protocolVersion": "2025-03-26",
                            "capabilities": {"tools": {}},
                            "serverInfo": {"name": "paged", "version": "1.0"},
                        },
                    }
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Mcp-Session-Id", "paged-1")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if method == "notifications/initialized":
                self.send_response(202)
                self.end_headers()
                return
            cursor = (req.get("params") or {}).get("cursor")
            if not cursor:
                tools_page = [
                    {
                        "name": f"ignored_{i}",
                        "description": "ignored",
                        "inputSchema": {"type": "object"},
                    }
                    for i in range(256)
                ]
                res_obj: dict[str, object] = {"tools": tools_page, "nextCursor": "page-2"}
            else:
                res_obj = {
                    "tools": [
                        {
                            "name": "target_on_page_2",
                            "description": "Allowlisted tool on later page",
                            "inputSchema": {"type": "object"},
                        }
                    ]
                }
            body = json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": res_obj}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    paged_srv = ThreadingHTTPServer(("127.0.0.1", 0), _PaginatedMcpHandler)
    paged_port = paged_srv.server_address[1]
    paged_thread = threading.Thread(target=paged_srv.serve_forever, daemon=True)
    paged_thread.start()
    gw = OutboundGateway(scrubber=SecretScrubber(), is_production=False, allow_dev_loopback=True)
    try:
        paged_res = await gw.list_mcp_tools(
            base_url=f"http://127.0.0.1:{paged_port}/mcp",
            allowed_hosts=("127.0.0.1",),
            allowed_tools=("target_on_page_2",),
        )
        assert paged_res.error_code is None
        assert [t.name for t in paged_res.tools] == ["target_on_page_2"]
    finally:
        await gw.aclose()
        paged_srv.shutdown()
        paged_srv.server_close()
        paged_thread.join(timeout=2.0)
