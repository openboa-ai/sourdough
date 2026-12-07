"""Atomic resolve-and-pin SSRF-enforcing HttpClient for ConnectorService (REQ-CEXT-03)."""

from __future__ import annotations

import asyncio
import fnmatch
import ipaddress
import socket
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, ValidationError

from sourdough.foundation.contracts.connector import HttpResponse
from sourdough.foundation.errors import (
    ExternalTransportError,
    PolicyDeniedError,
    ValidationFailedError,
)
from sourdough.foundation.telemetry import current_trace_id

DnsResolver = Callable[[str, int], Sequence[str]]

_MAX_REDIRECTS = 5
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_BLOCKED_NETS = (
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
)


@dataclass(frozen=True, slots=True)
class SsrfPolicy:
    """Per-connector outbound SSRF, host-allowlist, redirect & byte-cap policy."""

    allowed_hosts: tuple[str, ...] = ()
    allow_http: bool = False
    allow_private_ips: bool = False
    allow_redirects: bool = False
    max_response_bytes: int = 256 * 1024


class ActionPolicyOverride(BaseModel):
    """OS-owned per-action read-only / outbox override (takes precedence over upstream hints)."""

    model_config = ConfigDict(extra="forbid")

    read_only: StrictBool | None = None
    outbox_required: StrictBool | None = None


class ConnectorCallPolicyConfig(BaseModel):
    """Strict validated schema for connector call_policy JSON (REQ-REF-07, REQ-CONN-03)."""

    model_config = ConfigDict(extra="forbid")

    allowed_hosts: tuple[str, ...] = ()
    allow_http: StrictBool = False
    allow_private_ips: StrictBool = False
    allow_redirects: StrictBool = False
    max_response_bytes: StrictInt = Field(default=256 * 1024, gt=0, le=10 * 1024 * 1024)
    action_policies: dict[str, ActionPolicyOverride] = Field(default_factory=dict)

    def to_ssrf_policy(self) -> SsrfPolicy:
        return SsrfPolicy(
            allowed_hosts=self.allowed_hosts,
            allow_http=self.allow_http,
            allow_private_ips=self.allow_private_ips,
            allow_redirects=self.allow_redirects,
            max_response_bytes=self.max_response_bytes,
        )


def parse_call_policy(raw: Mapping[str, Any] | None) -> ConnectorCallPolicyConfig:
    """Validate raw connector call_policy dict strictly; convert ValidationError to 422."""
    try:
        return ConnectorCallPolicyConfig.model_validate(dict(raw or {}))
    except ValidationError as exc:
        raise ValidationFailedError(f"Invalid connector call_policy: {exc}") from exc


def _default_resolve(host: str, port: int) -> list[str]:
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    ips: list[str] = []
    for _fam, _typ, _proto, _canon, sockaddr in infos:
        ip = str(sockaddr[0])
        if ip not in ips:
            ips.append(ip)
    return ips


