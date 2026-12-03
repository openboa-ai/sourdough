"""Stdlib-only Plane 2 HTTP client for :8000 JSON Actions (Native Python Code Mode)."""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

DEFAULT_TIMEOUT_SECONDS = 30.0
MAX_RESPONSE_BYTES = 4 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class ActionClientError(Exception):
    """Structured error raised when :8000 /v1/actions* rejects or fails a call."""

    code: str
    message: str
    hint: str = ""
    retryable: bool = False
    trace_id: str = ""
    status_code: int = 0

    def to_payload(self) -> dict[str, Any]:
        return {
            "ok": False,
            "error": {
                "code": self.code,
                "message": self.message,
                "hint": self.hint,
                "retryable": self.retryable,
            },
            "meta": {"trace_id": self.trace_id},
        }


def project_fields(payload: Any, fields: Sequence[str]) -> Any:
    """Return a projected copy keeping only requested top-level or dot-path keys."""
    if not fields:
        return payload
    if isinstance(payload, list):
        return [project_fields(item, fields) for item in payload]
    if not isinstance(payload, Mapping):
        return payload
    projected: dict[str, Any] = {}
    for field_path in fields:
        parts = [p for p in field_path.split(".") if p]
        if not parts:
            continue
        _copy_path(payload, projected, parts)
    return projected


def _copy_path(source: Mapping[str, Any], target: dict[str, Any], parts: list[str]) -> None:
    head, *tail = parts
    if head not in source:
        return
    val = source[head]
    if not tail:
        target[head] = val
        return
    if isinstance(val, Mapping):
        nested = target.setdefault(head, {})
        if isinstance(nested, dict):
            _copy_path(val, nested, tail)
    elif isinstance(val, list):
        target[head] = [project_fields(item, [".".join(tail)]) for item in val]


class SourdoughClient:
    """Zero-dependency stdlib client communicating with Plane 1 :8000 /v1/actions*."""

    def __init__(
        self,
        *,
        gateway_url: str | None = None,
        shift_token: str | None = None,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        raw_url = (gateway_url or os.environ.get("SOURDOUGH_GATEWAY_URL", "")).rstrip("/")
        token = shift_token or os.environ.get("SOURDOUGH_SHIFT_TOKEN", "")
        if not raw_url:
            raise ActionClientError(
                code="precondition_failed",
                message="SOURDOUGH_GATEWAY_URL is not configured.",
                hint="Set SOURDOUGH_GATEWAY_URL or pass gateway_url explicitly.",
            )
        if not token:
            raise ActionClientError(
                code="unauthorized",
                message="SOURDOUGH_SHIFT_TOKEN is not configured.",
                hint="Shift token must be injected by Plane 1 sandbox execution.",
            )
        self._base_url = raw_url
        self._token = token
        self._timeout = timeout_seconds

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        body: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        url = f"{self._base_url}{path}"
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Accept": "application/json",
        }
        data: bytes | None = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode("utf-8")

        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self._timeout) as resp:
                raw = resp.read(MAX_RESPONSE_BYTES + 1)
                if len(raw) > MAX_RESPONSE_BYTES:
                    raise ActionClientError(
                        code="precondition_failed",
                        message="Gateway response exceeded maximum allowed byte limit.",
                        status_code=resp.status,
                    )
                parsed = json.loads(raw.decode("utf-8"))
                return parsed if isinstance(parsed, dict) else {"ok": True, "data": parsed}
        except urllib.error.HTTPError as exc:
            raise _parse_http_error(exc) from None
        except urllib.error.URLError as exc:
            raise ActionClientError(
                code="outcome_unknown",
                message=f"Gateway transport error: {exc.reason}",
                hint="Do not blind-retry mutating calls; verify state before retrying.",
                retryable=False,
            ) from None

    def list_actions(
        self,
        *,
        query: str | None = None,
        namespace: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, str] = {}
        if query:
            params["q"] = query
        if namespace:
            params["namespace"] = namespace
        suffix = f"?{urllib.parse.urlencode(params)}" if params else ""
        return self._request_json("GET", f"/v1/actions{suffix}")

    def describe(self, action: str) -> dict[str, Any]:
        encoded = urllib.parse.quote(action, safe="")
        return self._request_json("GET", f"/v1/actions/{encoded}")

    def call(
        self,
        action: str,
        args: Mapping[str, Any] | None = None,
        *,
        idempotency_key: str | None = None,
        dry_run: bool = False,
        fields: Sequence[str] = (),
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "action": action,
            "args": dict(args) if args else {},
            "dry_run": dry_run,
        }
        if idempotency_key:
            payload["idempotency_key"] = idempotency_key
        result = self._request_json("POST", "/v1/actions/call", body=payload)
        if fields and "data" in result:
            result = {**result, "data": project_fields(result["data"], fields)}
        return result


def _parse_http_error(exc: urllib.error.HTTPError) -> ActionClientError:
    raw = exc.read(MAX_RESPONSE_BYTES)
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except UnicodeDecodeError, json.JSONDecodeError:
        parsed = {}
    if isinstance(parsed, dict) and isinstance(parsed.get("error"), dict):
        err = parsed["error"]
        raw_meta = parsed.get("meta")
        meta: dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}
        return ActionClientError(
            code=str(err.get("code", "precondition_failed")),
            message=str(err.get("message", f"HTTP {exc.code}")),
            hint=str(err.get("hint", "")),
            retryable=bool(err.get("retryable", False)),
            trace_id=str(meta.get("trace_id", "")),
            status_code=exc.code,
        )
    return ActionClientError(
        code="precondition_failed",
        message=f"Gateway returned HTTP {exc.code}.",
        status_code=exc.code,
    )


def list_actions(*, query: str | None = None, namespace: str | None = None) -> dict[str, Any]:
    """Module-level convenience wrapper reading SOURDOUGH_GATEWAY_URL & SOURDOUGH_SHIFT_TOKEN."""
    return SourdoughClient().list_actions(query=query, namespace=namespace)


def describe(action: str) -> dict[str, Any]:
    """Module-level convenience wrapper returning the authorized schema for one action."""
    return SourdoughClient().describe(action)


def call(
    action: str,
    args: Mapping[str, Any] | None = None,
    *,
    idempotency_key: str | None = None,
    dry_run: bool = False,
    fields: Sequence[str] = (),
) -> dict[str, Any]:
    """Module-level convenience wrapper invoking an authorized action via :8000."""
    return SourdoughClient().call(
        action,
        args,
        idempotency_key=idempotency_key,
        dry_run=dry_run,
        fields=fields,
    )
