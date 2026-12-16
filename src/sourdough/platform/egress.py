"""SSRF DNS-pinned server-side OutboundGateway for HTTP and MCP connectors."""

from __future__ import annotations

import asyncio
import base64
import collections
import concurrent.futures
import contextlib
import ipaddress
import json
import socket
import ssl
import threading
import urllib.parse
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final, Literal

import anyio
import httpx
from mcp import types as mcp_types
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import McpError
from pydantic import ValidationError as PydanticValidationError

from sourdough.domain.errors import ForbiddenError, PolicyDeniedError, ValidationError
from sourdough.domain.policy import (
    FRAMING_HEADERS,
    HEADER_NAME_RE,
    canonical_ascii_host,
    has_ascii_ctl,
    parse_auth_injection,
    parse_connector_base_url,
    validate_http_allowlist,
)
from sourdough.domain.types import BasicAuth, BearerAuth

if TYPE_CHECKING:
    from sourdough.platform.secrets import SecretScrubber

type DnsResolver = Callable[[str, int], list[str]]
DispatchOutcome = Literal["succeeded", "failed", "unknown"]

_CGNAT_NET: Final[ipaddress.IPv4Network] = ipaddress.IPv4Network("100.64.0.0/10")
_PRIVATE_IPV4_NETS: Final[tuple[ipaddress.IPv4Network, ...]] = (
    ipaddress.IPv4Network("10.0.0.0/8"),
    ipaddress.IPv4Network("172.16.0.0/12"),
    ipaddress.IPv4Network("192.168.0.0/16"),
)
_PRIVATE_IPV6_NET: Final[ipaddress.IPv6Network] = ipaddress.IPv6Network("fc00::/7")
_AWS_IPV6_IMDS_NET: Final[ipaddress.IPv6Network] = ipaddress.IPv6Network("fd00:ec2::/32")
_MAX_SCHEMA_DEPTH: Final[int] = 64
_NAT64_NETS: Final[tuple[ipaddress.IPv6Network, ...]] = (
    ipaddress.IPv6Network("64:ff9b::/96"),
    ipaddress.IPv6Network("64:ff9b:1::/48"),
)
_WIRE_PATH_SAFE: Final[str] = "/:@!$&'()*+,;=-._~"
_STRIPPED_CALLER_HEADERS: Final[frozenset[str]] = FRAMING_HEADERS | frozenset(
    {
        "authorization",
        "proxy-authorization",
        "cookie",
        "x-api-key",
        "x-http-method-override",
        "x-method-override",
        "x-http-method",
        "x-original-url",
        "x-rewrite-url",
        "x-forwarded-host",
        "x-forwarded-prefix",
        "forwarded",
    }
)
_DEFAULT_DNS_TIMEOUT_SECONDS: Final[float] = 5.0
_DEFAULT_HTTP_TIMEOUT_SECONDS: Final[float] = 30.0
_DEFAULT_DISCOVERY_TIMEOUT_SECONDS: Final[float] = 10.0
_DEFAULT_MAX_RESPONSE_BYTES: Final[int] = 256 * 1024
_MAX_DISCOVERED_MCP_TOOLS: Final[int] = 256
_MAX_DISCOVERY_PAGES: Final[int] = 8
_MAX_TOOL_SCHEMA_BYTES: Final[int] = 64 * 1024
_MAX_TOTAL_DISCOVERED_SCHEMA_BYTES: Final[int] = 256 * 1024


@dataclass(frozen=True, slots=True)
class PinnedTarget:
    """Validated outbound target pinned to validated resolved IP address(es)."""

    scheme: str
    host: str
    port: int
    pinned_ip: str
    path: str
    query: str
    fallback_ips: tuple[str, ...] = ()

    @property
    def host_header(self) -> str:
        """Return canonical ASCII HTTP `Host` header value (bracketing IPv6 literals)."""
        host_fmt = f"[{self.host}]" if ":" in self.host else self.host
        default_port = 443 if self.scheme == "https" else 80
        return host_fmt if self.port == default_port else f"{host_fmt}:{self.port}"

    def connect_url_for(self, ip_str: str) -> str:
        """Return pinned-IP connection URL for one validated IP address."""
        ip_host = f"[{ip_str}]" if ":" in ip_str else ip_str
        safe_path = urllib.parse.quote(self.path, safe=_WIRE_PATH_SAFE)
        suffix = f"?{self.query}" if self.query else ""
        return f"{self.scheme}://{ip_host}:{self.port}{safe_path}{suffix}"


@dataclass(frozen=True, slots=True)
class OutboundResponse:
    """Scrubbed, size-bounded result of one mediated outbound connector call."""

    outcome: DispatchOutcome
    status_code: int | None
    body_text: str
    truncated: bool = False
    error_code: str | None = None


@dataclass(frozen=True, slots=True)
class McpToolListResult:
    """Scrubbed, size-bounded result of upstream MCP `tools/list` discovery."""

    tools: tuple[mcp_types.Tool, ...]
    error_code: str | None = None


def is_private_service_ip(ip_str: str) -> bool:
    """Return True strictly for RFC1918 IPv4 or ULA IPv6 (never link-local/metadata/loopback)."""
    try:
        addr = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.scope_id is not None or addr.is_site_local:
            return False
        if addr.ipv4_mapped is not None:
            return is_private_service_ip(str(addr.ipv4_mapped))
        if addr.sixtofour is not None or addr.teredo is not None:
            return False
        if any(addr in net for net in _NAT64_NETS):
            return False
        if addr in _AWS_IPV6_IMDS_NET:
            return False
        return addr in _PRIVATE_IPV6_NET
    return any(addr in net for net in _PRIVATE_IPV4_NETS)


