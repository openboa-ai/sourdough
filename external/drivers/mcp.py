"""L6 Streamable HTTP MCP & zero-secret Isolated Browser connector protocol drivers."""

from __future__ import annotations

import asyncio
import codecs
import contextlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

import httpx

from external.drivers.http_connector import (
    build_pinned_ip_request,
    read_bounded_http_body,
    sanitize_outbound_headers,
)
from sourdough.foundation.errors import (
    AuthenticationError,
    AuthorizationError,
    ConflictError,
    NotFoundError,
    ServiceUnavailableError,
    ValidationError,
)
from sourdough.security.gateway import (
    ConnectorRecord,
    DnsResolver,
    is_browser_mcp_connector,
    validate_and_resolve_outbound_url,
    verify_mcp_manifest_pin,
)

if TYPE_CHECKING:
    from sourdough.foundation.config import RuntimeConfig
    from sourdough.foundation.types import JsonObject

_FORBIDDEN_BROWSER_TOOLS: frozenset[str] = frozenset({"browser_evaluate", "browser_run_code"})
_HEX64_RE = re.compile(r"^[0-9a-f]{64}\Z")
_STANDALONE_URL_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.\-]*://\S+\Z")
_URL_ARG_KEYS: frozenset[str] = frozenset(
    {"url", "uri", "href", "target_url", "destination", "destination_url", "goto", "link"}
)
_DEFAULT_MCP_PROTOCOL_VERSION = "2025-03-26"
_MCP_ACCEPT_HEADER = "application/json, text/event-stream"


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
    if not isinstance(raw, str):
        raise ConflictError(
            "mcp_manifest_unpinned",
            f"MCP connector '{connector.slug}' has no valid pinned tool_manifest_sha256.",
        )
    clean = raw.strip().lower()
    if _HEX64_RE.fullmatch(clean) is None:
        raise ConflictError(
            "mcp_manifest_unpinned",
            f"MCP connector '{connector.slug}' has invalid tool_manifest_sha256 format.",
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
        # Post-send ambiguous tool execution NEVER advertises blind retryability!
        can_retry = (not post_send_ambiguous) and (status_code in {408, 429} or status_code >= 500)
        raise ServiceUnavailableError(
            "mcp_upstream_error",
            f"MCP server returned HTTP {status_code}.",
            retryable=can_retry,
        )
    raise ValidationError(
        "mcp_bad_request", f"MCP server rejected request with HTTP {status_code}."
    )


def _decode_json_object(raw: bytes, *, retryable: bool) -> dict[str, object]:
    try:
        parsed = json.loads(raw.decode("utf-8"), parse_constant=_reject_non_finite_json)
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


def _decode_sse_jsonrpc(
    raw: bytes,
    *,
    expected_id: int,
    retryable: bool,
) -> dict[str, object]:
    """Extract the matching JSON-RPC 2.0 response object from a bounded `text/event-stream` body."""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ServiceUnavailableError(
            "mcp_invalid_sse",
            "MCP server returned non-UTF-8 SSE stream.",
            retryable=retryable,
        ) from exc

    data_lines: list[str] = []
    matched: dict[str, object] | None = None
    for line in [*text.splitlines(), ""]:
        if line == "":
            if not data_lines:
                continue
            payload_str = "\n".join(data_lines).strip()
            data_lines.clear()
            if not payload_str or payload_str == "[DONE]":
                continue
            obj = _decode_json_object(payload_str.encode("utf-8"), retryable=retryable)
            if obj.get("jsonrpc") == "2.0" and obj.get("id") == expected_id:
                matched = obj
                break
        elif line.startswith("data:"):
            data_lines.append(line[5:].lstrip(" "))
    if matched is None:
        raise ServiceUnavailableError(
            "mcp_sse_missing_response",
            f"MCP SSE stream ended without a JSON-RPC response for id={expected_id}.",
            retryable=retryable,
        )
    return matched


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
    if not isinstance(result_obj, Mapping):
        raise ServiceUnavailableError(
            "mcp_ambiguous_response",
            f"MCP response for '{tool_name}' omitted result object.",
            retryable=False,
        )
    raw_content = result_obj.get("content")
    if not isinstance(raw_content, list) or any(
        not isinstance(item, Mapping)
        or not isinstance(item.get("type"), str)
        or not str(item["type"]).strip()
        for item in raw_content
    ):
        raise ServiceUnavailableError(
            "mcp_ambiguous_response",
            f"MCP response for '{tool_name}' contained missing or malformed content blocks.",
            retryable=False,
        )
    raw_is_error = result_obj.get("isError", False)
    if not isinstance(raw_is_error, bool):
        raise ServiceUnavailableError(
            "mcp_ambiguous_response",
            f"MCP response for '{tool_name}' contained non-boolean isError field.",
            retryable=False,
        )
    unwrapped = {str(k): v for k, v in result_obj.items()}
    return unwrapped, raw_is_error, None


def _try_parse_sse_event(
    data_lines: list[str],
    *,
    expected_id: int,
    retryable: bool,
) -> dict[str, object] | None:
    if not data_lines:
        return None
    payload_str = "\n".join(data_lines).strip()
    data_lines.clear()
    if not payload_str or payload_str == "[DONE]":
        return None
    obj = _decode_json_object(payload_str.encode("utf-8"), retryable=retryable)
    if obj.get("jsonrpc") == "2.0" and obj.get("id") == expected_id:
        return obj
    return None


def _drain_sse_line_buffer(
    line_buf: str,
    data_lines: list[str],
    *,
    expected_id: int,
    retryable: bool,
) -> tuple[str, dict[str, object] | None]:
    while "\n" in line_buf:
        raw_line, line_buf = line_buf.split("\n", 1)
        line = raw_line.rstrip("\r")
        if line == "":
            found = _try_parse_sse_event(data_lines, expected_id=expected_id, retryable=retryable)
            if found is not None:
                return line_buf, found
        elif line.startswith("data:"):
            data_lines.append(line[5:].lstrip(" "))
    return line_buf, None


async def _read_sse_jsonrpc_incremental(
    resp: httpx.Response,
    *,
    expected_id: int,
    max_response_bytes: int,
    retryable: bool,
) -> dict[str, object]:
    """Incrementally read SSE events and stop immediately once `expected_id` arrives."""
    if resp.is_stream_consumed:
        raw_buf = resp.content
        if len(raw_buf) > max_response_bytes:
            raise ServiceUnavailableError(
                "mcp_response_too_large",
                f"MCP SSE response exceeded {max_response_bytes} bytes.",
                retryable=retryable,
            )
        return _decode_sse_jsonrpc(raw_buf, expected_id=expected_id, retryable=retryable)

    total_bytes = 0
    line_buf = ""
    data_lines: list[str] = []
    decoder = codecs.getincrementaldecoder("utf-8")()
    try:
        async for raw_chunk in resp.aiter_bytes():
            total_bytes += len(raw_chunk)
            if total_bytes > max_response_bytes:
                raise ServiceUnavailableError(
                    "mcp_response_too_large",
                    f"MCP SSE response exceeded {max_response_bytes} bytes.",
                    retryable=retryable,
                )
            line_buf += decoder.decode(raw_chunk, final=False)
            line_buf, found = _drain_sse_line_buffer(
                line_buf, data_lines, expected_id=expected_id, retryable=retryable
            )
            if found is not None:
                return found
        line_buf += decoder.decode(b"", final=True)
    except (httpx.DecodingError, UnicodeDecodeError) as exc:
        raise ServiceUnavailableError(
            "mcp_invalid_sse",
            "MCP SSE stream failed decoding.",
            retryable=retryable,
        ) from exc

    if line_buf.startswith("data:"):
        data_lines.append(line_buf[5:].lstrip(" "))
    tail_found = _try_parse_sse_event(data_lines, expected_id=expected_id, retryable=retryable)
    if tail_found is not None:
        return tail_found
    raise ServiceUnavailableError(
        "mcp_sse_missing_response",
        f"MCP SSE stream ended without a JSON-RPC response for id={expected_id}.",
        retryable=retryable,
    )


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
) -> tuple[dict[str, object], httpx.Headers]:
    """Stream one MCP JSON-RPC POST supporting both `application/json` & incremental SSE."""
    retryable = not post_send_ambiguous
    async with client.stream(
        "POST",
        ip_url,
        json=dict(rpc_body),
        headers=dict(headers),
        extensions=dict(extensions),
    ) as resp:
        _raise_for_mcp_http_status(resp.status_code, post_send_ambiguous=post_send_ambiguous)
        resp_headers = resp.headers
        ct_base = (
            resp_headers.get("content-type", "application/json").split(";", 1)[0].strip().lower()
        )
        if ct_base == "text/event-stream":
            try:
                parsed_sse = await _read_sse_jsonrpc_incremental(
                    resp,
                    expected_id=expected_id,
                    max_response_bytes=max_response_bytes,
                    retryable=retryable,
                )
            except ServiceUnavailableError as exc:
                if post_send_ambiguous and exc.retryable:
                    raise ServiceUnavailableError(exc.code, exc.message, retryable=False) from exc
                raise
            return parsed_sse, resp_headers
        if ct_base != "application/json":
            raise ServiceUnavailableError(
                "mcp_unsupported_media_type",
                f"MCP server returned unsupported content-type '{ct_base}'.",
                retryable=retryable,
            )
        try:
            raw = await read_bounded_http_body(
                resp,
                max_response_bytes=max_response_bytes,
                error_code="mcp_response_too_large",
            )
        except ServiceUnavailableError as exc:
            if post_send_ambiguous and exc.retryable:
                raise ServiceUnavailableError(exc.code, exc.message, retryable=False) from exc
            raise
    if not raw:
        raise ServiceUnavailableError(
            "mcp_empty_response",
            "MCP server returned an empty JSON-RPC response body.",
            retryable=retryable,
        )
    return _decode_json_object(raw, retryable=retryable), resp_headers


