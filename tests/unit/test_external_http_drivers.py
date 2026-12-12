"""Unit tests for hardened L6 external connector protocol drivers (`$0` offline boundary)."""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import hmac
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import httpx

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
import pytest
from external.drivers.channel import ChannelConnectorDriver, verify_channel_webhook_signature
from external.drivers.git_https import GitHttpsDriver
from external.drivers.http_connector import (
    HttpConnectorDriver,
    build_pinned_ip_request,
    sanitize_outbound_headers,
)

from sourdough.foundation.clock import FixedClock
from sourdough.foundation.config import RuntimeConfig
from sourdough.foundation.errors import (
    AuthenticationError,
    AuthorizationError,
    NotFoundError,
    PayloadTooLargeError,
    ServiceUnavailableError,
    ValidationError,
)
from sourdough.security.gateway import (
    ConnectorRecord,
    PinnedEndpoint,
)


def _public_dns(_host: str, _port: int) -> list[str]:
    return ["93.184.216.34"]


def _cfg(*, max_response_bytes: int = 1024) -> RuntimeConfig:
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


def _pkt(payload: bytes) -> bytes:
    return f"{len(payload) + 4:04x}".encode("ascii") + payload


def test_http_connector_headers_ipv6_host_and_gzip_bomb_rejection() -> None:
    """Verify IPv6 Host bracketing, header sanitization without secret echo, & gzip bomb cap."""
    pinned_v6 = PinnedEndpoint(
        url="https://[2001:db8::1]:8443/v1",
        scheme="https",
        host="2001:db8::1",
        port=8443,
        pinned_ip="2001:db8::1",
    )
    _, host_hdrs, _ = build_pinned_ip_request(pinned_v6)
    assert host_hdrs["Host"] == "[2001:db8::1]:8443"

    # Case-insensitive merge: secret overrides extra, Host pinned last, framing headers stripped.
    merged = sanitize_outbound_headers(
        base_headers={"User-Agent": "Sourdough"},
        extra_headers={
            "authorization": "Bearer attacker",
            "Transfer-Encoding": "chunked",
            "Host": "evil.example",
            "X-Custom": "ok",
        },
        secret_headers={"Authorization": "Bearer real-token"},
        host_headers={"Host": "api.example.com"},
    )
    assert merged["Authorization"] == "Bearer real-token"
    assert merged["Host"] == "api.example.com"
    assert merged["Accept-Encoding"] == "identity"
    assert "Transfer-Encoding" not in merged
    assert merged["X-Custom"] == "ok"

    # Control char in secret header raises ValidationError WITHOUT echoing secret plaintext.
    with pytest.raises(ValidationError) as hdr_err:
        sanitize_outbound_headers(
            base_headers={},
            secret_headers={"Authorization": "Bearer super_secret_leak\r\nX-Evil: 1"},
            host_headers={"Host": "api.example.com"},
        )
    assert "super_secret_leak" not in str(hdr_err.value)

    # Gzip decompression bomb (small compressed payload expanding > max_response_bytes) fails 413.
    bomb = gzip.compress(b"A" * 65_536)
    assert len(bomb) < 512

    class _RawAsyncStream(httpx.AsyncByteStream):
        def __init__(self, data: bytes) -> None:
            self._data = data

        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield self._data

    def _bomb_handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["accept-encoding"] == "identity"
        return httpx.Response(
            200,
            headers={"Content-Encoding": "gzip", "Content-Type": "text/plain"},
            stream=_RawAsyncStream(bomb),
        )

    drv = HttpConnectorDriver(
        config=_cfg(max_response_bytes=1024),
        transport=httpx.MockTransport(_bomb_handler),
        resolver=_public_dns,
    )
    with pytest.raises(PayloadTooLargeError) as bomb_err:
        asyncio.run(
            drv.request(
                method="GET",
                url="https://api.example.com/bomb",
                secret_headers={},
            )
        )
    assert bomb_err.value.code == "response_too_large"

    # Stacked Content-Encoding is rejected outright.
    def _stacked_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Encoding": "gzip, gzip"},
            stream=_RawAsyncStream(bomb),
        )

    drv_stack = HttpConnectorDriver(
        config=_cfg(),
        transport=httpx.MockTransport(_stacked_handler),
        resolver=_public_dns,
    )
    with pytest.raises(ValidationError) as enc_err:
        asyncio.run(
            drv_stack.request(
                method="GET",
                url="https://api.example.com/stacked",
                secret_headers={},
            )
        )
    assert enc_err.value.code == "unsupported_content_encoding"