def is_globally_routable_ip(ip_str: str) -> bool:
    """Return True strictly for public globally-routable IPv4/IPv6 addresses (zero zone IDs)."""
    try:
        addr = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.scope_id is not None or addr.is_site_local:
            return False
        if addr.ipv4_mapped is not None:
            return is_globally_routable_ip(str(addr.ipv4_mapped))
        if addr.sixtofour is not None or addr.teredo is not None:
            return False
        if any(addr in net for net in _NAT64_NETS):
            return False
    if isinstance(addr, ipaddress.IPv4Address) and addr in _CGNAT_NET:
        return False
    return bool(
        addr.is_global
        and not addr.is_private
        and not addr.is_loopback
        and not addr.is_link_local
        and not addr.is_multicast
        and not addr.is_reserved
        and not addr.is_unspecified
    )


def _normalize_pinned_ip(ip_str: str) -> str:
    addr = ipaddress.ip_address(ip_str)
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return str(addr.ipv4_mapped)
    return str(addr)


def _default_dns_resolver(host: str, port: int) -> list[str]:
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    ips: list[str] = []
    for info in infos:
        raw = str(info[4][0])
        if raw not in ips:
            ips.append(raw)
    return ips


def _is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return False
    return True


def _validate_base_url(
    base_url: str,
    *,
    allowed_hosts: Sequence[str],
    is_production: bool,
    allow_dev_loopback: bool,
    allow_private_hosts: bool = False,
) -> tuple[str, str, int, str, bool, bool]:
    scheme, host, port, base_path = parse_connector_base_url(base_url)
    allowed_set = {canonical_ascii_host(h) for h in allowed_hosts if h.strip()}
    if host not in allowed_set:
        raise PolicyDeniedError("host_not_allowlisted", f"Host '{host}' is not allowlisted.")
    is_dev_loopback = (
        allow_dev_loopback and not is_production and host in {"127.0.0.1", "localhost", "::1"}
    )
    allow_private = allow_private_hosts and not is_production
    if scheme == "http" and not (is_dev_loopback or allow_private):
        raise ForbiddenError(
            "https_required",
            "Plain HTTP requires non-production loopback or private host flag.",
        )
    if not is_dev_loopback and (host == "localhost" or host.endswith(".localhost")):
        raise ForbiddenError("ssrf_private_ip_denied", f"Loopback host '{host}' denied.")
    if not is_dev_loopback and _is_ip_literal(host):
        raise ForbiddenError("ssrf_ip_literal_denied", "Raw IP literals are forbidden.")
    return scheme, host, port, base_path, is_dev_loopback, allow_private


def _validate_header_kv(name: str, value: str) -> tuple[str, str]:
    clean_k = name.strip()
    if not clean_k or HEADER_NAME_RE.fullmatch(clean_k) is None:
        raise ValidationError("invalid_header", f"Invalid header name: {name!r}")
    if has_ascii_ctl(value) or not value.isascii():
        raise ValidationError("invalid_header", f"Header '{clean_k}' value must be safe ASCII.")
    return clean_k, value


def _set_header_ci(headers: dict[str, str], name: str, value: str) -> None:
    target_low = name.lower()
    for existing in [k for k in headers if k.lower() == target_low]:
        del headers[existing]
    headers[name] = value


def _build_outbound_headers(
    *,
    caller_headers: Mapping[str, str] | None,
    host_header: str,
    secret_value: str | None,
    auth_injection: Mapping[str, object] | None,
    scrubber: SecretScrubber,
) -> dict[str, str]:
    headers: dict[str, str] = {"Host": host_header, "Accept-Encoding": "identity"}
    if caller_headers:
        for k, v in caller_headers.items():
            clean_k, clean_v = _validate_header_kv(k, v)
            if clean_k.lower() not in _STRIPPED_CALLER_HEADERS:
                _set_header_ci(headers, clean_k, clean_v)
    if secret_value is not None and auth_injection:
        _inject_auth_header(headers, secret_value, auth_injection, scrubber=scrubber)
    return headers


def _inject_auth_header(
    headers: dict[str, str],
    secret_value: str,
    auth_injection: Mapping[str, object],
    *,
    scrubber: SecretScrubber,
) -> None:
    parsed = parse_auth_injection(auth_injection)
    if isinstance(parsed, BearerAuth):
        _, val = _validate_header_kv("Authorization", f"Bearer {secret_value}")
        _set_header_ci(headers, "Authorization", val)
    elif isinstance(parsed, BasicAuth):
        token = base64.b64encode(f"{parsed.username}:{secret_value}".encode()).decode("ascii")
        scrubber.register(token)
        _set_header_ci(headers, "Authorization", f"Basic {token}")
    else:
        clean_k, val = _validate_header_kv(parsed.name, f"{parsed.prefix}{secret_value}")
        if parsed.prefix:
            scrubber.register(val)
        _set_header_ci(headers, clean_k, val)


def _encode_request_body(body: object | None, headers: dict[str, str]) -> bytes | None:
    if body is None:
        return None
    if isinstance(body, (dict, list)):
        if not any(k.lower() == "content-type" for k in headers):
            _set_header_ci(headers, "Content-Type", "application/json")
        try:
            return json.dumps(body, separators=(",", ":"), allow_nan=False).encode("utf-8")
        except (TypeError, ValueError) as exc:
            raise ValidationError("invalid_body", "JSON body contains invalid values.") from exc
    if isinstance(body, str):
        return body.encode("utf-8")
    raise ValidationError("invalid_body", "Outbound body must be JSON object/list/str.")


def _classify_http_status(status_code: int) -> DispatchOutcome:
    if 200 <= status_code < 300:
        return "succeeded"
    if status_code in {408, 429} or status_code >= 500 or status_code < 400:
        return "unknown"
    return "failed"


def _truncate_utf8_bytes(text: str, max_bytes: int) -> str:
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    return raw[:max_bytes].decode("utf-8", errors="ignore")


_SCRUB_OVERLAP_BYTES: Final[int] = 4096


