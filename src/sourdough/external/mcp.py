"""Built-in Streamable HTTP McpConnectorAdapter with SHA-256 pinning (REQ-CONN-03)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from pydantic import BaseModel

from sourdough.external.mcp_protocol import (
    MCP_PROTOCOL_VERSION,
    McpConnectorConfig,
    McpRpcContext,
    build_mcp_headers,
    compute_tool_schema_hash,
    header_ci,
    map_mcp_reconcile_outcome,
    parse_mcp_rpc_result,
    tool_to_action_spec,
    verify_mcp_pin,
)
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
from sourdough.foundation.errors import (
    ExternalTransportError,
    SchemaDriftError,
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
    )

    def config_schema(self) -> type[BaseModel]:
        return McpConnectorConfig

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

    async def _rpc(
        self, ctx: McpRpcContext, *, method: str, params: Mapping[str, Any]
    ) -> tuple[dict[str, Any], str | None]:
        headers = build_mcp_headers(ctx.cfg, ctx.auth, ctx.session_id)
        resp = await ctx.http.request(
            "POST",
            ctx.cfg.server_url,
            headers=headers,
            json_body={"jsonrpc": "2.0", "id": 1, "method": method, "params": dict(params)},
            timeout_seconds=ctx.timeout_seconds,
        )
        if resp.status_code >= 500:
            raise TimeoutError(f"MCP upstream HTTP {resp.status_code}")
        if resp.status_code >= 400:
            raise ValidationFailedError(f"MCP HTTP {resp.status_code}")
        next_sid = header_ci(resp.headers, "mcp-session-id") or ctx.session_id
        res = parse_mcp_rpc_result(header_ci(resp.headers, "content-type"), resp.body)
        return res, next_sid

    async def initialize_session(
        self, cfg: McpConnectorConfig, *, http: HttpClient, auth: AuthContext | None
    ) -> str | None:
        """Perform Streamable HTTP initialize handshake; fall back cleanly on stateless servers."""
        try:
            _res, sid = await self._rpc(
                McpRpcContext(cfg=cfg, http=http, auth=auth, timeout_seconds=15.0),
                method="initialize",
                params={
                    "protocolVersion": cfg.protocol_version or MCP_PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "sourdough", "version": "0.1.0"},
                },
            )
        except ValidationFailedError:
            return None
        if sid:
            await http.request(
                "POST",
                cfg.server_url,
                headers=build_mcp_headers(cfg, auth, sid),
                json_body={"jsonrpc": "2.0", "method": "notifications/initialized"},
                timeout_seconds=10.0,
            )
        return sid

    async def _rpc_with_session(
        self, ctx: McpRpcContext, *, method: str, params: Mapping[str, Any]
    ) -> tuple[dict[str, Any], str | None]:
        try:
            return await self._rpc(ctx, method=method, params=params)
        except ValidationFailedError:
            if ctx.session_id is not None:
                raise
            sid = await self.initialize_session(ctx.cfg, http=ctx.http, auth=ctx.auth)
            if not sid:
                raise
            next_ctx = McpRpcContext(
                cfg=ctx.cfg,
                http=ctx.http,
                auth=ctx.auth,
                session_id=sid,
                timeout_seconds=ctx.timeout_seconds,
            )
            return await self._rpc(next_ctx, method=method, params=params)

    async def _fetch_raw_tools(
        self,
        cfg: McpConnectorConfig,
        *,
        http: HttpClient,
        auth: AuthContext | None,
        session_id: str | None = None,
    ) -> tuple[list[dict[str, Any]], str | None]:
        ctx = McpRpcContext(cfg=cfg, http=http, auth=auth, session_id=session_id)
        res, next_sid = await self._rpc_with_session(ctx, method="tools/list", params={})
        tools = res.get("tools", [])
        valid = [t for t in tools if isinstance(t, dict) and isinstance(t.get("name"), str)]
        return valid, next_sid

    async def preview_tools(
        self, config: BaseModel, *, http: HttpClient, auth: AuthContext | None
    ) -> list[tuple[ConnectorActionSpec, str]]:
        assert isinstance(config, McpConnectorConfig)
        tools, _ = await self._fetch_raw_tools(config, http=http, auth=auth)
        return [
            (spec, compute_tool_schema_hash(spec.name, spec.summary, spec.input_schema))
            for spec in (tool_to_action_spec(tool) for tool in tools)
        ]

    async def health_check(
        self, config: BaseModel, *, http: HttpClient, auth: AuthContext | None
    ) -> HealthStatus:
        assert isinstance(config, McpConnectorConfig)
        try:
            tools, _ = await self._fetch_raw_tools(config, http=http, auth=auth)
        except Exception as exc:
            return HealthStatus(ok=False, detail=str(exc))
        return HealthStatus(ok=True, detail=f"MCP reachable ({len(tools)} tools advertised).")

    async def list_actions(
        self, config: BaseModel, *, http: HttpClient, auth: AuthContext | None
    ) -> Sequence[ConnectorActionSpec]:
        assert isinstance(config, McpConnectorConfig)
        tools, _ = await self._fetch_raw_tools(config, http=http, auth=auth)
        return [tool_to_action_spec(t) for t in tools if verify_mcp_pin(config, t)]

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
        if config.verify_pin_on_invoke:
            try:
                tools, sid = await self._fetch_raw_tools(config, http=http, auth=auth)
            except (TimeoutError, ExternalTransportError) as exc:
                return InvokeUnknown(message=str(exc))
            target = next((t for t in tools if t.get("name") == request.action_name), None)
            if target is None:
                return InvokeFailed(
                    error_code="not_found", message=f"MCP tool '{request.action_name}' not found."
                )
            verify_mcp_pin(config, target)
        args = dict(request.args)
        if request.idempotency_key:
            args.setdefault("idempotency_key", request.idempotency_key)
        try:
            ctx = McpRpcContext(
                cfg=config,
                http=http,
                auth=auth,
                session_id=sid,
                timeout_seconds=request.timeout_seconds,
            )
            res, _ = await self._rpc_with_session(
                ctx,
                method="tools/call",
                params={"name": request.action_name, "arguments": args},
            )
        except (TimeoutError, ExternalTransportError) as exc:
            return InvokeUnknown(message=str(exc))
        except ValidationFailedError as exc:
            return InvokeFailed(error_code="mcp_error", message=exc.message)
        if bool(res.get("isError", False)):
            return InvokeFailed(error_code="mcp_tool_error", message=str(res.get("content", "")))
        return InvokeSucceeded(
            data=res,
            external_ref_id=str(res["external_ref_id"]) if res.get("external_ref_id") else None,
        )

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
