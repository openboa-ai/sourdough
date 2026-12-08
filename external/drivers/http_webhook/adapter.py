"""Lean HttpWebhookAdapter supporting signed webhooks, verified challenges, JSON calls & views."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

from pydantic import BaseModel

from external.drivers.http_webhook.models import (
    HttpViewConfig,
    HttpWebhookConfig,
    OutboundJsonAction,
    append_query_params,
    parse_reconcile_body,
    resolve_endpoint_url,
)
from external.sdk.webhook_verify import header_get, verify_webhook_signature
from sourdough.foundation.contracts.connector import (
    ActionInvokeRequest,
    AuthContext,
    ConnectorActionSpec,
    ConnectorCapabilities,
    ConnectorCapabilityGuide,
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
    ReconcileStillPending,
    ReconcileUnsupported,
    WebhookParseResult,
)
from sourdough.foundation.errors import (
    ExternalTransportError,
    NotFoundError,
    UnauthorizedError,
    ValidationFailedError,
)


class HttpWebhookAdapter:
    """Stateless HttpWebhookAdapter registered via entry_points (ADR-26, REQ-CONN-04)."""

    adapter_type = "http_webhook"
    capabilities = ConnectorCapabilities(
        supports_outbound=True,
        supports_webhook_inbound=True,
        supports_stream_inbound=False,
        supports_idempotency_key=True,
        supports_reconcile=True,
        supports_views=True,
        supports_oauth_discovery=True,
    )

    def config_schema(self) -> type[BaseModel]:
        return HttpWebhookConfig

    def describe_capabilities(self, config: BaseModel | None = None) -> ConnectorCapabilityGuide:
        if isinstance(config, HttpWebhookConfig):
            return ConnectorCapabilityGuide(
                event_topics=tuple(config.event_topics), agent_guide=config.agent_guide
            )
        return ConnectorCapabilityGuide()

    def oauth_config(self, config: BaseModel | None = None) -> OAuthConfig | None:
        if not isinstance(config, HttpWebhookConfig):
            return None
        if not (config.oauth_authorize_url and config.oauth_token_url):
            return None
        return OAuthConfig(
            authorize_url=config.oauth_authorize_url,
            token_url=config.oauth_token_url,
            scopes=tuple(config.oauth_scopes),
            pkce_required=True,
            client_id=config.oauth_client_id,
        )

    def discovery_url(self, config: BaseModel) -> str | None:
        if not isinstance(config, HttpWebhookConfig):
            return None
        if config.health_url:
            return resolve_endpoint_url(config.health_url, config.base_url)
        if config.base_url and config.base_url.strip():
            return config.base_url.strip()
        return None

    def apply_discovered_oauth(
        self, raw_config: Mapping[str, Any], oauth: OAuthConfig
    ) -> Mapping[str, Any]:
        merged = dict(raw_config)
        merged["oauth_authorize_url"] = oauth.authorize_url
        merged["oauth_token_url"] = oauth.token_url
        if oauth.client_id and not merged.get("oauth_client_id"):
            merged["oauth_client_id"] = oauth.client_id
        if oauth.scopes and not merged.get("oauth_scopes"):
            merged["oauth_scopes"] = list(oauth.scopes)
        return merged

    def static_actions(self, config: BaseModel) -> Sequence[ConnectorActionSpec]:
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
        url = resolve_endpoint_url(config.health_url, config.base_url)
        headers: dict[str, str] = {}
        if auth is not None:
            auth.apply_outbound_headers(headers)
        resp = await http.request("GET", url, headers=headers, timeout_seconds=10.0)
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
        base_target = resolve_endpoint_url(spec.url, config.base_url)
        url = (
            append_query_params(base_target, request.args)
            if spec.method == "GET" and request.args
            else base_target
        )
        try:
            resp = await http.request(
                spec.method,
                url,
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
        reconcile_target = resolve_endpoint_url(config.reconcile_url, config.base_url)
        url = append_query_params(reconcile_target, {"idempotency_key": idempotency_key})
        headers: dict[str, str] = {"Accept": "application/json"}
        if auth is not None:
            auth.apply_outbound_headers(headers)
        try:
            resp = await http.request("GET", url, headers=headers, timeout_seconds=10.0)
        except TimeoutError, ExternalTransportError:
            return ReconcileStillPending()
        return parse_reconcile_body(resp.status_code, resp.body)

    async def parse_webhook(
        self, config: BaseModel, raw_request: RawWebhookRequest, *, webhook_auth: AuthContext | None
    ) -> Sequence[NormalizedInboundEvent] | WebhookParseResult:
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
        if payload.get("type") == "url_verification" and isinstance(payload.get("challenge"), str):
            return WebhookParseResult(
                events=(), challenge_response={"challenge": payload["challenge"]}
            )
        ev_type = str(
            payload.get("type")
            or header_get(raw_request.headers, "x-github-event")
            or "webhook.received"
        )
        return (
            NormalizedInboundEvent(
                event_type=ev_type.lower().replace(" ", "_"),
                dedupe_key=dedupe_key,
                resource_ref=str(payload.get("id") or payload.get("event_id") or ""),
                payload=payload,
                occurred_at_ns=raw_request.received_at_ns,
            ),
        )

    def list_views(self, config: BaseModel | None = None) -> Sequence[ConnectorViewSpec]:
        if not isinstance(config, HttpWebhookConfig):
            return ()
        return tuple(
            ConnectorViewSpec(
                view_id=vid, title=spec.title, layout=spec.layout, ttl_seconds=spec.ttl_seconds
            )
            for vid, spec in sorted(config.views.items())
        )

    async def fetch_view(
        self,
        config: BaseModel,
        view_id: str,
        params: Mapping[str, Any],
        *,
        http: HttpClient,
        auth: AuthContext | None,
    ) -> Mapping[str, Any]:
        assert isinstance(config, HttpWebhookConfig)
        spec = config.views.get(view_id)
        if spec is None:
            raise NotFoundError(f"HttpWebhookAdapter has no view '{view_id}'.")
        headers: dict[str, str] = {"Accept": "application/json"}
        if auth is not None:
            auth.apply_outbound_headers(headers)
        target = resolve_endpoint_url(spec.url, config.base_url)
        resp = await http.request(
            "GET", append_query_params(target, params), headers=headers, timeout_seconds=15.0
        )
        if not (200 <= resp.status_code < 300):
            raise ExternalTransportError(f"View '{view_id}' upstream HTTP {resp.status_code}.")
        try:
            parsed: Any = json.loads(resp.body.decode("utf-8")) if resp.body else {}
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ExternalTransportError(f"View '{view_id}' malformed JSON: {exc}") from exc
        if not isinstance(parsed, dict):
            raise ValidationFailedError(f"View '{view_id}' response must be a JSON object.")
        return parsed


__all__ = ["HttpViewConfig", "HttpWebhookAdapter", "HttpWebhookConfig", "OutboundJsonAction"]