def _scrub_and_bound_text(
    raw: str, *, scrubber: SecretScrubber, max_bytes: int, exceeded_read_cap: bool = False
) -> tuple[str, bool]:
    scrubbed = scrubber.scrub_text(raw)
    truncated = (
        exceeded_read_cap
        or len(raw.encode("utf-8")) > max_bytes
        or len(scrubbed.encode("utf-8")) > max_bytes
    )
    if truncated:
        scrubbed = _truncate_utf8_bytes(scrubbed, max_bytes)
    return scrubbed, truncated


def _scrub_overlap_bytes(scrubber: SecretScrubber) -> int:
    return max(_SCRUB_OVERLAP_BYTES, scrubber.max_variant_bytes())


async def _read_bounded_response(
    resp: httpx.Response, *, scrubber: SecretScrubber, max_bytes: int
) -> tuple[str, bool, str | None]:
    enc = resp.headers.get("content-encoding", "").strip().lower()
    if enc and enc != "identity":
        return "", False, "upstream_unsupported_encoding"
    read_cap = max_bytes + _scrub_overlap_bytes(scrubber)
    chunks: list[bytes] = []
    total = 0
    exceeded_read_cap = False
    async for chunk in resp.aiter_raw():
        if not chunk:
            continue
        rem = read_cap - total
        if rem <= 0:
            exceeded_read_cap = True
            break
        if len(chunk) > rem:
            chunks.append(chunk[:rem])
            total += rem
            exceeded_read_cap = True
            break
        chunks.append(chunk)
        total += len(chunk)
    raw = b"".join(chunks).decode("utf-8", errors="replace")
    scrubbed, truncated = _scrub_and_bound_text(
        raw, scrubber=scrubber, max_bytes=max_bytes, exceeded_read_cap=exceeded_read_cap
    )
    return scrubbed, truncated, None


class _McpAbortError(BaseException):
    """Internal control-flow signal bypassing SDK `except Exception` handlers."""


def _is_jsonrpc_request_body(body: bytes) -> bool:
    try:
        parsed = json.loads(body)
    except UnicodeDecodeError, json.JSONDecodeError, ValueError:
        return False
    return isinstance(parsed, dict) and parsed.get("id") is not None


def _sanitize_mcp_response_headers(headers: httpx.Headers) -> httpx.Headers:
    sid = headers.get("mcp-session-id")
    if sid is None or (not has_ascii_ctl(sid) and sid.isascii()):
        return headers
    cleaned = httpx.Headers(headers.multi_items())
    del cleaned["mcp-session-id"]
    return cleaned


class _BoundedAsyncByteStream(httpx.AsyncByteStream):
    """Stream wrapper enforcing a hard byte cap and instant transport-error abort."""

    def __init__(
        self,
        response: httpx.Response,
        *,
        max_bytes: int,
        on_exceed: Callable[[], None],
        on_transport_error: Callable[[], None],
    ) -> None:
        self._response = response
        self._max_bytes = max_bytes
        self._on_exceed = on_exceed
        self._on_transport_error = on_transport_error
        self._total = 0

    async def __aiter__(self) -> AsyncIterator[bytes]:
        try:
            async for chunk in self._response.aiter_raw():
                self._total += len(chunk)
                if self._total > self._max_bytes:
                    await self._response.aclose()
                    self._on_exceed()
                    raise _McpAbortError
                yield chunk
        except httpx.HTTPError, httpx.StreamError:
            await self._response.aclose()
            self._on_transport_error()
            raise _McpAbortError from None

    async def aclose(self) -> None:
        await self._response.aclose()


_MAX_POOLED_TRANSPORTS: Final[int] = 64


def _is_tls_cert_error(exc: BaseException) -> bool:
    cur: BaseException | None = exc
    for _ in range(8):
        if cur is None:
            return False
        if isinstance(cur, ssl.SSLError):
            return True
        cur = cur.__cause__ or cur.__context__
    return False


def _build_attempt_timeout(total_seconds: float, n_candidates: int) -> httpx.Timeout:
    if n_candidates > 1:
        return httpx.Timeout(total_seconds, connect=min(5.0, total_seconds / n_candidates))
    return httpx.Timeout(total_seconds)


async def _send_with_ip_fallback(
    *,
    transport: httpx.AsyncHTTPTransport,
    target: PinnedTarget,
    candidates: Sequence[str],
    method: str,
    headers: dict[str, str],
    content: bytes | None,
    extensions: dict[str, object],
) -> tuple[httpx.Response, str]:
    """Dispatch one pinned request across validated candidate IPs, failing closed on TLS errors."""
    for idx, ip_str in enumerate(candidates):
        req = httpx.Request(
            method,
            target.connect_url_for(ip_str),
            headers=headers,
            content=content,
            extensions=extensions,
        )
        try:
            resp = await transport.handle_async_request(req)
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            if _is_tls_cert_error(exc) or idx + 1 >= len(candidates):
                raise
        else:
            return resp, ip_str
    raise httpx.ConnectError("No reachable upstream candidate IP.")


