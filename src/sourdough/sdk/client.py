"""Stdlib-only Plane 2 HTTP client for :8000 JSON Actions (Native Python Code Mode)."""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

DEFAULT_TIMEOUT_SECONDS = 30.0
MAX_RESPONSE_BYTES = 4 * 1024 * 1024

_HTTP_STATUS_CODE_MAP: dict[int, tuple[str, bool]] = {
    401: ("unauthorized", False),
    403: ("policy_denied", False),
    404: ("not_found", False),
    409: ("precondition_failed", False),
    422: ("validation_error", False),
    429: ("rate_limited", True),
    503: ("paused", False),
}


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


@dataclass(frozen=True, slots=True)
class ActionResponse(Mapping[str, Any]):
    """Frozen typed envelope returned by SourdoughClient with dict-compatible access."""

    ok: bool
    data: Any
    meta: Mapping[str, Any]
    action: str | None = None
    dry_run: bool | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"ok": self.ok, "data": self.data, "meta": dict(self.meta)}
        if self.action is not None:
            out["action"] = self.action
        if self.dry_run is not None:
            out["dry_run"] = self.dry_run
        return out

    def __getitem__(self, key: str) -> Any:
        return self.to_dict()[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self.to_dict())

    def __len__(self) -> int:
        return len(self.to_dict())


@dataclass(frozen=True, slots=True)
class ActionListResponse(ActionResponse):
    """Frozen typed response returned by SourdoughClient.list_actions()."""


@dataclass(frozen=True, slots=True)
class ActionDescribeResponse(ActionResponse):
    """Frozen typed response returned by SourdoughClient.describe()."""


@dataclass(frozen=True, slots=True)
class ActionCallResponse(ActionResponse):
    """Frozen typed response returned by SourdoughClient.call()."""


def _parse_action_response[RespT: ActionResponse](
    raw: dict[str, Any],
    cls: type[RespT],
) -> RespT:
    raw_meta = raw.get("meta")
    meta = dict(raw_meta) if isinstance(raw_meta, Mapping) else {}
    action = str(raw["action"]) if "action" in raw and raw["action"] is not None else None
    dry_run = bool(raw["dry_run"]) if "dry_run" in raw and raw["dry_run"] is not None else None
    return cls(
        ok=bool(raw.get("ok", True)),
        data=raw.get("data"),
        meta=meta,
        action=action,
        dry_run=dry_run,
    )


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
                try:
                    parsed = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise ActionClientError(
                        code="outcome_unknown",
                        message=f"Gateway returned malformed JSON response: {exc}",
                        hint="Do not blind-retry mutating calls; verify state before retrying.",
                        retryable=False,
                        status_code=resp.status,
                    ) from None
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
    ) -> ActionListResponse:
        params: dict[str, str] = {}
        if query:
            params["q"] = query
        if namespace:
            params["namespace"] = namespace
        suffix = f"?{urllib.parse.urlencode(params)}" if params else ""
        return _parse_action_response(
            self._request_json("GET", f"/v1/actions{suffix}"), ActionListResponse
        )

    def describe(self, action: str) -> ActionDescribeResponse:
        encoded = urllib.parse.quote(action, safe="")
        return _parse_action_response(
            self._request_json("GET", f"/v1/actions/{encoded}"), ActionDescribeResponse
        )

    def call(
        self,
        action: str,
        args: Mapping[str, Any] | None = None,
        *,
        idempotency_key: str | None = None,
        dry_run: bool = False,
        fields: Sequence[str] = (),
    ) -> ActionCallResponse:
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
        return _parse_action_response(result, ActionCallResponse)


def _default_error_for_status(status: int) -> tuple[str, bool]:
    if status in _HTTP_STATUS_CODE_MAP:
        return _HTTP_STATUS_CODE_MAP[status]
    if status >= 500:
        return ("outcome_unknown", True)
    return ("precondition_failed", False)


def _parse_http_error(exc: urllib.error.HTTPError) -> ActionClientError:
    raw = exc.read(MAX_RESPONSE_BYTES)
    default_code, default_retryable = _default_error_for_status(exc.code)
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except UnicodeDecodeError, json.JSONDecodeError:
        parsed = {}
    if isinstance(parsed, dict) and isinstance(parsed.get("error"), dict):
        err = parsed["error"]
        raw_meta = parsed.get("meta")
        meta: dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}
        return ActionClientError(
            code=str(err.get("code") or default_code),
            message=str(err.get("message") or f"HTTP {exc.code}"),
            hint=str(err.get("hint", "")),
            retryable=bool(err.get("retryable", default_retryable)),
            trace_id=str(meta.get("trace_id", "")),
            status_code=exc.code,
        )
    if isinstance(parsed, dict) and ("detail" in parsed or "title" in parsed):
        return ActionClientError(
            code=str(parsed.get("code") or default_code),
            message=str(parsed.get("detail") or parsed.get("title") or f"HTTP {exc.code}"),
            hint=str(parsed.get("hint", "")),
            retryable=bool(parsed.get("retryable", default_retryable)),
            trace_id=str(parsed.get("trace_id", "")),
            status_code=exc.code,
        )
    return ActionClientError(
        code=default_code,
        message=f"Gateway returned HTTP {exc.code}.",
        retryable=default_retryable,
        status_code=exc.code,
    )


def list_actions(*, query: str | None = None, namespace: str | None = None) -> ActionListResponse:
    """Module-level convenience wrapper reading SOURDOUGH_GATEWAY_URL & SOURDOUGH_SHIFT_TOKEN."""
    return SourdoughClient().list_actions(query=query, namespace=namespace)


def describe(action: str) -> ActionDescribeResponse:
    """Module-level convenience wrapper returning the authorized schema for one action."""
    return SourdoughClient().describe(action)


def call(
    action: str,
    args: Mapping[str, Any] | None = None,
    *,
    idempotency_key: str | None = None,
    dry_run: bool = False,
    fields: Sequence[str] = (),
) -> ActionCallResponse:
    """Module-level convenience wrapper invoking an authorized action via :8000."""
    return SourdoughClient().call(
        action,
        args,
        idempotency_key=idempotency_key,
        dry_run=dry_run,
        fields=fields,
    )
