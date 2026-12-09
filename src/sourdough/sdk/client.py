"""Stdlib-only Plane 2 HTTP client for :8000 JSON Actions (Native Python Code Mode)."""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal, TypedDict, Unpack, overload

RetryClass = Literal["same_call", "change_first", "never", "unknown_outcome"]

DEFAULT_TIMEOUT_SECONDS = 30.0
MAX_RESPONSE_BYTES = 4 * 1024 * 1024

_VALID_RETRY_CLASSES: frozenset[str] = frozenset(
    {"same_call", "change_first", "never", "unknown_outcome"}
)

_HTTP_STATUS_CODE_MAP: dict[int, tuple[str, RetryClass]] = {
    401: ("unauthorized", "never"),
    403: ("policy_denied", "never"),
    404: ("not_found", "never"),
    409: ("precondition_failed", "change_first"),
    422: ("validation_error", "change_first"),
    429: ("rate_limited", "same_call"),
    503: ("paused", "never"),
    504: ("outcome_unknown", "unknown_outcome"),
}

_DEFAULT_CODE_RETRY_CLASS: dict[str, RetryClass] = {
    "unauthorized": "never",
    "shift_fenced": "never",
    "paused": "never",
    "policy_denied": "never",
    "thrashing_detected": "change_first",
    "validation_error": "change_first",
    "not_found": "never",
    "version_conflict": "change_first",
    "precondition_failed": "change_first",
    "outcome_unknown": "unknown_outcome",
    "rate_limited": "same_call",
}


class ClientErrorOptions(TypedDict, total=False):
    """Optional structured error metadata accepted by ActionClientError."""

    hint: str
    retryable: bool | None
    retry_class: RetryClass | None
    trace_id: str
    status_code: int
    recovery: Sequence[Mapping[str, Any]]
    details: Mapping[str, Any] | None
    provenance: Mapping[str, Any] | None


def _coerce_retry_class(raw: object) -> RetryClass | None:
    if isinstance(raw, str) and raw in _VALID_RETRY_CLASSES:
        return raw  # type: ignore[return-value]
    return None


def _resolve_client_retry_class(
    code: str,
    *,
    retry_class: RetryClass | None,
    retryable: bool | None,
) -> RetryClass:
    coerced = _coerce_retry_class(retry_class)
    if coerced is not None:
        return coerced
    if retryable is True:
        return "same_call"
    default_rc = _DEFAULT_CODE_RETRY_CLASS.get(code, "never")
    if retryable is False:
        return "never" if default_rc == "same_call" else default_rc
    return default_rc


@dataclass(frozen=True, slots=True, init=False)
class ActionClientError(Exception):
    """Structured error raised when :8000 /v1/actions* rejects or fails a call."""

    code: str
    message: str
    hint: str
    retry_class: RetryClass
    retryable: bool
    trace_id: str
    status_code: int
    recovery: tuple[Mapping[str, Any], ...]
    details: Mapping[str, Any] | None
    provenance: Mapping[str, Any] | None

    def __init__(
        self,
        code: str,
        message: str,
        **opts: Unpack[ClientErrorOptions],
    ) -> None:
        super().__init__(message)
        rc = _resolve_client_retry_class(
            code,
            retry_class=opts.get("retry_class"),
            retryable=opts.get("retryable"),
        )
        raw_recovery = opts.get("recovery")
        raw_details = opts.get("details")
        raw_prov = opts.get("provenance")
        object.__setattr__(self, "code", code)
        object.__setattr__(self, "message", message)
        object.__setattr__(self, "hint", opts.get("hint") or "")
        object.__setattr__(self, "retry_class", rc)
        object.__setattr__(self, "retryable", rc == "same_call")
        object.__setattr__(self, "trace_id", opts.get("trace_id") or "")
        object.__setattr__(self, "status_code", int(opts.get("status_code") or 0))
        object.__setattr__(
            self,
            "recovery",
            tuple(dict(item) for item in raw_recovery) if raw_recovery else (),
        )
        object.__setattr__(
            self,
            "details",
            dict(raw_details) if raw_details is not None else None,
        )
        object.__setattr__(
            self,
            "provenance",
            dict(raw_prov) if raw_prov is not None else None,
        )

    def to_payload(self) -> dict[str, Any]:
        err_obj: dict[str, Any] = {
            "code": self.code,
            "message": self.message,
            "hint": self.hint,
            "retry_class": self.retry_class,
            "retryable": self.retryable,
        }
        if self.recovery:
            err_obj["recovery"] = [dict(step) for step in self.recovery]
        if self.details is not None:
            err_obj["details"] = dict(self.details)
        meta: dict[str, Any] = {"trace_id": self.trace_id}
        if self.provenance is not None:
            meta["provenance"] = dict(self.provenance)
        return {
            "ok": False,
            "error": err_obj,
            "meta": meta,
        }


