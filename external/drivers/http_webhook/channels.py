"""Composable 3-channel drivers for HTTP JSON outbound, Webhook/SSE inbound & HTTP views."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from typing import Any, Literal

from pydantic import BaseModel

from external.drivers.http_webhook.adapter import (
    HttpViewFetchRequest,
    SignedWebhookSpec,
    execute_http_json_action,
    execute_http_view_fetch,
    parse_signed_webhook,
)
from external.drivers.http_webhook.models import (
    HttpJsonOutboundConfig,
    HttpViewChannelConfig,
    SseGenericInboundConfig,
    WebhookInboundConfig,
    append_query_params,
    parse_reconcile_body,
    resolve_dot_path,
    resolve_endpoint_url,
)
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
    NormalizedInboundEvent,
    OAuthConfig,
    OutboundSessionContext,
    RawWebhookRequest,
    ReconcileOutcome,
    ReconcileStillPending,
    ReconcileUnsupported,
    StreamOpenSpec,
    WebhookParseResult,
)
from sourdough.foundation.errors import ExternalTransportError, NotFoundError, ValidationFailedError


def _require_config[T: BaseModel](config: BaseModel, expected: type[T]) -> T:
    if not isinstance(config, expected):
        raise ValidationFailedError(f"Expected {expected.__name__}, got {type(config).__name__}.")
    return config


class HttpJsonOutboundDriver:
    """Composable http_json OutboundDriver (GET|POST|PUT|PATCH|DELETE + path params)."""

    driver_type = "http_json"
    capabilities = ConnectorCapabilities(
        supports_outbound=True,
        supports_idempotency_key=True,
        supports_reconcile=True,
        supports_oauth_discovery=True,
    )

    def config_schema(self) -> type[BaseModel]:
        return HttpJsonOutboundConfig

    def describe_capabilities(self, config: BaseModel | None = None) -> ConnectorCapabilityGuide:
        if isinstance(config, HttpJsonOutboundConfig):
            return ConnectorCapabilityGuide(tuple(config.event_topics), config.agent_guide)
        return ConnectorCapabilityGuide()

    def oauth_config(self, config: BaseModel | None = None) -> OAuthConfig | None:
        if not isinstance(config, HttpJsonOutboundConfig):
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
        if not isinstance(config, HttpJsonOutboundConfig):
            return None
        if config.health_url:
            return resolve_endpoint_url(config.health_url, config.base_url)
        return config.base_url.strip() if config.base_url and config.base_url.strip() else None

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
        cfg = _require_config(config, HttpJsonOutboundConfig)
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
        cfg = _require_config(config, HttpJsonOutboundConfig)
        if not cfg.health_url:
            return HealthStatus(ok=True, detail="HTTP JSON outbound channel ready.")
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
        request: ActionInvokeRequest,
        config: BaseModel,
        *,
        http: HttpClient,
        auth: AuthContext | None,
        session_ctx: OutboundSessionContext | None = None,
    ) -> tuple[InvokeOutcome, str | None]:
        del session_ctx
        cfg = _require_config(config, HttpJsonOutboundConfig)
        spec = cfg.outbound_actions.get(request.action_name)
        if spec is None:
            return (
                InvokeFailed(
                    error_code="not_found", message=f"Unknown action '{request.action_name}'."
                ),
                None,
            )
        outcome = await execute_http_json_action(
            spec, request, base_url=cfg.base_url, http=http, auth=auth
        )
        return outcome, None

    async def reconcile(
        self, config: BaseModel, idempotency_key: str, *, http: HttpClient, auth: AuthContext | None
    ) -> ReconcileOutcome:
        cfg = _require_config(config, HttpJsonOutboundConfig)
        if not cfg.reconcile_url:
            return ReconcileUnsupported(
                reason="HttpJsonOutboundDriver requires reconcile_url to reconcile outbox records."
            )
        target = resolve_endpoint_url(cfg.reconcile_url, cfg.base_url)
        url = append_query_params(target, {"idempotency_key": idempotency_key})
        headers: dict[str, str] = {"Accept": "application/json"}
        if auth is not None:
            auth.apply_outbound_headers(headers)
        try:
            resp = await http.request("GET", url, headers=headers, timeout_seconds=10.0)
        except TimeoutError, ExternalTransportError:
            return ReconcileStillPending()
        return parse_reconcile_body(resp.status_code, resp.body)


class WebhookInboundDriver:
    """Composable webhook InboundDriver with declarative header/json_path event routing."""

    driver_type = "webhook"
    mode: Literal["webhook", "stream"] = "webhook"

    def config_schema(self) -> type[BaseModel]:
        return WebhookInboundConfig

    def describe_capabilities(self, config: BaseModel | None = None) -> ConnectorCapabilityGuide:
        if isinstance(config, WebhookInboundConfig):
            return ConnectorCapabilityGuide(tuple(config.event_topics), config.agent_guide)
        return ConnectorCapabilityGuide()

    async def parse_webhook(
        self, config: BaseModel, raw_request: RawWebhookRequest, *, webhook_auth: AuthContext | None
    ) -> Sequence[NormalizedInboundEvent] | WebhookParseResult:
        cfg = _require_config(config, WebhookInboundConfig)
        return parse_signed_webhook(
            raw_request,
            SignedWebhookSpec(
                preset=cfg.signature_preset,
                signature_header=cfg.signature_header,
                timestamp_header=cfg.timestamp_header,
                replay_window_seconds=cfg.replay_window_seconds,
                event_type_header=cfg.event_type_header,
                event_type_json_path=cfg.event_type_json_path,
            ),
            webhook_auth=webhook_auth,
        )

    async def prepare_stream(
        self,
        config: BaseModel,
        *,
        http: HttpClient,
        auth: AuthContext | None,
        last_event_id: str | None = None,
    ) -> StreamOpenSpec | None:
        del config, http, auth, last_event_id
        return None

    def parse_stream_event(
        self,
        config: BaseModel,
        *,
        event_id: str | None,
        event_type: str,
        data: str,
        now_ns: int,
    ) -> NormalizedInboundEvent | None:
        del config, event_id, event_type, data, now_ns
        return None


class SseGenericInboundDriver:
    """Composable generic SSE stream InboundDriver."""

    driver_type = "sse_generic"
    mode: Literal["webhook", "stream"] = "stream"

    def config_schema(self) -> type[BaseModel]:
        return SseGenericInboundConfig

    def describe_capabilities(self, config: BaseModel | None = None) -> ConnectorCapabilityGuide:
        if isinstance(config, SseGenericInboundConfig):
            return ConnectorCapabilityGuide(tuple(config.event_topics), config.agent_guide)
        return ConnectorCapabilityGuide()

    async def parse_webhook(
        self, config: BaseModel, raw_request: RawWebhookRequest, *, webhook_auth: AuthContext | None
    ) -> Sequence[NormalizedInboundEvent]:
        del config, raw_request, webhook_auth
        raise ValidationFailedError("SseGenericInboundDriver operates in stream mode.")

    async def prepare_stream(
        self,
        config: BaseModel,
        *,
        http: HttpClient,
        auth: AuthContext | None,
        last_event_id: str | None = None,
    ) -> StreamOpenSpec | None:
        del http
        cfg = _require_config(config, SseGenericInboundConfig)
        url = resolve_endpoint_url(cfg.stream_url, cfg.base_url).strip()
        if not url:
            return None
        headers: dict[str, str] = {"Accept": "text/event-stream", **cfg.headers}
        if last_event_id:
            headers["Last-Event-ID"] = last_event_id
        if auth is not None:
            auth.apply_outbound_headers(headers)
        return StreamOpenSpec(url=url, headers=headers)

    def parse_stream_event(
        self,
        config: BaseModel,
        *,
        event_id: str | None,
        event_type: str,
        data: str,
        now_ns: int,
    ) -> NormalizedInboundEvent | None:
        cfg = _require_config(config, SseGenericInboundConfig)
        stripped = data.strip()
        if not stripped:
            return None
        try:
            parsed: Any = json.loads(stripped)
            payload: dict[str, Any] = parsed if isinstance(parsed, dict) else {"value": parsed}
        except json.JSONDecodeError:
            payload = {"raw": stripped}
        chosen = ""
        if cfg.event_type_json_path:
            raw_ev = resolve_dot_path(payload, cfg.event_type_json_path)
            if isinstance(raw_ev, str) and raw_ev.strip():
                chosen = raw_ev.strip()
        if not chosen and event_type and event_type != "message":
            chosen = event_type.strip()
        if not chosen:
            raw_t = payload.get("type")
            chosen = raw_t.strip() if isinstance(raw_t, str) and raw_t.strip() else "stream.event"
        dedupe = event_id or hashlib.sha256(stripped.encode("utf-8")).hexdigest()[:24]
        return NormalizedInboundEvent(
            event_type=chosen.lower().replace(" ", "_"),
            dedupe_key=dedupe,
            resource_ref=str(payload.get("id") or ""),
            payload=payload,
            occurred_at_ns=now_ns,
        )


class HttpViewDriver:
    """Composable http_view ViewDriver with dot-path projection and per-view auth_mode."""

    driver_type = "http_view"

    def config_schema(self) -> type[BaseModel]:
        return HttpViewChannelConfig

    def list_views(self, config: BaseModel | None = None) -> Sequence[ConnectorViewSpec]:
        if not isinstance(config, HttpViewChannelConfig):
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
        cfg = _require_config(config, HttpViewChannelConfig)
        spec = cfg.views.get(view_id)
        if spec is None:
            raise NotFoundError(f"HttpViewDriver has no view '{view_id}'.")
        merged_params: dict[str, Any] = {**cfg.default_params, **spec.default_params, **params}
        return await execute_http_view_fetch(
            HttpViewFetchRequest(
                spec=spec, view_id=view_id, params=merged_params, base_url=cfg.base_url
            ),
            http=http,
            auth=auth,
        )


__all__ = [
    "HttpJsonOutboundDriver",
    "HttpViewDriver",
    "SseGenericInboundDriver",
    "WebhookInboundDriver",
]
