"""Unit and live-socket tests for web domain policy, SSRF pinning, TLS SNI, and `WebEgressProxy`."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import ssl
import struct
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from sourdough.domain.errors import ValidationError
from sourdough.domain.policy import is_web_domain_allowed, normalize_allowed_web_domains
from sourdough.platform.egress import web_proxy as web_proxy_mod
from sourdough.platform.egress.ssrf import SsrfPolicy, is_ip_allowed, resolve_and_pin_ips
from sourdough.platform.egress.tls_sni import inspect_tls_client_hello
from sourdough.platform.egress.web_proxy import RegisteredWebProxyGrant, WebEgressProxy


def _basic_auth_header(token: str) -> str:
    raw = base64.b64encode(f"sd:{token}".encode()).decode("ascii")
    return f"Proxy-Authorization: Basic {raw}"


def _build_client_hello(
    sni: str | None,
    *,
    include_ech: bool = False,
    duplicate_sni: bool = False,
    extra_sni_entry: str | None = None,
    split_records: bool = False,
) -> bytes:
    """Construct a valid TLS 1.2/1.3 `ClientHello` record (optionally fragmented or mutated)."""
    exts = bytearray()
    if sni is not None:
        host_b = sni.encode("ascii")
        entries = bytearray(struct.pack("!BH", 0, len(host_b)) + host_b)
        if extra_sni_entry is not None:
            extra_b = extra_sni_entry.encode("ascii")
            entries.extend(struct.pack("!BH", 0, len(extra_b)) + extra_b)
        sni_payload = struct.pack("!H", len(entries)) + bytes(entries)
        sni_ext = struct.pack("!HH", 0x0000, len(sni_payload)) + sni_payload
        exts.extend(sni_ext)
        if duplicate_sni:
            exts.extend(sni_ext)
    if include_ech:
        ech_body = b"\x00\x01\x00\x01"
        exts.extend(struct.pack("!HH", 0xFE0D, len(ech_body)) + ech_body)
    body = (
        b"\x03\x03"
        + (b"\x11" * 32)
        + b"\x00"
        + struct.pack("!HH", 2, 0x1301)
        + b"\x01\x00"
        + struct.pack("!H", len(exts))
        + bytes(exts)
    )
    hs = b"\x01" + len(body).to_bytes(3, "big") + body
    if split_records:
        mid = len(hs) // 2
        p1, p2 = hs[:mid], hs[mid:]
        return (
            b"\x16\x03\x01"
            + struct.pack("!H", len(p1))
            + p1
            + b"\x16\x03\x01"
            + struct.pack("!H", len(p2))
            + p2
        )
    return b"\x16\x03\x01" + struct.pack("!H", len(hs)) + hs


def _generate_openssl_client_hello(hostname: str) -> bytes:
    """Generate a real OpenSSL TLS 1.3 `ClientHello` with SNI via `ssl.MemoryBIO`."""
    ctx = ssl.create_default_context()
    in_bio = ssl.MemoryBIO()
    out_bio = ssl.MemoryBIO()
    ssl_obj = ctx.wrap_bio(in_bio, out_bio, server_hostname=hostname)
    with contextlib.suppress(ssl.SSLWantReadError):
        ssl_obj.do_handshake()
    return out_bio.read()


def _start_echo_http_server() -> tuple[HTTPServer, int, list[dict[str, str]]]:
    seen_headers: list[dict[str, str]] = []

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            hdrs = {k.lower(): v for k, v in self.headers.items()}
            seen_headers.append(hdrs)
            body = json.dumps({"path": self.path, "headers": hdrs}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            _ = (format, args)

    srv = HTTPServer(("127.0.0.1", 0), _Handler)
    port = int(srv.server_address[1])
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, port, seen_headers


async def _raw_proxy_exchange(port: int, payload: bytes, *, half_close: bool = False) -> bytes:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        writer.write(payload)
        await writer.drain()
        if half_close and writer.can_write_eof():
            writer.write_eof()
        return await asyncio.wait_for(reader.read(), timeout=5.0)
    finally:
        writer.close()
        with contextlib.suppress(OSError, RuntimeError):
            await writer.wait_closed()


def test_allowed_web_domains_normalization_and_matching() -> None:
    """Domain allowlists normalize cleanly, enforce dot-boundary matching, and fail closed."""
    assert normalize_allowed_web_domains(()) == ()
    assert normalize_allowed_web_domains(["*.GitHub.COM.", "docs.python.org", "github.com"]) == (
        "github.com",
        "docs.python.org",
    )
    assert normalize_allowed_web_domains(["example.com", "*"]) == ("*",)

    assert is_web_domain_allowed("docs.python.org", ("python.org",))
    assert is_web_domain_allowed("python.org", ("python.org",))
    assert not is_web_domain_allowed("evilpython.org", ("python.org",))
    assert not is_web_domain_allowed("python.org", ())
    assert is_web_domain_allowed("any.domain.test", ("*",))
    assert not is_web_domain_allowed("93.184.216.34", ("*",))
    assert not is_web_domain_allowed("127.0.0.1", ("*",))
    assert not is_web_domain_allowed("127.1", ("*",))
    assert not is_web_domain_allowed("2130706433", ("*",))
    assert not is_web_domain_allowed("0x7f000001", ("*",))
    assert not is_web_domain_allowed("0177.0.0.1", ("*",))
    assert not is_web_domain_allowed("1572395042", ("*",))
    assert not is_web_domain_allowed("0x5db8d822", ("*",))
    assert not is_web_domain_allowed(".example.com", ("example.com",))
    assert not is_web_domain_allowed("[::1]", ("*",))
    assert not is_web_domain_allowed("docs.python.org..", ("python.org",))

    for bad in (
        "https://example.com",
        "example.com:443",
        "example.com/path",
        "127.0.0.1",
        "127.1",
        "2130706433",
        "0x7f000001",
        "0177.0.0.1",
        "169.254.169.254",
        "foo.*.com",
        "*.",
        "*...",
        "*. ",
        "example.com..",
        "   ",
    ):
        with pytest.raises(ValidationError):
            normalize_allowed_web_domains([bad])

    with pytest.raises(ValidationError):
        normalize_allowed_web_domains("*.example.com")
    with pytest.raises(ValidationError):
        normalize_allowed_web_domains(["*", "https://invalid.example"])


def test_tls_client_hello_sni_parser_real_openssl_and_fail_closed_cases() -> None:
    """TLS SNI parser handles real OpenSSL 1.3 + fragmented records and rejects ECH/bypasses."""
    real_hello = _generate_openssl_client_hello("Docs.Python.ORG")
    prog_real = inspect_tls_client_hello(real_hello)
    assert prog_real.status == "valid"
    assert prog_real.sni == "docs.python.org"

    # Incremental byte-by-byte / fragmented record delivery
    frag = _build_client_hello("api.example.com.", split_records=True)
    assert inspect_tls_client_hello(frag[:10]).status == "need_more"
    assert inspect_tls_client_hello(frag[: len(frag) // 2]).status == "need_more"
    prog_frag = inspect_tls_client_hello(frag)
    assert prog_frag.status == "valid"
    assert prog_frag.sni == "api.example.com"

    # Fail closed on missing SNI, ECH, dup/multi SNI, canonical/non-canonical IP, record flood
    record_flood = b"".join(b"\x16\x03\x01\x00\x01\x01" for _ in range(17))
    for bad in (
        _build_client_hello(None),
        _build_client_hello("allowed.example", include_ech=True),
        _build_client_hello("allowed.example", duplicate_sni=True),
        _build_client_hello("allowed.example", extra_sni_entry="evil.example"),
        _build_client_hello("127.0.0.1"),
        _build_client_hello("127.1"),
        _build_client_hello("1572395042"),
        _build_client_hello("0x5db8d822"),
        _build_client_hello("docs.python.org.."),
        record_flood,
        b"GET / HTTP/1.1\r\nHost: evil.example\r\n\r\n",
        b"SSH-2.0-OpenSSH_9.0\r\n",
    ):
        assert inspect_tls_client_hello(bad).status == "invalid"


@pytest.mark.asyncio
async def test_web_egress_proxy_auth_domain_ssrf_internal_port_and_half_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Proxy enforces Basic auth, domain allowlist, SSRF/prod rules, header strip & half-close."""
    upstream, up_port, seen_headers = _start_echo_http_server()
    blocked_srv, blocked_port, _ = _start_echo_http_server()
    proxy = WebEgressProxy(ssrf_policy=SsrfPolicy(is_production=False, allow_dev_loopback=True))
    prod_proxy = WebEgressProxy(ssrf_policy=SsrfPolicy(is_production=True))
    try:
        _, proxy_port = await proxy.start(host="127.0.0.1", port=0)
        proxy.set_blocked_loopback_ports((blocked_port, proxy_port), internal_hosts=("127.0.0.1",))
        proxy.register_run(
            RegisteredWebProxyGrant(
                token="tok-ok-1",
                run_id="run_1",
                agent_id="agt_1",
                allowed_domains=("localhost",),
            )
        )

        # Missing & invalid auth -> 407 Proxy Authentication Required
        r_noauth = await _raw_proxy_exchange(
            proxy_port,
            f"GET http://localhost:{up_port}/a HTTP/1.1\r\nHost: localhost\r\n\r\n".encode(),
        )
        assert r_noauth.startswith(b"HTTP/1.1 407 ")
        assert b"Proxy-Authenticate: Basic" in r_noauth

        r_bad = await _raw_proxy_exchange(
            proxy_port,
            (
                f"GET http://localhost:{up_port}/a HTTP/1.1\r\n"
                f"Host: localhost\r\n{_basic_auth_header('wrong')}\r\n\r\n"
            ).encode(),
        )
        assert r_bad.startswith(b"HTTP/1.1 407 ")

        # Disallowed domain -> 403
        r_deny = await _raw_proxy_exchange(
            proxy_port,
            (
                "GET http://example.com/ HTTP/1.1\r\n"
                f"Host: example.com\r\n{_basic_auth_header('tok-ok-1')}\r\n\r\n"
            ).encode(),
        )
        assert r_deny.startswith(b"HTTP/1.1 403 ")

        # Blocked internal Sourdough port -> 403
        r_int = await _raw_proxy_exchange(
            proxy_port,
            (
                f"GET http://localhost:{blocked_port}/api/v1/briefing HTTP/1.1\r\n"
                f"Host: localhost\r\n{_basic_auth_header('tok-ok-1')}\r\n\r\n"
            ).encode(),
        )
        assert r_int.startswith(b"HTTP/1.1 403 ")

        # Allowed HTTP forward + half-close client + Proxy-Authorization stripped + pinned Host
        r_ok = await _raw_proxy_exchange(
            proxy_port,
            (
                f"GET http://localhost:{up_port}/hello?x=1 HTTP/1.1\r\n"
                "Host: spoofed-vhost.example\r\n"
                f"{_basic_auth_header('tok-ok-1')}\r\n"
                "Proxy-Connection: keep-alive\r\n"
                "Connection: X-Secret-Hop\r\n"
                "X-Secret-Hop: drop-me\r\n"
                "X-Safe: keep-me\r\n\r\n"
            ).encode(),
            half_close=True,
        )
        assert r_ok.startswith((b"HTTP/1.0 200 ", b"HTTP/1.1 200 "))
        body = json.loads(r_ok.split(b"\r\n\r\n", 1)[1].decode("utf-8"))
        assert body["path"] == "/hello?x=1"
        assert seen_headers[-1].get("host") == f"localhost:{up_port}"
        assert seen_headers[-1].get("x-safe") == "keep-me"
        assert "proxy-authorization" not in seen_headers[-1]
        assert "proxy-connection" not in seen_headers[-1]
        assert "x-secret-hop" not in seen_headers[-1]

        # Malformed headers, bare LF injection, superscript port, and invalid URLs -> 400
        auth_ok = _basic_auth_header("tok-ok-1")
        for bad_req in (
            f"GET http://localhost:{up_port}/ HTTP/1.1\nX-Split: 1\r\n{auth_ok}\r\n\r\n".encode(),
            (
                f"GET http://localhost:{up_port}/ HTTP/1.1\r\n"
                f"Content-Length : 5\r\n{auth_ok}\r\n\r\n"
            ).encode(),
            b"CONNECT example.com:\xb2 HTTP/1.1\r\n" + auth_ok.encode() + b"\r\n\r\n",
            f"CONNECT [example.com]:443 HTTP/1.1\r\n{auth_ok}\r\n\r\n".encode(),
            f"CONNECT ...:443 HTTP/1.1\r\n{auth_ok}\r\n\r\n".encode(),
            f"GET http://@localhost:{up_port}/ HTTP/1.1\r\n{auth_ok}\r\n\r\n".encode(),
            f"GET http://localhost:0/ HTTP/1.1\r\n{auth_ok}\r\n\r\n".encode(),
            f"GET http://[127.0.0.1]:{up_port}/ HTTP/1.1\r\n{auth_ok}\r\n\r\n".encode(),
            f"GET http://[::1:{up_port}/ HTTP/1.1\r\n{auth_ok}\r\n\r\n".encode(),
            f"CONNECT docs.python.org..:443 HTTP/1.1\r\n{auth_ok}\r\n\r\n".encode(),
            f"CONNECT [fd00:ec2::254%lo0]:443 HTTP/1.1\r\n{auth_ok}\r\n\r\n".encode(),
            f"GET http://[fd00:ec2::254%lo0]:80/ HTTP/1.1\r\n{auth_ok}\r\n\r\n".encode(),
        ):
            r_mal = await _raw_proxy_exchange(proxy_port, bad_req)
            assert r_mal.startswith(b"HTTP/1.1 400 "), (bad_req, r_mal)

        # Pre-start wildcard internal_hosts ('0.0.0.0') must survive start(host='127.0.0.1')
        wild_proxy = WebEgressProxy(
            ssrf_policy=SsrfPolicy(is_production=False, allow_private_hosts=True)
        )
        wild_proxy.set_blocked_loopback_ports((8443,), internal_hosts=("0.0.0.0",))
        try:
            _, wild_port = await wild_proxy.start(host="127.0.0.1", port=0)
            wild_proxy.register_run(
                RegisteredWebProxyGrant(
                    token="tok-w", run_id="run_w", agent_id="agt_w", allowed_domains=("*",)
                )
            )
            monkeypatch.setattr(
                web_proxy_mod,
                "resolve_and_pin_ips",
                lambda host, *, policy: (
                    ("192.168.1.10",)
                    if host == "lan.internal"
                    else resolve_and_pin_ips(host, policy=policy)
                ),
            )
            wild_req = (
                f"CONNECT lan.internal:8443 HTTP/1.1\r\n{_basic_auth_header('tok-w')}\r\n\r\n"
            ).encode()
            r_wild = await _raw_proxy_exchange(wild_port, wild_req)
            assert r_wild.startswith(b"HTTP/1.1 403 ")
        finally:
            await wild_proxy.stop()

        # allow_dev_loopback must NOT open non-443/80 ports on DNS-resolved public IPs
        orig_resolve = resolve_and_pin_ips

        def _fake_pub_resolve(host: str, *, policy: SsrfPolicy) -> tuple[str, ...]:
            if host == "public.example":
                return ("93.184.216.34",)
            return orig_resolve(host, policy=policy)

        monkeypatch.setattr(web_proxy_mod, "resolve_and_pin_ips", _fake_pub_resolve)
        proxy.register_run(
            RegisteredWebProxyGrant(
                token="tok-pub", run_id="run_pub", agent_id="agt_1", allowed_domains=("*",)
            )
        )
        auth_pub = _basic_auth_header("tok-pub")
        r_pub_ssh = await _raw_proxy_exchange(
            proxy_port,
            f"CONNECT public.example:22 HTTP/1.1\r\n{auth_pub}\r\n\r\n".encode(),
        )
        assert r_pub_ssh.startswith(b"HTTP/1.1 403 ")
        assert not is_ip_allowed(
            "fd00:ec2::254%lo0", SsrfPolicy(is_production=False, allow_private_hosts=True)
        )

        # Production policy blocks plaintext HTTP, non-443 CONNECT, loopback, and cloud metadata
        _, prod_port = await prod_proxy.start(host="127.0.0.1", port=0)
        prod_proxy.register_run(
            RegisteredWebProxyGrant(
                token="tok-prod", run_id="run_p", agent_id="agt_p", allowed_domains=("*",)
            )
        )
        for req_line in (
            "GET http://example.com/ HTTP/1.1",
            "CONNECT example.com:80 HTTP/1.1",
            "CONNECT 127.0.0.1:443 HTTP/1.1",
            "CONNECT 169.254.169.254:443 HTTP/1.1",
        ):
            resp = await _raw_proxy_exchange(
                prod_port,
                f"{req_line}\r\nHost: x\r\n{_basic_auth_header('tok-prod')}\r\n\r\n".encode(),
            )
            assert resp.startswith(b"HTTP/1.1 403 "), (req_line, resp)
    finally:
        await proxy.stop()
        await prod_proxy.stop()
        upstream.shutdown()
        blocked_srv.shutdown()


