"""Lean built-in HttpWebhookAdapter (zero REST DSL, shared raw-body HMAC & replay window)."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from sourdough.external.webhook_verify import WebhookPreset, header_get, verify_webhook_signature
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
    webhook_preset: WebhookPreset = "standard_webhooks"
    signature_header: str = "x-signature-256"
    timestamp_header: str = "x-timestamp"
    replay_window_seconds: int = Field(default=300, ge=1, le=3600)
    health_url: str | None = None
    outbound_actions: dict[str, OutboundJsonAction] = Field(default_factory=dict)


class HttpWebhookAdapter:
    """Built-in stateless HttpWebhookAdapter strictly outside company/ (ADR-26, ADR-34)."""

    adapter_type = "http_webhook"
    capabilities = ConnectorCapabilities(
        supports_outbound=True, supports_webhook_inbound=True, supports_idempotency_key=True
    )

    def config_schema(self) -> type[BaseModel]:
        return HttpWebhookConfig

    def oauth_config(self) -> OAuthConfig | None:
        return None

    def static_actions(self, config: BaseModel) -> Sequence[ConnectorActionSpec]:
        """Return deterministic config-declared actions for restart hydration (ADR-34)."""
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
        return self.static_actions(config)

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
        dedupe_key = verify_webhook_signature(
            preset=config.webhook_preset,
            raw_request=raw_request,
            auth=webhook_auth,
            signature_header=config.signature_header,
            timestamp_header=config.timestamp_header,
            replay_window_seconds=config.replay_window_seconds,
        )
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
            or header_get(raw_request.headers, "x-github-event")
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