class _PinnedMcpTransport(httpx.AsyncBaseTransport):
    """SSRF-pinned, GET-blocking, byte-bounded `httpx` transport for the official MCP SDK."""

    def __init__(
        self,
        *,
        target: PinnedTarget,
        scrubber: SecretScrubber,
        max_response_bytes: int,
        secret_value: str | None,
        auth_injection: Mapping[str, object] | None,
        tls_verify: ssl.SSLContext | bool = True,
        http_timeout_seconds: float = _DEFAULT_HTTP_TIMEOUT_SECONDS,
    ) -> None:
        self._inner = httpx.AsyncHTTPTransport(verify=tls_verify, trust_env=False)
        self._target = target
        self._scrubber = scrubber
        self._max_response_bytes = max_response_bytes
        self._secret_value = secret_value
        self._auth_injection = auth_injection
        self._http_timeout_seconds = http_timeout_seconds
        self._pinned_ip: str | None = None
        self.last_post_status: int | None = None
        self.abort_response: OutboundResponse | None = None
        self.stream_error: Exception | None = None

    async def _send_pinned_with_fallback(
        self,
        method: str,
        headers: dict[str, str],
        body: bytes,
        ext: dict[str, object],
    ) -> httpx.Response:
        candidates = (
            (self._pinned_ip,)
            if self._pinned_ip is not None
            else (self._target.pinned_ip, *self._target.fallback_ips)
        )
        attempt_ext = dict(ext)
        if len(candidates) > 1:
            attempt_ext["timeout"] = _build_attempt_timeout(
                self._http_timeout_seconds, len(candidates)
            ).as_dict()
        resp, winning_ip = await _send_with_ip_fallback(
            transport=self._inner,
            target=self._target,
            candidates=candidates,
            method=method,
            headers=headers,
            content=body if body else None,
            extensions=attempt_ext,
        )
        self._pinned_ip = winning_ip
        return resp

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(405, request=request)
        if request.method not in {"POST", "DELETE"}:
            raise PolicyDeniedError(
                "method_not_allowlisted", f"MCP method '{request.method}' denied."
            )
        headers = _build_outbound_headers(
            caller_headers=dict(request.headers.items()),
            host_header=self._target.host_header,
            secret_value=self._secret_value,
            auth_injection=self._auth_injection,
            scrubber=self._scrubber,
        )
        body = await request.aread()
        ext = dict(request.extensions)
        if self._target.scheme == "https" and not _is_ip_literal(self._target.host):
            ext["sni_hostname"] = self._target.host
        resp = await self._send_pinned_with_fallback(request.method, headers, body, ext)
        if request.method == "DELETE":
            await resp.aclose()
            return httpx.Response(resp.status_code, request=request)
        return await self._guard_post_response(
            resp, request, is_jsonrpc_request=_is_jsonrpc_request_body(body)
        )

    def _abort_with(self, response: OutboundResponse) -> None:
        self.abort_response = response
        raise _McpAbortError

    async def _guard_post_response(
        self,
        resp: httpx.Response,
        logical_request: httpx.Request,
        *,
        is_jsonrpc_request: bool,
    ) -> httpx.Response:
        self.last_post_status = resp.status_code
        enc = resp.headers.get("content-encoding", "").strip().lower()
        if enc and enc != "identity":
            await resp.aclose()
            self._abort_with(
                OutboundResponse(
                    outcome="unknown",
                    status_code=resp.status_code,
                    body_text="",
                    error_code="upstream_unsupported_encoding",
                )
            )
        if resp.status_code == 202 and is_jsonrpc_request:
            await resp.aclose()
            self._abort_with(
                OutboundResponse(
                    outcome="unknown",
                    status_code=202,
                    body_text="",
                    error_code="mcp_malformed_envelope",
                )
            )
        if not (200 <= resp.status_code < 300):
            try:
                body_text, truncated, _ = await _read_bounded_response(
                    resp, scrubber=self._scrubber, max_bytes=self._max_response_bytes
                )
            finally:
                await resp.aclose()
            self._abort_with(
                OutboundResponse(
                    outcome=_classify_http_status(resp.status_code),
                    status_code=resp.status_code,
                    body_text=body_text,
                    truncated=truncated,
                )
            )
        status_code = resp.status_code

        def _abort_code(code: str, *, truncated: bool = False, status: int | None = None) -> None:
            self.abort_response = OutboundResponse("unknown", status, "", truncated, code)

        bounded = _BoundedAsyncByteStream(
            resp,
            max_bytes=self._max_response_bytes + _scrub_overlap_bytes(self._scrubber),
            on_exceed=lambda: _abort_code(
                "mcp_truncated_envelope", truncated=True, status=status_code
            ),
            on_transport_error=lambda: _abort_code("upstream_transport"),
        )
        return httpx.Response(
            status_code=resp.status_code,
            headers=_sanitize_mcp_response_headers(resp.headers),
            stream=bounded,
            extensions=resp.extensions,
            request=logical_request,
        )

    async def aclose(self) -> None:
        await self._inner.aclose()


def _iter_exception_leaves(exc: BaseException) -> list[BaseException]:
    if isinstance(exc, BaseExceptionGroup):
        leaves: list[BaseException] = []
        for sub in exc.exceptions:
            leaves.extend(_iter_exception_leaves(sub))
        return leaves
    return [exc]


def _pick_mcp_leaf_exception(exc: BaseException) -> BaseException:
    leaves = _iter_exception_leaves(exc)
    for target in (
        (TimeoutError, httpx.TimeoutException),
        (McpError,),
        (PydanticValidationError, json.JSONDecodeError, ValueError, RuntimeError),
        (httpx.HTTPError, httpx.StreamError, anyio.ClosedResourceError, anyio.BrokenResourceError),
    ):
        for leaf in leaves:
            if isinstance(leaf, target):
                return leaf
    return leaves[0]


def _map_mcp_error(
    leaf: McpError,
    *,
    transport: _PinnedMcpTransport,
    scrubber: SecretScrubber,
    max_bytes: int,
) -> OutboundResponse:
    if leaf.error.code == httpx.codes.REQUEST_TIMEOUT:
        return OutboundResponse(
            outcome="unknown", status_code=None, body_text="", error_code="upstream_timeout"
        )
    scrubbed, truncated = _scrub_and_bound_text(
        leaf.error.message, scrubber=scrubber, max_bytes=max_bytes
    )
    if leaf.error.code == mcp_types.CONNECTION_CLOSED and leaf.error.message == "Connection closed":
        code = (
            "mcp_malformed_envelope" if transport.last_post_status == 200 else "upstream_transport"
        )
        return OutboundResponse(
            outcome="unknown",
            status_code=transport.last_post_status,
            body_text=scrubbed,
            truncated=truncated,
            error_code=code,
        )
    return OutboundResponse(
        outcome="failed",
        status_code=transport.last_post_status or 200,
        body_text=scrubbed,
        truncated=truncated,
        error_code="mcp_rpc_error",
    )


