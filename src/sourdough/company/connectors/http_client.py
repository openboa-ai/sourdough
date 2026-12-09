"""Atomic resolve-and-pin SSRF-enforcing HttpClient backed by SsrfPooledTransport."""

from __future__ import annotations

import asyncio
import http.cookiejar
import ssl
from collections.abc import AsyncIterator, Callable, Mapping
from dataclasses import dataclass
from typing import TypedDict, Unpack
from urllib.parse import urljoin, urlparse

import httpx
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    ValidationError,
    model_validator,
)

from sourdough.company.connectors.transport import (
    ConnectorResilienceGuard,
    DnsResolver,
    ResilientHttpClient,
    SsrfPooledTransport,
    check_host_allowlist,
    default_dns_resolve,
    is_blocked_ip,
    resolve_and_validate_ips,
)
from sourdough.foundation.contracts.connector import HttpRequestOptions, HttpResponse
from sourdough.foundation.contracts.state_models import ConnectorEffectClass
from sourdough.foundation.contracts.types import Clock
from sourdough.foundation.errors import (
    ExternalTransportError,
    PolicyDeniedError,
    ValidationFailedError,
)
from sourdough.foundation.json_codec import JsonMapping
from sourdough.foundation.telemetry import current_trace_id

_MAX_REDIRECTS = 5
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})


class _NoOpCookieJar(http.cookiejar.CookieJar):
    """Stateless CookieJar preventing Set-Cookie persistence across pooled requests."""

    def set_cookie(self, cookie: http.cookiejar.Cookie) -> None:
        del cookie

    def extract_cookies(self, response: object, request: object) -> None:
        del response, request

    def add_cookie_header(self, request: object) -> None:
        del request


def _stateless_cookies() -> http.cookiejar.CookieJar:
    return _NoOpCookieJar()


@dataclass(frozen=True, slots=True)
class SsrfPolicy:
    """Per-connector outbound SSRF, host-allowlist, redirect & byte-cap policy."""

    allowed_hosts: tuple[str, ...] = ()
    allow_http: bool = False
    allow_private_ips: bool = False
    allow_redirects: bool = False
    max_response_bytes: int = 256 * 1024


class ActionPolicyOverride(BaseModel):
    """OS-owned per-action effect_class / read-only / outbox override (overrides upstream hints)."""

    model_config = ConfigDict(extra="forbid")

    effect_class: ConnectorEffectClass | None = None
    read_only: StrictBool | None = None
    outbox_required: StrictBool | None = None

    @model_validator(mode="after")
    def _reject_contradictory_flags(self) -> ActionPolicyOverride:
        if self.effect_class == "read":
            if self.outbox_required is True:
                raise ValueError(
                    "effect_class='read' cannot be combined with outbox_required=true."
                )
            if self.read_only is False:
                raise ValueError("effect_class='read' cannot be combined with read_only=false.")
        elif self.effect_class is not None and self.read_only is True:
            raise ValueError(
                f"effect_class='{self.effect_class}' cannot be combined with read_only=true."
            )
        return self


class OutboxPaceCapConfig(BaseModel):
    """Per-connector external mutating outbox pace caps enforced before external dispatch."""

    model_config = ConfigDict(extra="forbid")

    max_per_window: StrictInt | None = Field(default=None, ge=1, le=100_000)
    window_seconds: StrictInt = Field(default=60, ge=1, le=86_400)
    max_open_pending: StrictInt | None = Field(default=None, ge=1, le=10_000)


class ConnectorCallPolicyConfig(BaseModel):
    """Strict validated schema for connector call_policy JSON."""

    model_config = ConfigDict(extra="forbid")

    allowed_hosts: tuple[str, ...] = ()
    allow_http: StrictBool = False
    allow_private_ips: StrictBool = False
    allow_redirects: StrictBool = False
    max_response_bytes: StrictInt = Field(default=256 * 1024, gt=0, le=10 * 1024 * 1024)
    action_policies: dict[str, ActionPolicyOverride] = Field(default_factory=dict)
    max_concurrency: StrictInt = Field(default=8, ge=1, le=256)
    rate_limit_rpm: StrictInt = Field(default=120, ge=1, le=60_000)
    circuit_breaker_failure_threshold: StrictInt = Field(default=5, ge=1, le=100)
    circuit_breaker_recovery_seconds: StrictInt = Field(default=30, ge=1, le=3600)
    pace_caps: OutboxPaceCapConfig | None = None

    def to_ssrf_policy(self) -> SsrfPolicy:
        return SsrfPolicy(
            allowed_hosts=self.allowed_hosts,
            allow_http=self.allow_http,
            allow_private_ips=self.allow_private_ips,
            allow_redirects=self.allow_redirects,
            max_response_bytes=self.max_response_bytes,
        )


