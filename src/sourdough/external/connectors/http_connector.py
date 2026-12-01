"""Secret-less generic HTTP protocol Connector (zero POST retries, zero redirect following)."""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping, Sequence
from typing import Any

from ...errors import DomainRefused
from ...foundation.contracts import (
    ActionHints,
    ConnectorOperationSpec,
    ConnectorResult,
    MaskedSecret,
    VerifiedCallContext,
)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        raise urllib.error.HTTPError(
            req.full_url, code, f"HTTP redirects are disabled ({code})", headers, fp
        )


def _assert_host_allowlisted(
    url: str, allowlist: Sequence[str]
) -> urllib.parse.ParseResult:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise DomainRefused(f"Invalid HTTP connector URL: {url!r}")
    host = parsed.hostname.lower()
    allowed = {h.strip().lower() for h in allowlist if h.strip()}
    if not allowed or host not in allowed:
        raise DomainRefused(f"Host '{host}' is not in connector endpoint_allowlist")
    return parsed


class HttpConnector:
    """Secret-less pure protocol HTTP connector with allowlist pinning and zero auto-retries."""

    plugin_name = "http"

    def __init__(self, *, timeout_seconds: float = 15.0) -> None:
        self._timeout_seconds = timeout_seconds
        self._opener = urllib.request.build_opener(_NoRedirectHandler)

    def describe_operations(self) -> Sequence[ConnectorOperationSpec]:
        return (
            ConnectorOperationSpec(
                operation="request",
                hints=ActionHints(open_world=True),
                input_schema={
                    "type": "object",
                    "properties": {
                        "method": {"type": "string"},
                        "url": {"type": "string"},
                        "headers": {"type": "object"},
                        "body": {"type": "object"},
                        "auth_header": {"type": "string"},
                        "auth_prefix": {"type": "string"},
                    },
                    "required": ["method", "url"],
                },
            ),
        )

    def execute(
        self,
        ctx: VerifiedCallContext,
        operation: str,
        payload: Mapping[str, Any],
        secret: MaskedSecret | None,
        idempotency_key: str,
    ) -> ConnectorResult:
        if operation != "request":
            return ConnectorResult(
                status="failed",
                external_ref=None,
                payload={"error": f"Unsupported operation: {operation}"},
                error_code="unsupported_operation",
            )
        url = str(payload.get("url") or "").strip()
        method = str(payload.get("method") or "GET").strip().upper()
        if method not in ("GET", "POST", "PUT", "DELETE"):
            return ConnectorResult(
                status="failed",
                external_ref=None,
                payload={"error": f"Unsupported method: {method}"},
                error_code="invalid_method",
            )
        try:
            _assert_host_allowlisted(url, ctx.endpoint_allowlist)
        except DomainRefused as exc:
            return ConnectorResult(
                status="failed",
                external_ref=None,
                payload={"error": str(exc)},
                error_code="host_not_allowlisted",
            )

        headers: dict[str, str] = {
            "Accept": "application/json",
            "Idempotency-Key": idempotency_key,
            "X-Correlation-Id": ctx.correlation_id,
        }
        raw_headers = payload.get("headers")
        if isinstance(raw_headers, Mapping):
            for k, v in raw_headers.items():
                headers[str(k)] = str(v)

        if secret is not None:
            auth_header = str(payload.get("auth_header") or "Authorization")
            auth_prefix = str(payload.get("auth_prefix") or "Bearer ")
            headers[auth_header] = f"{auth_prefix}{secret.reveal_once()}"

        body_bytes: bytes | None = None
        if "body" in payload and payload["body"] is not None:
            headers.setdefault("Content-Type", "application/json")
            body_bytes = json.dumps(
                payload["body"], sort_keys=True, separators=(",", ":")
            ).encode("utf-8")

        req = urllib.request.Request(
            url, data=body_bytes, headers=headers, method=method
        )
        try:
            with self._opener.open(req, timeout=self._timeout_seconds) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                status_code = int(resp.status)
        except urllib.error.HTTPError as exc:
            if exc.code in (408, 429, 500, 502, 503, 504):
                return ConnectorResult(
                    status="outcome_unknown",
                    external_ref=None,
                    payload={"http_status": exc.code},
                    error_code=f"http_{exc.code}",
                )
            return ConnectorResult(
                status="failed",
                external_ref=None,
                payload={"http_status": exc.code},
                error_code=f"http_{exc.code}",
            )
        except (urllib.error.URLError, TimeoutError, OSError):
            return ConnectorResult(
                status="outcome_unknown",
                external_ref=None,
                payload={},
                error_code="transport_ambiguous",
            )

        try:
            parsed = json.loads(raw) if raw.strip() else {}
        except json.JSONDecodeError:
            parsed = {"raw_text": raw[:2048]}
        return ConnectorResult(
            status="settled",
            external_ref=idempotency_key,
            payload={"http_status": status_code, "body": parsed},
        )

    def reconcile(
        self,
        ctx: VerifiedCallContext,
        idempotency_key: str,
        secret: MaskedSecret | None,
    ) -> ConnectorResult:
        _ = (ctx, idempotency_key, secret)
        return ConnectorResult(
            status="outcome_unknown",
            external_ref=None,
            payload={},
            error_code="reconcile_not_implemented_for_generic_http",
        )


__all__ = ["HttpConnector"]