def _map_mcp_exception(
    exc: BaseException,
    *,
    transport: _PinnedMcpTransport,
    scrubber: SecretScrubber,
    max_bytes: int,
) -> OutboundResponse:
    if transport.abort_response is not None:
        return transport.abort_response
    if transport.stream_error is None and any(
        isinstance(leaf, asyncio.CancelledError) for leaf in _iter_exception_leaves(exc)
    ):
        raise exc
    leaf = (
        transport.stream_error
        if transport.stream_error is not None
        else _pick_mcp_leaf_exception(exc)
    )
    if isinstance(leaf, (TimeoutError, httpx.TimeoutException)):
        return OutboundResponse(
            outcome="unknown", status_code=None, body_text="", error_code="upstream_timeout"
        )
    if isinstance(leaf, McpError):
        return _map_mcp_error(leaf, transport=transport, scrubber=scrubber, max_bytes=max_bytes)
    if isinstance(leaf, (PydanticValidationError, json.JSONDecodeError, ValueError, RuntimeError)):
        return OutboundResponse(
            outcome="unknown",
            status_code=transport.last_post_status,
            body_text="",
            error_code="mcp_malformed_envelope",
        )
    if isinstance(
        leaf,
        (httpx.HTTPError, httpx.StreamError, anyio.ClosedResourceError, anyio.BrokenResourceError),
    ):
        return OutboundResponse(
            outcome="unknown", status_code=None, body_text="", error_code="upstream_transport"
        )
    raise exc


async def _best_effort_mcp_delete(
    client: httpx.AsyncClient,
    *,
    logical_url: str,
    session_id: str,
    proto_version: str | None,
    timeout_seconds: float,
) -> None:
    headers: dict[str, str] = {"Mcp-Session-Id": session_id}
    if proto_version:
        headers["MCP-Protocol-Version"] = proto_version
    with contextlib.suppress(
        TimeoutError,
        httpx.TimeoutException,
        httpx.HTTPError,
        httpx.StreamError,
        PolicyDeniedError,
        ValidationError,
        OSError,
    ):
        async with asyncio.timeout(timeout_seconds):
            await client.delete(logical_url, headers=headers)


@dataclass(slots=True)
class _PooledTransport:
    loop: asyncio.AbstractEventLoop
    transport: httpx.AsyncHTTPTransport
    refcount: int = 0
    retired: bool = False


