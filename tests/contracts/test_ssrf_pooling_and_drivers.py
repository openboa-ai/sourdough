"""Contract tests for SsrfPooledTransport (TLS SNI/X.509/Keep-Alive), resilience & HTTP driver."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import pathlib
import socket
import ssl
import subprocess
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import httpx
import pytest
from external.drivers.http_webhook import (
    HttpJsonOutboundDriver,
    HttpViewDriver,
    HttpWebhookAdapter,
    WebhookInboundDriver,
)

from sourdough.company.connectors.auth import SecretStoreAuthContext
from sourdough.company.connectors.http_client import (
    ConnectorCallPolicyConfig,
    PinnedSsrfHttpClient,
    SsrfPolicy,
)
from sourdough.company.connectors.transport import (
    ConnectorCircuitBreaker,
    ConnectorResilienceGuard,
    DnsResolver,
    ResilientHttpClient,
    SlidingWindowRateLimiter,
    is_blocked_ip,
)
from sourdough.foundation.contracts.connector import (
    ActionInvokeRequest,
    HttpResponse,
    RawWebhookRequest,
    WebhookParseResult,
)
from sourdough.foundation.errors import (
    CircuitBreakerOpenError,
    ExternalTransportError,
    PolicyDeniedError,
    RateLimitedError,
    ValidationFailedError,
)
from sourdough.runtime.secrets.env import EnvSecretStore


class _FakeClock:
    def __init__(self, start_ns: int = 1_700_000_000_000_000_000) -> None:
        self.now = start_ns

    def now_ns(self) -> int:
        return self.now

    def advance_seconds(self, seconds: int) -> None:
        self.now += seconds * 1_000_000_000


def _make_resolver(ips: list[str]) -> DnsResolver:
    def _resolve(_host: str, _port: int) -> list[str]:
        return list(ips)

    return _resolve


def _generate_loopback_cert(tmp_path: pathlib.Path, cn: str = "loopback.test") -> tuple[str, str]:
    cert_path = tmp_path / f"{cn}.crt"
    key_path = tmp_path / f"{cn}.key"
    cmd = [
        "openssl",
        "req",
        "-x509",
        "-newkey",
        "rsa:2048",
        "-keyout",
        str(key_path),
        "-out",
        str(cert_path),
        "-days",
        "1",
        "-nodes",
        "-subj",
        f"/CN={cn}",
        "-addext",
        f"subjectAltName=DNS:{cn}",
    ]
    subprocess.run(cmd, check=True, capture_output=True)
    return str(cert_path), str(key_path)


class _KeepAliveHttpsServer:
    """Deterministic HTTP/1.1 Keep-Alive TLS server counting accepted TCP sockets & SNI hosts."""

    def __init__(self, certfile: str, keyfile: str) -> None:
        self.accepted_sockets = 0
        self.handled_requests = 0
        self.seen_sni: list[str] = []
        self._stop = threading.Event()
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(16)
        self._sock.settimeout(0.1)
        self.port: int = int(self._sock.getsockname()[1])
        self._ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self._ctx.load_cert_chain(certfile=certfile, keyfile=keyfile)
        self._ctx.sni_callback = self._on_sni
        self._threads: list[threading.Thread] = []
        self._accept_thread = threading.Thread(target=self._accept_loop, daemon=True)

    def _on_sni(self, _sock: ssl.SSLObject, server_name: str, _ctx: ssl.SSLContext) -> int | None:
        if server_name:
            self.seen_sni.append(server_name)
        return None

    def start(self) -> None:
        self._accept_thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._sock.close()
        self._accept_thread.join(timeout=2.0)
        for t in self._threads:
            t.join(timeout=1.0)

    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            try:
                raw_conn, _ = self._sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            self.accepted_sockets += 1
            t = threading.Thread(target=self._serve_conn, args=(raw_conn,), daemon=True)
            t.start()
            self._threads.append(t)

    def _serve_conn(self, raw_conn: socket.socket) -> None:
        try:
            with self._ctx.wrap_socket(raw_conn, server_side=True) as tls_conn:
                tls_conn.settimeout(0.5)
                while not self._stop.is_set():
                    req_buf = b""
                    while b"\r\n\r\n" not in req_buf:
                        try:
                            chunk = tls_conn.recv(4096)
                        except TimeoutError:
                            if self._stop.is_set():
                                return
                            continue
                        if not chunk:
                            return
                        req_buf += chunk
                    self.handled_requests += 1
                    body = json.dumps({"ok": True, "req": self.handled_requests}).encode("utf-8")
                    resp = (
                        b"HTTP/1.1 200 OK\r\n"
                        b"Content-Type: application/json\r\n"
                        b"Connection: keep-alive\r\n"
                        + f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
                        + body
                    )
                    tls_conn.sendall(resp)
        except ssl.SSLError, OSError:
            return


@pytest.mark.asyncio
async def test_ssrf_pooled_transport_tls_sni_keepalive_proxy_immunity_and_rebinding(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Oracle 2: TLS SNI/X.509 verification, Keep-Alive reuse, HTTP_PROXY immunity & SSRF blocks."""
    certfile, keyfile = _generate_loopback_cert(tmp_path, "loopback.test")
    srv = _KeepAliveHttpsServer(certfile, keyfile)
    srv.start()
    trusted_ctx = ssl.create_default_context(cafile=certfile)
    try:
        # 1. Poison proxy env vars; trust_env=False must ignore them completely.
        monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
        monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
        monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:1")

        client = PinnedSsrfHttpClient(
            SsrfPolicy(allowed_hosts=("loopback.test",), allow_private_ips=True),
            resolver=_make_resolver(["127.0.0.1"]),
            ssl_context=trusted_ctx,
        )
        try:
            for idx in range(1, 4):
                resp = await client.request("GET", f"https://loopback.test:{srv.port}/ping")
                assert resp.status_code == 200
                assert json.loads(resp.body.decode("utf-8"))["req"] == idx
            # Strictly 1 TCP socket reused across all 3 requests + SNI matched original hostname!
            assert srv.accepted_sockets == 1
            assert srv.handled_requests == 3
            assert srv.seen_sni == ["loopback.test"]
        finally:
            await client.aclose()

        # 2. Mismatched X.509 hostname fails closed even when pinned to same IP + trusted CA.
        wrong_host_client = PinnedSsrfHttpClient(
            SsrfPolicy(allowed_hosts=("evil.test",), allow_private_ips=True),
            resolver=_make_resolver(["127.0.0.1"]),
            ssl_context=trusted_ctx,
        )
        try:
            with pytest.raises(ExternalTransportError):
                await wrong_host_client.request("GET", f"https://evil.test:{srv.port}/ping")
        finally:
            await wrong_host_client.aclose()

        # 3. Untrusted self-signed cert fails closed under default CA bundle.
        untrusted_client = PinnedSsrfHttpClient(
            SsrfPolicy(allowed_hosts=("loopback.test",), allow_private_ips=True),
            resolver=_make_resolver(["127.0.0.1"]),
        )
        try:
            with pytest.raises(ExternalTransportError):
                await untrusted_client.request("GET", f"https://loopback.test:{srv.port}/ping")
        finally:
            await untrusted_client.aclose()

        # 4. SSRF rebinding / private IP ranges fail closed before opening any TCP socket.
        sockets_before = srv.accepted_sockets
        for bad_ips in (
            ["127.0.0.1"],
            ["93.184.216.34", "127.0.0.1"],
            ["10.0.0.5"],
            ["100.64.0.1"],
            ["172.16.0.1"],
            ["192.168.1.1"],
            ["169.254.169.254"],
            ["::1"],
            ["fc00::1"],
            ["fe80::1%lo0"],
            ["::ffff:127.0.0.1"],
            ["::ffff:169.254.169.254"],
        ):
            rebind_client = PinnedSsrfHttpClient(
                SsrfPolicy(allowed_hosts=("loopback.test",), allow_private_ips=False),
                resolver=_make_resolver(bad_ips),
                ssl_context=trusted_ctx,
            )
            try:
                with pytest.raises(PolicyDeniedError, match="SSRF blocked"):
                    await rebind_client.request("GET", f"https://loopback.test:{srv.port}/ping")
            finally:
                await rebind_client.aclose()
        assert srv.accepted_sockets == sockets_before
        assert is_blocked_ip("::ffff:10.0.0.1") is True
        assert is_blocked_ip("fe80::1%en0") is True
        assert is_blocked_ip("93.184.216.34") is False
    finally:
        srv.stop()


