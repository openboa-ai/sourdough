"""Server-side SSRF-pinned HTTP connector dispatch with zero-secret injection."""

from __future__ import annotations

import base64
import json
import urllib.parse
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

import httpx

from sourdough.domain.errors import ExternalGatewayError, ForbiddenError, ValidationError
from sourdough.domain.policy import normalize_http_connector_path, normalize_http_method
from sourdough.platform.egress.ssrf import SsrfPolicy, build_pinned_async_client

if TYPE_CHECKING:
    from collections.abc import Mapping

    from sourdough.domain.types import ConnectorRecord
    from sourdough.platform.secrets import SecretScrubber

MAX_RESPONSE_BYTES: Final[int] = 256 * 1024
MAX_READ_RESPONSE_BYTES: Final[int] = 4 * 1024 * 1024
DEFAULT_HTTP_TIMEOUT_SECONDS: Final[float] = 30.0


@dataclass(frozen=True, slots=True)
class HttpDispatchResult:
    """Bounded, scrubbed HTTP response returned to `OutboundGateway`."""

    status_code: int
    body_text: str
    truncated: bool


def build_auth_headers(
    auth_injection_json: str | None,
    secret_plaintext: str | None,
) -> dict[str, str]:
    """Build server-side auth injection headers without exposing secrets to worker compute."""
    if not secret_plaintext:
        return {}
    cfg = json.loads(auth_injection_json) if auth_injection_json else {"kind": "bearer"}
    if not isinstance(cfg, dict):
        raise ValidationError("invalid_auth_injection", "auth_injection_json must be an object.")
    kind = str(cfg.get("kind", "bearer")).lower()
    if kind == "bearer":
        return {"Authorization": f"Bearer {secret_plaintext}"}
    if kind == "header":
        header_name = str(cfg.get("header", "X-API-Key")).strip()
        prefix = str(cfg.get("prefix", ""))
        return {header_name: f"{prefix}{secret_plaintext}"}
    if kind == "basic":
        username = str(cfg.get("username", ""))
        encoded = base64.b64encode(f"{username}:{secret_plaintext}".encode()).decode("ascii")
        return {"Authorization": f"Basic {encoded}"}
    raise ValidationError("invalid_auth_injection", f"Unsupported auth injection kind: {kind!r}")


def _validate_method_and_path(method: str, path: str) -> tuple[str, str, str]:
    upper = normalize_http_method(method)
    norm_path, query = normalize_http_connector_path(path)
    return upper, norm_path, query


def _build_pinned_target_url(base_url: str, rel_path: str, query: str) -> str:
    base_parts = urllib.parse.urlsplit(base_url)
    if base_parts.scheme.lower() not in {"http", "https"} or not base_parts.netloc:
        raise ValidationError("invalid_base_url", f"Invalid connector base_url: {base_url!r}")
    base_prefix = base_parts.path.rstrip("/")
    joined_path = f"{base_prefix}/{rel_path.lstrip('/')}"
    target_url = urllib.parse.urlunsplit(
        (base_parts.scheme, base_parts.netloc, joined_path, query, "")
    )
    final_parts = urllib.parse.urlsplit(target_url)
    if (
        (final_parts.scheme, final_parts.netloc) != (base_parts.scheme, base_parts.netloc)
        or final_parts.path != joined_path
        or final_parts.query != query
        or final_parts.fragment != ""
    ):
        raise ForbiddenError("url_host_override", "Resolved URL escaped connector origin or path.")
    return target_url


async def dispatch_connector_http(
    connector: ConnectorRecord,
    *,
    method: str,
    path: str,
    body: object | None,
    headers: Mapping[str, str] | None,
    secret_plaintext: str | None,
    ssrf_policy: SsrfPolicy,
    scrubber: SecretScrubber,
    timeout_seconds: float = DEFAULT_HTTP_TIMEOUT_SECONDS,
    max_response_bytes: int = MAX_RESPONSE_BYTES,
) -> HttpDispatchResult:
    """Execute one SSRF-pinned HTTP connector call with bounded response and secret scrubbing."""
    if connector.kind != "http":
        raise ValidationError(
            "connector_kind_mismatch",
            f"Connector {connector.slug!r} has kind={connector.kind!r}, expected 'http'.",
        )
    upper_method, rel_path, query = _validate_method_and_path(method, path)
    target_url = _build_pinned_target_url(connector.base_url, rel_path, query)
    req_headers: dict[str, str] = {}
    for k, v in (headers or {}).items():
        if k.lower() in {"authorization", "host", "x-api-key"}:
            continue
        req_headers[k] = v
    req_headers.update(build_auth_headers(connector.auth_injection_json, secret_plaintext))

    byte_cap = max(1, max_response_bytes)
    async with build_pinned_async_client(
        allowed_hosts=connector.allowed_hosts,
        policy=ssrf_policy,
        timeout_seconds=timeout_seconds,
    ) as client:
        try:
            async with client.stream(
                upper_method,
                target_url,
                json=body if body is not None else None,
                headers=req_headers,
            ) as resp:
                buf = bytearray()
                truncated = False
                async for chunk in resp.aiter_bytes():
                    rem = byte_cap - len(buf)
                    if rem <= 0:
                        truncated = True
                        break
                    if len(chunk) > rem:
                        buf.extend(chunk[:rem])
                        truncated = True
                        break
                    buf.extend(chunk)
                text = scrubber.scrub_text(buf.decode("utf-8", errors="replace"))
                return HttpDispatchResult(
                    status_code=resp.status_code,
                    body_text=text,
                    truncated=truncated,
                )
        except httpx.TimeoutException as exc:
            raise ExternalGatewayError(
                "upstream_timeout", f"Connector {connector.slug!r} timed out."
            ) from exc
        except httpx.HTTPError as exc:
            raise ExternalGatewayError(
                "upstream_http_error",
                scrubber.scrub_text(f"Connector {connector.slug!r} HTTP error: {exc}"),
            ) from exc