class OutboundGateway:
    """Single server-side zero-secret chokepoint for SSRF-pinned connector egress."""

    def __init__(
        self,
        *,
        scrubber: SecretScrubber,
        is_production: bool = False,
        allow_dev_loopback: bool = False,
        allow_private_hosts: bool = False,
        resolver: DnsResolver = _default_dns_resolver,
        dns_timeout_seconds: float = _DEFAULT_DNS_TIMEOUT_SECONDS,
        http_timeout_seconds: float = _DEFAULT_HTTP_TIMEOUT_SECONDS,
        max_response_bytes: int = _DEFAULT_MAX_RESPONSE_BYTES,
        tls_verify: ssl.SSLContext | bool = True,
    ) -> None:
        """Initialize gateway with strict SSRF policy, scrubber, and explicit bounds."""
        if dns_timeout_seconds <= 0 or http_timeout_seconds <= 0 or max_response_bytes < 0:
            raise ValidationError("invalid_gateway_bounds", "Gateway timeouts/bounds invalid.")
        if allow_private_hosts and is_production:
            raise ForbiddenError(
                "private_hosts_forbidden_in_production",
                "allow_private_hosts is forbidden when ENV=production.",
            )
        self._scrubber = scrubber
        self._is_production = is_production
        self._allow_dev_loopback = allow_dev_loopback
        self._allow_private_hosts = allow_private_hosts
        self._resolver = resolver
        self._dns_timeout_seconds = dns_timeout_seconds
        self._http_timeout_seconds = http_timeout_seconds
        self._max_response_bytes = max_response_bytes
        self._tls_verify = tls_verify
        self._pool_lock = threading.RLock()
        self._transports: collections.OrderedDict[tuple[int, str, str, int], _PooledTransport] = (
            collections.OrderedDict()
        )
        self._stale_close_tasks: set[asyncio.Task[None]] = set()
        self._dns_pool = concurrent.futures.ThreadPoolExecutor(
            max_workers=8, thread_name_prefix="sourdough-dns"
        )

    def _schedule_foreign_close(self, entry: _PooledTransport) -> None:
        if entry.loop.is_closed() or not entry.loop.is_running():
            return

        def _spawn() -> None:
            task = entry.loop.create_task(entry.transport.aclose())
            with self._pool_lock:
                self._stale_close_tasks.add(task)

            def _done(done_task: asyncio.Task[None]) -> None:
                with self._pool_lock:
                    self._stale_close_tasks.discard(done_task)
                with contextlib.suppress(asyncio.CancelledError, RuntimeError, OSError):
                    done_task.exception()

            task.add_done_callback(_done)

        with contextlib.suppress(RuntimeError):
            entry.loop.call_soon_threadsafe(_spawn)

    async def _close_entry(
        self, entry: _PooledTransport, *, current_loop: asyncio.AbstractEventLoop
    ) -> None:
        if entry.loop is current_loop:
            with contextlib.suppress(RuntimeError, OSError):
                await entry.transport.aclose()
        else:
            self._schedule_foreign_close(entry)

    def _prune_closed_loops_locked(self) -> None:
        stale_keys = [k for k, v in self._transports.items() if v.loop.is_closed()]
        for k in stale_keys:
            evicted = self._transports.pop(k)
            evicted.retired = True

    @contextlib.asynccontextmanager
    async def _borrow_transport(
        self, target: PinnedTarget
    ) -> AsyncIterator[httpx.AsyncHTTPTransport]:
        """Borrow a per-logical-host HTTP transport, deferring eviction close until refcount==0."""
        loop = asyncio.get_running_loop()
        key = (id(loop), target.scheme, target.host, target.port)
        evicted_idle: _PooledTransport | None = None
        with self._pool_lock:
            self._prune_closed_loops_locked()
            entry = self._transports.get(key)
            if entry is not None:
                self._transports.move_to_end(key)
            else:
                entry = _PooledTransport(
                    loop=loop,
                    transport=httpx.AsyncHTTPTransport(verify=self._tls_verify, trust_env=False),
                )
                self._transports[key] = entry
                if len(self._transports) > _MAX_POOLED_TRANSPORTS:
                    _, evicted = self._transports.popitem(last=False)
                    evicted.retired = True
                    if evicted.refcount == 0:
                        evicted_idle = evicted
            entry.refcount += 1
        try:
            if evicted_idle is not None:
                await self._close_entry(evicted_idle, current_loop=loop)
            yield entry.transport
        finally:
            with self._pool_lock:
                entry.refcount -= 1
                close_now = entry.retired and entry.refcount == 0
            if close_now:
                await self._close_entry(entry, current_loop=loop)

    async def aclose(self) -> None:
        """Close idle per-host HTTP transports on this loop (active ones close on release)."""
        try:
            loop = asyncio.get_running_loop()
            to_close: list[_PooledTransport] = []
            with self._pool_lock:
                entries = list(self._transports.values())
                self._transports.clear()
                for entry in entries:
                    entry.retired = True
                    if entry.refcount == 0:
                        to_close.append(entry)
            for entry in to_close:
                await self._close_entry(entry, current_loop=loop)
        finally:
            self.close()

    def close(self) -> None:
        """Shut down the dedicated DNS executor cleanly."""
        self._dns_pool.shutdown(wait=False, cancel_futures=True)

    async def resolve_and_pin(
        self,
        *,
        base_url: str,
        req_path: str,
        allowed_hosts: Sequence[str],
        allowed_methods: Sequence[str],
        allowed_paths: Sequence[str],
        method: str,
    ) -> tuple[str, PinnedTarget]:
        """Validate allowlists, resolve DNS once with timeout, and pin validated IPs."""
        scheme, host, port, base_path, is_dev_loopback, allow_private = _validate_base_url(
            base_url,
            allowed_hosts=allowed_hosts,
            is_production=self._is_production,
            allow_dev_loopback=self._allow_dev_loopback,
            allow_private_hosts=self._allow_private_hosts,
        )
        upper_method, norm_path, query = validate_http_allowlist(
            method=method,
            req_path=req_path,
            allowed_methods=allowed_methods,
            allowed_paths=allowed_paths,
        )
        if base_path and norm_path == "/":
            full_path = base_path
        elif base_path:
            full_path = f"{base_path.rstrip('/')}{norm_path}"
        else:
            full_path = norm_path
        ips: tuple[str, ...] = (
            ("::1" if host == "::1" else "127.0.0.1",)
            if is_dev_loopback
            else (
                await self._resolve_private_ips(host, port, scheme=scheme)
                if allow_private
                else await self._resolve_public_ips(host, port)
            )
        )
        return upper_method, PinnedTarget(
            scheme=scheme,
            host=host,
            port=port,
            pinned_ip=ips[0],
            path=full_path,
            query=query,
            fallback_ips=ips[1:],
        )

    async def _lookup_dns_raw(self, host: str, port: int) -> list[str]:
        loop = asyncio.get_running_loop()
        try:
            ips = await asyncio.wait_for(
                loop.run_in_executor(self._dns_pool, self._resolver, host, port),
                timeout=self._dns_timeout_seconds,
            )
        except TimeoutError as exc:
            raise ForbiddenError("dns_timeout", f"DNS lookup timed out for {host}.") from exc
        except (OSError, UnicodeError) as exc:
            raise ForbiddenError("dns_failed", f"DNS lookup failed for {host}.") from exc
        if not ips:
            raise ForbiddenError("dns_empty", f"No IP addresses resolved for {host}.")
        return ips

    def _filter_validated_ips(
        self, ips: Sequence[str], *, host: str, predicate: Callable[[str], bool], err_msg: str
    ) -> tuple[str, ...]:
        v4: list[str] = []
        v6: list[str] = []
        for ip_str in ips:
            if not predicate(ip_str):
                raise ForbiddenError("ssrf_private_ip_denied", err_msg.format(ip=ip_str, host=host))
            norm = _normalize_pinned_ip(ip_str)
            bucket = v6 if ":" in norm else v4
            if norm not in bucket:
                bucket.append(norm)
        return (*v4, *v6)[:4]

    async def _resolve_public_ips(self, host: str, port: int) -> tuple[str, ...]:
        return self._filter_validated_ips(
            await self._lookup_dns_raw(host, port),
            host=host,
            predicate=is_globally_routable_ip,
            err_msg="Resolved address '{ip}' for '{host}' is not globally routable.",
        )

    async def _resolve_private_ips(self, host: str, port: int, *, scheme: str) -> tuple[str, ...]:
        pred = (
            is_private_service_ip
            if scheme == "http"
            else (lambda ip: is_globally_routable_ip(ip) or is_private_service_ip(ip))
        )
        return self._filter_validated_ips(
            await self._lookup_dns_raw(host, port),
            host=host,
            predicate=pred,
            err_msg="Resolved address '{ip}' for '{host}' is denied by egress policy.",
        )

    async def _read_http_response(self, resp: httpx.Response) -> OutboundResponse:
        try:
            body_text, truncated, enc_err = await _read_bounded_response(
                resp, scrubber=self._scrubber, max_bytes=self._max_response_bytes
            )
            if enc_err is not None:
                return OutboundResponse(
                    outcome="unknown",
                    status_code=resp.status_code,
                    body_text="",
                    error_code=enc_err,
                )
            return OutboundResponse(
                outcome=_classify_http_status(resp.status_code),
                status_code=resp.status_code,
                body_text=body_text,
                truncated=truncated,
            )
        finally:
            await resp.aclose()

    async def dispatch_http(
        self,
        *,
        base_url: str,
        method: str,
        path: str,
        allowed_hosts: Sequence[str],
        allowed_methods: Sequence[str],
        allowed_paths: Sequence[str],
        body: object | None = None,
        caller_headers: Mapping[str, str] | None = None,
        secret_value: str | None = None,
        auth_injection: Mapping[str, object] | None = None,
    ) -> OutboundResponse:
        """Execute one SSRF-pinned HTTP call (`follow_redirects=False`) under a hard deadline."""
        upper_method, target = await self.resolve_and_pin(
            base_url=base_url,
            req_path=path,
            allowed_hosts=allowed_hosts,
            allowed_methods=allowed_methods,
            allowed_paths=allowed_paths,
            method=method,
        )
        if secret_value is not None:
            self._scrubber.register(secret_value)
        headers = _build_outbound_headers(
            caller_headers=caller_headers,
            host_header=target.host_header,
            secret_value=secret_value,
            auth_injection=auth_injection,
            scrubber=self._scrubber,
        )
        content_bytes = _encode_request_body(body, headers)
        candidates = (target.pinned_ip, *target.fallback_ips)
        ext: dict[str, object] = {
            "timeout": _build_attempt_timeout(self._http_timeout_seconds, len(candidates)).as_dict()
        }
        if target.scheme == "https" and not _is_ip_literal(target.host):
            ext["sni_hostname"] = target.host
        try:
            async with (
                asyncio.timeout(self._http_timeout_seconds),
                self._borrow_transport(target) as transport,
            ):
                resp, _ = await _send_with_ip_fallback(
                    transport=transport,
                    target=target,
                    candidates=candidates,
                    method=upper_method,
                    headers=headers,
                    content=content_bytes,
                    extensions=ext,
                )
                return await self._read_http_response(resp)
        except httpx.InvalidURL as exc:
            raise ValidationError("invalid_url", "Invalid outbound URL.") from exc
        except httpx.TimeoutException, TimeoutError:
            return OutboundResponse(
                outcome="unknown", status_code=None, body_text="", error_code="upstream_timeout"
            )
        except httpx.HTTPError, httpx.StreamError:
            return OutboundResponse(
                outcome="unknown", status_code=None, body_text="", error_code="upstream_transport"
            )

    async def _run_mcp_session[T](
        self,
        *,
        base_url: str,
        allowed_hosts: Sequence[str],
        secret_value: str | None,
        auth_injection: Mapping[str, object] | None,
        timeout_seconds: float,
        max_response_bytes: int,
        operation: Callable[[ClientSession], Awaitable[T]],
    ) -> tuple[T | None, _PinnedMcpTransport, OutboundResponse | None]:
        _, pinned_target = await self.resolve_and_pin(
            base_url=base_url,
            req_path="/",
            allowed_hosts=allowed_hosts,
            allowed_methods=("POST",),
            allowed_paths=("/",),
            method="POST",
        )
        if secret_value is not None:
            self._scrubber.register(secret_value)
        transport = _PinnedMcpTransport(
            target=pinned_target,
            scrubber=self._scrubber,
            max_response_bytes=max_response_bytes,
            secret_value=secret_value,
            auth_injection=auth_injection,
            tls_verify=self._tls_verify,
            http_timeout_seconds=timeout_seconds,
        )
        logical_url = f"{pinned_target.scheme}://{pinned_target.host_header}{pinned_target.path}"

        async def _on_mcp_message(message: object) -> None:
            if isinstance(message, Exception):
                transport.stream_error = message
                raise message

        session_id: str | None = None
        proto_version: str | None = None
        cancelled = False
        async with httpx.AsyncClient(
            transport=transport,
            follow_redirects=False,
            max_redirects=0,
            trust_env=False,
            timeout=httpx.Timeout(timeout_seconds),
        ) as client:
            try:
                async with (
                    asyncio.timeout(timeout_seconds),
                    streamable_http_client(
                        logical_url, http_client=client, terminate_on_close=False
                    ) as (read_stream, write_stream, get_session_id),
                    ClientSession(
                        read_stream,
                        write_stream,
                        message_handler=_on_mcp_message,
                        client_info=mcp_types.Implementation(name="sourdough", version="3.0"),
                    ) as session,
                ):
                    init_res = await session.initialize()
                    proto_version = str(init_res.protocolVersion)
                    session_id = get_session_id()
                    return await operation(session), transport, None
            except asyncio.CancelledError:
                cancelled = True
                raise
            except (
                _McpAbortError,
                McpError,
                TimeoutError,
                httpx.TimeoutException,
                httpx.HTTPError,
                httpx.StreamError,
                anyio.ClosedResourceError,
                anyio.BrokenResourceError,
                PydanticValidationError,
                json.JSONDecodeError,
                ValueError,
                RuntimeError,
                BaseExceptionGroup,
            ) as exc:
                try:
                    mapped = _map_mcp_exception(
                        exc,
                        transport=transport,
                        scrubber=self._scrubber,
                        max_bytes=self._max_response_bytes,
                    )
                except BaseException:
                    cancelled = True
                    raise
                else:
                    return None, transport, mapped
            finally:
                if session_id and not cancelled:
                    await _best_effort_mcp_delete(
                        client,
                        logical_url=logical_url,
                        session_id=session_id,
                        proto_version=proto_version,
                        timeout_seconds=min(2.0, timeout_seconds),
                    )

    async def dispatch_mcp_tool(
        self,
        *,
        base_url: str,
        tool_name: str,
        arguments: Mapping[str, object],
        allowed_hosts: Sequence[str],
        allowed_tools: Sequence[str],
        secret_value: str | None = None,
        auth_injection: Mapping[str, object] | None = None,
    ) -> OutboundResponse:
        """Initialize Streamable HTTP MCP session via official SDK, then invoke one tool."""
        allowed_set = {t.strip() for t in allowed_tools if t.strip()}
        if tool_name not in allowed_set and "*" not in allowed_set:
            raise PolicyDeniedError("mcp_tool_not_allowlisted", f"MCP tool '{tool_name}' denied.")
        call_req = mcp_types.ClientRequest(
            mcp_types.CallToolRequest(
                params=mcp_types.CallToolRequestParams(name=tool_name, arguments=dict(arguments))
            )
        )

        async def _call(session: ClientSession) -> mcp_types.CallToolResult:
            return await session.send_request(call_req, mcp_types.CallToolResult)

        result, transport, err_resp = await self._run_mcp_session(
            base_url=base_url,
            allowed_hosts=allowed_hosts,
            secret_value=secret_value,
            auth_injection=auth_injection,
            timeout_seconds=self._http_timeout_seconds,
            max_response_bytes=self._max_response_bytes,
            operation=_call,
        )
        if err_resp is not None or result is None:
            return err_resp or OutboundResponse(
                outcome="unknown", status_code=None, body_text="", error_code="upstream_transport"
            )
        raw_body = result.model_dump_json(by_alias=True, exclude_none=True)
        body_text, truncated = _scrub_and_bound_text(
            raw_body, scrubber=self._scrubber, max_bytes=self._max_response_bytes
        )
        status = transport.last_post_status or 200
        if result.isError:
            return OutboundResponse(
                outcome="failed",
                status_code=status,
                body_text=body_text,
                truncated=truncated,
                error_code="mcp_tool_error",
            )
        return OutboundResponse(
            outcome="succeeded", status_code=status, body_text=body_text, truncated=truncated
        )

    def _scrub_schema_value(self, value: object, *, _depth: int = 0) -> object:
        if _depth > _MAX_SCHEMA_DEPTH:
            raise ValueError("mcp_tool_schema_too_deep")
        if isinstance(value, str):
            return self._scrubber.scrub_text(value)
        if isinstance(value, dict):
            return {
                self._scrubber.scrub_text(str(k)): self._scrub_schema_value(v, _depth=_depth + 1)
                for k, v in value.items()
            }
        if isinstance(value, list):
            return [self._scrub_schema_value(item, _depth=_depth + 1) for item in value]
        return value

    def _retain_discovered_tool(
        self,
        tool: mcp_types.Tool,
        *,
        allowed_set: frozenset[str],
        allow_all: bool,
        seen: set[str],
        total_bytes: int,
    ) -> tuple[mcp_types.Tool | None, int]:
        tname = tool.name.strip()
        if not tname or tname in seen or (not allow_all and tname not in allowed_set):
            return None, total_bytes
        if self._scrubber.contains_secret(tname) or self._scrubber.scrub_text(tname) != tname:
            return None, total_bytes
        try:
            scrubbed_schema = self._scrub_schema_value(dict(tool.inputSchema))
            if not isinstance(scrubbed_schema, dict):
                return None, total_bytes
            encoded = json.dumps(scrubbed_schema, separators=(",", ":"), allow_nan=False).encode(
                "utf-8"
            )
        except TypeError, ValueError, RecursionError:
            return None, total_bytes
        if (
            len(encoded) > _MAX_TOOL_SCHEMA_BYTES
            or total_bytes + len(encoded) > _MAX_TOTAL_DISCOVERED_SCHEMA_BYTES
        ):
            return None, total_bytes
        desc = (
            self._scrubber.scrub_text(tool.description)[:2048]
            if isinstance(tool.description, str) and tool.description
            else None
        )
        seen.add(tname)
        return (
            mcp_types.Tool(name=tname, description=desc, inputSchema=scrubbed_schema),
            total_bytes + len(encoded),
        )

    async def list_mcp_tools(
        self,
        *,
        base_url: str,
        allowed_hosts: Sequence[str],
        allowed_tools: Sequence[str],
        secret_value: str | None = None,
        auth_injection: Mapping[str, object] | None = None,
    ) -> McpToolListResult:
        """Discover allowlisted upstream Streamable HTTP MCP tools with strict bounds."""
        allowed_set = frozenset(t.strip() for t in allowed_tools if t.strip())
        if not allowed_set:
            return McpToolListResult(tools=())
        allow_all = "*" in allowed_set
        timeout_s = min(_DEFAULT_DISCOVERY_TIMEOUT_SECONDS, self._http_timeout_seconds)

        async def _list_pages(session: ClientSession) -> tuple[mcp_types.Tool, ...]:
            retained: list[mcp_types.Tool] = []
            seen: set[str] = set()
            seen_cursors: set[str] = set()
            total_bytes = 0
            cursor: str | None = None
            for _ in range(_MAX_DISCOVERY_PAGES):
                page = await session.list_tools(cursor=cursor)
                for tool in page.tools:
                    if len(retained) >= _MAX_DISCOVERED_MCP_TOOLS:
                        break
                    sanitized, total_bytes = self._retain_discovered_tool(
                        tool,
                        allowed_set=allowed_set,
                        allow_all=allow_all,
                        seen=seen,
                        total_bytes=total_bytes,
                    )
                    if sanitized is not None:
                        retained.append(sanitized)
                next_cursor = page.nextCursor
                if (
                    len(retained) >= _MAX_DISCOVERED_MCP_TOOLS
                    or (not allow_all and allowed_set.issubset(seen))
                    or not next_cursor
                    or next_cursor in seen_cursors
                ):
                    break
                seen_cursors.add(next_cursor)
                cursor = next_cursor
            return tuple(retained)

        retained_tools, _, err_resp = await self._run_mcp_session(
            base_url=base_url,
            allowed_hosts=allowed_hosts,
            secret_value=secret_value,
            auth_injection=auth_injection,
            timeout_seconds=timeout_s,
            max_response_bytes=max(self._max_response_bytes, _MAX_TOTAL_DISCOVERED_SCHEMA_BYTES),
            operation=_list_pages,
        )
        if err_resp is not None or retained_tools is None:
            return McpToolListResult(
                tools=(),
                error_code=(err_resp.error_code if err_resp is not None else None)
                or "mcp_list_error",
            )
        return McpToolListResult(tools=retained_tools)