def _breaker_state(breaker: ConnectorCircuitBreaker) -> str:
    return breaker.state


@pytest.mark.asyncio
async def test_resilience_concurrency_rate_limit_and_circuit_breaker() -> None:
    """Enforce per-connector max_concurrency, sliding-window RPM & 3-state circuit breaker."""
    clk = _FakeClock()

    # 1. SlidingWindowRateLimiter
    limiter = SlidingWindowRateLimiter(max_rpm=2, clock=clk)
    limiter.check_and_record("demo")
    limiter.check_and_record("demo")
    with pytest.raises(RateLimitedError):
        limiter.check_and_record("demo")
    clk.advance_seconds(61)
    limiter.check_and_record("demo")

    # 2. 3-State Circuit Breaker (closed -> open -> half_open -> open -> half_open -> closed)
    breaker = ConnectorCircuitBreaker(
        connector_name="demo", failure_threshold=2, recovery_seconds=30, clock=clk
    )
    assert _breaker_state(breaker) == "closed"
    breaker.before_call()
    breaker.record_failure()
    assert _breaker_state(breaker) == "closed"
    breaker.before_call()
    breaker.record_failure()
    assert _breaker_state(breaker) == "open"
    with pytest.raises(CircuitBreakerOpenError, match="circuit breaker is open"):
        breaker.before_call()

    clk.advance_seconds(31)
    assert breaker.before_call() is True
    assert _breaker_state(breaker) == "half_open"
    with pytest.raises(CircuitBreakerOpenError, match="probe already in flight"):
        breaker.before_call()
    breaker.record_failure()
    assert _breaker_state(breaker) == "open"

    clk.advance_seconds(31)
    assert breaker.before_call() is True
    breaker.record_success()
    assert _breaker_state(breaker) == "closed"

    # 3. ResilientHttpClient concurrency cap + breaker integration
    in_flight = 0
    max_observed = 0
    upstream_calls = 0

    class _SlowInner:
        async def request(
            self,
            method: str,
            url: str,
            *,
            headers: Mapping[str, str] | None = None,
            json_body: Any = None,
            content: bytes | None = None,
            timeout_seconds: float = 30.0,
        ) -> HttpResponse:
            nonlocal in_flight, max_observed, upstream_calls
            del method, headers, json_body, content, timeout_seconds
            upstream_calls += 1
            in_flight += 1
            max_observed = max(max_observed, in_flight)
            await asyncio.sleep(0.02)
            in_flight -= 1
            if "fail" in url:
                return HttpResponse(status_code=503, headers={}, body=b"unavailable")
            return HttpResponse(status_code=200, headers={}, body=b"{}")

        def stream_sse(self, *_a: Any, **_kw: Any) -> Any:
            raise NotImplementedError

        async def aclose(self) -> None:
            return None

    guard = ConnectorResilienceGuard(
        connector_name="svc",
        max_concurrency=2,
        rate_limit_rpm=20,
        failure_threshold=2,
        recovery_seconds=30,
        clock=clk,
    )
    rclient = ResilientHttpClient(_SlowInner(), guard)
    results = await asyncio.gather(
        *(rclient.request("GET", "https://api.example.com/ok") for _ in range(4))
    )
    assert all(r.status_code == 200 for r in results)
    assert max_observed == 2

    await rclient.request("GET", "https://api.example.com/fail")
    await rclient.request("GET", "https://api.example.com/fail")
    assert _breaker_state(guard.circuit_breaker) == "open"
    calls_before_open = upstream_calls
    with pytest.raises(CircuitBreakerOpenError, match="circuit breaker is open"):
        await rclient.request("GET", "https://api.example.com/ok")
    assert upstream_calls == calls_before_open


