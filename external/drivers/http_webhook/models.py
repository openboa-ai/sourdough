"""Pydantic config models & pure endpoint/path/projection/reconcile helpers for HTTP drivers."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any, Literal

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator

from external.sdk.webhook_verify import WebhookPreset, header_get
from sourdough.foundation.contracts.connector import (
    MAX_AGENT_GUIDE_BYTES,
    ReconcileConfirmedFailed,
    ReconcileConfirmedSucceeded,
    ReconcileNotFound,
    ReconcileOutcome,
    ReconcileStillPending,
    ViewAuthMode,
    ViewLayout,
)
from sourdough.foundation.errors import ValidationFailedError

_URL_SAFE_BYTES = frozenset(b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_.~")
_PATH_PARAM_RE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")
_CONFIRMED_SUCCESS_STATES = frozenset({"succeeded", "completed", "filled"})
_CONFIRMED_FAILED_STATES = frozenset({"failed", "rejected", "canceled", "cancelled"})
_FORBIDDEN_ENCODED_TOKENS = ("%2f", "%5c", "%00", "%2e%2e")
HttpMethod = Literal["GET", "POST", "PUT", "PATCH", "DELETE"]


def _validate_guide_bytes(value: str) -> str:
    if len(value.encode("utf-8")) > MAX_AGENT_GUIDE_BYTES:
        raise ValueError(f"agent_guide must be <= {MAX_AGENT_GUIDE_BYTES} UTF-8 bytes.")
    return value


class OutboundJsonAction(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: str
    method: HttpMethod = "POST"
    summary: str = "Invoke configured HTTP JSON endpoint."
    read_only: bool = False
    input_schema: dict[str, Any] = Field(default_factory=lambda: {"type": "object"})


class HttpViewConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str
    layout: ViewLayout = "json"
    url: str
    ttl_seconds: int = Field(default=30, ge=1, le=300)
    auth_mode: ViewAuthMode = "shared"
    root_path: str | None = None
    fields: dict[str, str] = Field(default_factory=dict)
    max_rows: int = Field(default=200, ge=1, le=1000)
    headers: dict[str, str] = Field(default_factory=dict)
    default_params: dict[str, str] = Field(default_factory=dict)


class HttpWebhookConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    base_url: str | None = None
    webhook_preset: WebhookPreset = "standard_webhooks"
    signature_header: str = "x-signature-256"
    timestamp_header: str = "x-timestamp"
    replay_window_seconds: int = Field(default=300, ge=1, le=3600)
    event_type_header: str | None = None
    event_type_json_path: str | None = None
    health_url: str | None = None
    reconcile_url: str | None = None
    oauth_authorize_url: str | None = None
    oauth_token_url: str | None = None
    oauth_client_id: str | None = None
    oauth_scopes: list[str] = Field(default_factory=list)
    outbound_actions: dict[str, OutboundJsonAction] = Field(default_factory=dict)
    views: dict[str, HttpViewConfig] = Field(default_factory=dict)
    event_topics: list[str] = Field(default_factory=list)
    agent_guide: str = Field(default="", max_length=MAX_AGENT_GUIDE_BYTES)

    @field_validator("agent_guide")
    @classmethod
    def _check_guide_bytes(cls, value: str) -> str:
        return _validate_guide_bytes(value)


class HttpJsonOutboundConfig(BaseModel):
    """Composable http_json OutboundDriver configuration."""

    model_config = ConfigDict(extra="forbid")
    base_url: str | None = None
    health_url: str | None = None
    reconcile_url: str | None = None
    oauth_authorize_url: str | None = None
    oauth_token_url: str | None = None
    oauth_client_id: str | None = None
    oauth_scopes: list[str] = Field(default_factory=list)
    outbound_actions: dict[str, OutboundJsonAction] = Field(default_factory=dict)
    event_topics: list[str] = Field(default_factory=list)
    agent_guide: str = Field(default="", max_length=MAX_AGENT_GUIDE_BYTES)

    @field_validator("agent_guide")
    @classmethod
    def _check_guide_bytes(cls, value: str) -> str:
        return _validate_guide_bytes(value)


class WebhookInboundConfig(BaseModel):
    """Composable webhook InboundDriver configuration."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)
    signature_preset: WebhookPreset = Field(
        default="standard_webhooks",
        validation_alias=AliasChoices("signature_preset", "webhook_preset"),
    )
    signature_header: str = "x-signature-256"
    timestamp_header: str = "x-timestamp"
    replay_window_seconds: int = Field(default=300, ge=1, le=3600)
    event_type_header: str | None = None
    event_type_json_path: str | None = None
    event_topics: list[str] = Field(default_factory=list)
    agent_guide: str = Field(default="", max_length=MAX_AGENT_GUIDE_BYTES)

    @field_validator("agent_guide")
    @classmethod
    def _check_guide_bytes(cls, value: str) -> str:
        return _validate_guide_bytes(value)