@pytest.mark.asyncio
async def test_web_egress_proxy_connect_sni_enforcement_and_0ms_abort() -> None:
    """`CONNECT` enforces exact TLS ClientHello SNI == authority, blocks ECH, and kills in `0ms`."""
    upstream_received: list[bytes] = []

    async def _echo_tcp(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        buf = bytearray()
        try:
            while data := await reader.read(4096):
                buf.extend(data)
                writer.write(data)
                await writer.drain()
        except OSError, RuntimeError:
            pass
        finally:
            if buf:
                upstream_received.append(bytes(buf))
            writer.close()

    echo_srv = await asyncio.start_server(_echo_tcp, "127.0.0.1", 0)
    assert echo_srv.sockets
    echo_port = int(echo_srv.sockets[0].getsockname()[1])
    proxy = WebEgressProxy(
        ssrf_policy=SsrfPolicy(is_production=False, allow_dev_loopback=True),
        max_tunnels_per_run=1,
        connect_timeout_seconds=0.4,
    )
    try:
        _, proxy_port = await proxy.start(host="127.0.0.1", port=0)
        proxy.register_run(
            RegisteredWebProxyGrant(
                token="tok-tun", run_id="run_tun", agent_id="agt_1", allowed_domains=("localhost",)
            )
        )
        auth_hdr = _basic_auth_header("tok-tun")

        # Mismatched SNI, missing SNI, ECH, and cleartext MUST fail closed with 0 upstream bytes
        for bad_hello in (
            _generate_openssl_client_hello("evil.example"),
            _build_client_hello(None),
            _build_client_hello("localhost", include_ech=True),
            b"GET /secret HTTP/1.1\r\nHost: evil.example\r\n\r\n",
        ):
            r, w = await asyncio.open_connection("127.0.0.1", proxy_port)
            try:
                w.write(
                    (
                        f"CONNECT localhost:{echo_port} HTTP/1.1\r\n"
                        f"Host: localhost:{echo_port}\r\n{auth_hdr}\r\n\r\n"
                    ).encode()
                )
                await w.drain()
                head = await asyncio.wait_for(r.readuntil(b"\r\n\r\n"), timeout=2.0)
                assert head.startswith(b"HTTP/1.1 200 ")
                w.write(bad_hello)
                await w.drain()
                try:
                    tail = await asyncio.wait_for(r.read(64), timeout=2.0)
                    assert tail == b""
                except ConnectionResetError:
                    pass
            finally:
                w.close()
                with contextlib.suppress(OSError, RuntimeError):
                    await w.wait_closed()
        await asyncio.sleep(0.05)
        assert upstream_received == []

        # Matching OpenSSL TLS 1.3 ClientHello SNI streams bidirectionally and kills in 0ms
        good_hello = _generate_openssl_client_hello("localhost")
        reader, writer = await asyncio.open_connection("127.0.0.1", proxy_port)
        try:
            writer.write(
                (
                    f"CONNECT localhost:{echo_port} HTTP/1.1\r\n"
                    f"Host: localhost:{echo_port}\r\n{auth_hdr}\r\n\r\n"
                ).encode()
            )
            await writer.drain()
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=3.0)
            assert head.startswith(b"HTTP/1.1 200 ")

            # Exceeding max_tunnels_per_run rejects 429 BEFORE 200 Connection Established
            r_lim = await _raw_proxy_exchange(
                proxy_port,
                (
                    f"CONNECT localhost:{echo_port} HTTP/1.1\r\n"
                    f"Host: localhost:{echo_port}\r\n{auth_hdr}\r\n\r\n"
                ).encode(),
            )
            assert r_lim.startswith(b"HTTP/1.1 429 ")

            writer.write(good_hello)
            await writer.drain()
            echoed_hello = await asyncio.wait_for(reader.readexactly(len(good_hello)), timeout=3.0)
            assert echoed_hello == good_hello

            writer.write(b"ping-after-hello\n")
            await writer.drain()
            echoed = await asyncio.wait_for(reader.readline(), timeout=3.0)
            assert echoed == b"ping-after-hello\n"

            # 0ms kill aborts the active socket immediately
            proxy.revoke_run("run_tun")
            try:
                tail = await asyncio.wait_for(reader.read(64), timeout=1.0)
                assert tail == b""
            except ConnectionResetError:
                pass
        finally:
            writer.close()
            with contextlib.suppress(OSError, RuntimeError):
                await writer.wait_closed()
    finally:
        await proxy.stop()
        echo_srv.close()
        await echo_srv.wait_closed()


