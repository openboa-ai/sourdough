"""L6 Streamable HTTP MCP & zero-secret Isolated Browser connector protocol drivers."""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import time
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import httpx

from external.drivers.http_connector import (
    build_pinned_ip_request,
    iter_bounded_http_chunks,
    read_bounded_http_body,
    sanitize_outbound_headers,
)
from sourdough.foundation.errors import (
    AuthenticationError,
    AuthorizationError,
    ConflictError,
    NotFoundError,
    PayloadTooLargeError,
    ServiceUnavailableError,
    ValidationError,
)
from sourdough.security.gateway import (
    ConnectorRecord,
    DnsResolver,
    PinnedEndpoint,
    is_browser_mcp_connector,
    validate_and_resolve_outbound_url,
    validate_outbound_url_syntax,
    verify_mcp_manifest_pin,
)

if TYPE_CHECKING:
    from sourdough.foundation.config import RuntimeConfig
    from sourdough.foundation.types import IsolationScope, JsonObject

_FORBIDDEN_BROWSER_TOOLS: frozenset[str] = frozenset({"browser_evaluate", "browser_run_code"})
_VALID_BROWSER_EGRESS_MODES: frozenset[str] = frozenset(
    {"l3_l4_egress_filter", "ssrf_pinning_proxy"}
)
_HEX64_RE = re.compile(r"^[0-9a-f]{64}\Z")
_STANDALONE_URL_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.\-]*://\S+\Z")
_SSE_EOL_BYTES_RE = re.compile(rb"\r\n|\r|\n")
_UTF8_BOM = b"\xef\xbb\xbf"
_JSON_STRUCT_RE = re.compile(r'"[^"\\]*(?:\\.[^"\\]*)*"|"|[{\[\]},:]')
_URL_ARG_KEYS: frozenset[str] = frozenset(
    {"url", "uri", "href", "target_url", "destination", "destination_url", "goto", "link"}
)
_DEFAULT_MCP_PROTOCOL_VERSION = "2025-03-26"
_MCP_ACCEPT_HEADER = "application/json, text/event-stream"
_MAX_MANIFEST_RESPONSE_BYTES = 1_048_576
_MAX_MANIFEST_TOOLS = 512

BrowserEgressVerifier = Callable[
    [ConnectorRecord, str, "IsolationScope", frozenset[str]], Awaitable[bool]
]


@dataclass(frozen=True, slots=True)
class BrowserEgressPolicy:
    """Host-attested fetch-boundary egress policy enforced by an Isolated Browser runtime."""

    enforced_allowed_hosts: frozenset[str] | None = None

    def normalized_hosts(self) -> frozenset[str] | None:
        """Return lowercase enforced host allowlist or None for open-web public-only isolation."""
        if self.enforced_allowed_hosts is None:
            return None
        return frozenset(h.strip().lower() for h in self.enforced_allowed_hosts if h.strip())


@dataclass(frozen=True, slots=True)
class _JsonStructureLimits:
    max_depth: int = 32
    max_containers: int = 8_192
    max_tokens: int = 65_536


_DEFAULT_JSON_LIMITS = _JsonStructureLimits()
_MANIFEST_JSON_LIMITS = _JsonStructureLimits(max_depth=24, max_containers=4_096, max_tokens=32_768)


@dataclass(slots=True)
class _SseStreamState:
    """Coalesced bytearray SSE state keeping memory strictly proportional to payload bytes."""

    expected_id: int
    retryable: bool
    json_limits: _JsonStructureLimits
    line_buf: bytearray = field(default_factory=bytearray)
    data_buf: bytearray = field(default_factory=bytearray)
    bom_buf: bytearray = field(default_factory=bytearray)
    has_data: bool = False
    skip_leading_lf: bool = False
    bom_resolved: bool = False


@dataclass(frozen=True, slots=True)
class McpCallResult:
    """Validated, unwrapped MCP `tools/call` response envelope."""

    tool_name: str
    content: dict[str, object]
    manifest_sha256: str
    is_error: bool = False
    protocol_error: dict[str, object] | None = None


def _reject_non_finite_json(raw: str) -> object:
    raise ValidationError("mcp_invalid_json", f"Non-finite JSON token rejected: {raw!r}")


