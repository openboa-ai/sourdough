"""Atomic resolve-and-pin SSRF-enforcing HttpClient for ConnectorService (REQ-CEXT-03)."""

from __future__ import annotations

import asyncio
import fnmatch
import ipaddress
import socket
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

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


def is_blocked_ip(ip_str: str) -> bool:
    """Return True if ip_str belongs to loopback, private, link-local, or metadata ranges."""
    addr = ipaddress.ip_address(ip_str)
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


async def _iter_sse_frames(
    resp: httpx.Response, *, max_bytes: int
) -> AsyncIterator[tuple[str | None, str, str]]:
    ev_id: str | None = None
    ev_name = "message"
    data_lines: list[str] = []
    buf_size = 0
    async for raw_line in resp.aiter_lines():
        line = raw_line.rstrip("\r")
        if not line:
            if data_lines:
                yield ev_id, ev_name, "\n".join(data_lines)
                ev_id, ev_name, data_lines, buf_size = None, "message", [], 0
            continue
        if line.startswith(":"):
            continue
        if line.startswith("id:"):
            ev_id = line[3:].strip()
        elif line.startswith("event:"):
            ev_name = line[6:].strip() or "message"
        elif line.startswith("data:"):
            chunk = line[5:].lstrip()
            buf_size += len(chunk)
            if buf_size <= max_bytes:
                data_lines.append(chunk)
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
    req_headers.setdefault("Host", parsed.netloc)
    extensions: dict[str, Any] = {"sni_hostname": host} if scheme == "https" else {}
    return f"{scheme}://{ip_host}:{port}{path_q}", extensions


class PinnedSsrfHttpClient:
    """HttpClient enforcing single-resolve IP pinning, disabled redirects & byte caps."""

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
        scheme, host, port, pinned_ip = await asyncio.to_thread(
            validate_and_pin_target, url, self._policy, resolver=self._resolver
        )
        req_headers = dict(headers or {})
        trace_id = current_trace_id()
        if trace_id and "traceparent" not in {k.lower() for k in req_headers}:
            req_headers["traceparent"] = f"00-{trace_id}-0000000000000001-01"

        # Pin connection directly to the validated resolved IP when using real network transport.
        target_url = url
        extensions: dict[str, Any] = {}
        if self._transport is None:
            target_url, extensions = _pinned_request_target(
                url,
                scheme=scheme,
                host=host,
                port=port,
                pinned_ip=pinned_ip,
                req_headers=req_headers,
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
                    headers=req_headers,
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
                body = await _read_capped_stream(resp, self._policy.max_response_bytes)
        except httpx.TimeoutException as exc:
            raise TimeoutError(f"Connector HTTP request timed out: {exc}") from exc
        except httpx.TransportError as exc:
            raise ExternalTransportError(f"Connector HTTP transport error: {exc}") from exc
        return HttpResponse(status_code=status_code, headers=resp_headers, body=body)

    async def stream_sse(
        self,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        timeout_seconds: float = 60.0,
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
            async for frame in _iter_sse_frames(resp, max_bytes=self._policy.max_response_bytes):
                yield frame
