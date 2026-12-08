"""Pydantic config models & pure endpoint/query/reconcile helpers for HttpWebhookAdapter."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from external.sdk.webhook_verify import WebhookPreset
from sourdough.foundation.contracts.connector import (
    MAX_AGENT_GUIDE_BYTES,
    ReconcileConfirmedFailed,
    ReconcileConfirmedSucceeded,
    ReconcileNotFound,
    ReconcileOutcome,
    ReconcileStillPending,
    ViewLayout,
)
from sourdough.foundation.errors import ValidationFailedError

_URL_SAFE_BYTES = frozenset(b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_.~")
_CONFIRMED_SUCCESS_STATES = frozenset({"succeeded", "completed", "filled"})
_CONFIRMED_FAILED_STATES = frozenset({"failed", "rejected", "canceled", "cancelled"})


class OutboundJsonAction(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: str
    method: Literal["GET", "POST"] = "POST"
    summary: str = "Invoke configured HTTP JSON endpoint."
    read_only: bool = False
    input_schema: dict[str, Any] = Field(default_factory=lambda: {"type": "object"})


class HttpViewConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str
    layout: ViewLayout = "json"
    url: str
    ttl_seconds: int = Field(default=30, ge=1, le=300)


class HttpWebhookConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    base_url: str | None = None
    webhook_preset: WebhookPreset = "standard_webhooks"
    signature_header: str = "x-signature-256"
    timestamp_header: str = "x-timestamp"
    replay_window_seconds: int = Field(default=300, ge=1, le=3600)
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
        if len(value.encode("utf-8")) > MAX_AGENT_GUIDE_BYTES:
            raise ValueError(f"agent_guide must be <= {MAX_AGENT_GUIDE_BYTES} UTF-8 bytes.")
        return value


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


__all__ = [
    "HttpViewConfig",
    "HttpWebhookConfig",
    "OutboundJsonAction",
    "append_query_params",
    "encode_query_value",
    "parse_reconcile_body",
    "resolve_endpoint_url",
]