def parse_call_policy(raw: JsonMapping | None) -> ConnectorCallPolicyConfig:
    """Validate raw connector call_policy dict strictly; convert ValidationError to 422."""
    try:
        return ConnectorCallPolicyConfig.model_validate(dict(raw or {}))
    except ValidationError as exc:
        raise ValidationFailedError(f"Invalid connector call_policy: {exc}") from exc


def validate_target_policy(url: str, policy: SsrfPolicy) -> tuple[str, str, int]:
    """Validate URL scheme, plaintext policy, hostname & allowlist synchronously."""
    parsed = urlparse(url)
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"}:
        raise ValidationFailedError(f"Unsupported URL scheme '{scheme}'.")
    if scheme == "http" and not policy.allow_http:
        raise PolicyDeniedError(f"Plaintext http:// blocked by SSRF policy for '{url}'.")
    host = (parsed.hostname or "").lower()
    check_host_allowlist(host, policy.allowed_hosts)
    port = parsed.port or (443 if scheme == "https" else 80)
    return scheme, host, port


def validate_and_pin_target(
    url: str,
    policy: SsrfPolicy,
    *,
    resolver: DnsResolver = default_dns_resolve,
) -> tuple[str, str, int, str]:
    """Validate scheme/host, resolve DNS ONCE, reject private/metadata IPs, return pinned IP."""
    scheme, host, port = validate_target_policy(url, policy)
    pinned_ip = resolve_and_validate_ips(
        host,
        port,
        allowed_hosts=policy.allowed_hosts,
        allow_private_ips=policy.allow_private_ips,
        resolver=resolver,
    )
    return scheme, host, port, pinned_ip


async def _read_capped_stream(resp: httpx.Response, max_bytes: int) -> bytes:
    if max_bytes <= 0:
        return b""
    buf = bytearray()
    async for chunk in resp.aiter_bytes():
        if not chunk:
            continue
        remaining = max_bytes - len(buf)
        if remaining <= 0:
            break
        buf.extend(chunk[:remaining])
        if len(buf) >= max_bytes:
            break
    return bytes(buf)


def _strip_single_sse_space(value: str) -> str:
    return value[1:] if value.startswith(" ") else value


async def _iter_bounded_sse_lines(resp: httpx.Response, *, max_bytes: int) -> AsyncIterator[str]:
    """Yield decoded SSE lines from raw byte chunks while enforcing a hard line byte cap."""
    buf = bytearray()
    async for chunk in resp.aiter_bytes():
        if not chunk:
            continue
        buf.extend(chunk)
        while True:
            nl_idx = buf.find(b"\n")
            if nl_idx == -1:
                if len(buf) > max_bytes:
                    raise ExternalTransportError(
                        f"SSE line exceeded max_response_bytes ({max_bytes})."
                    )
                break
            raw_line = bytes(buf[:nl_idx])
            del buf[: nl_idx + 1]
            if raw_line.endswith(b"\r"):
                raw_line = raw_line[:-1]
            if len(raw_line) > max_bytes:
                raise ExternalTransportError(f"SSE line exceeded max_response_bytes ({max_bytes}).")
            yield raw_line.decode("utf-8", errors="replace")
    if buf:
        if len(buf) > max_bytes:
            raise ExternalTransportError(f"SSE line exceeded max_response_bytes ({max_bytes}).")
        raw_tail = bytes(buf[:-1] if buf.endswith(b"\r") else buf)
        yield raw_tail.decode("utf-8", errors="replace")


