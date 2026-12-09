"""HTTP & Webhook adapter with 5 HTTP methods, RFC 3986 path params, views & webhooks."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel

from external.drivers.http_webhook.models import (
    HttpViewConfig,
    HttpWebhookConfig,
    OutboundJsonAction,
    append_query_params,
    interpolate_path_params,
    parse_reconcile_body,
    project_view_payload,
    resolve_endpoint_url,
    resolve_webhook_event_type,
)
from external.sdk.webhook_verify import WebhookPreset, verify_webhook_signature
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

_BODY_METHODS = frozenset({"POST", "PUT", "PATCH"})


async def execute_http_json_action(
    spec: OutboundJsonAction,
    request: ActionInvokeRequest,
    *,
    base_url: str | None,
    http: HttpClient,
    auth: AuthContext | None,
) -> InvokeOutcome:
    """Invoke one configured HTTP JSON endpoint (GET|POST|PUT|PATCH|DELETE + path params)."""
    headers: dict[str, str] = {"Accept": "application/json"}
    if auth is not None:
        auth.apply_outbound_headers(headers)
    if request.idempotency_key:
        headers["Idempotency-Key"] = request.idempotency_key
    resolved_base = resolve_endpoint_url(spec.url, base_url)
    interpolated, remaining = interpolate_path_params(resolved_base, request.args)
    send_body = spec.method in _BODY_METHODS
    url = (
        interpolated if send_body or not remaining else append_query_params(interpolated, remaining)
    )
    try:
        resp = await http.request(
            spec.method,
            url,
            headers=headers,
            json_body=remaining if send_body else None,
            timeout_seconds=request.timeout_seconds,
        )
    except (TimeoutError, ExternalTransportError) as exc:
        return InvokeUnknown(message=f"HTTP transport error: {exc}")
    if 200 <= resp.status_code < 300:
        try:
            body: Any = json.loads(resp.body.decode("utf-8")) if resp.body else {}
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            return InvokeUnknown(message=f"Malformed 2xx JSON response: {exc}")
        data = (
            body
            if isinstance(body, dict)
            else {"items": body}
            if isinstance(body, list)
            else {"value": body}
        )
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


@dataclass(frozen=True, slots=True)
class HttpViewFetchRequest:
    """Parameters needed to fetch and project one configured HTTP view."""

    spec: HttpViewConfig
    view_id: str
    params: Mapping[str, Any]
    base_url: str | None = None


@dataclass(frozen=True, slots=True)
class SignedWebhookSpec:
    """Signature verification and event-type routing rules for inbound webhooks."""

    preset: WebhookPreset
    signature_header: str
    timestamp_header: str
    replay_window_seconds: int
    event_type_header: str | None = None
    event_type_json_path: str | None = None


def _require_webhook_config(config: BaseModel) -> HttpWebhookConfig:
    if not isinstance(config, HttpWebhookConfig):
        raise ValidationFailedError(f"Expected HttpWebhookConfig, got {type(config).__name__}.")
    return config


async def execute_http_view_fetch(
    request: HttpViewFetchRequest,
    *,
    http: HttpClient,
    auth: AuthContext | None,
) -> Mapping[str, Any]:
    """Fetch and project one HTTP read-through view with path interpolation & auth_mode."""
    spec = request.spec
    headers: dict[str, str] = {"Accept": "application/json", **spec.headers}
    if auth is not None and spec.auth_mode == "shared":
        auth.apply_outbound_headers(headers)
    resolved_base = resolve_endpoint_url(spec.url, request.base_url)
    effective_params: dict[str, Any] = {**spec.default_params, **request.params}
    interpolated, remaining = interpolate_path_params(resolved_base, effective_params)
    resp = await http.request(
        "GET", append_query_params(interpolated, remaining), headers=headers, timeout_seconds=15.0
    )
    if not (200 <= resp.status_code < 300):
        raise ExternalTransportError(f"View '{request.view_id}' upstream HTTP {resp.status_code}.")
    try:
        parsed: object = json.loads(resp.body.decode("utf-8")) if resp.body else {}
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ExternalTransportError(f"View '{request.view_id}' malformed JSON: {exc}") from exc
    return project_view_payload(parsed, spec, view_id=request.view_id)


def parse_signed_webhook(
    raw_request: RawWebhookRequest,
    spec: SignedWebhookSpec,
    *,
    webhook_auth: AuthContext | None,
) -> Sequence[NormalizedInboundEvent] | WebhookParseResult:
    """Verify raw-body webhook HMAC signature, handle challenges & normalize event type."""
    if webhook_auth is None:
        raise UnauthorizedError("Webhook connector requires configured webhook_secret_ref.")
    dedupe_key = verify_webhook_signature(
        preset=spec.preset,
        raw_request=raw_request,
        auth=webhook_auth,
        signature_header=spec.signature_header,
        timestamp_header=spec.timestamp_header,
        replay_window_seconds=spec.replay_window_seconds,
    )
    try:
        payload = json.loads(raw_request.raw_body.decode("utf-8")) if raw_request.raw_body else {}
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValidationFailedError("Webhook body is not valid UTF-8 JSON.") from exc
    if not isinstance(payload, dict):
        payload = {"value": payload}
    if payload.get("type") == "url_verification" and isinstance(payload.get("challenge"), str):
        return WebhookParseResult(events=(), challenge_response={"challenge": payload["challenge"]})
    ev_type = resolve_webhook_event_type(
        raw_request.headers,
        payload,
        event_type_header=spec.event_type_header,
        event_type_json_path=spec.event_type_json_path,
    )
    return (
        NormalizedInboundEvent(
            event_type=ev_type,
            dedupe_key=dedupe_key,
            resource_ref=str(payload.get("id") or payload.get("event_id") or ""),
            payload=payload,
            occurred_at_ns=raw_request.received_at_ns,
        ),
    )


class HttpWebhookAdapter:
    """Stateless HttpWebhookAdapter registered via entry_points."""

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
        cfg = _require_webhook_config(config)
        return [
            ConnectorActionSpec(
                name=name,
                summary=spec.summary,
                input_schema=dict(spec.input_schema),
                read_only_hint=spec.read_only,
                destructive_hint=not spec.read_only,
            )
            for name, spec in sorted(cfg.outbound_actions.items())
        ]

    async def health_check(
        self, config: BaseModel, *, http: HttpClient, auth: AuthContext | None
    ) -> HealthStatus:
        cfg = _require_webhook_config(config)
        if not cfg.health_url:
            return HealthStatus(ok=True, detail="Webhook-only connector ready.")
        url = resolve_endpoint_url(cfg.health_url, cfg.base_url)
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
        cfg = _require_webhook_config(config)
        spec = cfg.outbound_actions.get(request.action_name)
        if spec is None:
            return InvokeFailed(
                error_code="not_found", message=f"Unknown action '{request.action_name}'."
            )
        return await execute_http_json_action(
            spec, request, base_url=cfg.base_url, http=http, auth=auth
        )

    async def reconcile(
        self, config: BaseModel, idempotency_key: str, *, http: HttpClient, auth: AuthContext | None
    ) -> ReconcileOutcome:
        cfg = _require_webhook_config(config)
        if not cfg.reconcile_url:
            return ReconcileUnsupported(
                reason="HttpWebhookAdapter requires reconcile_url to reconcile outbox records."
            )
        reconcile_target = resolve_endpoint_url(cfg.reconcile_url, cfg.base_url)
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
        cfg = _require_webhook_config(config)
        return parse_signed_webhook(
            raw_request,
            SignedWebhookSpec(
                preset=cfg.webhook_preset,
                signature_header=cfg.signature_header,
                timestamp_header=cfg.timestamp_header,
                replay_window_seconds=cfg.replay_window_seconds,
                event_type_header=cfg.event_type_header,
                event_type_json_path=cfg.event_type_json_path,
            ),
            webhook_auth=webhook_auth,
        )

    def list_views(self, config: BaseModel | None = None) -> Sequence[ConnectorViewSpec]:
        if not isinstance(config, HttpWebhookConfig):
            return ()
        return tuple(
            ConnectorViewSpec(
                view_id=vid,
                title=spec.title,
                layout=spec.layout,
                ttl_seconds=spec.ttl_seconds,
                auth_mode=spec.auth_mode,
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
        cfg = _require_webhook_config(config)
        spec = cfg.views.get(view_id)
        if spec is None:
            raise NotFoundError(f"HttpWebhookAdapter has no view '{view_id}'.")
        return await execute_http_view_fetch(
            HttpViewFetchRequest(spec=spec, view_id=view_id, params=params, base_url=cfg.base_url),
            http=http,
            auth=auth,
        )


__all__ = [
    "HttpViewConfig",
    "HttpViewFetchRequest",
    "HttpWebhookAdapter",
    "HttpWebhookConfig",
    "OutboundJsonAction",
    "SignedWebhookSpec",
    "execute_http_json_action",
    "execute_http_view_fetch",
    "parse_signed_webhook",
]