def _validate_tool_name(tool_name: str) -> str:
    if not isinstance(tool_name, str):
        raise ValidationError("invalid_mcp_tool_name", "MCP tool name must be a string.")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in tool_name):
        raise ValidationError(
            "invalid_mcp_tool_name",
            "MCP tool name must not contain control characters or NUL bytes.",
        )
    clean = tool_name.strip()
    if not clean:
        raise ValidationError("invalid_mcp_tool_name", "MCP tool name must be non-empty.")
    return clean


def _extract_valid_pinned_sha(connector: ConnectorRecord) -> str:
    raw = connector.config.get("tool_manifest_sha256")
    clean = raw.strip().lower() if isinstance(raw, str) else ""
    if _HEX64_RE.fullmatch(clean) is None:
        raise ConflictError(
            "mcp_manifest_unpinned",
            f"MCP connector '{connector.slug}' has missing or invalid tool_manifest_sha256.",
        )
    return clean


def _raise_for_mcp_http_status(status_code: int, *, post_send_ambiguous: bool) -> None:
    if 200 <= status_code < 300:
        return
    if 300 <= status_code < 400:
        raise AuthorizationError("mcp_redirect_denied", "MCP HTTP redirects are forbidden.")
    if status_code == 401:
        raise AuthenticationError("mcp_auth_failed", "MCP authentication failed (401).")
    if status_code == 403:
        raise AuthorizationError("mcp_access_denied", "MCP access denied (403).")
    if status_code == 404:
        raise NotFoundError("mcp_endpoint_not_found", "MCP endpoint not found (404).")
    if status_code in {408, 429} or status_code >= 500 or post_send_ambiguous:
        can_retry = (not post_send_ambiguous) and (status_code in {408, 429} or status_code >= 500)
        raise ServiceUnavailableError(
            "mcp_upstream_error", f"MCP server returned HTTP {status_code}.", retryable=can_retry
        )
    raise ValidationError(
        "mcp_bad_request", f"MCP server rejected request with HTTP {status_code}."
    )


def _validate_bounded_json_structure(text: str, *, limits: _JsonStructureLimits) -> None:
    """Enforce JSON depth, container, and token caps before `json.loads` materializes objects."""
    depth = containers = tokens = 0
    for match in _JSON_STRUCT_RE.finditer(text):
        tok = match.group(0)
        if tok == '"':
            raise ValidationError("mcp_invalid_json", "Unterminated JSON string literal.")
        if tok[0] == '"':
            continue
        if tok in {"{", "["}:
            depth += 1
            containers += 1
            tokens += 1
        elif tok in {"}", "]"}:
            depth -= 1
            if depth < 0:
                raise ValidationError("mcp_invalid_json", "Unbalanced JSON closing delimiter.")
        else:
            tokens += 1
        if (
            depth > limits.max_depth
            or containers > limits.max_containers
            or tokens > limits.max_tokens
        ):
            raise PayloadTooLargeError(
                "mcp_json_too_complex",
                f"MCP JSON response exceeded structural bounds (depth<={limits.max_depth}, "
                f"containers<={limits.max_containers}, tokens<={limits.max_tokens}).",
            )


def _decode_json_object(
    raw: bytes,
    *,
    retryable: bool,
    limits: _JsonStructureLimits = _DEFAULT_JSON_LIMITS,
) -> dict[str, object]:
    try:
        text = raw.decode("utf-8")
        _validate_bounded_json_structure(text, limits=limits)
        parsed = json.loads(text, parse_constant=_reject_non_finite_json)
    except (UnicodeDecodeError, json.JSONDecodeError, ValidationError) as exc:
        raise ServiceUnavailableError(
            "mcp_invalid_json",
            "MCP server returned malformed JSON-RPC response.",
            retryable=retryable,
        ) from exc
    if not isinstance(parsed, dict):
        raise ServiceUnavailableError(
            "mcp_invalid_json",
            "MCP server returned non-object JSON-RPC payload.",
            retryable=retryable,
        )
    return parsed


