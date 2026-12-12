"""L6 HTTP/OpenAPI connector protocol driver with SSRF pinning and bounded response reading."""

from __future__ import annotations

import asyncio
import re
import zlib
from dataclasses import dataclass
from typing import TYPE_CHECKING
from urllib.parse import urlsplit, urlunsplit

import httpx

from sourdough.foundation.errors import (
    PayloadTooLargeError,
    ServiceUnavailableError,
    ValidationError,
)
from sourdough.security.gateway import (
    DnsResolver,
    PinnedEndpoint,
    validate_and_resolve_outbound_url,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Mapping

    from sourdough.foundation.config import RuntimeConfig
    from sourdough.foundation.types import JsonObject

_HEADER_NAME_RE = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+\Z")
_FORBIDDEN_EXTRA_HEADERS: frozenset[str] = frozenset(
    {
        "host",
        "content-length",
        "transfer-encoding",
        "connection",
        "keep-alive",
        "proxy-connection",
        "proxy-authorization",
        "te",
        "trailer",
        "upgrade",
        "accept-encoding",
    }
)


def _validate_header_pair(name: str, value: str) -> tuple[str, str]:
    clean_name = name.strip()
    if not clean_name or _HEADER_NAME_RE.fullmatch(clean_name) is None:
        raise ValidationError("invalid_header_name", f"Invalid HTTP header name: {name!r}")
    for ch in value:
        code = ord(ch)
        if code in {0, 10, 13} or (code < 32 and code != 9) or code >= 127:
            raise ValidationError(
                "invalid_header_value",
                f"Header '{clean_name}' contains disallowed control or non-ASCII characters.",
            )
    return clean_name, value


def sanitize_outbound_headers(
    *,
    base_headers: Mapping[str, str],
    extra_headers: Mapping[str, str] | None = None,
    secret_headers: Mapping[str, str] | None = None,
    host_headers: Mapping[str, str],
) -> dict[str, str]:
    """Merge headers case-insensitively with strict validation and pinned `Host` last."""
    merged: dict[str, tuple[str, str]] = {}
    for k, v in base_headers.items():
        ck, cv = _validate_header_pair(k, v)
        merged[ck.lower()] = (ck, cv)
    if extra_headers is not None:
        for k, v in extra_headers.items():
            ck, cv = _validate_header_pair(k, v)
            low = ck.lower()
            if low in _FORBIDDEN_EXTRA_HEADERS:
                continue
            merged[low] = (ck, cv)
    if secret_headers is not None:
        for k, v in secret_headers.items():
            ck, cv = _validate_header_pair(k, v)
            low = ck.lower()
            if low in {"host", "content-length", "transfer-encoding"}:
                continue
            merged[low] = (ck, cv)
    merged["accept-encoding"] = ("Accept-Encoding", "identity")
    for k, v in host_headers.items():
        ck, cv = _validate_header_pair(k, v)
        merged[ck.lower()] = (ck, cv)
    return dict(merged.values())


def _parse_single_content_encoding(raw_header: str) -> str:
    tokens = [t.strip().lower() for t in raw_header.split(",") if t.strip()]
    if not tokens:
        return "identity"
    if len(tokens) > 1:
        raise ValidationError(
            "unsupported_content_encoding",
            "Stacked HTTP Content-Encoding responses are rejected.",
        )
    enc = tokens[0]
    if enc not in {"identity", "gzip", "x-gzip", "deflate"}:
        raise ValidationError(
            "unsupported_content_encoding",
            f"Unsupported HTTP Content-Encoding '{enc}'.",
        )
    return "gzip" if enc == "x-gzip" else enc


def _decompress_chunk_into(
    decomp: zlib._Decompress,
    raw_chunk: bytes,
    out: bytearray,
    *,
    encoding: str,
    wbits: int,
    max_response_bytes: int,
    error_code: str,
) -> zlib._Decompress:
    """Incrementally decompress `raw_chunk` (handling concatenated gzip members) under byte cap."""
    pending_chunk = raw_chunk
    while pending_chunk:
        if decomp.eof:
            if encoding != "gzip":
                raise ServiceUnavailableError(
                    "invalid_compressed_response",
                    "External deflate response contained trailing bytes.",
                )
            decomp = zlib.decompressobj(wbits)
        remaining = max_response_bytes - len(out)
        piece = decomp.decompress(pending_chunk, remaining + 1)
        out.extend(piece)
        if len(out) > max_response_bytes or decomp.unconsumed_tail:
            raise PayloadTooLargeError(
                error_code,
                f"External response exceeded {max_response_bytes} bytes.",
            )
        if not decomp.eof:
            break
        tail = decomp.flush(max_response_bytes - len(out) + 1)
        out.extend(tail)
        if len(out) > max_response_bytes:
            raise PayloadTooLargeError(
                error_code,
                f"External response exceeded {max_response_bytes} bytes.",
            )
        unused = decomp.unused_data
        if not unused:
            break
        if encoding != "gzip":
            raise ServiceUnavailableError(
                "invalid_compressed_response",
                "External deflate response contained trailing bytes.",
            )
        decomp = zlib.decompressobj(wbits)
        pending_chunk = unused
    return decomp


async def _iter_decompressed_bounded(
    resp: httpx.Response,
    *,
    encoding: str,
    max_response_bytes: int,
    error_code: str,
) -> AsyncIterator[bytes]:
    wbits = 16 + zlib.MAX_WBITS if encoding == "gzip" else zlib.MAX_WBITS
    decomp = zlib.decompressobj(wbits)
    decoded_total = 0
    wire_total = 0
    max_wire_bytes = max_response_bytes * 2 + 4096
    try:
        async for raw_chunk in resp.aiter_raw():
            wire_total += len(raw_chunk)
            if wire_total > max_wire_bytes:
                raise PayloadTooLargeError(
                    error_code,
                    f"Compressed external response exceeded {max_wire_bytes} wire bytes.",
                )
            piece_out = bytearray()
            decomp = _decompress_chunk_into(
                decomp,
                raw_chunk,
                piece_out,
                encoding=encoding,
                wbits=wbits,
                max_response_bytes=max_response_bytes - decoded_total,
                error_code=error_code,
            )
            if piece_out:
                decoded_total += len(piece_out)
                yield bytes(piece_out)
        tail = decomp.flush(max_response_bytes - decoded_total + 1)
        if decoded_total + len(tail) > max_response_bytes:
            raise PayloadTooLargeError(
                error_code,
                f"External response exceeded {max_response_bytes} bytes.",
            )
        if not decomp.eof or decomp.unused_data:
            raise ServiceUnavailableError(
                "invalid_compressed_response",
                "External compressed response ended incomplete or with trailing bytes.",
            )
        if tail:
            yield bytes(tail)
    except zlib.error as exc:
        raise ServiceUnavailableError(
            "invalid_compressed_response",
            "External response contained malformed compressed payload.",
        ) from exc


async def iter_bounded_http_chunks(
    resp: httpx.Response,
    *,
    max_response_bytes: int,
    error_code: str = "response_too_large",
    skip_body: bool = False,
) -> AsyncIterator[bytes]:
    """Yield decoded HTTP chunks under strict byte caps and bounded incremental decompression."""
    if skip_body or resp.status_code in {204, 304}:
        return
    encoding = _parse_single_content_encoding(resp.headers.get("content-encoding", ""))
    if resp.is_stream_consumed:
        # Pre-buffered in-memory responses (e.g., httpx.MockTransport with `json=`/`content=`).
        raw_buffered = resp.content
        if len(raw_buffered) > max_response_bytes:
            raise PayloadTooLargeError(
                error_code,
                f"External response exceeded {max_response_bytes} bytes.",
            )
        if raw_buffered:
            yield raw_buffered
        return
    if encoding != "identity":
        async for piece in _iter_decompressed_bounded(
            resp,
            encoding=encoding,
            max_response_bytes=max_response_bytes,
            error_code=error_code,
        ):
            yield piece
        return
    total = 0
    async for raw_chunk in resp.aiter_raw():
        total += len(raw_chunk)
        if total > max_response_bytes:
            raise PayloadTooLargeError(
                error_code,
                f"External response exceeded {max_response_bytes} bytes.",
            )
        if raw_chunk:
            yield raw_chunk


async def read_bounded_http_body(
    resp: httpx.Response,
    *,
    max_response_bytes: int,
    error_code: str = "response_too_large",
    skip_body: bool = False,
) -> bytes:
    """Read raw wire bytes under strict cap and bounded incremental decompression (anti-OOM)."""
    chunks = [
        piece
        async for piece in iter_bounded_http_chunks(
            resp,
            max_response_bytes=max_response_bytes,
            error_code=error_code,
            skip_body=skip_body,
        )
    ]
    return b"".join(chunks)


def build_pinned_ip_request(
    pinned: PinnedEndpoint,
) -> tuple[str, dict[str, str], dict[str, object]]:
    """Rewrite URL to resolved `pinned_ip` with `Host` header + TLS SNI (anti-DNS-rebinding)."""
    parsed = urlsplit(pinned.url)
    ip_host = f"[{pinned.pinned_ip}]" if ":" in pinned.pinned_ip else pinned.pinned_ip
    default_port = 443 if pinned.scheme == "https" else 80
    netloc = ip_host if pinned.port == default_port else f"{ip_host}:{pinned.port}"
    ip_url = urlunsplit((pinned.scheme, netloc, parsed.path or "/", parsed.query, ""))
    host_for_hdr = f"[{pinned.host}]" if ":" in pinned.host else pinned.host
    host_hdr = host_for_hdr if pinned.port == default_port else f"{host_for_hdr}:{pinned.port}"
    extensions: dict[str, object] = (
        {"sni_hostname": pinned.host} if pinned.scheme == "https" else {}
    )
    return ip_url, {"Host": host_hdr}, extensions


@dataclass(frozen=True, slots=True)
class HttpConnectorResponse:
    """Bounded HTTP response from an external connector endpoint."""

    status_code: int
    headers: dict[str, str]
    body_bytes: bytes
    content_type: str


class HttpConnectorDriver:
    """Zero-trust outbound HTTP driver enforcing public-IP pinning and strict size ceilings."""

    def __init__(
        self,
        *,
        config: RuntimeConfig,
        transport: httpx.AsyncBaseTransport | None = None,
        resolver: DnsResolver | None = None,
    ) -> None:
        """Initialize HTTP connector driver with bounded timeouts, byte limits, and DI hooks."""
        self._config = config
        self._transport = transport
        self._resolver = resolver

    async def request(
        self,
        *,
        method: str,
        url: str,
        secret_headers: Mapping[str, str],
        extra_headers: Mapping[str, str] | None = None,
        json_body: JsonObject | None = None,
        allow_loopback_http: bool | None = None,
    ) -> HttpConnectorResponse:
        """Validate SSRF rules and execute one bounded non-redirecting outbound HTTP request."""
        upper = method.strip().upper()
        if upper not in {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"}:
            raise ValidationError("invalid_http_method", f"Unsupported HTTP method '{method}'.")
        eff_loopback = (
            self._config.allow_plain_http_loopback_connectors
            if allow_loopback_http is None
            else allow_loopback_http
        )
        try:
            async with asyncio.timeout(self._config.gateway_total_timeout_seconds):
                if self._resolver is not None:
                    pinned = await asyncio.to_thread(
                        validate_and_resolve_outbound_url,
                        url,
                        config=self._config,
                        resolver=self._resolver,
                        allow_loopback_http=eff_loopback,
                    )
                else:
                    pinned = await asyncio.to_thread(
                        validate_and_resolve_outbound_url,
                        url,
                        config=self._config,
                        allow_loopback_http=eff_loopback,
                    )
                ip_url, host_hdrs, extensions = build_pinned_ip_request(pinned)
                headers = sanitize_outbound_headers(
                    base_headers={"User-Agent": "Sourdough-Gateway/0.2"},
                    extra_headers=extra_headers,
                    secret_headers=secret_headers,
                    host_headers=host_hdrs,
                )
                timeout = httpx.Timeout(
                    connect=self._config.gateway_connect_timeout_seconds,
                    read=self._config.gateway_read_timeout_seconds,
                    write=self._config.gateway_connect_timeout_seconds,
                    pool=self._config.gateway_connect_timeout_seconds,
                )
                async with (
                    httpx.AsyncClient(
                        timeout=timeout,
                        follow_redirects=False,
                        trust_env=False,
                        transport=self._transport,
                    ) as client,
                    client.stream(
                        upper,
                        ip_url,
                        headers=headers,
                        json=dict(json_body) if json_body is not None else None,
                        extensions=extensions,
                    ) as resp,
                ):
                    body = await read_bounded_http_body(
                        resp,
                        max_response_bytes=self._config.max_response_bytes,
                        error_code="response_too_large",
                        skip_body=(upper == "HEAD"),
                    )
                    return HttpConnectorResponse(
                        status_code=resp.status_code,
                        headers={k.lower(): v for k, v in resp.headers.items()},
                        body_bytes=body,
                        content_type=resp.headers.get("content-type", "application/octet-stream"),
                    )
        except (httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
            raise ServiceUnavailableError(
                "gateway_connect_timeout",
                f"External HTTP connection timed out before dispatch ({upper}).",
                retryable=True,
            ) from exc
        except (httpx.TimeoutException, TimeoutError) as exc:
            is_safe_read = upper in {"GET", "HEAD"}
            raise ServiceUnavailableError(
                "gateway_timeout",
                f"External HTTP request exceeded deadline ({upper}).",
                retryable=is_safe_read,
            ) from exc