@dataclass(frozen=True, slots=True)
class ActionResponse(Mapping[str, object]):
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

    @overload
    def __getitem__(self, key: Literal["ok"]) -> bool: ...

    @overload
    def __getitem__(self, key: Literal["data"]) -> dict[str, Any]: ...

    @overload
    def __getitem__(self, key: Literal["meta"]) -> dict[str, Any]: ...

    @overload
    def __getitem__(self, key: Literal["action"]) -> str: ...

    @overload
    def __getitem__(self, key: Literal["dry_run"]) -> bool: ...

    @overload
    def __getitem__(self, key: str) -> object: ...

    def __getitem__(self, key: str) -> object:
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


def project_fields(payload: object, fields: Sequence[str]) -> object:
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
                retry_class="change_first",
            )
        if not token:
            raise ActionClientError(
                code="unauthorized",
                message="SOURDOUGH_SHIFT_TOKEN is not configured.",
                hint="Shift token must be injected by Plane 1 sandbox execution.",
                retry_class="never",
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
                        retry_class="change_first",
                        status_code=resp.status,
                    )
                try:
                    parsed = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise ActionClientError(
                        code="outcome_unknown",
                        message=f"Gateway returned malformed JSON response: {exc}",
                        hint="Do not blind-retry mutating calls; verify state before retrying.",
                        retry_class="unknown_outcome",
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
                retry_class="unknown_outcome",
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
        if fields and "data" in result and not _is_delivery_spill_payload(result["data"]):
            result = {**result, "data": project_fields(result["data"], fields)}
        return _parse_action_response(result, ActionCallResponse)


def _is_delivery_spill_payload(data: object) -> bool:
    return (
        isinstance(data, Mapping)
        and isinstance(data.get("delivery"), Mapping)
        and "overflow_recovery" in data["delivery"]
    )


def _default_error_for_status(status: int) -> tuple[str, RetryClass]:
    if status in _HTTP_STATUS_CODE_MAP:
        return _HTTP_STATUS_CODE_MAP[status]
    if status >= 500:
        return ("outcome_unknown", "unknown_outcome")
    return ("precondition_failed", "change_first")


def _extract_recovery(raw: object) -> tuple[dict[str, Any], ...]:
    if not isinstance(raw, list):
        return ()
    return tuple(dict(item) for item in raw if isinstance(item, Mapping))


def _resolve_parsed_retry_class(obj: Mapping[str, Any], default_rc: RetryClass) -> RetryClass:
    explicit = _coerce_retry_class(obj.get("retry_class"))
    if explicit is not None:
        return explicit
    if "retryable" in obj and isinstance(obj["retryable"], bool):
        if obj["retryable"]:
            return "same_call"
        return "never" if default_rc == "same_call" else default_rc
    return default_rc


def _parse_http_error(exc: urllib.error.HTTPError) -> ActionClientError:
    raw = exc.read(MAX_RESPONSE_BYTES)
    default_code, default_rc = _default_error_for_status(exc.code)
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except UnicodeDecodeError, json.JSONDecodeError:
        parsed = {}
    if isinstance(parsed, dict) and isinstance(parsed.get("error"), dict):
        err = parsed["error"]
        raw_meta = parsed.get("meta")
        meta: dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}
        raw_details = err.get("details")
        raw_prov = meta.get("provenance")
        code = str(err.get("code") or default_code)
        code_default_rc = _DEFAULT_CODE_RETRY_CLASS.get(code, default_rc)
        return ActionClientError(
            code=code,
            message=str(err.get("message") or f"HTTP {exc.code}"),
            hint=str(err.get("hint", "")),
            retry_class=_resolve_parsed_retry_class(err, code_default_rc),
            trace_id=str(meta.get("trace_id", "")),
            status_code=exc.code,
            recovery=_extract_recovery(err.get("recovery")),
            details=dict(raw_details) if isinstance(raw_details, Mapping) else None,
            provenance=dict(raw_prov) if isinstance(raw_prov, Mapping) else None,
        )
    if isinstance(parsed, dict) and ("detail" in parsed or "title" in parsed):
        raw_details = parsed.get("details")
        raw_prov = parsed.get("provenance")
        code = str(parsed.get("code") or default_code)
        code_default_rc = _DEFAULT_CODE_RETRY_CLASS.get(code, default_rc)
        return ActionClientError(
            code=code,
            message=str(parsed.get("detail") or parsed.get("title") or f"HTTP {exc.code}"),
            hint=str(parsed.get("hint", "")),
            retry_class=_resolve_parsed_retry_class(parsed, code_default_rc),
            trace_id=str(parsed.get("trace_id", "")),
            status_code=exc.code,
            recovery=_extract_recovery(parsed.get("recovery")),
            details=dict(raw_details) if isinstance(raw_details, Mapping) else None,
            provenance=dict(raw_prov) if isinstance(raw_prov, Mapping) else None,
        )
    return ActionClientError(
        code=default_code,
        message=f"Gateway returned HTTP {exc.code}.",
        retry_class=default_rc,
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
