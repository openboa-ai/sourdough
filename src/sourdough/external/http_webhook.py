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
    ReconcileConfirmedFailed,
    ReconcileConfirmedSucceeded,
    ReconcileNotFound,
    ReconcileOutcome,
    ReconcileStillPending,
    ReconcileUnsupported,
)
from sourdough.foundation.errors import (
    ExternalTransportError,
    UnauthorizedError,
    ValidationFailedError,
)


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
    reconcile_url: str | None = None
    outbound_actions: dict[str, OutboundJsonAction] = Field(default_factory=dict)


_URL_SAFE_BYTES = frozenset(b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_.~")


def _encode_query_value(value: str) -> str:
    return "".join(chr(b) if b in _URL_SAFE_BYTES else f"%{b:02X}" for b in value.encode("utf-8"))


_CONFIRMED_SUCCESS_STATES = frozenset({"succeeded", "completed", "filled"})
_CONFIRMED_FAILED_STATES = frozenset({"failed", "rejected", "canceled", "cancelled"})


def _parse_reconcile_body(status_code: int, raw: bytes) -> ReconcileOutcome:
    if status_code == 404:
        return ReconcileNotFound()
    # Non-404 4xx (e.g. 401/403/429), 5xx, or 202 Accepted mean lookup did not confirm terminal
    # outcome of the original action; preserve unresolved state so reconcile can safely retry.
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


class HttpWebhookAdapter:
    """Built-in stateless HttpWebhookAdapter strictly outside company/ (ADR-26, ADR-34)."""

    adapter_type = "http_webhook"
    capabilities = ConnectorCapabilities(
        supports_outbound=True,
        supports_webhook_inbound=True,
        supports_idempotency_key=True,
        supports_reconcile=True,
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
        except (TimeoutError, ExternalTransportError) as exc:
            return InvokeUnknown(message=f"HTTP transport error: {exc}")
        if 200 <= resp.status_code < 300:
            try:
                body: Any = json.loads(resp.body.decode("utf-8")) if resp.body else {}
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                return InvokeUnknown(message=f"Malformed 2xx JSON response: {exc}")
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
        assert isinstance(config, HttpWebhookConfig)
        if not config.reconcile_url:
            return ReconcileUnsupported(
                reason="HttpWebhookAdapter requires reconcile_url to reconcile outbox records."
            )
        sep = "&" if "?" in config.reconcile_url else "?"
        url = f"{config.reconcile_url}{sep}idempotency_key={_encode_query_value(idempotency_key)}"
        headers: dict[str, str] = {"Accept": "application/json"}
        if auth is not None:
            auth.apply_outbound_headers(headers)
        try:
            resp = await http.request("GET", url, headers=headers, timeout_seconds=10.0)
        except TimeoutError, ExternalTransportError:
            return ReconcileStillPending()
        return _parse_reconcile_body(resp.status_code, resp.body)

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