async def _iter_sse_frames(
    resp: httpx.Response, *, max_bytes: int
) -> AsyncIterator[tuple[str | None, str, str]]:
    ev_id: str | None = None
    ev_name = "message"
    data_lines: list[str] = []
    buf_size = 0
    async for line in _iter_bounded_sse_lines(resp, max_bytes=max_bytes):
        if not line:
            if data_lines:
                yield ev_id, ev_name, "\n".join(data_lines)
                ev_id, ev_name, data_lines, buf_size = None, "message", [], 0
            continue
        if line.startswith(":"):
            continue
        field, sep, raw_val = line.partition(":")
        val = _strip_single_sse_space(raw_val) if sep else ""
        if field == "id" and "\x00" not in val:
            ev_id = val
        elif field == "event":
            ev_name = val or "message"
        elif field == "data":
            buf_size += len(val.encode("utf-8"))
            if buf_size > max_bytes:
                raise ExternalTransportError(
                    f"SSE event exceeded max_response_bytes ({max_bytes})."
                )
            data_lines.append(val)
    if data_lines:
        yield ev_id, ev_name, "\n".join(data_lines)


def _url_origin(url: str) -> tuple[str, str, int]:
    parsed = urlparse(url)
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    port = parsed.port or (443 if scheme == "https" else 80)
    return scheme, host, port


def _advance_redirect(
    cur_url: str,
    cur_method: str,
    status_code: int,
    resp_headers: Mapping[str, str],
    req_headers: dict[str, str],
) -> tuple[str, str, bool]:
    location = next((v for k, v in resp_headers.items() if k.lower() == "location"), "")
    if not location:
        raise PolicyDeniedError(f"HTTP redirect ({status_code}) missing Location header.")
    next_url = urljoin(cur_url, location)
    for k in [k for k in req_headers if k.lower() == "host"]:
        req_headers.pop(k, None)
    if _url_origin(cur_url) != _url_origin(next_url):
        for k in [k for k in req_headers if k.lower() in {"authorization", "cookie"}]:
            req_headers.pop(k, None)
    drop_body = status_code == 303 or (
        status_code in {301, 302} and cur_method.upper() not in {"GET", "HEAD"}
    )
    next_method = "GET" if drop_body else cur_method
    if drop_body:
        for k in [k for k in req_headers if k.lower() in {"content-length", "content-type"}]:
            req_headers.pop(k, None)
    return next_url, next_method, drop_body


class _BorrowedTransport(httpx.AsyncBaseTransport):
    """Non-owning transport wrapper so transient SSE clients never close caller transports."""

    def __init__(self, inner: httpx.AsyncBaseTransport) -> None:
        self._inner = inner

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        return None


class PinnedHttpClientOptions(TypedDict, total=False):
    """Optional resolver, transport, TLS context, and connection pool tuning."""

    resolver: DnsResolver | None
    transport: httpx.AsyncBaseTransport | None
    ssl_context: ssl.SSLContext | None
    max_connections: int
    max_keepalive_connections: int
    keepalive_expiry: float


@dataclass(frozen=True, slots=True)
class _HttpHopRequest:
    method: str
    url: str
    headers: dict[str, str]
    json_body: object = None
    content: bytes | None = None
    timeout_seconds: float = 30.0


