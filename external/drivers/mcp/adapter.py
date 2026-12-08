"""Streamable HTTP McpConnectorAdapter with SHA-256 pinning & SSE streams (REQ-CONN-03/04)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from pydantic import BaseModel

from external.drivers.mcp.protocol import (
    MCP_PROTOCOL_VERSION,
    McpConnectorConfig,
    McpRpcContext,
    compute_tool_schema_hash,
    map_mcp_reconcile_outcome,
    parse_mcp_stream_event,
    tool_accepts_idempotency_key,
    tool_to_action_spec,
    translate_mcp_invoke_error,
    verify_mcp_pin,
)
from external.drivers.mcp.transport import (
    fetch_mcp_raw_tools,
    initialize_mcp_session,
    mcp_rpc_with_session,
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
    InvokeSucceeded,
    NormalizedInboundEvent,
    OAuthConfig,
    RawWebhookRequest,
    ReconcileOutcome,
    ReconcileUnsupported,
    StreamOpenSpec,
)
from sourdough.foundation.errors import (
    ExternalTransportError,
    RateLimitedError,
    SchemaDriftError,
    UnauthorizedError,
    ValidationFailedError,
)


class McpConnectorAdapter:
    """Plane 1 outbound Streamable HTTP Remote MCP adapter (zero Plane 2 MCP mounts)."""

    adapter_type = "mcp"
    capabilities = ConnectorCapabilities(
        supports_outbound=True,
        supports_webhook_inbound=False,
        supports_stream_inbound=True,
        supports_idempotency_key=True,
        supports_reconcile=True,
        supports_views=False,
        supports_pinning=True,
        requires_explicit_read_only_policy=True,
        supports_oauth_discovery=True,
    )

    def config_schema(self) -> type[BaseModel]:
        return McpConnectorConfig

    def describe_capabilities(self, config: BaseModel | None = None) -> ConnectorCapabilityGuide:
        if isinstance(config, McpConnectorConfig):
            return ConnectorCapabilityGuide(tuple(config.event_topics), config.agent_guide)
        return ConnectorCapabilityGuide()

    def oauth_config(self, config: BaseModel | None = None) -> OAuthConfig | None:
        if not isinstance(config, McpConnectorConfig):
            return None
        if not (config.oauth_authorize_url and config.oauth_token_url):
            return None
        return OAuthConfig(
            authorize_url=config.oauth_authorize_url,
            token_url=config.oauth_token_url,
            scopes=tuple(config.oauth_scopes),
            pkce_required=True,
            client_id=config.oauth_client_id,
            resource=config.server_url or None,
        )

    def discovery_url(self, config: BaseModel) -> str | None:
        if not isinstance(config, McpConnectorConfig):
            return None
        return config.server_url.strip() or None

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

    def apply_approved_pins(
        self, raw_config: Mapping[str, Any], approved_pins: Mapping[str, str]
    ) -> Mapping[str, Any]:
        merged = dict(raw_config)
        merged["pinned_tool_hashes"] = dict(approved_pins)
        return merged

    def extract_pinned_hashes(self, raw_config: Mapping[str, Any]) -> Mapping[str, str]:
        raw = raw_config.get("pinned_tool_hashes")
        if not isinstance(raw, Mapping):
            return {}
        return {str(k): str(v) for k, v in raw.items() if isinstance(k, str) and isinstance(v, str)}

    async def preview_tools(
        self, config: BaseModel, *, http: HttpClient, auth: AuthContext | None
    ) -> list[tuple[ConnectorActionSpec, str]]:
        assert isinstance(config, McpConnectorConfig)
        tools, _ = await fetch_mcp_raw_tools(config, http=http, auth=auth)
        return [
            (spec, compute_tool_schema_hash(spec.name, spec.summary, spec.input_schema))
            for spec in (tool_to_action_spec(tool) for tool in tools)
        ]

    async def prepare_stream(
        self,
        config: BaseModel,
        *,
        http: HttpClient,
        auth: AuthContext | None,
        last_event_id: str | None = None,
    ) -> StreamOpenSpec | None:
        assert isinstance(config, McpConnectorConfig)
        if not config.server_url.strip():
            return None
        sid = await initialize_mcp_session(config, http=http, auth=auth)
        headers: dict[str, str] = {
            "Accept": "text/event-stream",
            "Mcp-Protocol-Version": config.protocol_version or MCP_PROTOCOL_VERSION,
        }
        if sid:
            headers["Mcp-Session-Id"] = sid
        if last_event_id:
            headers["Last-Event-ID"] = last_event_id
        if auth is not None:
            auth.apply_outbound_headers(headers)
        return StreamOpenSpec(url=config.server_url, headers=headers)

    def parse_stream_event(
        self,
        config: BaseModel,
        *,
        event_id: str | None,
        event_type: str,
        data: str,
        now_ns: int,
    ) -> NormalizedInboundEvent | None:
        del config, event_type
        return parse_mcp_stream_event(event_id, data, now_ns=now_ns)

    async def health_check(
        self, config: BaseModel, *, http: HttpClient, auth: AuthContext | None
    ) -> HealthStatus:
        assert isinstance(config, McpConnectorConfig)
        try:
            tools, _ = await fetch_mcp_raw_tools(config, http=http, auth=auth)
        except Exception as exc:
            return HealthStatus(ok=False, detail=str(exc))
        return HealthStatus(ok=True, detail=f"MCP reachable ({len(tools)} tools advertised).")

    async def list_actions(
        self, config: BaseModel, *, http: HttpClient, auth: AuthContext | None
    ) -> Sequence[ConnectorActionSpec]:
        assert isinstance(config, McpConnectorConfig)
        tools, _ = await fetch_mcp_raw_tools(config, http=http, auth=auth)
        return [tool_to_action_spec(t) for t in tools if verify_mcp_pin(config, t)]

    async def _verify_live_pin(
        self,
        cfg: McpConnectorConfig,
        action_name: str,
        *,
        http: HttpClient,
        auth: AuthContext | None,
    ) -> tuple[dict[str, Any] | None, str | None, InvokeOutcome | None]:
        try:
            tools, sid = await fetch_mcp_raw_tools(cfg, http=http, auth=auth)
        except (TimeoutError, ExternalTransportError, UnauthorizedError, RateLimitedError) as exc:
            return None, None, translate_mcp_invoke_error(exc)
        target = next((t for t in tools if t.get("name") == action_name), None)
        if target is None:
            return (
                None,
                sid,
                InvokeFailed(
                    error_code="not_found", message=f"MCP tool '{action_name}' not found."
                ),
            )
        verify_mcp_pin(cfg, target)
        return target, sid, None

    async def invoke(
        self,
        config: BaseModel,
        request: ActionInvokeRequest,
        *,
        http: HttpClient,
        auth: AuthContext | None,
    ) -> InvokeOutcome:
        assert isinstance(config, McpConnectorConfig)
        if request.action_name not in config.pinned_tool_hashes:
            raise SchemaDriftError(
                f"schema_drift: MCP tool '{request.action_name}' is not pinned.",
                hint="Run Board sync with approve=true to pin this tool before invocation.",
            )
        sid: str | None = None
        target: dict[str, Any] | None = None
        if config.verify_pin_on_invoke:
            target, sid, err_outcome = await self._verify_live_pin(
                config, request.action_name, http=http, auth=auth
            )
            if err_outcome is not None:
                return err_outcome
        args = dict(request.args)
        if request.idempotency_key and tool_accepts_idempotency_key(target):
            args.setdefault("idempotency_key", request.idempotency_key)
        ctx = McpRpcContext(
            cfg=config,
            http=http,
            auth=auth,
            session_id=sid,
            timeout_seconds=request.timeout_seconds,
            idempotency_key=request.idempotency_key,
        )
        try:
            res, _ = await mcp_rpc_with_session(
                ctx, method="tools/call", params={"name": request.action_name, "arguments": args}
            )
        except (
            TimeoutError,
            ExternalTransportError,
            UnauthorizedError,
            RateLimitedError,
            ValidationFailedError,
        ) as exc:
            return translate_mcp_invoke_error(exc)
        if bool(res.get("isError", False)):
            return InvokeFailed(error_code="mcp_tool_error", message=str(res.get("content", "")))
        ext_ref = res.get("external_ref_id")
        return InvokeSucceeded(data=res, external_ref_id=str(ext_ref) if ext_ref else None)

    async def reconcile(
        self, config: BaseModel, idempotency_key: str, *, http: HttpClient, auth: AuthContext | None
    ) -> ReconcileOutcome:
        assert isinstance(config, McpConnectorConfig)
        if not config.reconcile_action:
            return ReconcileUnsupported(reason="No reconcile_action configured for MCP connector.")
        outcome = await self.invoke(
            config,
            ActionInvokeRequest(
                action_name=config.reconcile_action, args={"idempotency_key": idempotency_key}
            ),
            http=http,
            auth=auth,
        )
        return map_mcp_reconcile_outcome(outcome)

    async def parse_webhook(
        self, config: BaseModel, raw_request: RawWebhookRequest, *, webhook_auth: AuthContext | None
    ) -> Sequence[NormalizedInboundEvent]:
        del config, raw_request, webhook_auth
        raise ValidationFailedError("McpConnectorAdapter does not accept inbound webhooks.")

    def list_views(self, config: BaseModel | None = None) -> Sequence[ConnectorViewSpec]:
        del config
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
        raise ValidationFailedError(f"McpConnectorAdapter has no view '{view_id}'.")


__all__ = ["McpConnectorAdapter", "McpConnectorConfig", "compute_tool_schema_hash"]
