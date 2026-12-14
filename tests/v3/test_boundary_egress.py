"""Real-substrate contract tests for L1 `boundary/egress.py`."""

from __future__ import annotations

import gzip
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING

import pytest

from sourdough.boundary.egress import OutboundGateway, is_globally_routable_ip
from sourdough.boundary.secrets import REDACTED_TOKEN, SecretScrubber
from sourdough.kernel.errors import ForbiddenError, PolicyDeniedError, ValidationError

if TYPE_CHECKING:
    from collections.abc import Iterator


@pytest.fixture
def local_venue_url() -> Iterator[str]:
    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            _ = (format, args)

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8") if length else ""
            if self.path == "/redirect":
                self.send_response(302)
                self.send_header("Location", "http://169.254.169.254/latest")
                self.end_headers()
                return
            if self.path == "/gzip-bomb":
                gz = gzip.compress(b"A" * 200_000)
                self.send_response(200)
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Content-Length", str(len(gz)))
                self.end_headers()
                self.wfile.write(gz)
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
                self.send_response(503)
                self.end_headers()
                self.wfile.write(b"unavailable")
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
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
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

        mcp_resp = await dev_gw.dispatch_mcp_tool(
            base_url=f"{local_venue_url}/mcp",
            tool_name="get_quote",
            arguments={"symbol": "SPY"},
            allowed_hosts=("127.0.0.1",),
            allowed_tools=("get_quote",),
        )
        assert mcp_resp.outcome == "succeeded"
        assert json.loads(mcp_resp.body_text)["path"] == "/mcp"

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
        dev_gw.close()
