"""Streamable HTTP MCP JSON-RPC protocol, session transport, pagination & SHA-256 pinning."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from sourdough.foundation.contracts.connector import (
    MAX_AGENT_GUIDE_BYTES,
    AuthContext,
    ConnectorActionSpec,
    HttpClient,
    InvokeFailed,
    InvokeOutcome,
    InvokeSucceeded,
    InvokeUnknown,
    NormalizedInboundEvent,
    ReconcileConfirmedFailed,
    ReconcileConfirmedSucceeded,
    ReconcileNotFound,
    ReconcileOutcome,
    ReconcileStillPending,
    ReconcileUnsupported,
    ViewAuthMode,
    ViewLayout,
)
from sourdough.foundation.errors import (
    ExternalTransportError,
    RateLimitedError,
    SchemaDriftError,
    UnauthorizedError,
    ValidationFailedError,
)

MCP_PROTOCOL_VERSION = "2025-06-18"
MAX_MCP_TOOL_PAGES = 20
_MCP_RECONCILE_SUCCEEDED = frozenset({"succeeded", "success", "completed", "settled", "confirmed"})
_MCP_RECONCILE_FAILED = frozenset({"failed", "error", "rejected", "cancelled", "voided"})
_MCP_RECONCILE_NOT_FOUND = frozenset({"not_found", "unknown", "missing"})


class McpConnectorConfig(BaseModel):
    """Schema-validated configuration for a Plane 1 outbound Remote MCP connector."""

    model_config = ConfigDict(extra="forbid")
    server_url: str
    pinned_tool_hashes: dict[str, str] = Field(default_factory=dict)
    reconcile_action: str | None = None
    protocol_version: str = MCP_PROTOCOL_VERSION
    verify_pin_on_invoke: bool = True
    pin_verify_ttl_seconds: int = Field(default=300, ge=0, le=86400)
    oauth_authorize_url: str | None = None
    oauth_token_url: str | None = None
    oauth_client_id: str | None = None
    oauth_scopes: list[str] = Field(default_factory=list)
    event_topics: list[str] = Field(default_factory=list)
    agent_guide: str = Field(default="", max_length=MAX_AGENT_GUIDE_BYTES)

    @field_validator("agent_guide")
    @classmethod
    def _check_guide_bytes(cls, value: str) -> str:
        if len(value.encode("utf-8")) > MAX_AGENT_GUIDE_BYTES:
            raise ValueError(f"agent_guide must be <= {MAX_AGENT_GUIDE_BYTES} UTF-8 bytes.")
        return value


class McpResourceViewItem(BaseModel):
    """One read-through view backed by an MCP resources/read URI."""

    model_config = ConfigDict(extra="forbid")
    title: str
    layout: ViewLayout = "json"
    uri: str
    ttl_seconds: int = Field(default=30, ge=1, le=300)
    auth_mode: ViewAuthMode = "shared"


class McpResourceViewConfig(BaseModel):
    """Schema-validated configuration for the mcp_resource_view ViewDriver."""

    model_config = ConfigDict(extra="forbid")
    server_url: str
    protocol_version: str = MCP_PROTOCOL_VERSION
    views: dict[str, McpResourceViewItem] = Field(default_factory=dict)


class McpSessionExpiredError(ValidationFailedError):
    """Internal signal that an existing Mcp-Session-Id expired (HTTP 404)."""


def extract_mcp_reconcile_payload(data: Mapping[str, Any]) -> Mapping[str, Any]:
    """Extract reconcile dict from structuredContent, top-level keys, or JSON content[0].text."""
    structured = data.get("structuredContent")
    if isinstance(structured, Mapping) and structured:
        return structured
    if data.get("status") is not None:
        return data
    content = data.get("content")
    if isinstance(content, list) and content and isinstance(content[0], Mapping):
        text = content[0].get("text")
        if isinstance(text, str):
            try:
                parsed: Any = json.loads(text)
            except json.JSONDecodeError:
                return data
            if isinstance(parsed, Mapping):
                return parsed
    return data


def map_mcp_reconcile_outcome(outcome: InvokeOutcome) -> ReconcileOutcome:
    """Translate an MCP reconcile tool outcome into a terminal or pending ReconcileOutcome."""
    if isinstance(outcome, InvokeSucceeded):
        payload = extract_mcp_reconcile_payload(outcome.data)
        status = str(payload.get("status", "")).strip().lower()
        if status in _MCP_RECONCILE_NOT_FOUND:
            return ReconcileNotFound()
        if status in _MCP_RECONCILE_FAILED:
            return ReconcileConfirmedFailed(
                message=str(payload.get("error") or payload.get("message") or "")
            )
        if status in _MCP_RECONCILE_SUCCEEDED:
            raw_ref = (
                payload.get("external_ref_id")
                or payload.get("external_ref")
                or payload.get("id")
                or outcome.external_ref_id
            )
            ext_ref = str(raw_ref) if isinstance(raw_ref, str) and raw_ref else None
            return ReconcileConfirmedSucceeded(data=payload, external_ref_id=ext_ref)
        return ReconcileStillPending()
    if isinstance(outcome, InvokeUnknown):
        return ReconcileStillPending()
    return ReconcileUnsupported(reason="Reconcile call did not return a terminal state.")


def compute_tool_schema_hash(name: str, description: str, input_schema: Mapping[str, Any]) -> str:
    """Compute canonical SHA-256 digest of (name, description, inputSchema)."""
    canonical = json.dumps(
        {"name": name, "description": description, "inputSchema": dict(input_schema)},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def header_ci(headers: Mapping[str, str], name: str) -> str:
    """Case-insensitive header lookup."""
    low = name.lower()
    for key, val in headers.items():
        if key.lower() == low:
            return val
    return ""


def _append_json_dict(target: list[dict[str, Any]], payload: str) -> None:
    stripped = payload.strip()
    if not stripped or stripped == "[DONE]":
        return
    try:
        parsed: Any = json.loads(stripped)
    except json.JSONDecodeError:
        return
    if isinstance(parsed, dict):
        target.append(parsed)


def parse_sse_json_frames(raw_body: bytes) -> list[dict[str, Any]]:
    """Extract JSON-RPC objects from text/event-stream response frames."""
    frames: list[dict[str, Any]] = []
    data_lines: list[str] = []
    for raw_line in raw_body.decode("utf-8", errors="replace").splitlines():
        line = raw_line.rstrip("\r")
        if not line:
            if data_lines:
                _append_json_dict(frames, "\n".join(data_lines))
                data_lines.clear()
            continue
        if line.startswith("data:"):
            val = line[5:]
            data_lines.append(val[1:] if val.startswith(" ") else val)
    if data_lines:
        _append_json_dict(frames, "\n".join(data_lines))
    return frames


def parse_mcp_rpc_result(content_type: str, raw_body: bytes) -> dict[str, Any]:
    """Parse Streamable HTTP MCP JSON or SSE body and return JSON-RPC result dict."""
    if not raw_body:
        return {}
    if "text/event-stream" in content_type.lower():
        frames = parse_sse_json_frames(raw_body)
        if not frames:
            raise ExternalTransportError("MCP SSE response contained no JSON-RPC frames.")
        body: Any = next((f for f in reversed(frames) if "result" in f or "error" in f), frames[-1])
    else:
        try:
            body = json.loads(raw_body.decode("utf-8"))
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


def tool_accepts_idempotency_key(tool: Mapping[str, Any] | None) -> bool:
    """Return True iff the MCP tool's inputSchema explicitly declares 'idempotency_key'."""
    if not isinstance(tool, Mapping):
        return False
    schema = tool.get("inputSchema")
    if not isinstance(schema, Mapping):
        return False
    props = schema.get("properties")
    return isinstance(props, Mapping) and "idempotency_key" in props