@pytest.mark.asyncio
async def test_web_egress_proxy_dns_timeout_releases_slot_and_idle_expiry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stalled DNS hits 504 and frees tunnel slot; idle tunnels close cleanly on deadline."""
    upstream, up_port, _ = _start_echo_http_server()
    silent_srv = await asyncio.start_server(lambda _r, _w: asyncio.sleep(5.0), "127.0.0.1", 0)
    assert silent_srv.sockets
    silent_port = int(silent_srv.sockets[0].getsockname()[1])
    proxy = WebEgressProxy(
        ssrf_policy=SsrfPolicy(is_production=False, allow_dev_loopback=True),
        max_tunnels_per_run=1,
        connect_timeout_seconds=0.2,
        idle_timeout_seconds=0.25,
    )
    unblock_dns = threading.Event()
    orig_resolve = resolve_and_pin_ips

    def _stalling_resolve(host: str, *, policy: SsrfPolicy) -> tuple[str, ...]:
        if host == "stalled.test":
            unblock_dns.wait(timeout=5.0)
            return ("93.184.216.34",)
        return orig_resolve(host, policy=policy)

    monkeypatch.setattr(web_proxy_mod, "resolve_and_pin_ips", _stalling_resolve)
    try:
        _, proxy_port = await proxy.start(host="127.0.0.1", port=0)
        proxy.register_run(
            RegisteredWebProxyGrant(
                token="tok-dns",
                run_id="run_dns",
                agent_id="agt_dns",
                allowed_domains=("stalled.test", "localhost"),
            )
        )
        auth_dns = _basic_auth_header("tok-dns")

        # Stalled DNS hits connect_timeout_seconds (504) and releases the sole tunnel slot
        r_timeout = await _raw_proxy_exchange(
            proxy_port,
            (
                f"CONNECT stalled.test:443 HTTP/1.1\r\nHost: stalled.test:443\r\n{auth_dns}\r\n\r\n"
            ).encode(),
        )
        assert r_timeout.startswith(b"HTTP/1.1 504 ")

        # Immediate follow-up succeeds (200), not 429 Too Many Tunnels
        r_after = await _raw_proxy_exchange(
            proxy_port,
            (
                f"GET http://localhost:{up_port}/after-dns-timeout HTTP/1.1\r\n"
                f"Host: localhost:{up_port}\r\n{auth_dns}\r\n\r\n"
            ).encode(),
            half_close=True,
        )
        assert r_after.startswith((b"HTTP/1.0 200 ", b"HTTP/1.1 200 "))

        # Idle tunnel expires cleanly after valid ClientHello at idle_timeout_seconds (0.25s)
        reader, writer = await asyncio.open_connection("127.0.0.1", proxy_port)
        try:
            writer.write(
                (f"CONNECT localhost:{silent_port} HTTP/1.1\r\n{auth_dns}\r\n\r\n").encode()
            )
            await writer.drain()
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=2.0)
            assert head.startswith(b"HTTP/1.1 200 ")
            writer.write(_build_client_hello("localhost", split_records=True))
            await writer.drain()
            eof = await asyncio.wait_for(reader.read(64), timeout=2.0)
            assert eof == b""
        finally:
            writer.close()
            with contextlib.suppress(OSError, RuntimeError):
                await writer.wait_closed()

        # Backpressured peer that stops reading must abort cleanly and release the sole tunnel slot
        async def _flood_tcp(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
            try:
                await asyncio.wait_for(r.read(2048), timeout=2.0)
                chunk = b"x" * 65_536
                for _ in range(256):
                    w.write(chunk)
                    await w.drain()
            except OSError, RuntimeError, TimeoutError:
                pass
            finally:
                w.close()

        flood_srv = await asyncio.start_server(_flood_tcp, "127.0.0.1", 0)
        assert flood_srv.sockets
        flood_port = int(flood_srv.sockets[0].getsockname()[1])
        fr, fw = await asyncio.open_connection("127.0.0.1", proxy_port)
        try:
            fw.write((f"CONNECT localhost:{flood_port} HTTP/1.1\r\n{auth_dns}\r\n\r\n").encode())
            await fw.drain()
            fhead = await asyncio.wait_for(fr.readuntil(b"\r\n\r\n"), timeout=2.0)
            assert fhead.startswith(b"HTTP/1.1 200 ")
            fw.write(_build_client_hello("localhost"))
            await fw.drain()
            # Intentionally stop reading from `fr` so proxy->client transport hits backpressure
            await asyncio.sleep(0.8)
            r_post_bp = await _raw_proxy_exchange(
                proxy_port,
                (
                    f"GET http://localhost:{up_port}/after-backpressure HTTP/1.1\r\n"
                    f"Host: localhost:{up_port}\r\n{auth_dns}\r\n\r\n"
                ).encode(),
                half_close=True,
            )
            assert r_post_bp.startswith((b"HTTP/1.0 200 ", b"HTTP/1.1 200 "))
        finally:
            fw.close()
            with contextlib.suppress(OSError, RuntimeError):
                await fw.wait_closed()
            flood_srv.close()
            await flood_srv.wait_closed()
    finally:
        unblock_dns.set()
        await proxy.stop()
        silent_srv.close()
        await silent_srv.wait_closed()
        upstream.shutdown()


@pytest.mark.asyncio
async def test_web_egress_proxy_dual_stack_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stalled first pinned IP must fall back to subsequent permitted IP before returning 504."""
    upstream, up_port, _ = _start_echo_http_server()
    proxy = WebEgressProxy(
        ssrf_policy=SsrfPolicy(is_production=False, allow_dev_loopback=True),
        connect_timeout_seconds=0.4,
    )
    orig_resolve = resolve_and_pin_ips
    orig_open = asyncio.open_connection

    def _dual_resolve(host: str, *, policy: SsrfPolicy) -> tuple[str, ...]:
        if host == "dualstack.test":
            return ("127.0.0.2", "127.0.0.1")
        return orig_resolve(host, policy=policy)

    async def _stalling_first_open(
        host: str, port: int
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        if host == "127.0.0.2":
            await asyncio.sleep(5.0)
        return await orig_open(host, port)

    monkeypatch.setattr(web_proxy_mod, "resolve_and_pin_ips", _dual_resolve)
    monkeypatch.setattr(asyncio, "open_connection", _stalling_first_open)
    try:
        _, proxy_port = await proxy.start(host="127.0.0.1", port=0)
        proxy.register_run(
            RegisteredWebProxyGrant(
                token="tok-dual",
                run_id="run_dual",
                agent_id="agt_dns",
                allowed_domains=("dualstack.test",),
            )
        )
        r_dual = await _raw_proxy_exchange(
            proxy_port,
            (
                f"GET http://dualstack.test:{up_port}/fallback HTTP/1.1\r\n"
                f"Host: dualstack.test:{up_port}\r\n{_basic_auth_header('tok-dual')}\r\n\r\n"
            ).encode(),
            half_close=True,
        )
        assert r_dual.startswith((b"HTTP/1.0 200 ", b"HTTP/1.1 200 "))
    finally:
        await proxy.stop()
        upstream.shutdown()


@pytest.mark.asyncio
async def test_web_egress_proxy_full_duplex_activity_extends_backpressured_drain() -> None:
    """Opposite-direction traffic keeps backpressured drain alive past `idle_timeout_seconds`."""
    proxy = WebEgressProxy(
        ssrf_policy=SsrfPolicy(is_production=False, allow_dev_loopback=True),
        idle_timeout_seconds=0.25,
    )
    received_beats: list[bytes] = []

    async def _duplex_srv(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        async def _blast() -> None:
            with contextlib.suppress(OSError, RuntimeError):
                chunk = b"y" * 65_536
                for _ in range(256):
                    w.write(chunk)
                    await w.drain()

        blast_task = asyncio.create_task(_blast())
        try:
            await asyncio.wait_for(r.read(2048), timeout=2.0)
            while line := await asyncio.wait_for(r.readline(), timeout=1.0):
                received_beats.append(line)
                if len(received_beats) >= 5:
                    break
        except OSError, RuntimeError, TimeoutError:
            pass
        finally:
            blast_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await blast_task
            w.close()

    duplex_srv = await asyncio.start_server(_duplex_srv, "127.0.0.1", 0)
    assert duplex_srv.sockets
    duplex_port = int(duplex_srv.sockets[0].getsockname()[1])
    try:
        _, proxy_port = await proxy.start(host="127.0.0.1", port=0)
        proxy.register_run(
            RegisteredWebProxyGrant(
                token="tok-dup",
                run_id="run_dup",
                agent_id="agt_dns",
                allowed_domains=("localhost",),
            )
        )
        auth_dup = _basic_auth_header("tok-dup")
        dr, dw = await asyncio.open_connection("127.0.0.1", proxy_port)
        try:
            dw.write(f"CONNECT localhost:{duplex_port} HTTP/1.1\r\n{auth_dup}\r\n\r\n".encode())
            await dw.drain()
            dhead = await asyncio.wait_for(dr.readuntil(b"\r\n\r\n"), timeout=2.0)
            assert dhead.startswith(b"HTTP/1.1 200 ")
            dw.write(_build_client_hello("localhost"))
            await dw.drain()
            for i in range(5):
                await asyncio.sleep(0.09)
                dw.write(f"beat-{i}\n".encode())
                await dw.drain()
            await asyncio.sleep(0.05)
            assert len(received_beats) == 5
        finally:
            dw.close()
            with contextlib.suppress(OSError, RuntimeError):
                await dw.wait_closed()
    finally:
        await proxy.stop()
        duplex_srv.close()
        await duplex_srv.wait_closed()