def _unwrap_mcp_call_envelope(
    parsed: Mapping[str, object],
    *,
    expected_id: int,
    tool_name: str,
) -> tuple[dict[str, object], bool, dict[str, object] | None]:
    """Validate MCP `tools/call` response (`content` array & strict bool `isError`)."""
    if parsed.get("jsonrpc") != "2.0" or parsed.get("id") != expected_id:
        raise ServiceUnavailableError(
            "mcp_ambiguous_response",
            f"MCP response for '{tool_name}' had invalid JSON-RPC 2.0 framing or mismatched id.",
            retryable=False,
        )
    if parsed.get("error") is not None:
        raw_err = parsed["error"]
        if isinstance(raw_err, Mapping):
            err_code = raw_err.get("code")
            if isinstance(err_code, int) and not isinstance(err_code, bool) and err_code == -32603:
                raise ServiceUnavailableError(
                    "mcp_internal_error",
                    f"MCP server reported ambiguous internal error (-32603) for '{tool_name}'.",
                    retryable=False,
                )
            err_dict: dict[str, object] = {str(k): v for k, v in raw_err.items()}
        else:
            err_dict = {"message": str(raw_err)}
        return err_dict, True, err_dict

    result_obj = parsed.get("result")
    raw_content = result_obj.get("content") if isinstance(result_obj, Mapping) else None
    raw_is_error = result_obj.get("isError", False) if isinstance(result_obj, Mapping) else None
    if (
        not isinstance(result_obj, Mapping)
        or not isinstance(raw_content, list)
        or any(
            not isinstance(item, Mapping)
            or not isinstance(item.get("type"), str)
            or not str(item["type"]).strip()
            for item in raw_content
        )
        or not isinstance(raw_is_error, bool)
    ):
        raise ServiceUnavailableError(
            "mcp_ambiguous_response",
            f"MCP response for '{tool_name}' had malformed result, content blocks, or isError.",
            retryable=False,
        )
    return {str(k): v for k, v in result_obj.items()}, raw_is_error, None


def _try_parse_sse_event_bytes(state: _SseStreamState) -> dict[str, object] | None:
    if not state.has_data:
        return None
    payload = bytes(state.data_buf).strip()
    state.data_buf.clear()
    state.has_data = False
    if not payload or payload == b"[DONE]":
        return None
    obj = _decode_json_object(payload, retryable=state.retryable, limits=state.json_limits)
    return obj if (obj.get("jsonrpc") == "2.0" and obj.get("id") == state.expected_id) else None


def _process_sse_line_bytes(line_bytes: bytes, state: _SseStreamState) -> dict[str, object] | None:
    line_bytes.decode("utf-8")
    if not line_bytes:
        return _try_parse_sse_event_bytes(state)
    if line_bytes.startswith(b"data:"):
        if state.has_data:
            state.data_buf.extend(b"\n")
        state.data_buf.extend(line_bytes[5:].lstrip(b" "))
        state.has_data = True
    return None


def _strip_leading_sse_bom(chunk: bytes, state: _SseStreamState, *, final: bool) -> bytes:
    if state.bom_resolved:
        return chunk
    if chunk:
        need = 3 - len(state.bom_buf)
        state.bom_buf.extend(chunk[:need])
        chunk = chunk[need:]
    if _UTF8_BOM.startswith(state.bom_buf) and len(state.bom_buf) < 3 and not final:
        return b""
    state.bom_resolved = True
    prefix = b"" if bytes(state.bom_buf) == _UTF8_BOM else bytes(state.bom_buf)
    state.bom_buf.clear()
    return prefix + chunk


def _drain_sse_bytes(
    raw_chunk: bytes, state: _SseStreamState, *, final: bool
) -> dict[str, object] | None:
    """Scan SSE bytes into coalesced `bytearray` buffers per WHATWG CR/LF/CRLF rules."""
    data = _strip_leading_sse_bom(raw_chunk, state, final=final)
    if not data:
        return None
    pos = 1 if (state.skip_leading_lf and data[:1] == b"\n") else 0
    state.skip_leading_lf = False
    data_len = len(data)
    for match in _SSE_EOL_BYTES_RE.finditer(data, pos):
        segment = data[pos : match.start()]
        if state.line_buf:
            state.line_buf.extend(segment)
            line_bytes = bytes(state.line_buf)
            state.line_buf.clear()
        else:
            line_bytes = segment
        pos = match.end()
        if match.group(0) == b"\r" and pos == data_len:
            state.skip_leading_lf = True
        found = _process_sse_line_bytes(line_bytes, state)
        if found is not None:
            return found
    if pos < data_len:
        state.line_buf.extend(data[pos:])
    return None