@dataclass
class _CapturedRequest:
    method: str
    url: str
    headers: dict[str, str]
    json_body: Any


def _build_capture_http(
    captured: list[_CapturedRequest],
) -> tuple[PinnedSsrfHttpClient, SecretStoreAuthContext, SecretStoreAuthContext]:
    def _handler(req: httpx.Request) -> httpx.Response:
        body_obj = json.loads(req.content.decode("utf-8")) if req.content else None
        captured.append(
            _CapturedRequest(
                method=req.method,
                url=str(req.url),
                headers=dict(req.headers),
                json_body=body_obj,
            )
        )
        if req.url.path.endswith("/pulls"):
            return httpx.Response(
                200,
                json=[
                    {"number": 1, "title": "First", "user": {"login": "alice"}},
                    {"number": 2, "title": "Second", "user": {"login": "bob"}},
                    {"number": 3, "title": "Third", "user": {"login": "carol"}},
                ],
            )
        return httpx.Response(200, json={"id": "res_1", "ok": True})

    http = PinnedSsrfHttpClient(
        SsrfPolicy(allowed_hosts=("api.example.com",)),
        resolver=_make_resolver(["93.184.216.34"]),
        transport=httpx.MockTransport(_handler),
    )
    store = EnvSecretStore(
        environ={"SOURDOUGH_SECRET_API_TOK": "tok-secret", "SOURDOUGH_SECRET_WH_SEC": "wh-secret"}
    )
    bearer_auth = SecretStoreAuthContext(
        auth_kind="bearer", secret_store=store, secret_ref="envref:API_TOK"
    )
    wh_auth = SecretStoreAuthContext(
        auth_kind="hmac", secret_store=store, secret_ref="envref:WH_SEC"
    )
    return http, bearer_auth, wh_auth


