"""Lean built-in HttpWebhookAdapter (<= 150 LOC, zero REST DSL, raw-body HMAC & replay window)."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from sourdough.foundation.contracts.connector import (
    ActionInvokeRequest,
    AuthContext,
    ConnectorActionSpec,
    ConnectorCapabilities,
    ConnectorViewSpec,
    HealthStatus,
    HttpClient,
    InvokeFailed,
    InvokeOutcome,
    InvokeSucceeded,
    InvokeUnknown,
    NormalizedInboundEvent,
    OAuthConfig,
    RawWebhookRequest,
    ReconcileOutcome,
    ReconcileUnsupported,
)
from sourdough.foundation.errors import UnauthorizedError, ValidationFailedError


class OutboundJsonAction(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: str
    method: Literal["GET", "POST"] = "POST"
    summary: str = "Invoke configured HTTP JSON endpoint."
    read_only: bool = False
    input_schema: dict[str, Any] = Field(default_factory=lambda: {"type": "object"})


class HttpWebhookConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    webhook_preset: Literal[
        "standard_webhooks", "stripe_v1", "github_sha256", "hmac_sha256_header"
    ] = "standard_webhooks"
    signature_header: str = "x-signature-256"
    timestamp_header: str = "x-timestamp"
    replay_window_seconds: int = Field(default=300, ge=1, le=3600)
    health_url: str | None = None
    outbound_actions: dict[str, OutboundJsonAction] = Field(default_factory=dict)


def _hget(headers: Mapping[str, str], name: str) -> str:
    low = name.lower()
    for k, v in headers.items():
        if k.lower() == low:
            return v
    return ""


def _check_replay(ts_raw: str, received_at_ns: int, window_s: int) -> str:
    if not ts_raw or not ts_raw.strip().lstrip("-").isdigit():
        raise UnauthorizedError("Missing or invalid webhook timestamp header.")
    ts_s = int(ts_raw.strip())
    now_s = received_at_ns // 1_000_000_000
    if abs(now_s - ts_s) > window_s:
        raise UnauthorizedError(f"Webhook timestamp outside {window_s}s replay window.")
    return str(ts_s)


def _verify_webhook_sig(cfg: HttpWebhookConfig, req: RawWebhookRequest, auth: AuthContext) -> str:
    if cfg.webhook_preset == "standard_webhooks":
        wid = _hget(req.headers, "webhook-id")
        ts = _check_replay(
            _hget(req.headers, "webhook-timestamp"), req.received_at_ns, cfg.replay_window_seconds
        )
        sigs = [
            s.split(",", 1)[1]
            for s in _hget(req.headers, "webhook-signature").split()
            if s.startswith("v1,")
        ]
        signed = f"{wid}.{ts}.".encode() + req.raw_body
        if not wid or not any(auth.verify_hmac_sha256(signed, sig) for sig in sigs):
            raise UnauthorizedError("Invalid standard_webhooks signature.")
        return wid
    if cfg.webhook_preset == "stripe_v1":
        parts = dict(
            p.split("=", 1) for p in _hget(req.headers, "stripe-signature").split(",") if "=" in p
        )
        ts = _check_replay(parts.get("t", ""), req.received_at_ns, cfg.replay_window_seconds)
        signed = f"{ts}.".encode() + req.raw_body
        if not auth.verify_hmac_sha256(signed, parts.get("v1", "")):
            raise UnauthorizedError("Invalid stripe_v1 webhook signature.")
        return f"stripe:{ts}:{hashlib.sha256(req.raw_body).hexdigest()[:16]}"
    if cfg.webhook_preset == "github_sha256":
        sig = _hget(req.headers, "x-hub-signature-256").removeprefix("sha256=")
        if not auth.verify_hmac_sha256(req.raw_body, sig):
            raise UnauthorizedError("Invalid github_sha256 webhook signature.")
        return _hget(req.headers, "x-github-delivery") or hashlib.sha256(req.raw_body).hexdigest()
    sig = _hget(req.headers, cfg.signature_header).removeprefix("sha256=")
    ts_raw = _hget(req.headers, cfg.timestamp_header)
    signed = (
        req.raw_body
        if not ts_raw
        else f"{_check_replay(ts_raw, req.received_at_ns, cfg.replay_window_seconds)}.".encode()
        + req.raw_body
    )
    if not auth.verify_hmac_sha256(signed, sig):
        raise UnauthorizedError("Invalid hmac_sha256_header webhook signature.")
    return hashlib.sha256(req.raw_body).hexdigest()


class HttpWebhookAdapter:
    """Built-in stateless HttpWebhookAdapter strictly outside company/ (ADR-26)."""

    adapter_type = "http_webhook"
    capabilities = ConnectorCapabilities(
        supports_outbound=True, supports_webhook_inbound=True, supports_idempotency_key=True
    )

    def config_schema(self) -> type[BaseModel]:
        return HttpWebhookConfig

    def oauth_config(self) -> OAuthConfig | None:
        return None

    async def health_check(
        self, config: BaseModel, *, http: HttpClient, auth: AuthContext | None
    ) -> HealthStatus:
        assert isinstance(config, HttpWebhookConfig)
        if not config.health_url:
            return HealthStatus(ok=True, detail="Webhook-only connector ready.")
        headers: dict[str, str] = {}
        if auth is not None:
            auth.apply_outbound_headers(headers)
        resp = await http.request("GET", config.health_url, headers=headers, timeout_seconds=10.0)
        return HealthStatus(ok=200 <= resp.status_code < 300, detail=f"HTTP {resp.status_code}")

    async def list_actions(
        self, config: BaseModel, *, http: HttpClient, auth: AuthContext | None
    ) -> Sequence[ConnectorActionSpec]:
        del http, auth
        assert isinstance(config, HttpWebhookConfig)
        return [
            ConnectorActionSpec(
                name=name,
                summary=spec.summary,
                input_schema=dict(spec.input_schema),
                read_only_hint=spec.read_only,
                destructive_hint=not spec.read_only,
            )
            for name, spec in sorted(config.outbound_actions.items())
        ]

    async def invoke(
        self,
        config: BaseModel,
        request: ActionInvokeRequest,
        *,
        http: HttpClient,
        auth: AuthContext | None,
    ) -> InvokeOutcome:
        assert isinstance(config, HttpWebhookConfig)
        spec = config.outbound_actions.get(request.action_name)
        if spec is None:
            return InvokeFailed(
                error_code="not_found", message=f"Unknown action '{request.action_name}'."
            )
        headers: dict[str, str] = {"Accept": "application/json"}
        if auth is not None:
            auth.apply_outbound_headers(headers)
        if request.idempotency_key:
            headers["Idempotency-Key"] = request.idempotency_key
        try:
            resp = await http.request(
                spec.method,
                spec.url,
                headers=headers,
                json_body=dict(request.args) if spec.method == "POST" else None,
                timeout_seconds=request.timeout_seconds,
            )
        except TimeoutError as exc:
            return InvokeUnknown(message=f"HTTP request timed out: {exc}")
        if 200 <= resp.status_code < 300:
            body: Any = json.loads(resp.body.decode("utf-8")) if resp.body else {}
            data = body if isinstance(body, dict) else {"value": body}
            ext_ref = data.get("external_ref") or data.get("order_id") or data.get("id")
            return InvokeSucceeded(
                data=data,
                external_ref_id=str(ext_ref) if isinstance(ext_ref, str) and ext_ref else None,
            )
        if resp.status_code >= 500:
            return InvokeUnknown(message=f"Upstream HTTP {resp.status_code}")
        return InvokeFailed(
            error_code=f"http_{resp.status_code}",
            message=resp.body.decode("utf-8", errors="replace")[:200],
        )

    async def reconcile(
        self, config: BaseModel, idempotency_key: str, *, http: HttpClient, auth: AuthContext | None
    ) -> ReconcileOutcome:
        del config, idempotency_key, http, auth
        return ReconcileUnsupported(reason="HttpWebhookAdapter does not implement reconcile().")

    async def parse_webhook(
        self, config: BaseModel, raw_request: RawWebhookRequest, *, webhook_auth: AuthContext | None
    ) -> Sequence[NormalizedInboundEvent]:
        assert isinstance(config, HttpWebhookConfig)
        if webhook_auth is None:
            raise UnauthorizedError("Webhook connector requires configured webhook_secret_ref.")
        dedupe_key = _verify_webhook_sig(config, raw_request, webhook_auth)
        try:
            payload = (
                json.loads(raw_request.raw_body.decode("utf-8")) if raw_request.raw_body else {}
            )
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValidationFailedError("Webhook body is not valid UTF-8 JSON.") from exc
        if not isinstance(payload, dict):
            payload = {"value": payload}
        ev_type = str(
            payload.get("type")
            or _hget(raw_request.headers, "x-github-event")
            or "webhook.received"
        )
        return (
            NormalizedInboundEvent(
                event_type=ev_type.lower().replace(" ", "_"),
                dedupe_key=dedupe_key,
                resource_ref=str(payload.get("id", "")),
                payload=payload,
                occurred_at_ns=raw_request.received_at_ns,
            ),
        )

    def list_views(self) -> Sequence[ConnectorViewSpec]:
        return ()

    async def fetch_view(
        self,
        config: BaseModel,
        view_id: str,
        params: Mapping[str, Any],
        *,
        http: HttpClient,
        auth: AuthContext | None,
    ) -> Mapping[str, Any]:
        del config, params, http, auth
        raise ValidationFailedError(f"HttpWebhookAdapter has no view '{view_id}'.")