async def _read_sse_jsonrpc_incremental(
    resp: httpx.Response,
    *,
    expected_id: int,
    max_response_bytes: int,
    retryable: bool,
    json_limits: _JsonStructureLimits = _DEFAULT_JSON_LIMITS,
) -> dict[str, object]:
    """Incrementally read SSE events using coalesced bytearrays, BOM strip, and O(N) scan."""
    state = _SseStreamState(expected_id=expected_id, retryable=retryable, json_limits=json_limits)
    try:
        async for decoded_chunk in iter_bounded_http_chunks(
            resp, max_response_bytes=max_response_bytes, error_code="mcp_response_too_large"
        ):
            if (found := _drain_sse_bytes(decoded_chunk, state, final=False)) is not None:
                return found
        if (tail_found := _drain_sse_bytes(b"", state, final=True)) is not None:
            return tail_found
        if state.line_buf:
            trailing = bytes(state.line_buf)
            state.line_buf.clear()
            if (trailing_found := _process_sse_line_bytes(trailing, state)) is not None:
                return trailing_found
    except (httpx.DecodingError, UnicodeDecodeError) as exc:
        raise ServiceUnavailableError(
            "mcp_invalid_sse", "MCP SSE stream failed decoding.", retryable=retryable
        ) from exc
    if (eof_found := _try_parse_sse_event_bytes(state)) is not None:
        return eof_found
    raise ServiceUnavailableError(
        "mcp_sse_missing_response",
        f"MCP SSE stream ended without a JSON-RPC response for id={expected_id}.",
        retryable=retryable,
    )


async def _read_jsonrpc_response(
    resp: httpx.Response,
    *,
    expected_id: int,
    max_response_bytes: int,
    retryable: bool,
    json_limits: _JsonStructureLimits,
) -> dict[str, object]:
    ct_base = resp.headers.get("content-type", "application/json").split(";", 1)[0].strip().lower()
    if ct_base == "text/event-stream":
        return await _read_sse_jsonrpc_incremental(
            resp,
            expected_id=expected_id,
            max_response_bytes=max_response_bytes,
            retryable=retryable,
            json_limits=json_limits,
        )
    if ct_base != "application/json":
        raise ServiceUnavailableError(
            "mcp_unsupported_media_type",
            f"MCP server returned unsupported content-type '{ct_base}'.",
            retryable=retryable,
        )
    raw = await read_bounded_http_body(
        resp, max_response_bytes=max_response_bytes, error_code="mcp_response_too_large"
    )
    if not raw:
        raise ServiceUnavailableError(
            "mcp_empty_response",
            "MCP server returned an empty JSON-RPC response body.",
            retryable=retryable,
        )
    return _decode_json_object(raw, retryable=retryable, limits=json_limits)


async def _post_jsonrpc_bounded(
    client: httpx.AsyncClient,
    *,
    ip_url: str,
    headers: Mapping[str, str],
    extensions: Mapping[str, object],
    rpc_body: Mapping[str, object],
    expected_id: int,
    max_response_bytes: int,
    post_send_ambiguous: bool,
    json_limits: _JsonStructureLimits = _DEFAULT_JSON_LIMITS,
) -> tuple[dict[str, object], httpx.Headers]:
    """Stream one MCP JSON-RPC POST supporting both `application/json` & incremental SSE."""
    retryable = not post_send_ambiguous
    try:
        async with client.stream(
            "POST",
            ip_url,
            json=dict(rpc_body),
            headers=dict(headers),
            extensions=dict(extensions),
        ) as resp:
            _raise_for_mcp_http_status(resp.status_code, post_send_ambiguous=post_send_ambiguous)
            parsed = await _read_jsonrpc_response(
                resp,
                expected_id=expected_id,
                max_response_bytes=max_response_bytes,
                retryable=retryable,
                json_limits=json_limits,
            )
            return parsed, resp.headers
    except ServiceUnavailableError as exc:
        if post_send_ambiguous and exc.retryable:
            raise ServiceUnavailableError(exc.code, exc.message, retryable=False) from exc
        raise