class SseGenericInboundConfig(BaseModel):
    """Composable sse_generic stream InboundDriver configuration."""

    model_config = ConfigDict(extra="forbid")
    stream_url: str
    base_url: str | None = None
    headers: dict[str, str] = Field(default_factory=dict)
    event_type_json_path: str | None = None
    event_topics: list[str] = Field(default_factory=list)
    agent_guide: str = Field(default="", max_length=MAX_AGENT_GUIDE_BYTES)

    @field_validator("agent_guide")
    @classmethod
    def _check_guide_bytes(cls, value: str) -> str:
        return _validate_guide_bytes(value)


class HttpViewChannelConfig(BaseModel):
    """Composable http_view ViewDriver configuration."""

    model_config = ConfigDict(extra="forbid")
    base_url: str | None = None
    default_params: dict[str, str] = Field(default_factory=dict)
    views: dict[str, HttpViewConfig] = Field(default_factory=dict)


def resolve_endpoint_url(url: str, base_url: str | None) -> str:
    """Resolve {base_url} template placeholders or leading-slash paths against base_url."""
    clean_base = (base_url or "").strip().rstrip("/")
    if "{base_url}" in url:
        if not clean_base:
            raise ValidationFailedError(
                f"Endpoint '{url}' requires non-empty 'base_url' in connector config."
            )
        return url.replace("{base_url}", clean_base)
    if url.startswith("/"):
        if not clean_base:
            raise ValidationFailedError(
                f"Relative endpoint '{url}' requires non-empty 'base_url' in connector config."
            )
        return f"{clean_base}{url}"
    return url


def encode_query_value(value: str) -> str:
    return "".join(chr(b) if b in _URL_SAFE_BYTES else f"%{b:02X}" for b in value.encode("utf-8"))


def _validate_path_segment(name: str, raw: str) -> str:
    if not raw or not raw.strip():
        raise ValidationFailedError(f"Path parameter '{name}' must be non-empty.")
    lowered = raw.lower()
    if (
        "/" in raw
        or "\\" in raw
        or ".." in raw
        or raw == "."
        or lowered == "%2e"
        or "\x00" in raw
        or "\r" in raw
        or "\n" in raw
        or "?" in raw
        or "#" in raw
        or any(tok in lowered for tok in _FORBIDDEN_ENCODED_TOKENS)
    ):
        raise ValidationFailedError(
            f"Path parameter '{name}' contains forbidden traversal or delimiter characters."
        )
    return encode_query_value(raw)


def interpolate_path_params(
    url_template: str, params: Mapping[str, Any]
) -> tuple[str, dict[str, Any]]:
    """Interpolate RFC 3986 {param} segments safely, returning (url, unconsumed_params)."""
    consumed: set[str] = set()

    def _replace(match: re.Match[str]) -> str:
        key = match.group(1)
        if key not in params or params[key] is None:
            raise ValidationFailedError(f"Missing required path parameter '{key}'.")
        consumed.add(key)
        return _validate_path_segment(key, str(params[key]))

    rendered = _PATH_PARAM_RE.sub(_replace, url_template)
    remaining = {k: v for k, v in params.items() if k not in consumed}
    return rendered, remaining


def append_query_params(url: str, params: Mapping[str, Any]) -> str:
    pairs = [
        f"{encode_query_value(str(k))}={encode_query_value(str(v))}"
        for k, v in params.items()
        if v is not None
    ]
    if not pairs:
        return url
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}{'&'.join(pairs)}"