@pytest.mark.asyncio
async def test_http_driver_five_methods_and_path_param_safety() -> None:
    """Verify GET/POST/PUT/PATCH/DELETE and RFC 3986 path traversal fail-closed validation."""
    captured: list[_CapturedRequest] = []
    http, auth, _ = _build_capture_http(captured)
    try:
        out_drv = HttpJsonOutboundDriver()
        out_cfg = out_drv.config_schema().model_validate(
            {
                "base_url": "https://api.example.com",
                "outbound_actions": {
                    "get_item": {
                        "method": "GET",
                        "url": "/orgs/{org}/items/{id}",
                        "read_only": True,
                    },
                    "create_item": {"method": "POST", "url": "/orgs/{org}/items"},
                    "replace_item": {"method": "PUT", "url": "/orgs/{org}/items/{id}"},
                    "patch_item": {"method": "PATCH", "url": "/orgs/{org}/items/{id}"},
                    "delete_item": {"method": "DELETE", "url": "/orgs/{org}/items/{id}"},
                },
            }
        )
        for act, expected_method, args in (
            ("get_item", "GET", {"org": "acme", "id": "42", "expand": "yes"}),
            ("create_item", "POST", {"org": "acme", "title": "Hello"}),
            ("replace_item", "PUT", {"org": "acme", "id": "42", "title": "Replaced"}),
            ("patch_item", "PATCH", {"org": "acme", "id": "42", "title": "Patched"}),
            ("delete_item", "DELETE", {"org": "acme", "id": "42", "force": "1"}),
        ):
            outcome, _sid = await out_drv.invoke(
                ActionInvokeRequest(action_name=act, args=args, idempotency_key="k1"),
                out_cfg,
                http=http,
                auth=auth,
            )
            assert outcome.kind == "succeeded"
            last = captured[-1]
            assert last.method == expected_method
            assert "/orgs/acme/items" in last.url
            if expected_method in {"POST", "PUT", "PATCH"}:
                assert last.json_body is not None
                assert "org" not in last.json_body
            else:
                assert last.json_body is None

        bad_segments = (
            "",
            "   ",
            "a/b",
            "a\\b",
            "..",
            ".",
            "foo%2fbar",
            "foo%2Fbar",
            "a%5cb",
            "a\x00b",
            "%2e%2e",
            "%2e",
            "a\rb",
            "a\nb",
        )
        for bad_val in bad_segments:
            with pytest.raises(ValidationFailedError):
                await out_drv.invoke(
                    ActionInvokeRequest(action_name="get_item", args={"org": bad_val, "id": "1"}),
                    out_cfg,
                    http=http,
                    auth=auth,
                )
    finally:
        await http.aclose()