async def _initialize_mcp_session(
    client: httpx.AsyncClient,
    *,
    ip_url: str,
    base_headers: Mapping[str, str],
    extensions: Mapping[str, object],
    max_response_bytes: int,
    session_teardown_slot: list[tuple[str, dict[str, str], dict[str, object]]],
) -> dict[str, str]:
    """Execute Streamable HTTP `initialize` + `notifications/initialized` handshake."""
    init_resp, resp_headers = await _post_jsonrpc_bounded(
        client,
        ip_url=ip_url,
        headers=base_headers,
        extensions=extensions,
        rpc_body={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": _DEFAULT_MCP_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "sourdough-gateway", "version": "0.2.0"},
            },
        },
        expected_id=1,
        max_response_bytes=max_response_bytes,
        post_send_ambiguous=False,
    )
    if init_resp.get("jsonrpc") != "2.0" or init_resp.get("id") != 1 or init_resp.get("error"):
        raise ServiceUnavailableError(
            "mcp_initialize_failed",
            "MCP server rejected Streamable HTTP initialize handshake.",
            retryable=False,
        )
    res_obj = init_resp.get("result")
    proto_ver = _DEFAULT_MCP_PROTOCOL_VERSION
    if isinstance(res_obj, Mapping):
        raw_ver = res_obj.get("protocolVersion")
        if isinstance(raw_ver, str) and raw_ver.strip():
            proto_ver = raw_ver.strip()

    session_headers = dict(base_headers)
    session_headers["MCP-Protocol-Version"] = proto_ver
    session_id = resp_headers.get("mcp-session-id")
    if session_id and session_id.strip():
        session_headers["Mcp-Session-Id"] = session_id.strip()
        # Register teardown BEFORE any further fallible network call (notifications/initialized).
        session_teardown_slot.append((ip_url, dict(session_headers), dict(extensions)))

    async with client.stream(
        "POST",
        ip_url,
        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
        headers=session_headers,
        extensions=dict(extensions),
    ) as notify_resp:
        _raise_for_mcp_http_status(notify_resp.status_code, post_send_ambiguous=False)
    return session_headers


def _extract_mcp_tools_list(
    parsed: Mapping[str, object],
    *,
    expected_id: int,
    connector_slug: str,
) -> tuple[list[Mapping[str, object]], frozenset[str]]:
    """Extract and validate strict JSON-RPC 2.0 `tools/list` manifest (rejecting pagination)."""
    result_obj = parsed.get("result")
    if (
        parsed.get("jsonrpc") != "2.0"
        or parsed.get("id") != expected_id
        or parsed.get("error")
        or not isinstance(result_obj, Mapping)
    ):
        raise ConflictError(
            "mcp_manifest_invalid",
            f"MCP server '{connector_slug}' returned invalid JSON-RPC tools/list response.",
        )
    if result_obj.get("nextCursor") is not None:
        raise ConflictError(
            "mcp_manifest_paginated",
            f"MCP server '{connector_slug}' returned a paginated tools/list manifest.",
        )
    raw_tools = result_obj.get("tools")
    if not isinstance(raw_tools, list) or any(not isinstance(item, Mapping) for item in raw_tools):
        raise ConflictError(
            "mcp_manifest_invalid",
            f"MCP server '{connector_slug}' returned malformed tools/list manifest.",
        )
    if len(raw_tools) > _MAX_MANIFEST_TOOLS:
        raise PayloadTooLargeError(
            "mcp_manifest_too_large",
            f"MCP server '{connector_slug}' returned more than {_MAX_MANIFEST_TOOLS} tools.",
        )
    tools = [item for item in raw_tools if isinstance(item, Mapping)]
    names = frozenset(
        str(item["name"]).strip()
        for item in tools
        if isinstance(item.get("name"), str) and str(item["name"]).strip()
    )
    return tools, names


def _canonical_endpoint_key(url: str, *, config: RuntimeConfig) -> str:
    clean = url.strip()
    parsed = urlsplit(clean)
    if parsed.fragment:
        raise ValidationError("invalid_mcp_endpoint", "MCP endpoint URL must not have a fragment.")
    scheme, host, port, _ = validate_outbound_url_syntax(
        clean, config=config, allow_loopback_http=config.allow_plain_http_loopback_connectors
    )
    path = parsed.path or "/"
    return f"{scheme}://{host}:{port}{path}" + (f"?{parsed.query}" if parsed.query else "")


def _collect_browser_urls_recursive(node: object, *, out: list[str], depth: int = 0) -> None:
    if depth > 16:
        raise ValidationError("browser_args_too_deep", "Browser tool arguments exceed max depth.")
    if isinstance(node, Mapping):
        for k, v in node.items():
            if isinstance(v, str):
                trimmed = v.strip()
                if trimmed and (
                    str(k).strip().lower() in _URL_ARG_KEYS
                    or _STANDALONE_URL_RE.fullmatch(trimmed) is not None
                ):
                    out.append(trimmed)
            else:
                _collect_browser_urls_recursive(v, out=out, depth=depth + 1)
    elif isinstance(node, Sequence) and not isinstance(node, (str, bytes, bytearray)):
        for item in node:
            if isinstance(item, str):
                trimmed = item.strip()
                if _STANDALONE_URL_RE.fullmatch(trimmed) is not None:
                    out.append(trimmed)
            else:
                _collect_browser_urls_recursive(item, out=out, depth=depth + 1)