def resolve_dot_path(obj: object, path: str) -> object:
    """Zero-dependency O(depth) dot-path resolver over nested JSON mappings and lists."""
    cur: object = obj
    for part in path.split("."):
        if not part:
            continue
        if isinstance(cur, Mapping):
            cur = cur.get(part)
        elif isinstance(cur, list) and part.isdigit():
            idx = int(part)
            cur = cur[idx] if 0 <= idx < len(cur) else None
        else:
            return None
        if cur is None:
            return None
    return cur


def _project_rows(rows: list[Any], spec: HttpViewConfig) -> dict[str, Any]:
    sliced = rows[: spec.max_rows]
    if spec.fields:
        projected = [
            {col: resolve_dot_path(item, dot_path) for col, dot_path in spec.fields.items()}
            for item in sliced
        ]
        if spec.layout == "table":
            return {
                "columns": [{"key": col, "label": col} for col in spec.fields],
                "rows": projected,
            }
        return {"items": projected}
    if spec.layout == "table":
        first = sliced[0] if sliced and isinstance(sliced[0], Mapping) else {}
        cols = [{"key": str(k), "label": str(k)} for k in first]
        return {"columns": cols, "rows": sliced}
    return {"items": sliced}


def project_view_payload(
    parsed: object, spec: HttpViewConfig, *, view_id: str
) -> Mapping[str, Any]:
    """Auto-wrap JSON arrays as {'items': parsed} and apply O(N) dot-path projection."""
    if isinstance(parsed, list):
        wrapped: dict[str, Any] = {"items": parsed}
    elif isinstance(parsed, dict):
        wrapped = parsed
    else:
        raise ValidationFailedError(f"View '{view_id}' response must be a JSON object or array.")

    if not spec.root_path and not spec.fields:
        if spec.layout == "table" and isinstance(parsed, list):
            return _project_rows(parsed, spec)
        return wrapped

    extracted: Any = (
        resolve_dot_path(wrapped, spec.root_path)
        if spec.root_path
        else (wrapped["items"] if isinstance(wrapped.get("items"), list) else wrapped)
    )
    if isinstance(extracted, list):
        return _project_rows(extracted, spec)
    if extracted is None and spec.layout == "table":
        return _project_rows([], spec)
    if spec.fields:
        projected = {
            col: resolve_dot_path(extracted, dot_path) for col, dot_path in spec.fields.items()
        }
        if spec.layout == "metrics":
            return {"items": [{"label": k, "value": v} for k, v in projected.items()]}
        return projected
    if isinstance(extracted, dict):
        return extracted
    return {"value": extracted}


def resolve_webhook_event_type(
    headers: Mapping[str, str],
    payload: Mapping[str, Any],
    *,
    event_type_header: str | None,
    event_type_json_path: str | None,
) -> str:
    """Resolve webhook event type: explicit header -> explicit json_path -> payload.type."""
    chosen = ""
    if event_type_header:
        chosen = header_get(headers, event_type_header).strip()
    if not chosen and event_type_json_path:
        raw_val = resolve_dot_path(payload, event_type_json_path)
        if isinstance(raw_val, str) and raw_val.strip():
            chosen = raw_val.strip()
    if not chosen:
        raw_type = payload.get("type")
        if isinstance(raw_type, str) and raw_type.strip():
            chosen = raw_type.strip()
    return (chosen or "webhook.received").lower().replace(" ", "_")


def parse_reconcile_body(status_code: int, raw: bytes) -> ReconcileOutcome:
    if status_code == 404:
        return ReconcileNotFound()
    if status_code != 200 or not raw:
        return ReconcileStillPending()
    try:
        body: Any = json.loads(raw.decode("utf-8"))
    except UnicodeDecodeError, json.JSONDecodeError:
        return ReconcileStillPending()
    if not isinstance(body, dict):
        return ReconcileStillPending()
    state = str(body.get("status") or "").strip().lower()
    if state == "not_found":
        return ReconcileNotFound()
    if state in _CONFIRMED_FAILED_STATES:
        return ReconcileConfirmedFailed(message=str(body.get("error", "")))
    if state in _CONFIRMED_SUCCESS_STATES:
        ext_ref = body.get("external_ref") or body.get("order_id") or body.get("id")
        return ReconcileConfirmedSucceeded(
            data=body,
            external_ref_id=str(ext_ref) if isinstance(ext_ref, str) and ext_ref else None,
        )
    return ReconcileStillPending()