def test_channel_webhook_uniform_401_on_non_ascii_and_strict_timestamp() -> None:
    """Verify non-ASCII signatures return uniform 401 (never TypeError 500) & strict epoch."""
    clock = FixedClock(datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC))
    ts = str(int(clock.now_utc().timestamp()))
    body = b'{"event":"ping"}'
    secret = "whsec_test_123"
    sig = hmac.new(secret.encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()

    digest = verify_channel_webhook_signature(
        raw_body=body,
        timestamp_header=ts,
        signature_header=f"SHA256={sig.upper()}",
        shared_secret=secret,
        max_body_bytes=1024,
        clock=clock,
    )
    assert len(digest) == 64

    # Non-ASCII signature MUST raise AuthenticationError (401), never TypeError (500).
    with pytest.raises(AuthenticationError):
        verify_channel_webhook_signature(
            raw_body=body,
            timestamp_header=ts,
            signature_header="sha256=é",
            shared_secret=secret,
            max_body_bytes=1024,
            clock=clock,
        )

    # Non-canonical timestamps (+ts, underscores, Unicode digits) fail closed with 401.
    unicode_digits = "\u0661\u0667" + ("\u0660" * 8)
    for bad_ts in (f"+{ts}", f"{ts[:4]}_{ts[4:]}", unicode_digits):
        with pytest.raises(AuthenticationError):
            verify_channel_webhook_signature(
                raw_body=body,
                timestamp_header=bad_ts,
                signature_header=f"sha256={sig}",
                shared_secret=secret,
                max_body_bytes=1024,
                clock=clock,
            )

    # Outbound ChannelConnectorDriver delivers cleanly via injected transport/resolver.
    def _ok_channel(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(202, content=b"ok")

    ch = ChannelConnectorDriver(
        config=_cfg(),
        transport=httpx.MockTransport(_ok_channel),
        resolver=_public_dns,
    )
    status = asyncio.run(
        ch.send_notification(
            webhook_url="https://hooks.example.com/notify",
            event_kind="waiting_on_you",
            payload={"reason": "pending_proposal"},
            bearer_token="tok_abc",
        )
    )
    assert status == 202


def test_git_https_driver_pktline_status_and_url_validation() -> None:
    """Verify GitHttpsDriver validates URLs, HTTP statuses, content-type, and pkt-line framing."""
    sha_main = "a" * 40
    valid_body = (
        _pkt(b"# service=git-upload-pack\n")
        + b"0000"
        + _pkt(f"{sha_main} refs/heads/main\x00multi_ack\n".encode())
        + _pkt(f"{'0' * 40} capabilities^{{}}\n".encode())
        + b"0000"
    )
    responses: list[httpx.Response] = [
        httpx.Response(
            200,
            headers={"Content-Type": "application/x-git-upload-pack-advertisement"},
            content=valid_body,
        ),
        httpx.Response(404, content=b"not found"),
        httpx.Response(
            200,
            headers={"Content-Type": "application/x-git-upload-pack-advertisement"},
            content=_pkt(b"# service=git-upload-pack\n") + b"0000",  # valid empty repo
        ),
        httpx.Response(
            200,
            headers={"Content-Type": "application/x-git-upload-pack-advertisement"},
            content=_pkt(b"# service=git-upload-pack\n"),  # truncated (no flush)
        ),
    ]

    drv = GitHttpsDriver(
        config=_cfg(),
        transport=httpx.MockTransport(lambda _r: responses.pop(0)),
        resolver=_public_dns,
    )
    refs = asyncio.run(drv.discover_refs(remote_url="https://git.example.com/org/repo"))
    assert refs.refs == {"refs/heads/main": sha_main}

    with pytest.raises(NotFoundError):
        asyncio.run(drv.discover_refs(remote_url="https://git.example.com/org/missing"))

    empty = asyncio.run(drv.discover_refs(remote_url="https://git.example.com/org/empty"))
    assert empty.refs == {}

    with pytest.raises(ValidationError) as trunc_err:
        asyncio.run(drv.discover_refs(remote_url="https://git.example.com/org/trunc"))
    assert trunc_err.value.code == "git_invalid_pktline"

    # Reject query/fragment/userinfo/colon-username before any network call.
    with pytest.raises(ValidationError):
        asyncio.run(drv.discover_refs(remote_url="https://git.example.com/org/repo?x=1"))
    with pytest.raises(ValidationError):
        asyncio.run(drv.discover_refs(remote_url="https://git.example.com/org/repo#frag"))
    with pytest.raises(ValidationError):
        asyncio.run(
            drv.discover_refs(
                remote_url="https://git.example.com/org/repo",
                username="bad:user",
                token="tok",
            )
        )


def test_http_timeout_retryability_and_gzip_integrity() -> None:
    """Write timeouts stay non-retryable; truncated gzip fails and concatenated gzip decodes."""

    def _read_timeout(req: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=req)

    def _connect_timeout(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("connect timed out", request=req)

    drv_read = HttpConnectorDriver(
        config=_cfg(),
        transport=httpx.MockTransport(_read_timeout),
        resolver=_public_dns,
    )
    with pytest.raises(ServiceUnavailableError) as post_exc:
        asyncio.run(
            drv_read.request(
                method="POST",
                url="https://api.example.com/v1/charge",
                secret_headers={},
                json_body={"amt": 100},
            )
        )
    assert post_exc.value.retryable is False

    with pytest.raises(ServiceUnavailableError) as get_exc:
        asyncio.run(
            drv_read.request(
                method="GET",
                url="https://api.example.com/v1/items",
                secret_headers={},
            )
        )
    assert get_exc.value.retryable is True

    drv_conn = HttpConnectorDriver(
        config=_cfg(),
        transport=httpx.MockTransport(_connect_timeout),
        resolver=_public_dns,
    )
    with pytest.raises(ServiceUnavailableError) as conn_exc:
        asyncio.run(
            drv_conn.request(
                method="POST",
                url="https://api.example.com/v1/charge",
                secret_headers={},
            )
        )
    assert conn_exc.value.retryable is True

    # Truncated gzip fails; concatenated gzip across separate chunks decodes; HEAD skips body.
    part1 = gzip.compress(b"hello ")
    part2 = gzip.compress(b"world")
    trunc_gz = gzip.compress(b"hello world")[:-8]

    class _StreamChunks(httpx.AsyncByteStream):
        def __init__(self, chunks: tuple[bytes, ...]) -> None:
            self._chunks = chunks

        async def __aiter__(self) -> AsyncIterator[bytes]:
            for chunk in self._chunks:
                yield chunk

    def _gz_handler(req: httpx.Request) -> httpx.Response:
        if req.method == "HEAD":
            return httpx.Response(
                200, headers={"Content-Encoding": "gzip"}, stream=_StreamChunks(())
            )
        if req.url.path == "/concat":
            return httpx.Response(
                200,
                headers={"Content-Encoding": "gzip"},
                stream=_StreamChunks((part1, part2)),
            )
        return httpx.Response(
            200,
            headers={"Content-Encoding": "gzip"},
            stream=_StreamChunks((trunc_gz,)),
        )

    drv_gz = HttpConnectorDriver(
        config=_cfg(),
        transport=httpx.MockTransport(_gz_handler),
        resolver=_public_dns,
    )
    ok_res = asyncio.run(
        drv_gz.request(method="GET", url="https://api.example.com/concat", secret_headers={})
    )
    assert ok_res.body_bytes == b"hello world"

    head_res = asyncio.run(
        drv_gz.request(method="HEAD", url="https://api.example.com/concat", secret_headers={})
    )
    assert head_res.status_code == 200
    assert head_res.body_bytes == b""

    with pytest.raises(ServiceUnavailableError) as trunc_exc:
        asyncio.run(
            drv_gz.request(method="GET", url="https://api.example.com/trunc", secret_headers={})
        )
    assert trunc_exc.value.code == "invalid_compressed_response"


def test_git_err_pktline_and_channel_outbound_event_allowlist() -> None:
    """Git ERR/malformed records fail closed; Channel rejects healthy or non-opted-in events."""
    err_body = (
        _pkt(b"# service=git-upload-pack\n") + b"0000" + _pkt(b"ERR access denied\n") + b"0000"
    )
    bad_body = (
        _pkt(b"# service=git-upload-pack\n") + b"0000" + _pkt(b"not-a-sha refs/heads/a\n") + b"0000"
    )
    resps = [
        httpx.Response(
            200,
            headers={"Content-Type": "application/x-git-upload-pack-advertisement"},
            content=err_body,
        ),
        httpx.Response(
            200,
            headers={"Content-Type": "application/x-git-upload-pack-advertisement"},
            content=bad_body,
        ),
    ]
    git_drv = GitHttpsDriver(
        config=_cfg(),
        transport=httpx.MockTransport(lambda _r: resps.pop(0)),
        resolver=_public_dns,
    )
    with pytest.raises(ServiceUnavailableError) as git_err:
        asyncio.run(git_drv.discover_refs(remote_url="https://git.example.com/org/private"))
    assert git_err.value.code == "git_remote_error"

    with pytest.raises(ValidationError) as bad_ref:
        asyncio.run(git_drv.discover_refs(remote_url="https://git.example.com/org/corrupt"))
    assert bad_ref.value.code == "git_invalid_ref_record"

    calls: list[str] = []

    def _record_post(req: httpx.Request) -> httpx.Response:
        calls.append(str(req.url))
        return httpx.Response(202, content=b"ok")

    ch_default = ChannelConnectorDriver(
        config=_cfg(),
        transport=httpx.MockTransport(_record_post),
        resolver=_public_dns,
    )
    with pytest.raises(ValidationError) as healthy_exc:
        asyncio.run(
            ch_default.send_notification(
                webhook_url="https://hooks.example.com/notify",
                event_kind="working",
                payload={},
            )
        )
    assert healthy_exc.value.code == "unsupported_channel_event"
    with pytest.raises(AuthorizationError) as opt_exc:
        asyncio.run(
            ch_default.send_notification(
                webhook_url="https://hooks.example.com/notify",
                event_kind="periodic_briefing",
                payload={},
            )
        )
    assert opt_exc.value.code == "channel_event_not_opted_in"
    assert calls == []

    ch_opted = ChannelConnectorDriver(
        config=_cfg(),
        outbound_events=("waiting_on_you", "periodic_briefing"),
        transport=httpx.MockTransport(_record_post),
        resolver=_public_dns,
    )
    status = asyncio.run(
        ch_opted.send_notification(
            webhook_url="https://hooks.example.com/notify",
            event_kind="periodic_briefing",
            payload={"summary": "daily"},
        )
    )
    assert status == 202
    assert len(calls) == 1