class PinnedSsrfHttpClient:
    """Pooled HttpClient enforcing DNS IP pinning, TLS SNI/X.509, trust_env=False & byte caps."""

    def __init__(
        self,
        policy: SsrfPolicy,
        **opts: Unpack[PinnedHttpClientOptions],
    ) -> None:
        self._policy = policy
        self._resolver: DnsResolver = opts.get("resolver") or default_dns_resolve
        self._custom_transport = opts.get("transport")
        self._ssl_context = opts.get("ssl_context")
        self._max_connections = opts.get("max_connections", 20)
        self._max_keepalive_connections = opts.get("max_keepalive_connections", 10)
        self._keepalive_expiry = opts.get("keepalive_expiry", 30.0)
        self._client: httpx.AsyncClient | None = None
        self._client_loop: asyncio.AbstractEventLoop | None = None
        self._owned_transport: SsrfPooledTransport | None = None

    @property
    def policy(self) -> SsrfPolicy:
        return self._policy

    @property
    def resolver(self) -> DnsResolver:
        return self._resolver

    @property
    def pooled_transport(self) -> SsrfPooledTransport | None:
        return self._owned_transport

    def _build_pooled_transport(
        self, *, max_connections: int, max_keepalive: int, keepalive_expiry: float
    ) -> SsrfPooledTransport:
        return SsrfPooledTransport(
            allowed_hosts=self._policy.allowed_hosts,
            allow_private_ips=self._policy.allow_private_ips,
            resolver=self._resolver,
            ssl_context=self._ssl_context,
            max_connections=max_connections,
            max_keepalive_connections=max_keepalive,
            keepalive_expiry=keepalive_expiry,
        )

    def _ensure_request_client(self) -> httpx.AsyncClient:
        loop = asyncio.get_running_loop()
        if self._client is not None and self._client_loop is loop and not self._client.is_closed:
            return self._client
        if self._custom_transport is not None:
            transport: httpx.AsyncBaseTransport = self._custom_transport
            self._owned_transport = None
        else:
            self._owned_transport = self._build_pooled_transport(
                max_connections=self._max_connections,
                max_keepalive=self._max_keepalive_connections,
                keepalive_expiry=self._keepalive_expiry,
            )
            transport = self._owned_transport
        self._client = httpx.AsyncClient(
            transport=transport,
            cookies=_stateless_cookies(),
            follow_redirects=False,
            trust_env=False,
        )
        self._client_loop = loop
        return self._client

    async def aclose(self) -> None:
        """Close the pooled AsyncClient and underlying httpcore connections cleanly."""
        client = self._client
        self._client = None
        self._client_loop = None
        self._owned_transport = None
        if client is not None and not client.is_closed:
            await client.aclose()

    async def _send_single_hop(self, hop: _HttpHopRequest) -> tuple[int, dict[str, str], bytes]:
        if self._custom_transport is not None:
            await asyncio.to_thread(
                validate_and_pin_target, hop.url, self._policy, resolver=self._resolver
            )
        else:
            validate_target_policy(hop.url, self._policy)
        client = self._ensure_request_client()
        try:
            async with client.stream(
                hop.method,
                hop.url,
                headers=dict(hop.headers),
                json=hop.json_body,
                content=hop.content,
                timeout=hop.timeout_seconds,
            ) as resp:
                status_code = resp.status_code
                resp_headers = dict(resp.headers)
                if 300 <= status_code < 400 and not self._policy.allow_redirects:
                    raise PolicyDeniedError(
                        f"HTTP redirect ({status_code}) blocked by SSRF policy."
                    )
                if status_code in _REDIRECT_STATUSES and self._policy.allow_redirects:
                    return status_code, resp_headers, b""
                body = await _read_capped_stream(resp, self._policy.max_response_bytes)
        except httpx.TimeoutException as exc:
            raise TimeoutError(f"Connector HTTP request timed out: {exc}") from exc
        except httpx.TransportError as exc:
            raise ExternalTransportError(f"Connector HTTP transport error: {exc}") from exc
        return status_code, resp_headers, body

    async def request(
        self,
        method: str,
        url: str,
        **opts: Unpack[HttpRequestOptions],
    ) -> HttpResponse:
        headers = opts.get("headers")
        json_body = opts.get("json_body")
        content = opts.get("content")
        timeout_seconds = opts.get("timeout_seconds", 30.0)
        req_headers = dict(headers or {})
        trace_id = current_trace_id()
        if trace_id and "traceparent" not in {k.lower() for k in req_headers}:
            req_headers["traceparent"] = f"00-{trace_id}-0000000000000001-01"

        cur_url, cur_method = url, method
        cur_json, cur_content = json_body, content
        for _ in range(_MAX_REDIRECTS + 1):
            status_code, resp_headers, body = await self._send_single_hop(
                _HttpHopRequest(
                    method=cur_method,
                    url=cur_url,
                    headers=req_headers,
                    json_body=cur_json,
                    content=cur_content,
                    timeout_seconds=timeout_seconds,
                )
            )
            if status_code not in _REDIRECT_STATUSES or not self._policy.allow_redirects:
                return HttpResponse(status_code=status_code, headers=resp_headers, body=body)
            cur_url, cur_method, drop_body = _advance_redirect(
                cur_url, cur_method, status_code, resp_headers, req_headers
            )
            if drop_body:
                cur_json, cur_content = None, None
        raise PolicyDeniedError(f"Exceeded max HTTP redirects ({_MAX_REDIRECTS}).")

    async def stream_sse(
        self,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        timeout_seconds: float = 60.0,
        on_connected: Callable[[], None] | None = None,
    ) -> AsyncIterator[tuple[str | None, str, str]]:
        """Stream bounded SSE via an isolated unpooled SSRF transport (never shares req pool)."""
        if self._custom_transport is not None:
            await asyncio.to_thread(
                validate_and_pin_target, url, self._policy, resolver=self._resolver
            )
            sse_transport: httpx.AsyncBaseTransport = _BorrowedTransport(self._custom_transport)
        else:
            validate_target_policy(url, self._policy)
            sse_transport = self._build_pooled_transport(
                max_connections=2, max_keepalive=0, keepalive_expiry=0.0
            )
        req_headers = {"Accept": "text/event-stream", **dict(headers or {})}
        timeout = httpx.Timeout(timeout_seconds, read=None)
        try:
            async with (
                httpx.AsyncClient(
                    transport=sse_transport,
                    cookies=_stateless_cookies(),
                    follow_redirects=False,
                    timeout=timeout,
                    trust_env=False,
                ) as client,
                client.stream("GET", url, headers=req_headers) as resp,
            ):
                if not (200 <= resp.status_code < 300):
                    raise ExternalTransportError(f"SSE stream returned HTTP {resp.status_code}.")
                if on_connected is not None:
                    on_connected()
                async for frame in _iter_sse_frames(
                    resp, max_bytes=self._policy.max_response_bytes
                ):
                    yield frame
        except httpx.TimeoutException as exc:
            raise TimeoutError(f"SSE stream timed out: {exc}") from exc
        except httpx.TransportError as exc:
            raise ExternalTransportError(f"SSE transport error: {exc}") from exc