@pytest.mark.asyncio
async def test_http_views_projection_auth_mode_and_webhook_event_type_precedence() -> None:
    """Verify O(N) dot-path projection, array wrap, auth_mode & declarative webhook routing."""
    captured: list[_CapturedRequest] = []
    http, bearer_auth, wh_auth = _build_capture_http(captured)
    try:
        view_drv = HttpViewDriver()
        view_cfg = view_drv.config_schema().model_validate(
            {
                "base_url": "https://api.example.com",
                "views": {
                    "prs_shared": {
                        "title": "PRs",
                        "layout": "table",
                        "url": "{base_url}/repos/{owner}/{repo}/pulls",
                        "auth_mode": "shared",
                        "root_path": "items",
                        "fields": {"num": "number", "author": "user.login"},
                        "max_rows": 2,
                    },
                    "prs_public": {
                        "title": "Public PRs",
                        "layout": "table",
                        "url": "{base_url}/repos/{owner}/{repo}/pulls",
                        "auth_mode": "none",
                        "root_path": "items",
                        "fields": {"num": "number", "author": "user.login"},
                    },
                },
            }
        )
        shared_res = await view_drv.fetch_view(
            view_cfg,
            "prs_shared",
            {"owner": "openboa", "repo": "sourdough"},
            http=http,
            auth=bearer_auth,
        )
        assert shared_res["columns"] == [
            {"key": "num", "label": "num"},
            {"key": "author", "label": "author"},
        ]
        assert shared_res["rows"] == [
            {"num": 1, "author": "alice"},
            {"num": 2, "author": "bob"},
        ]
        assert captured[-1].headers.get("authorization") == "Bearer tok-secret"

        pub_res = await view_drv.fetch_view(
            view_cfg,
            "prs_public",
            {"owner": "openboa", "repo": "sourdough"},
            http=http,
            auth=bearer_auth,
        )
        assert len(pub_res["rows"]) == 3
        assert "authorization" not in captured[-1].headers

        wh_drv = WebhookInboundDriver()
        raw_body = json.dumps({"type": "generic_type", "meta": {"kind": "nested.ev"}}).encode()
        sig = "sha256=" + hmac.new(b"wh-secret", raw_body, hashlib.sha256).hexdigest()

        wh_cfg_header = wh_drv.config_schema().model_validate(
            {"signature_preset": "github_sha256", "event_type_header": "x-github-event"}
        )
        evs_hdr = await wh_drv.parse_webhook(
            wh_cfg_header,
            RawWebhookRequest(
                headers={"x-hub-signature-256": sig, "x-github-event": "pull_request"},
                raw_body=raw_body,
                received_at_ns=1_700_000_000_000_000_000,
            ),
            webhook_auth=wh_auth,
        )
        assert not isinstance(evs_hdr, WebhookParseResult)
        assert next(iter(evs_hdr)).event_type == "pull_request"

        wh_cfg_path = wh_drv.config_schema().model_validate(
            {"signature_preset": "github_sha256", "event_type_json_path": "meta.kind"}
        )
        evs_path = await wh_drv.parse_webhook(
            wh_cfg_path,
            RawWebhookRequest(
                headers={"x-hub-signature-256": sig, "x-github-event": "ignored_when_unset"},
                raw_body=raw_body,
                received_at_ns=1_700_000_000_000_000_000,
            ),
            webhook_auth=wh_auth,
        )
        assert not isinstance(evs_path, WebhookParseResult)
        assert next(iter(evs_path)).event_type == "nested.ev"

        # Legacy HttpWebhookAdapter without event_type_header evaluates payload["type"].
        v1_adapter = HttpWebhookAdapter()
        v1_cfg = v1_adapter.config_schema().model_validate({"webhook_preset": "github_sha256"})
        evs_v1 = await v1_adapter.parse_webhook(
            v1_cfg,
            RawWebhookRequest(
                headers={"x-hub-signature-256": sig, "x-github-event": "ignored_without_config"},
                raw_body=raw_body,
                received_at_ns=1_700_000_000_000_000_000,
            ),
            webhook_auth=wh_auth,
        )
        assert not isinstance(evs_v1, WebhookParseResult)
        assert next(iter(evs_v1)).event_type == "generic_type"

        pol = ConnectorCallPolicyConfig.model_validate(
            {
                "max_concurrency": 4,
                "rate_limit_rpm": 60,
                "circuit_breaker_failure_threshold": 3,
                "circuit_breaker_recovery_seconds": 15,
                "pace_caps": {"max_per_window": 10, "window_seconds": 60, "max_open_pending": 2},
            }
        )
        assert pol.pace_caps is not None
        assert pol.pace_caps.max_per_window == 10

        # Missing root_path on table view returns empty table shape rather than broken dict.
        empty_cfg = view_drv.config_schema().model_validate(
            {
                "base_url": "https://api.example.com",
                "views": {
                    "missing_list": {
                        "title": "Empty",
                        "layout": "table",
                        "url": "/items",
                        "root_path": "nested.rows",
                        "fields": {"id": "id"},
                    }
                },
            }
        )
        empty_res = await view_drv.fetch_view(
            empty_cfg, "missing_list", {}, http=http, auth=bearer_auth
        )
        assert empty_res == {"columns": [{"key": "id", "label": "id"}], "rows": []}
    finally:
        await http.aclose()