async def _initialize_mcp_session(
    client: httpx.AsyncClient,
    *,
    ip_url: str,
    base_headers: Mapping[str, str],
    extensions: Mapping[str, object],
    max_response_bytes: int,
) -> tuple[dict[str, str], str | None]:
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
        clean_sid = session_id.strip()
        session_headers["Mcp-Session-Id"] = clean_sid
    else:
        clean_sid = None

    async with client.stream(
        "POST",
        ip_url,
        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
        headers=session_headers,
        extensions=dict(extensions),
    ) as notify_resp:
        _raise_for_mcp_http_status(notify_resp.status_code, post_send_ambiguous=False)
    return session_headers, clean_sid


def _extract_mcp_tools_list(
    parsed: Mapping[str, object],
    *,
    expected_id: int,
    connector_slug: str,
) -> tuple[list[Mapping[str, object]], frozenset[str]]:
    """Extract and validate strict JSON-RPC 2.0 `tools/list` manifest (rejecting pagination)."""
    if parsed.get("jsonrpc") != "2.0" or parsed.get("id") != expected_id or parsed.get("error"):
        raise ConflictError(
            "mcp_manifest_invalid",
            f"MCP server '{connector_slug}' returned invalid JSON-RPC tools/list response.",
        )
    result_obj = parsed.get("result")
    if not isinstance(result_obj, Mapping):
        raise ConflictError(
            "mcp_manifest_invalid",
            f"MCP server '{connector_slug}' omitted tools/list result object.",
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
    tools = [item for item in raw_tools if isinstance(item, Mapping)]
    names = frozenset(
        str(item["name"]).strip()
        for item in tools
        if isinstance(item.get("name"), str) and str(item["name"]).strip()
    )
    return tools, names


def _collect_browser_urls_recursive(node: object, *, out: list[str], depth: int = 0) -> None:
    if depth > 16:
        raise ValidationError("browser_args_too_deep", "Browser tool arguments exceed max depth.")
    if isinstance(node, Mapping):
        for k, v in node.items():
            key_low = str(k).strip().lower()
            if isinstance(v, str):
                trimmed = v.strip()
                if trimmed and (
                    key_low in _URL_ARG_KEYS or _STANDALONE_URL_RE.fullmatch(trimmed) is not None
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

    async def _verify_live_manifest(
        self,
        client: httpx.AsyncClient,
        *,
        connector: ConnectorRecord,
        ip_url: str,
        headers: Mapping[str, str],
        extensions: Mapping[str, object],
        live_tools_manifest: Sequence[Mapping[str, object]] | None,
    ) -> tuple[str, frozenset[str]]:
        """Verify live MCP `tools/list` matches pinned `tool_manifest_sha256` on every call."""
        if live_tools_manifest is not None:
            verified = verify_mcp_manifest_pin(connector, live_tools_manifest)
            names = frozenset(
                str(item["name"]).strip()
                for item in live_tools_manifest
                if isinstance(item.get("name"), str) and str(item["name"]).strip()
            )
            return verified, names

        _ = _extract_valid_pinned_sha(connector)
        list_resp, _ = await _post_jsonrpc_bounded(
            client,
            ip_url=ip_url,
            headers=headers,
            extensions=extensions,
            rpc_body={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            expected_id=2,
            max_response_bytes=self._config.max_response_bytes,
            post_send_ambiguous=False,
        )
        live_tools, tool_names = _extract_mcp_tools_list(
            list_resp,
            expected_id=2,
            connector_slug=connector.slug,
        )
        return verify_mcp_manifest_pin(connector, live_tools), tool_names

    async def _run_mcp_session_call(
        self,
        client: httpx.AsyncClient,
        *,
        connector: ConnectorRecord,
        clean_tool: str,
        arguments: JsonObject,
        ip_url: str,
        base_headers: Mapping[str, str],
        extensions: Mapping[str, object],
        live_tools_manifest: Sequence[Mapping[str, object]] | None,
        dispatched_flag: list[bool],
        session_teardown_slot: list[tuple[str, dict[str, str], dict[str, object]]],
    ) -> tuple[dict[str, object], str]:
        session_headers, session_id = await _initialize_mcp_session(
            client,
            ip_url=ip_url,
            base_headers=base_headers,
            extensions=extensions,
            max_response_bytes=self._config.max_response_bytes,
        )
        if session_id is not None:
            session_teardown_slot.append((ip_url, dict(session_headers), dict(extensions)))
        manifest_sha, tool_names = await self._verify_live_manifest(
            client,
            connector=connector,
            ip_url=ip_url,
            headers=session_headers,
            extensions=extensions,
            live_tools_manifest=live_tools_manifest,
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
            max_response_bytes=self._config.max_response_bytes,
            post_send_ambiguous=True,
        )
        return raw_envelope, manifest_sha

    async def invoke_tool(
        self,
        *,
        connector: ConnectorRecord,
        tool_name: str,
        arguments: JsonObject,
        secret_headers: Mapping[str, str],
        live_tools_manifest: Sequence[Mapping[str, object]] | None = None,
    ) -> McpCallResult:
        """Initialize Streamable HTTP session, verify live manifest pin, and execute MCP tool."""
        clean_tool = _validate_tool_name(tool_name)
        endpoint = connector.config.get("endpoint")
        if not isinstance(endpoint, str) or not endpoint.strip():
            raise ValidationError("missing_mcp_endpoint", "MCP connector requires an endpoint URL.")
        if live_tools_manifest is None:
            _ = _extract_valid_pinned_sha(connector)
        dispatched_flag = [False]
        session_teardown_slot: list[tuple[str, dict[str, str], dict[str, object]]] = []
        timeout = httpx.Timeout(
            connect=self._config.gateway_connect_timeout_seconds,
            read=self._config.gateway_read_timeout_seconds,
            write=self._config.gateway_connect_timeout_seconds,
            pool=self._config.gateway_connect_timeout_seconds,
        )
        async with httpx.AsyncClient(
            timeout=timeout,
            follow_redirects=False,
            trust_env=False,
            transport=self._transport,
        ) as client:
            try:
                async with asyncio.timeout(self._config.gateway_total_timeout_seconds):
                    if self._resolver is not None:
                        pinned = await asyncio.to_thread(
                            validate_and_resolve_outbound_url,
                            endpoint,
                            config=self._config,
                            resolver=self._resolver,
                            allow_loopback_http=self._config.allow_plain_http_loopback_connectors,
                        )
                    else:
                        pinned = await asyncio.to_thread(
                            validate_and_resolve_outbound_url,
                            endpoint,
                            config=self._config,
                            allow_loopback_http=self._config.allow_plain_http_loopback_connectors,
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
                    raw_envelope, manifest_sha = await self._run_mcp_session_call(
                        client,
                        connector=connector,
                        clean_tool=clean_tool,
                        arguments=arguments,
                        ip_url=ip_url,
                        base_headers=base_headers,
                        extensions=extensions,
                        live_tools_manifest=live_tools_manifest,
                        dispatched_flag=dispatched_flag,
                        session_teardown_slot=session_teardown_slot,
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
                    f"MCP call exceeded deadline ({self._config.gateway_total_timeout_seconds}s).",
                    retryable=not dispatched_flag[0],
                ) from exc
            finally:
                # Best-effort DELETE runs OUTSIDE outer total timeout so completed results survive!
                if session_teardown_slot:
                    td_url, td_headers, td_ext = session_teardown_slot[0]
                    with contextlib.suppress(httpx.HTTPError, OSError, TimeoutError):
                        async with asyncio.timeout(
                            min(2.0, self._config.gateway_connect_timeout_seconds)
                        ):
                            await client.delete(td_url, headers=td_headers, extensions=td_ext)

        unwrapped_content, is_error, protocol_error = _unwrap_mcp_call_envelope(
            raw_envelope,
            expected_id=3,
            tool_name=clean_tool,
        )
        return McpCallResult(
            tool_name=clean_tool,
            content=unwrapped_content,
            manifest_sha256=manifest_sha,
            is_error=is_error,
            protocol_error=protocol_error,
        )


class IsolatedBrowserDriver:
    """Zero-secret Isolated Browser MCP driver unconditionally denying arbitrary JS execution."""

    def __init__(
        self,
        *,
        config: RuntimeConfig,
        transport: httpx.AsyncBaseTransport | None = None,
        resolver: DnsResolver | None = None,
    ) -> None:
        """Initialize isolated browser MCP wrapper."""
        self._config = config
        self._resolver = resolver
        self._mcp = McpConnectorDriver(
            config=config,
            transport=transport,
            resolver=resolver,
        )

    def assert_tool_allowed(self, tool_name: str) -> str:
        """Validate tool_name and fail closed on `browser_evaluate` and `browser_run_code`."""
        clean = _validate_tool_name(tool_name)
        if clean.lower() in _FORBIDDEN_BROWSER_TOOLS:
            raise AuthorizationError(
                "browser_js_execution_forbidden",
                f"Isolated Browser unconditionally denies '{clean}'.",
            )
        return clean

    async def invoke_tool(
        self,
        *,
        connector: ConnectorRecord,
        tool_name: str,
        arguments: JsonObject,
        live_tools_manifest: Sequence[Mapping[str, object]] | None = None,
    ) -> McpCallResult:
        """Dispatch a read-only browser navigation/DOM action with zero injected secrets."""
        if not is_browser_mcp_connector(connector):
            raise AuthorizationError(
                "browser_connector_required",
                f"Connector '{connector.slug}' is not marked as an Isolated Browser MCP.",
            )
        clean_tool = self.assert_tool_allowed(tool_name)
        urls_to_check: list[str] = []
        _collect_browser_urls_recursive(arguments, out=urls_to_check)
        try:
            async with asyncio.timeout(self._config.gateway_total_timeout_seconds):
                for dest_url in dict.fromkeys(urls_to_check):
                    if self._resolver is not None:
                        await asyncio.to_thread(
                            validate_and_resolve_outbound_url,
                            dest_url,
                            config=self._config,
                            resolver=self._resolver,
                            allow_loopback_http=False,
                        )
                    else:
                        await asyncio.to_thread(
                            validate_and_resolve_outbound_url,
                            dest_url,
                            config=self._config,
                            allow_loopback_http=False,
                        )
        except TimeoutError as exc:
            raise ServiceUnavailableError(
                "gateway_timeout",
                f"Browser URL validation exceeded {self._config.gateway_total_timeout_seconds}s.",
                retryable=True,
            ) from exc
        return await self._mcp.invoke_tool(
            connector=connector,
            tool_name=clean_tool,
            arguments=arguments,
            secret_headers={},
            live_tools_manifest=live_tools_manifest,
        )