def _is_blocked_addr(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None and _is_blocked_addr(addr.ipv4_mapped):
            return True
        if addr.sixtofour is not None and _is_blocked_addr(addr.sixtofour):
            return True
        if addr.teredo is not None and (
            _is_blocked_addr(addr.teredo[0]) or _is_blocked_addr(addr.teredo[1])
        ):
            return True
    if (
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
    ):
        return True
    return any(addr in net for net in _BLOCKED_NETS)


def is_blocked_ip(ip_str: str) -> bool:
    """Return True if ip_str (or mapped IPv4) belongs to private, loopback, or metadata ranges."""
    return _is_blocked_addr(ipaddress.ip_address(ip_str))


def validate_and_pin_target(
    url: str,
    policy: SsrfPolicy,
    *,
    resolver: DnsResolver = _default_resolve,
) -> tuple[str, str, int, str]:
    """Validate scheme/host, resolve DNS ONCE, reject private/metadata IPs, return pinned IP."""
    parsed = urlparse(url)
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"}:
        raise ValidationFailedError(f"Unsupported URL scheme '{scheme}'.")
    if scheme == "http" and not policy.allow_http:
        raise PolicyDeniedError(
            f"Plaintext http:// blocked by SSRF policy for '{url}' (REQ-CEXT-03)."
        )
    host = (parsed.hostname or "").lower()
    if not host:
        raise ValidationFailedError("Connector URL missing hostname.")
    if policy.allowed_hosts and not any(
        fnmatch.fnmatchcase(host, pat.lower()) for pat in policy.allowed_hosts
    ):
        raise PolicyDeniedError(
            f"Host '{host}' is not in connector allowed_hosts ({list(policy.allowed_hosts)})."
        )
    port = parsed.port or (443 if scheme == "https" else 80)
    try:
        resolved_ips = list(resolver(host, port))
    except OSError as exc:
        raise ExternalTransportError(f"DNS resolution failed for host '{host}': {exc}") from exc
    if not resolved_ips:
        raise PolicyDeniedError(f"DNS resolution returned no addresses for '{host}'.")
    if not policy.allow_private_ips:
        for ip in resolved_ips:
            if is_blocked_ip(ip):
                raise PolicyDeniedError(
                    f"SSRF blocked resolved non-public IP '{ip}' for host '{host}' (REQ-CEXT-03)."
                )
    return scheme, host, port, resolved_ips[0]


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


def _pinned_request_target(
    url: str, *, scheme: str, host: str, port: int, pinned_ip: str, req_headers: dict[str, str]
) -> tuple[str, dict[str, Any]]:
    parsed = urlparse(url)
    ip_host = f"[{pinned_ip}]" if ":" in pinned_ip else pinned_ip
    path_q = parsed.path or "/"
    if parsed.query:
        path_q = f"{path_q}?{parsed.query}"
    req_headers["Host"] = parsed.netloc
    extensions: dict[str, Any] = {"sni_hostname": host} if scheme == "https" else {}
    return f"{scheme}://{ip_host}:{port}{path_q}", extensions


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


class PinnedSsrfHttpClient:
    """HttpClient enforcing single-resolve IP pinning, bounded redirect hops & byte caps."""

    def __init__(
        self,
        policy: SsrfPolicy,
        *,
        resolver: DnsResolver | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._policy = policy
        self._resolver: DnsResolver = resolver or _default_resolve
        self._transport = transport

    @property
    def policy(self) -> SsrfPolicy:
        return self._policy

    @property
    def resolver(self) -> DnsResolver:
        return self._resolver

    async def _send_single_hop(
        self,
        method: str,
        url: str,
        req_headers: dict[str, str],
        *,
        json_body: Any,
        content: bytes | None,
        timeout_seconds: float,
    ) -> tuple[int, dict[str, str], bytes]:
        scheme, host, port, pinned_ip = await asyncio.to_thread(
            validate_and_pin_target, url, self._policy, resolver=self._resolver
        )
        hop_headers = dict(req_headers)
        target_url = url
        extensions: dict[str, Any] = {}
        if self._transport is None:
            target_url, extensions = _pinned_request_target(
                url,
                scheme=scheme,
                host=host,
                port=port,
                pinned_ip=pinned_ip,
                req_headers=hop_headers,
            )
        try:
            async with (
                httpx.AsyncClient(
                    transport=self._transport,
                    follow_redirects=False,
                    timeout=timeout_seconds,
                ) as client,
                client.stream(
                    method,
                    target_url,
                    headers=hop_headers,
                    json=json_body,
                    content=content,
                    extensions=extensions or None,
                ) as resp,
            ):
                status_code = resp.status_code
                resp_headers = dict(resp.headers)
                if 300 <= status_code < 400 and not self._policy.allow_redirects:
                    raise PolicyDeniedError(
                        f"HTTP redirect ({status_code}) blocked by SSRF policy (REQ-CEXT-03)."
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
        *,
        headers: Mapping[str, str] | None = None,
        json_body: Any = None,
        content: bytes | None = None,
        timeout_seconds: float = 30.0,
    ) -> HttpResponse:
        req_headers = dict(headers or {})
        trace_id = current_trace_id()
        if trace_id and "traceparent" not in {k.lower() for k in req_headers}:
            req_headers["traceparent"] = f"00-{trace_id}-0000000000000001-01"

        cur_url, cur_method = url, method
        cur_json, cur_content = json_body, content
        for _ in range(_MAX_REDIRECTS + 1):
            status_code, resp_headers, body = await self._send_single_hop(
                cur_method,
                cur_url,
                req_headers,
                json_body=cur_json,
                content=cur_content,
                timeout_seconds=timeout_seconds,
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
        """Stream bounded Server-Sent Events via SSRF-pinned GET -> (event_id, event_type, data)."""
        scheme, host, port, pinned_ip = await asyncio.to_thread(
            validate_and_pin_target, url, self._policy, resolver=self._resolver
        )
        req_headers = {"Accept": "text/event-stream", **dict(headers or {})}
        target_url, extensions = (
            _pinned_request_target(
                url,
                scheme=scheme,
                host=host,
                port=port,
                pinned_ip=pinned_ip,
                req_headers=req_headers,
            )
            if self._transport is None
            else (url, {})
        )
        timeout = httpx.Timeout(timeout_seconds, read=None)
        try:
            async with (
                httpx.AsyncClient(
                    transport=self._transport, follow_redirects=False, timeout=timeout
                ) as client,
                client.stream(
                    "GET", target_url, headers=req_headers, extensions=extensions or None
                ) as resp,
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