class _MultiRouteHttpsServer:
    """Loopback HTTPS server supporting SSE, cross-origin redirects & IPv4/IPv6 binding."""

    def __init__(
        self,
        certfile: str,
        keyfile: str,
        *,
        family: socket.AddressFamily = socket.AF_INET,
        bind_host: str = "127.0.0.1",
    ) -> None:
        self.seen_requests: list[tuple[str, dict[str, str]]] = []
        self.release_sse = threading.Event()
        self._stop = threading.Event()
        self._sock = socket.socket(family, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind((bind_host, 0))
        self._sock.listen(16)
        self._sock.settimeout(0.1)
        self.port: int = int(self._sock.getsockname()[1])
        self._ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self._ctx.load_cert_chain(certfile=certfile, keyfile=keyfile)
        self._threads: list[threading.Thread] = []
        self._accept_thread = threading.Thread(target=self._accept_loop, daemon=True)

    def start(self) -> None:
        self._accept_thread.start()

    def stop(self) -> None:
        self.release_sse.set()
        self._stop.set()
        self._sock.close()
        self._accept_thread.join(timeout=2.0)
        for t in self._threads:
            t.join(timeout=1.0)

    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            try:
                raw_conn, _ = self._sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            t = threading.Thread(target=self._serve_conn, args=(raw_conn,), daemon=True)
            t.start()
            self._threads.append(t)

    def _serve_conn(self, raw_conn: socket.socket) -> None:
        try:
            with self._ctx.wrap_socket(raw_conn, server_side=True) as tls_conn:
                tls_conn.settimeout(0.5)
                req_buf = b""
                while b"\r\n\r\n" not in req_buf:
                    chunk = tls_conn.recv(4096)
                    if not chunk:
                        return
                    req_buf += chunk
                head = req_buf.split(b"\r\n\r\n", 1)[0].decode("latin1")
                lines = head.split("\r\n")
                path = lines[0].split(" ")[1]
                hdrs = {
                    k.strip().lower(): v.strip()
                    for line in lines[1:]
                    if ":" in line
                    for k, v in [line.split(":", 1)]
                }
                self.seen_requests.append((path, hdrs))
                if path == "/sse":
                    tls_conn.sendall(
                        b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
                        b"Connection: close\r\n\r\n"
                        b'id: 1\nevent: ping\ndata: {"ok":true}\n\n'
                    )
                    self.release_sse.wait(timeout=3.0)
                    tls_conn.sendall(b'id: 2\nevent: done\ndata: {"ok":true}\n\n')
                    return
                if path == "/redir-cross":
                    loc = f"https://other.test:{self.port}/target"
                    tls_conn.sendall(
                        f"HTTP/1.1 302 Found\r\nLocation: {loc}\r\nContent-Length: 0\r\n"
                        "Connection: close\r\n\r\n".encode("ascii")
                    )
                    return
                body = json.dumps({"path": path, "auth": hdrs.get("authorization")}).encode("utf-8")
                tls_conn.sendall(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\n"
                    + f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
                    + body
                )
        except ssl.SSLError, OSError:
            return


def _generate_multi_san_cert(tmp_path: pathlib.Path) -> tuple[str, str]:
    cert_path = tmp_path / "multi.crt"
    key_path = tmp_path / "multi.key"
    cmd = [
        "openssl",
        "req",
        "-x509",
        "-newkey",
        "rsa:2048",
        "-keyout",
        str(key_path),
        "-out",
        str(cert_path),
        "-days",
        "1",
        "-nodes",
        "-subj",
        "/CN=loopback.test",
        "-addext",
        "subjectAltName=DNS:loopback.test,DNS:other.test,IP:::1",
    ]
    subprocess.run(cmd, check=True, capture_output=True, timeout=15)
    return str(cert_path), str(key_path)


@pytest.mark.asyncio
async def test_ssrf_pooled_transport_sse_isolation_cross_origin_redirect_and_ipv6_tls(
    tmp_path: pathlib.Path,
) -> None:
    """Prove live SSE isolation (max_connections=1), cross-origin auth strip & IPv6 TLS pinning."""
    certfile, keyfile = _generate_multi_san_cert(tmp_path)
    trusted_ctx = ssl.create_default_context(cafile=certfile)
    srv = _MultiRouteHttpsServer(certfile, keyfile)
    srv.start()
    try:
        client = PinnedSsrfHttpClient(
            SsrfPolicy(
                allowed_hosts=("loopback.test", "other.test"),
                allow_private_ips=True,
                allow_redirects=True,
            ),
            resolver=_make_resolver(["127.0.0.1"]),
            ssl_context=trusted_ctx,
            max_connections=1,
            max_keepalive_connections=1,
        )
        try:
            # 1. Open SSE stream while max_connections=1; concurrent request() must NOT block!
            got_first = asyncio.Event()
            frames: list[tuple[str | None, str, str]] = []

            async def _consume_sse() -> None:
                async for frame in client.stream_sse(f"https://loopback.test:{srv.port}/sse"):
                    frames.append(frame)
                    got_first.set()

            sse_task = asyncio.create_task(_consume_sse())
            await asyncio.wait_for(got_first.wait(), timeout=2.0)
            req_resp = await asyncio.wait_for(
                client.request("GET", f"https://loopback.test:{srv.port}/concurrent"),
                timeout=2.0,
            )
            assert req_resp.status_code == 200
            srv.release_sse.set()
            await asyncio.wait_for(sse_task, timeout=2.0)
            assert [f[0] for f in frames] == ["1", "2"]

            # 2. Cross-origin redirect strips Authorization across pooled connections.
            redir_resp = await client.request(
                "GET",
                f"https://loopback.test:{srv.port}/redir-cross",
                headers={"Authorization": "Bearer top-secret"},
            )
            assert redir_resp.status_code == 200
            assert json.loads(redir_resp.body.decode("utf-8")) == {"path": "/target", "auth": None}
        finally:
            await client.aclose()
    finally:
        srv.stop()

    # 3. Live IPv6 (::1) TLS connection pinning.
    try:
        srv6 = _MultiRouteHttpsServer(certfile, keyfile, family=socket.AF_INET6, bind_host="::1")
    except OSError:
        return
    srv6.start()
    try:
        client6 = PinnedSsrfHttpClient(
            SsrfPolicy(allowed_hosts=("loopback.test",), allow_private_ips=True),
            resolver=_make_resolver(["::1"]),
            ssl_context=trusted_ctx,
        )
        try:
            r6 = await client6.request("GET", f"https://loopback.test:{srv6.port}/v6ping")
            assert r6.status_code == 200
            assert json.loads(r6.body.decode("utf-8"))["path"] == "/v6ping"
        finally:
            await client6.aclose()
    finally:
        srv6.stop()


@pytest.mark.asyncio
async def test_pooled_http_client_disables_implicit_cookie_persistence_and_view_defaults() -> None:
    """Set-Cookie from call #1 must never leak onto pooled call #2; view default_params work."""
    seen_cookies: list[str | None] = []
    seen_paths: list[str] = []

    def _handler(req: httpx.Request) -> httpx.Response:
        seen_cookies.append(req.headers.get("cookie"))
        seen_paths.append(req.url.path)
        if req.url.path == "/login":
            return httpx.Response(
                200, headers={"Set-Cookie": "sid=secret-session; Path=/"}, json={}
            )
        return httpx.Response(200, json=[{"id": 1}])

    client = PinnedSsrfHttpClient(
        SsrfPolicy(allowed_hosts=("api.example.com",)),
        transport=httpx.MockTransport(_handler),
        resolver=_make_resolver(["93.184.216.34"]),
    )
    try:
        await client.request("GET", "https://api.example.com/login")
        await client.request("GET", "https://api.example.com/public")
        assert seen_cookies == [None, None]

        # Verify HttpViewDriver default_params precedence: channel < view < caller.
        view_drv = HttpViewDriver()
        cfg = view_drv.config_schema().model_validate(
            {
                "base_url": "https://api.example.com",
                "default_params": {"owner": "ch-org", "repo": "ch-repo"},
                "views": {
                    "prs": {
                        "title": "PRs",
                        "layout": "table",
                        "url": "{base_url}/repos/{owner}/{repo}/pulls",
                        "default_params": {"repo": "view-repo"},
                        "root_path": "items",
                    }
                },
            }
        )
        await view_drv.fetch_view(cfg, "prs", {}, http=client, auth=None)
        assert seen_paths[-1] == "/repos/ch-org/view-repo/pulls"
        await view_drv.fetch_view(cfg, "prs", {"repo": "caller-repo"}, http=client, auth=None)
        assert seen_paths[-1] == "/repos/ch-org/caller-repo/pulls"

        # Array-backed table view with unset root_path and fields normalizes to columns+rows.
        raw_table_cfg = view_drv.config_schema().model_validate(
            {
                "base_url": "https://api.example.com",
                "views": {
                    "raw_table": {
                        "title": "Raw Table",
                        "layout": "table",
                        "url": "{base_url}/public",
                    }
                },
            }
        )
        raw_table = await view_drv.fetch_view(
            raw_table_cfg, "raw_table", {}, http=client, auth=None
        )
        assert raw_table == {"columns": [{"key": "id", "label": "id"}], "rows": [{"id": 1}]}

        # MCP resource_view array-backed table resource also normalizes to columns+rows.
        from external.drivers.mcp.plugin import McpResourceViewDriver

        from sourdough.company.connectors.view_cache import validate_view_layout

        mcp_res_http = PinnedSsrfHttpClient(
            SsrfPolicy(allowed_hosts=("api.example.com",)),
            transport=httpx.MockTransport(
                lambda _req: httpx.Response(
                    200,
                    json={
                        "jsonrpc": "2.0",
                        "id": 1,
                        "result": {
                            "contents": [{"uri": "mcp://rows", "text": '[{"id": 1, "name": "A"}]'}]
                        },
                    },
                )
            ),
            resolver=_make_resolver(["93.184.216.34"]),
        )
        try:
            mcp_view_drv = McpResourceViewDriver()
            mcp_cfg = mcp_view_drv.config_schema().model_validate(
                {
                    "server_url": "https://api.example.com/mcp",
                    "views": {"rows": {"title": "Rows", "layout": "table", "uri": "mcp://rows"}},
                }
            )
            mcp_table = await mcp_view_drv.fetch_view(
                mcp_cfg, "rows", {}, http=mcp_res_http, auth=None
            )
            assert mcp_table == {
                "columns": [{"key": "id", "label": "id"}, {"key": "name", "label": "name"}],
                "rows": [{"id": 1, "name": "A"}],
            }
            validate_view_layout("table", mcp_table)
        finally:
            await mcp_res_http.aclose()
    finally:
        await client.aclose()