def tool_to_action_spec(tool: Mapping[str, Any]) -> ConnectorActionSpec:
    """Convert raw MCP tool dict into ConnectorActionSpec (hints stay advisory)."""
    raw_ann = tool.get("annotations")
    ann: Mapping[str, Any] = raw_ann if isinstance(raw_ann, Mapping) else {}
    read_only = bool(ann.get("readOnlyHint", False))
    schema = tool.get("inputSchema")
    return ConnectorActionSpec(
        name=str(tool["name"]),
        summary=str(tool.get("description", "")),
        input_schema=schema if isinstance(schema, Mapping) else {"type": "object"},
        read_only_hint=read_only,
        destructive_hint=not read_only,
        idempotent_hint=bool(ann.get("idempotentHint", False)),
    )


def parse_mcp_stream_event(
    event_id: str | None, data_str: str, *, now_ns: int
) -> NormalizedInboundEvent | None:
    """Translate a server-initiated MCP JSON-RPC SSE notification frame."""
    try:
        msg: Any = json.loads(data_str)
    except json.JSONDecodeError:
        return None
    if not isinstance(msg, dict):
        return None
    method = msg.get("method")
    if not isinstance(method, str) or not method.strip():
        return None
    clean_method = method.strip().lower().replace("/", ".").replace(" ", "_")
    dedupe = event_id or hashlib.sha256(data_str.encode("utf-8")).hexdigest()[:24]
    params = msg.get("params")
    return NormalizedInboundEvent(
        event_type=f"mcp.{clean_method}",
        dedupe_key=dedupe,
        resource_ref=str(params.get("uri", "")) if isinstance(params, dict) else "",
        payload=params if isinstance(params, dict) else {"raw": msg},
        occurred_at_ns=now_ns,
    )


