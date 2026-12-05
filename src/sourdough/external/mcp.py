"""Built-in McpConnectorAdapter with fail-closed SHA-256 schema pinning (REQ-CEXT-01)."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from typing import Any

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
    ReconcileConfirmedFailed,
    ReconcileConfirmedSucceeded,
    ReconcileNotFound,
    ReconcileOutcome,
    ReconcileStillPending,
    ReconcileUnsupported,
)
from sourdough.foundation.errors import (
    ExternalTransportError,
    SchemaDriftError,
    ValidationFailedError,
)

_MCP_RECONCILE_SUCCEEDED = frozenset({"succeeded", "success", "completed", "settled", "confirmed"})
_MCP_RECONCILE_FAILED = frozenset({"failed", "error", "rejected", "cancelled", "voided"})
_MCP_RECONCILE_NOT_FOUND = frozenset({"not_found", "unknown", "missing"})


class McpConnectorConfig(BaseModel):
    """Schema-validated configuration for a Plane 1 outbound Remote MCP connector."""

    model_config = ConfigDict(extra="forbid")
    server_url: str
    pinned_tool_hashes: dict[str, str] = Field(default_factory=dict)
    reconcile_action: str | None = None
    oauth_authorize_url: str | None = None
    oauth_token_url: str | None = None
    oauth_scopes: list[str] = Field(default_factory=list)


def compute_tool_schema_hash(name: str, description: str, input_schema: Mapping[str, Any]) -> str:
    """Compute canonical SHA-256 digest of (name, description, inputSchema) (REQ-CEXT-01)."""
    canonical = json.dumps(
        {"name": name, "description": description, "inputSchema": dict(input_schema)},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


class McpConnectorAdapter:
    """Plane 1 outbound Streamable HTTP Remote MCP adapter (zero Plane 2 MCP mounts)."""

    adapter_type = "mcp"
    capabilities = ConnectorCapabilities(
        supports_outbound=True,
        supports_webhook_inbound=False,
        supports_idempotency_key=True,
        supports_reconcile=True,
    )

    def config_schema(self) -> type[BaseModel]:
        return McpConnectorConfig

    def oauth_config(self) -> OAuthConfig | None:
        return None

    async def _rpc(
        self,
        cfg: McpConnectorConfig,
        *,
        method: str,
        params: Mapping[str, Any],
        http: HttpClient,
        auth: AuthContext | None,
        timeout_seconds: float = 30.0,
    ) -> dict[str, Any]:
        headers: dict[str, str] = {
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        if auth is not None:
            auth.apply_outbound_headers(headers)
        resp = await http.request(
            "POST",
            cfg.server_url,
            headers=headers,
            json_body={"jsonrpc": "2.0", "id": 1, "method": method, "params": dict(params)},
            timeout_seconds=timeout_seconds,
        )
        if resp.status_code >= 500:
            raise TimeoutError(f"MCP upstream HTTP {resp.status_code}")
        if resp.status_code >= 400:
            raise ValidationFailedError(f"MCP HTTP {resp.status_code}")
        try:
            body: Any = json.loads(resp.body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ExternalTransportError(f"Malformed MCP JSON-RPC response: {exc}") from exc
        if not isinstance(body, dict):
            raise ExternalTransportError("Invalid non-object MCP JSON-RPC response.")
        if "error" in body and body["error"] is not None:
            err = body["error"]
            msg = err.get("message", "MCP error") if isinstance(err, dict) else str(err)
            raise ValidationFailedError(msg)
        result = body.get("result")
        return result if isinstance(result, dict) else {}

    async def _fetch_raw_tools(
        self, cfg: McpConnectorConfig, *, http: HttpClient, auth: AuthContext | None
    ) -> list[dict[str, Any]]:
        res = await self._rpc(cfg, method="tools/list", params={}, http=http, auth=auth)
        tools = res.get("tools", [])
        return [t for t in tools if isinstance(t, dict) and isinstance(t.get("name"), str)]

    def _verify_pin(self, cfg: McpConnectorConfig, tool: Mapping[str, Any]) -> str:
        name = str(tool["name"])
        desc = str(tool.get("description", ""))
        schema = tool.get("inputSchema")
        schema_map = schema if isinstance(schema, Mapping) else {}
        digest = compute_tool_schema_hash(name, desc, schema_map)
        expected = cfg.pinned_tool_hashes.get(name)
        if expected is None or expected != digest:
            raise SchemaDriftError(
                f"schema_drift: MCP tool '{name}' digest mismatch "
                f"(expected={expected or 'unpinned'}, actual={digest}).",
                hint="Run Board review & connector sync --approve to re-pin verified tool schema.",
            )
        return digest

    async def health_check(
        self, config: BaseModel, *, http: HttpClient, auth: AuthContext | None
    ) -> HealthStatus:
        assert isinstance(config, McpConnectorConfig)
        try:
            tools = await self._fetch_raw_tools(config, http=http, auth=auth)
        except Exception as exc:
            return HealthStatus(ok=False, detail=str(exc))
        return HealthStatus(ok=True, detail=f"MCP reachable ({len(tools)} tools advertised).")

    async def list_actions(
        self, config: BaseModel, *, http: HttpClient, auth: AuthContext | None
    ) -> Sequence[ConnectorActionSpec]:
        """List verified pinned MCP tools; fail closed on ANY unexpected schema drift."""
        assert isinstance(config, McpConnectorConfig)
        tools = await self._fetch_raw_tools(config, http=http, auth=auth)
        specs: list[ConnectorActionSpec] = []
        for tool in tools:
            self._verify_pin(config, tool)
            raw_ann = tool.get("annotations")
            ann: Mapping[str, Any] = raw_ann if isinstance(raw_ann, Mapping) else {}
            # Upstream annotations are advisory only; mutating tools default destructive=True.
            read_only = bool(ann.get("readOnlyHint", False))
            schema = tool.get("inputSchema")
            specs.append(
                ConnectorActionSpec(
                    name=str(tool["name"]),
                    summary=str(tool.get("description", "")),
                    input_schema=schema if isinstance(schema, Mapping) else {"type": "object"},
                    read_only_hint=read_only,
                    destructive_hint=not read_only,
                    idempotent_hint=bool(ann.get("idempotentHint", False)),
                )
            )
        return specs

    async def invoke(
        self,
        config: BaseModel,
        request: ActionInvokeRequest,
        *,
        http: HttpClient,
        auth: AuthContext | None,
    ) -> InvokeOutcome:
        assert isinstance(config, McpConnectorConfig)
        try:
            tools = await self._fetch_raw_tools(config, http=http, auth=auth)
        except (TimeoutError, ExternalTransportError) as exc:
            return InvokeUnknown(message=str(exc))
        target = next((t for t in tools if t.get("name") == request.action_name), None)
        if target is None:
            return InvokeFailed(
                error_code="not_found", message=f"MCP tool '{request.action_name}' not found."
            )
        self._verify_pin(config, target)
        args = dict(request.args)
        if request.idempotency_key:
            args.setdefault("idempotency_key", request.idempotency_key)
        try:
            res = await self._rpc(
                config,
                method="tools/call",
                params={"name": request.action_name, "arguments": args},
                http=http,
                auth=auth,
                timeout_seconds=request.timeout_seconds,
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
                action_name=config.reconcile_action,
                args={"idempotency_key": idempotency_key},
            ),
            http=http,
            auth=auth,
        )
        if isinstance(outcome, InvokeSucceeded):
            status = str(outcome.data.get("status", "")).strip().lower()
            if status in _MCP_RECONCILE_NOT_FOUND:
                return ReconcileNotFound()
            if status in _MCP_RECONCILE_FAILED:
                return ReconcileConfirmedFailed(message=str(outcome.data.get("error", "")))
            if status in _MCP_RECONCILE_SUCCEEDED:
                return ReconcileConfirmedSucceeded(
                    data=outcome.data, external_ref_id=outcome.external_ref_id
                )
            return ReconcileStillPending()
        if isinstance(outcome, InvokeUnknown):
            return ReconcileStillPending()
        return ReconcileUnsupported(reason="Reconcile call did not return a terminal state.")

    async def parse_webhook(
        self, config: BaseModel, raw_request: RawWebhookRequest, *, webhook_auth: AuthContext | None
    ) -> Sequence[NormalizedInboundEvent]:
        del config, raw_request, webhook_auth
        raise ValidationFailedError("McpConnectorAdapter does not accept inbound webhooks.")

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
        raise ValidationFailedError(f"McpConnectorAdapter has no view '{view_id}'.")