@dataclass(frozen=True, slots=True)
class ConnectorHttpPoolSpec:
    """Policy, resolver, and transport specification for one pooled connector HTTP client."""

    policy_fingerprint: str
    ssrf_policy: SsrfPolicy
    call_policy: ConnectorCallPolicyConfig
    resolver: DnsResolver | None = None
    http_transport: httpx.AsyncBaseTransport | None = None


class ConnectorHttpPool:
    """Pooled per-connector ResilientHttpClient cache with policy-change eviction & close."""

    def __init__(self, *, clock: Clock) -> None:
        self._clock = clock
        self._entries: dict[
            str, tuple[str, PinnedSsrfHttpClient, ResilientHttpClient[PinnedSsrfHttpClient]]
        ] = {}
        self._orphaned: list[PinnedSsrfHttpClient] = []
        self._closing_tasks: set[asyncio.Task[None]] = set()

    def _schedule_close(self, client: PinnedSsrfHttpClient) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self._orphaned.append(client)
            return
        task = loop.create_task(client.aclose())
        self._closing_tasks.add(task)
        task.add_done_callback(self._closing_tasks.discard)

    def get_or_create(
        self,
        pool_key: str,
        spec: ConnectorHttpPoolSpec,
    ) -> ResilientHttpClient[PinnedSsrfHttpClient]:
        existing = self._entries.get(pool_key)
        if existing is not None and existing[0] == spec.policy_fingerprint:
            return existing[2]
        if existing is not None:
            self._schedule_close(existing[1])
        raw_client = PinnedSsrfHttpClient(
            spec.ssrf_policy, resolver=spec.resolver, transport=spec.http_transport
        )
        guard = ConnectorResilienceGuard(
            connector_name=pool_key,
            max_concurrency=spec.call_policy.max_concurrency,
            rate_limit_rpm=spec.call_policy.rate_limit_rpm,
            failure_threshold=spec.call_policy.circuit_breaker_failure_threshold,
            recovery_seconds=spec.call_policy.circuit_breaker_recovery_seconds,
            clock=self._clock,
        )
        wrapped = ResilientHttpClient(raw_client, guard)
        self._entries[pool_key] = (spec.policy_fingerprint, raw_client, wrapped)
        return wrapped

    def evict(self, pool_key: str) -> None:
        entry = self._entries.pop(pool_key, None)
        if entry is not None:
            self._schedule_close(entry[1])

    async def aclose(self) -> None:
        clients = [entry[1] for entry in self._entries.values()]
        self._entries.clear()
        clients.extend(self._orphaned)
        self._orphaned.clear()
        for client in clients:
            await client.aclose()
        if self._closing_tasks:
            await asyncio.gather(*list(self._closing_tasks), return_exceptions=True)


__all__ = [
    "ActionPolicyOverride",
    "ConnectorCallPolicyConfig",
    "ConnectorHttpPool",
    "ConnectorHttpPoolSpec",
    "DnsResolver",
    "OutboxPaceCapConfig",
    "PinnedHttpClientOptions",
    "PinnedSsrfHttpClient",
    "SsrfPolicy",
    "is_blocked_ip",
    "parse_call_policy",
    "validate_and_pin_target",
    "validate_target_policy",
]