@dataclass(frozen=True, slots=True)
class McpRpcContext:
    """Bundled transport context for Streamable HTTP MCP JSON-RPC calls."""

    cfg: McpConnectorConfig
    http: HttpClient
    auth: AuthContext | None
    session_id: str | None = None
    timeout_seconds: float = 30.0
    idempotency_key: str | None = None


def build_mcp_headers(
    cfg: McpConnectorConfig,
    auth: AuthContext | None,
    session_id: str | None = None,
    *,
    idempotency_key: str | None = None,
) -> dict[str, str]:
    headers: dict[str, str] = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "Mcp-Protocol-Version": cfg.protocol_version or MCP_PROTOCOL_VERSION,
    }
    if session_id:
        headers["Mcp-Session-Id"] = session_id
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    if auth is not None:
        auth.apply_outbound_headers(headers)
    return headers


def verify_mcp_pin(cfg: McpConnectorConfig, tool: Mapping[str, Any]) -> str:
    name = str(tool["name"])
    desc = str(tool.get("description", ""))
    schema = tool.get("inputSchema")
    digest = compute_tool_schema_hash(name, desc, schema if isinstance(schema, Mapping) else {})
    expected = cfg.pinned_tool_hashes.get(name)
    if expected is None or expected != digest:
        raise SchemaDriftError(
            f"schema_drift: MCP tool '{name}' digest mismatch "
            f"(expected={expected or 'unpinned'}, actual={digest}).",
            hint="Run Board review & connector sync with approve=true to re-pin verified schema.",
        )
    return digest


def translate_mcp_invoke_error(exc: Exception) -> InvokeOutcome:
    """Map MCP transport, auth, rate-limit, and validation errors into InvokeOutcome."""
    if isinstance(exc, (TimeoutError, ExternalTransportError)):
        return InvokeUnknown(message=str(exc))
    if isinstance(exc, UnauthorizedError):
        return InvokeFailed(error_code="unauthorized", message=exc.message, retryable=False)
    if isinstance(exc, RateLimitedError):
        return InvokeFailed(error_code="rate_limited", message=exc.message, retryable=True)
    if isinstance(exc, ValidationFailedError):
        return InvokeFailed(error_code="mcp_error", message=exc.message)
    raise exc


