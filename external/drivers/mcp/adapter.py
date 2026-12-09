"""Streamable HTTP MCP adapter and composable Outbound/Inbound/View drivers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from pydantic import BaseModel

from external.drivers.mcp.protocol import (
    MCP_PROTOCOL_VERSION,
    McpConnectorConfig,
    McpRpcContext,
    McpSessionExpiredError,
    compute_tool_schema_hash,
    fetch_mcp_raw_tools,
    initialize_mcp_session,
    map_mcp_reconcile_outcome,
    mcp_rpc_with_session,
    parse_mcp_stream_event,
    tool_accepts_idempotency_key,
    tool_to_action_spec,
    translate_mcp_invoke_error,
    verify_mcp_pin,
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
    OutboundSessionContext,
    RawWebhookRequest,
    ReconcileOutcome,
    ReconcileUnsupported,
    StreamOpenSpec,
)
from sourdough.foundation.errors import (
    ExternalTransportError,
    RateLimitedError,
    SchemaDriftError,
    SourdoughError,
    UnauthorizedError,
    ValidationFailedError,
)


def _require_mcp_config(config: BaseModel) -> McpConnectorConfig:
    if not isinstance(config, McpConnectorConfig):
        raise ValidationFailedError(f"Expected McpConnectorConfig, got {type(config).__name__}.")
    return config


def _should_verify_live_pin(
    cfg: McpConnectorConfig, session_ctx: OutboundSessionContext | None
) -> bool:
    if not cfg.verify_pin_on_invoke:
        return False
    if cfg.pin_verify_ttl_seconds == 0:
        return True
    return session_ctx is None or not session_ctx.pin_verified_fresh


def _resolve_accepts_idempotency_key(
    target: Mapping[str, Any] | None, session_ctx: OutboundSessionContext | None
) -> bool:
    if target is not None:
        return tool_accepts_idempotency_key(target)
    if session_ctx is not None and session_ctx.accepts_idempotency_key is not None:
        return bool(session_ctx.accepts_idempotency_key)
    return False


class _McpDriverBase:
    """Shared stateless MCP schema, pinning, OAuth, stream & session invocation core."""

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
        return config.server_url.strip() or None if isinstance(config, McpConnectorConfig) else None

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
        cfg = _require_mcp_config(config)
        tools, _ = await fetch_mcp_raw_tools(cfg, http=http, auth=auth)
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
        cfg = _require_mcp_config(config)
        if not cfg.server_url.strip():
            return None
        sid = await initialize_mcp_session(cfg, http=http, auth=auth)
        headers: dict[str, str] = {
            "Accept": "text/event-stream",
            "Mcp-Protocol-Version": cfg.protocol_version or MCP_PROTOCOL_VERSION,
        }
        if sid:
            headers["Mcp-Session-Id"] = sid
        if last_event_id:
            headers["Last-Event-ID"] = last_event_id
        if auth is not None:
            auth.apply_outbound_headers(headers)
        return StreamOpenSpec(url=cfg.server_url, headers=headers)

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
        cfg = _require_mcp_config(config)
        try:
            tools, _ = await fetch_mcp_raw_tools(cfg, http=http, auth=auth)
        except (SourdoughError, OSError, TimeoutError, ValueError, RuntimeError, KeyError) as exc:
            return HealthStatus(ok=False, detail=str(exc))
        return HealthStatus(ok=True, detail=f"MCP reachable ({len(tools)} tools advertised).")

    async def list_actions(
        self, config: BaseModel, *, http: HttpClient, auth: AuthContext | None
    ) -> Sequence[ConnectorActionSpec]:
        cfg = _require_mcp_config(config)
        tools, _ = await fetch_mcp_raw_tools(cfg, http=http, auth=auth)
        pinned = [t for t in tools if t["name"] in cfg.pinned_tool_hashes]
        return [tool_to_action_spec(t) for t in pinned if verify_mcp_pin(cfg, t)]

    async def _verify_live_pin(
        self,
        cfg: McpConnectorConfig,
        action_name: str,
        *,
        http: HttpClient,
        auth: AuthContext | None,
        session_ctx: OutboundSessionContext | None = None,
    ) -> tuple[dict[str, Any] | None, str | None, InvokeOutcome | None]:
        session_id = session_ctx.session_id if session_ctx is not None else None
        on_pins_verified = session_ctx.on_pins_verified if session_ctx is not None else None
        try:
            tools, sid = await fetch_mcp_raw_tools(cfg, http=http, auth=auth, session_id=session_id)
        except (
            TimeoutError,
            ExternalTransportError,
            UnauthorizedError,
            RateLimitedError,
            ValidationFailedError,
        ) as exc:
            expired = isinstance(exc, McpSessionExpiredError) or isinstance(
                exc.__context__, McpSessionExpiredError
            )
            return None, (None if expired else session_id), translate_mcp_invoke_error(exc)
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
        verified_names: list[str] = [action_name]
        for tool in tools:
            t_name = tool.get("name")
            if (
                isinstance(t_name, str)
                and t_name != action_name
                and t_name in cfg.pinned_tool_hashes
            ):
                verify_mcp_pin(cfg, tool)
                verified_names.append(t_name)
        if on_pins_verified is not None:
            on_pins_verified(tuple(verified_names))
        return target, sid, None

    async def invoke_with_session(
        self,
        config: BaseModel,
        request: ActionInvokeRequest,
        *,
        http: HttpClient,
        auth: AuthContext | None,
        session_ctx: OutboundSessionContext | None = None,
    ) -> tuple[InvokeOutcome, str | None]:
        cfg = _require_mcp_config(config)
        if request.action_name not in cfg.pinned_tool_hashes:
            raise SchemaDriftError(
                f"schema_drift: MCP tool '{request.action_name}' is not pinned.",
                hint="Run Board sync with approve=true to pin this tool before invocation.",
            )
        sid = session_ctx.session_id if session_ctx is not None else None
        target: dict[str, Any] | None = None
        if _should_verify_live_pin(cfg, session_ctx):
            target, sid, err_outcome = await self._verify_live_pin(
                cfg,
                request.action_name,
                http=http,
                auth=auth,
                session_ctx=session_ctx,
            )
            if err_outcome is not None:
                return err_outcome, sid
        args = dict(request.args)
        if request.idempotency_key and _resolve_accepts_idempotency_key(target, session_ctx):
            args.setdefault("idempotency_key", request.idempotency_key)
        ctx = McpRpcContext(
            cfg=cfg,
            http=http,
            auth=auth,
            session_id=sid,
            timeout_seconds=request.timeout_seconds,
            idempotency_key=request.idempotency_key,
        )
        return await self._call_mcp_tool(ctx, request.action_name, args, sid)

    async def _call_mcp_tool(
        self, ctx: McpRpcContext, action_name: str, args: dict[str, Any], fallback_sid: str | None
    ) -> tuple[InvokeOutcome, str | None]:
        try:
            res, next_sid = await mcp_rpc_with_session(
                ctx, method="tools/call", params={"name": action_name, "arguments": args}
            )
        except (
            TimeoutError,
            ExternalTransportError,
            UnauthorizedError,
            RateLimitedError,
            ValidationFailedError,
        ) as exc:
            expired = isinstance(exc, McpSessionExpiredError) or isinstance(
                exc.__context__, McpSessionExpiredError
            )
            return translate_mcp_invoke_error(exc), (None if expired else fallback_sid)
        if bool(res.get("isError", False)):
            return (
                InvokeFailed(error_code="mcp_tool_error", message=str(res.get("content", ""))),
                next_sid,
            )
        ext_ref = res.get("external_ref_id")
        return InvokeSucceeded(
            data=res, external_ref_id=str(ext_ref) if ext_ref else None
        ), next_sid

    async def reconcile(
        self, config: BaseModel, idempotency_key: str, *, http: HttpClient, auth: AuthContext | None
    ) -> ReconcileOutcome:
        cfg = _require_mcp_config(config)
        if not cfg.reconcile_action:
            return ReconcileUnsupported(reason="No reconcile_action configured for MCP connector.")
        outcome, _ = await self.invoke_with_session(
            cfg,
            ActionInvokeRequest(
                action_name=cfg.reconcile_action, args={"idempotency_key": idempotency_key}
            ),
            http=http,
            auth=auth,
        )
        return map_mcp_reconcile_outcome(outcome)


class McpConnectorAdapter(_McpDriverBase):
    """Backward-compatible Plane 1 Streamable HTTP Remote MCP ConnectorAdapter."""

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

    async def invoke(
        self,
        config: BaseModel,
        request: ActionInvokeRequest,
        *,
        http: HttpClient,
        auth: AuthContext | None,
    ) -> InvokeOutcome:
        outcome, _ = await self.invoke_with_session(config, request, http=http, auth=auth)
        return outcome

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


class McpOutboundDriver(_McpDriverBase):
    """Composable OutboundDriver for Streamable HTTP Remote MCP servers."""

    driver_type = "mcp"
    capabilities = ConnectorCapabilities(
        supports_outbound=True,
        supports_idempotency_key=True,
        supports_reconcile=True,
        supports_pinning=True,
        requires_explicit_read_only_policy=True,
        supports_oauth_discovery=True,
    )

    async def invoke(
        self,
        request: ActionInvokeRequest,
        config: BaseModel,
        *,
        http: HttpClient,
        auth: AuthContext | None,
        session_ctx: OutboundSessionContext | None = None,
    ) -> tuple[InvokeOutcome, str | None]:
        return await self.invoke_with_session(
            config, request, http=http, auth=auth, session_ctx=session_ctx
        )


__all__ = [
    "McpConnectorAdapter",
    "McpConnectorConfig",
    "McpOutboundDriver",
    "_McpDriverBase",
    "compute_tool_schema_hash",
]