async def _resolve_outbound_url_async(
    url: str,
    *,
    config: RuntimeConfig,
    resolver: DnsResolver | None,
    allow_loopback_http: bool,
) -> PinnedEndpoint:
    if resolver is not None:
        return await asyncio.to_thread(
            validate_and_resolve_outbound_url,
            url,
            config=config,
            resolver=resolver,
            allow_loopback_http=allow_loopback_http,
        )
    return await asyncio.to_thread(
        validate_and_resolve_outbound_url,
        url,
        config=config,
        allow_loopback_http=allow_loopback_http,
    )


async def _dispatch_mcp_tool(
    *,
    config: RuntimeConfig,
    transport: httpx.AsyncBaseTransport | None,
    resolver: DnsResolver | None,
    connector: ConnectorRecord,
    tool_name: str,
    arguments: JsonObject,
    secret_headers: Mapping[str, str],
    deadline_monotonic: float | None = None,
) -> McpCallResult:
    clean_tool = _validate_tool_name(tool_name)
    endpoint = connector.config.get("endpoint")
    if not isinstance(endpoint, str) or not endpoint.strip():
        raise ValidationError("missing_mcp_endpoint", "MCP connector requires an endpoint URL.")
    _ = _extract_valid_pinned_sha(connector)
    dispatched_flag = [False]
    session_teardown_slot: list[tuple[str, dict[str, str], dict[str, object]]] = []
    timeout = httpx.Timeout(
        connect=config.gateway_connect_timeout_seconds,
        read=config.gateway_read_timeout_seconds,
        write=config.gateway_connect_timeout_seconds,
        pool=config.gateway_connect_timeout_seconds,
    )
    async with httpx.AsyncClient(
        timeout=timeout, follow_redirects=False, trust_env=False, transport=transport
    ) as client:
        try:
            rem = (
                max(0.0, deadline_monotonic - time.monotonic())
                if deadline_monotonic is not None
                else config.gateway_total_timeout_seconds
            )
            async with asyncio.timeout(rem):
                pinned = await _resolve_outbound_url_async(
                    endpoint,
                    config=config,
                    resolver=resolver,
                    allow_loopback_http=config.allow_plain_http_loopback_connectors,
                )
                ip_url, host_hdrs, extensions = build_pinned_ip_request(pinned)
                base_headers = sanitize_outbound_headers(
                    base_headers={
                        "Content-Type": "application/json",
                        "Accept": _MCP_ACCEPT_HEADER,
                    },
                    secret_headers=secret_headers,
                    host_headers=host_hdrs,
                )
                session_headers = await _initialize_mcp_session(
                    client,
                    ip_url=ip_url,
                    base_headers=base_headers,
                    extensions=extensions,
                    max_response_bytes=config.max_response_bytes,
                    session_teardown_slot=session_teardown_slot,
                )
                manifest_sha, tool_names = await _verify_live_manifest(
                    client,
                    config=config,
                    connector=connector,
                    ip_url=ip_url,
                    headers=session_headers,
                    extensions=extensions,
                )
                if clean_tool not in tool_names:
                    raise ValidationError(
                        "mcp_tool_not_in_manifest",
                        f"Tool '{clean_tool}' is not in pinned manifest for '{connector.slug}'.",
                    )
                dispatched_flag[0] = True
                raw_envelope, _ = await _post_jsonrpc_bounded(
                    client,
                    ip_url=ip_url,
                    headers=session_headers,
                    extensions=extensions,
                    rpc_body={
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "tools/call",
                        "params": {"name": clean_tool, "arguments": dict(arguments)},
                    },
                    expected_id=3,
                    max_response_bytes=config.max_response_bytes,
                    post_send_ambiguous=True,
                )
        except (httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
            raise ServiceUnavailableError(
                "gateway_connect_timeout",
                "MCP connection timed out before dispatch.",
                retryable=True,
            ) from exc
        except (httpx.TimeoutException, TimeoutError) as exc:
            raise ServiceUnavailableError(
                "gateway_timeout",
                f"MCP call exceeded deadline ({config.gateway_total_timeout_seconds}s).",
                retryable=not dispatched_flag[0],
            ) from exc
        finally:
            if session_teardown_slot:
                td_url, td_headers, td_ext = session_teardown_slot[0]
                with contextlib.suppress(httpx.HTTPError, OSError, TimeoutError):
                    async with (
                        asyncio.timeout(min(2.0, config.gateway_connect_timeout_seconds)),
                        client.stream("DELETE", td_url, headers=td_headers, extensions=td_ext),
                    ):
                        pass

    unwrapped_content, is_error, protocol_error = _unwrap_mcp_call_envelope(
        raw_envelope, expected_id=3, tool_name=clean_tool
    )
    return McpCallResult(
        tool_name=clean_tool,
        content=unwrapped_content,
        manifest_sha256=manifest_sha,
        is_error=is_error,
        protocol_error=protocol_error,
    )


async def _verify_live_manifest(
    client: httpx.AsyncClient,
    *,
    config: RuntimeConfig,
    connector: ConnectorRecord,
    ip_url: str,
    headers: Mapping[str, str],
    extensions: Mapping[str, object],
) -> tuple[str, frozenset[str]]:
    """Always verify live session `tools/list` against pinned `tool_manifest_sha256`."""
    _ = _extract_valid_pinned_sha(connector)
    list_resp, _ = await _post_jsonrpc_bounded(
        client,
        ip_url=ip_url,
        headers=headers,
        extensions=extensions,
        rpc_body={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        expected_id=2,
        max_response_bytes=min(config.max_response_bytes, _MAX_MANIFEST_RESPONSE_BYTES),
        post_send_ambiguous=False,
        json_limits=_MANIFEST_JSON_LIMITS,
    )
    live_tools, tool_names = _extract_mcp_tools_list(
        list_resp, expected_id=2, connector_slug=connector.slug
    )
    return verify_mcp_manifest_pin(connector, live_tools), tool_names


class McpConnectorDriver:
    """Zero-trust Streamable HTTP MCP driver enforcing handshake, live pin checks, & SSRF."""

    def __init__(
        self,
        *,
        config: RuntimeConfig,
        transport: httpx.AsyncBaseTransport | None = None,
        resolver: DnsResolver | None = None,
    ) -> None:
        """Initialize driver with operator-enforced timeouts, response caps, and DI hooks."""
        self._config = config
        self._transport = transport
        self._resolver = resolver

    async def invoke_tool(
        self,
        *,
        connector: ConnectorRecord,
        tool_name: str,
        arguments: JsonObject,
        secret_headers: Mapping[str, str],
    ) -> McpCallResult:
        """Initialize Streamable HTTP session, verify live manifest pin, and execute MCP tool."""
        if is_browser_mcp_connector(connector):
            raise AuthorizationError(
                "browser_driver_required",
                "Isolated Browser connectors must be invoked through IsolatedBrowserDriver.",
            )
        return await _dispatch_mcp_tool(
            config=self._config,
            transport=self._transport,
            resolver=self._resolver,
            connector=connector,
            tool_name=tool_name,
            arguments=arguments,
            secret_headers=secret_headers,
        )


class IsolatedBrowserDriver:
    """Zero-secret Isolated Browser MCP driver requiring verified fetch-boundary egress control."""

    def __init__(
        self,
        *,
        config: RuntimeConfig,
        transport: httpx.AsyncBaseTransport | None = None,
        resolver: DnsResolver | None = None,
        verified_egress_policies: Mapping[str, BrowserEgressPolicy] = {},
        egress_verifier: BrowserEgressVerifier | None = None,
    ) -> None:
        """Initialize browser driver; defaults fail closed unless host verifies runtime egress."""
        self._config = config
        self._transport = transport
        self._resolver = resolver
        self._verified_egress_policies: dict[str, BrowserEgressPolicy] = {
            _canonical_endpoint_key(ep, config=config): policy
            for ep, policy in verified_egress_policies.items()
        }
        self._egress_verifier = egress_verifier

    def assert_tool_allowed(self, tool_name: str) -> str:
        """Validate tool_name and fail closed on `browser_evaluate` and `browser_run_code`."""
        clean = _validate_tool_name(tool_name)
        if clean.lower() in _FORBIDDEN_BROWSER_TOOLS:
            raise AuthorizationError(
                "browser_js_execution_forbidden",
                f"Isolated Browser unconditionally denies '{clean}'.",
            )
        return clean

    async def _assert_runtime_egress_enforced(
        self,
        connector: ConnectorRecord,
        *,
        isolation_scope: IsolationScope,
        normalized_allowed_hosts: frozenset[str],
    ) -> None:
        """Fail closed unless browser runtime enforces SSRF + session host allowlist at fetch."""
        mode = connector.config.get("egress_isolation")
        if not isinstance(mode, str) or mode not in _VALID_BROWSER_EGRESS_MODES:
            raise AuthorizationError(
                "browser_egress_isolation_required",
                "Isolated Browser requires explicit connector egress_isolation "
                "('l3_l4_egress_filter' or 'ssrf_pinning_proxy').",
            )
        if isolation_scope != "workspace_blind" and not normalized_allowed_hosts:
            raise AuthorizationError(
                "browser_standard_allowlist_required",
                "Non-blind browser sessions require non-empty allowed_hosts enforced at fetch.",
            )
        endpoint = connector.config.get("endpoint")
        if not isinstance(endpoint, str) or not endpoint.strip():
            raise ValidationError("missing_mcp_endpoint", "MCP connector requires an endpoint URL.")
        canonical_ep = _canonical_endpoint_key(endpoint, config=self._config)
        if self._egress_verifier is not None:
            if not await self._egress_verifier(
                connector, canonical_ep, isolation_scope, normalized_allowed_hosts
            ):
                raise AuthorizationError(
                    "browser_egress_isolation_unverified",
                    "Browser runtime egress verifier rejected isolation or host allowlist.",
                )
            return
        policy = self._verified_egress_policies.get(canonical_ep)
        if policy is None:
            raise AuthorizationError(
                "browser_egress_isolation_unverified",
                "Isolated Browser endpoint is not bound to a host-verified L3/L4 egress filter "
                "or SSRF-pinning proxy enforcing redirects, subresources, and WebSockets.",
            )
        if isolation_scope != "workspace_blind" or normalized_allowed_hosts:
            enforced = policy.normalized_hosts()
            if enforced is None or not enforced or not enforced.issubset(normalized_allowed_hosts):
                raise AuthorizationError(
                    "browser_host_allowlist_unenforced",
                    "Browser runtime must enforce session allowed_hosts across all navigations, "
                    "redirects, subresources, and WebSockets.",
                )

    async def invoke_tool(
        self,
        *,
        connector: ConnectorRecord,
        tool_name: str,
        arguments: JsonObject,
        isolation_scope: IsolationScope = "workspace_blind",
        allowed_hosts: Collection[str] = (),
    ) -> McpCallResult:
        """Dispatch a zero-secret browser call under one shared deadline & fetch-boundary policy."""
        if not is_browser_mcp_connector(connector):
            raise AuthorizationError(
                "browser_connector_required",
                f"Connector '{connector.slug}' is not marked as an Isolated Browser MCP.",
            )
        clean_tool = self.assert_tool_allowed(tool_name)
        normalized_allowed = frozenset(h.strip().lower() for h in allowed_hosts if h.strip())
        deadline = time.monotonic() + self._config.gateway_total_timeout_seconds
        try:
            async with asyncio.timeout(self._config.gateway_total_timeout_seconds):
                await self._assert_runtime_egress_enforced(
                    connector,
                    isolation_scope=isolation_scope,
                    normalized_allowed_hosts=normalized_allowed,
                )
                urls_to_check: list[str] = []
                _collect_browser_urls_recursive(arguments, out=urls_to_check)
                for dest_url in dict.fromkeys(urls_to_check):
                    pinned = await _resolve_outbound_url_async(
                        dest_url,
                        config=self._config,
                        resolver=self._resolver,
                        allow_loopback_http=False,
                    )
                    if normalized_allowed and pinned.host.lower() not in normalized_allowed:
                        raise AuthorizationError(
                            "browser_host_not_allowed",
                            f"Browser URL host '{pinned.host}' is outside session allowed_hosts.",
                        )
        except TimeoutError as exc:
            raise ServiceUnavailableError(
                "gateway_timeout",
                f"Browser pre-dispatch exceeded {self._config.gateway_total_timeout_seconds}s.",
                retryable=True,
            ) from exc
        if deadline - time.monotonic() <= 0:
            raise ServiceUnavailableError(
                "gateway_timeout",
                f"Browser call exceeded deadline ({self._config.gateway_total_timeout_seconds}s).",
                retryable=True,
            )
        return await _dispatch_mcp_tool(
            config=self._config,
            transport=self._transport,
            resolver=self._resolver,
            connector=connector,
            tool_name=clean_tool,
            arguments=arguments,
            secret_headers={},
            deadline_monotonic=deadline,
        )