async def mcp_rpc_once(
    ctx: McpRpcContext, *, method: str, params: Mapping[str, Any]
) -> tuple[dict[str, Any], str | None]:
    """Execute one Streamable HTTP JSON-RPC POST and normalize HTTP error semantics."""
    headers = build_mcp_headers(
        ctx.cfg, ctx.auth, ctx.session_id, idempotency_key=ctx.idempotency_key
    )
    resp = await ctx.http.request(
        "POST",
        ctx.cfg.server_url,
        headers=headers,
        json_body={"jsonrpc": "2.0", "id": 1, "method": method, "params": dict(params)},
        timeout_seconds=ctx.timeout_seconds,
    )
    if resp.status_code in {401, 403}:
        raise UnauthorizedError(f"MCP upstream HTTP {resp.status_code}.")
    if resp.status_code == 429:
        raise RateLimitedError("MCP upstream HTTP 429 rate limited.")
    if resp.status_code == 404 and ctx.session_id is not None:
        raise McpSessionExpiredError("MCP session expired (HTTP 404).")
    if resp.status_code >= 500:
        raise ExternalTransportError(f"MCP upstream HTTP {resp.status_code}.")
    if resp.status_code >= 400:
        raise ValidationFailedError(f"MCP HTTP {resp.status_code}.")
    next_sid = header_ci(resp.headers, "mcp-session-id") or ctx.session_id
    return parse_mcp_rpc_result(header_ci(resp.headers, "content-type"), resp.body), next_sid


async def initialize_mcp_session(
    cfg: McpConnectorConfig, *, http: HttpClient, auth: AuthContext | None
) -> str | None:
    """Perform Streamable HTTP initialize handshake; fall back cleanly on stateless servers."""
    try:
        _res, sid = await mcp_rpc_once(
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


async def mcp_rpc_with_session(
    ctx: McpRpcContext, *, method: str, params: Mapping[str, Any]
) -> tuple[dict[str, Any], str | None]:
    """Run MCP RPC with lazy session init and single 404 Mcp-Session-Id renegotiation."""
    try:
        return await mcp_rpc_once(ctx, method=method, params=params)
    except McpSessionExpiredError:
        sid = await initialize_mcp_session(ctx.cfg, http=ctx.http, auth=ctx.auth)
        return await mcp_rpc_once(replace(ctx, session_id=sid), method=method, params=params)
    except ValidationFailedError:
        if ctx.session_id is not None:
            raise
        sid = await initialize_mcp_session(ctx.cfg, http=ctx.http, auth=ctx.auth)
        if not sid:
            raise
    return await mcp_rpc_once(replace(ctx, session_id=sid), method=method, params=params)


async def fetch_mcp_raw_tools(
    cfg: McpConnectorConfig,
    *,
    http: HttpClient,
    auth: AuthContext | None,
    session_id: str | None = None,
) -> tuple[list[dict[str, Any]], str | None]:
    """Fetch paginated tools/list via nextCursor (max 20 pages, cycle-guarded)."""
    seen_cursors: set[str] = set()
    cursor: str | None = None
    all_tools: list[dict[str, Any]] = []
    next_sid = session_id
    for _ in range(MAX_MCP_TOOL_PAGES):
        params: dict[str, Any] = {"cursor": cursor} if cursor is not None else {}
        ctx = McpRpcContext(cfg=cfg, http=http, auth=auth, session_id=next_sid)
        res, next_sid = await mcp_rpc_with_session(ctx, method="tools/list", params=params)
        tools = res.get("tools", [])
        if isinstance(tools, list):
            all_tools.extend(
                t for t in tools if isinstance(t, dict) and isinstance(t.get("name"), str)
            )
        raw_next = res.get("nextCursor")
        if not isinstance(raw_next, str) or not raw_next:
            return all_tools, next_sid
        if raw_next in seen_cursors:
            raise ExternalTransportError(
                f"MCP tools/list pagination cycle detected on cursor '{raw_next}'."
            )
        seen_cursors.add(raw_next)
        cursor = raw_next
    raise ExternalTransportError(
        f"MCP tools/list exceeded MAX_MCP_TOOL_PAGES ({MAX_MCP_TOOL_PAGES})."
    )
