"""Official `mcp` Python SDK Streamable HTTP client with SSRF pin & Rug-Pull hash defense."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

import mcp
from mcp.client.streamable_http import streamable_http_client

from sourdough.domain.errors import (
    ExternalGatewayError,
    ForbiddenError,
    SourdoughError,
    ValidationError,
)
from sourdough.domain.policy import compute_mcp_tools_sha256, sanitize_tool_description
from sourdough.platform.egress.http_client import build_auth_headers
from sourdough.platform.egress.ssrf import SsrfPolicy, build_pinned_async_client

if TYPE_CHECKING:
    from collections.abc import Mapping

    from sourdough.domain.types import ConnectorRecord
    from sourdough.platform.secrets import SecretScrubber

MAX_MCP_TOOLS: Final[int] = 256
MAX_MCP_TOOL_PAGES: Final[int] = 32
MAX_MCP_SCHEMA_BYTES: Final[int] = 256 * 1024
DEFAULT_MCP_TIMEOUT_SECONDS: Final[float] = 20.0
DEFAULT_MCP_CALL_TIMEOUT_SECONDS: Final[float] = 90.0
_DESCRIPTIVE_SCHEMA_KEYS: Final[frozenset[str]] = frozenset({"description", "title", "$comment"})


class McpRugPullError(ForbiddenError):
    """Raised fail-closed when upstream MCP tool definitions drift from `pinned_tools_sha256`."""

    def __init__(self, connector_slug: str, expected_sha: str, observed_sha: str) -> None:
        """Record expected vs observed MCP tool definition fingerprints."""
        super().__init__(
            "mcp_tool_pin_mismatch",
            f"MCP connector {connector_slug!r} tool definitions mutated (rug-pull blocked).",
            detail={
                "connector_slug": connector_slug,
                "expected_sha256": expected_sha,
                "observed_sha256": observed_sha,
            },
        )


@dataclass(frozen=True, slots=True)
class DiscoveredMcpTool:
    """Sanitized, allowlist-filtered external MCP tool descriptor."""

    name: str
    description: str
    input_schema: dict[str, object]


@dataclass(frozen=True, slots=True)
class McpDiscoveryResult:
    """Bounded MCP `tools/list` result with canonical cryptographic fingerprint."""

    tools: tuple[DiscoveredMcpTool, ...]
    tools_sha256: str


def _sanitize_schema_value(
    value: object,
    scrubber: SecretScrubber,
    *,
    depth: int = 0,
    descriptive: bool = False,
) -> object:
    if depth > 20:
        raise ValidationError("mcp_schema_too_deep", "MCP tool schema nesting exceeds limit.")
    if isinstance(value, str):
        scrubbed = scrubber.scrub_text(value)
        return sanitize_tool_description(scrubbed) if descriptive else scrubbed
    if isinstance(value, list):
        return [
            _sanitize_schema_value(item, scrubber, depth=depth + 1, descriptive=descriptive)
            for item in value
        ]
    if isinstance(value, dict):
        return {
            scrubber.scrub_text(str(k)): _sanitize_schema_value(
                v,
                scrubber,
                depth=depth + 1,
                descriptive=(str(k) in _DESCRIPTIVE_SCHEMA_KEYS),
            )
            for k, v in value.items()
        }
    return value


def _filter_and_sanitize_tools(
    connector: ConnectorRecord,
    raw_tools: list[mcp.types.Tool],
    scrubber: SecretScrubber,
) -> McpDiscoveryResult:
    if len(raw_tools) > MAX_MCP_TOOLS:
        raise ValidationError(
            "mcp_too_many_tools",
            f"MCP connector {connector.slug!r} returned {len(raw_tools)} tools "
            f"(max {MAX_MCP_TOOLS}).",
        )
    allowed_set = set(connector.allowed_tools)
    allow_all = "*" in allowed_set
    descriptors: list[DiscoveredMcpTool] = []
    hash_inputs: list[dict[str, object]] = []
    total_bytes = 0

    for tool in raw_tools:
        if not allowed_set or (not allow_all and tool.name not in allowed_set):
            continue
        raw_schema = dict(tool.inputSchema) if isinstance(tool.inputSchema, dict) else {}
        schema_str = json.dumps(raw_schema, sort_keys=True)
        total_bytes += len(schema_str.encode("utf-8"))
        if total_bytes > MAX_MCP_SCHEMA_BYTES:
            raise ValidationError(
                "mcp_schema_limit_exceeded",
                f"MCP connector {connector.slug!r} schemas exceed {MAX_MCP_SCHEMA_BYTES} bytes.",
            )
        clean_desc = sanitize_tool_description(scrubber.scrub_text(tool.description or ""))
        clean_schema_obj = _sanitize_schema_value(raw_schema, scrubber)
        clean_schema = dict(clean_schema_obj) if isinstance(clean_schema_obj, dict) else {}
        descriptors.append(
            DiscoveredMcpTool(
                name=tool.name,
                description=clean_desc,
                input_schema=clean_schema,
            )
        )
        hash_inputs.append(
            {
                "name": tool.name,
                "description": tool.description or "",
                "inputSchema": raw_schema,
            }
        )

    observed_sha = compute_mcp_tools_sha256(hash_inputs)
    if connector.pinned_tools_sha256 and observed_sha != connector.pinned_tools_sha256:
        raise McpRugPullError(connector.slug, connector.pinned_tools_sha256, observed_sha)
    return McpDiscoveryResult(tools=tuple(descriptors), tools_sha256=observed_sha)


def _unwrap_deterministic_error(exc: BaseException) -> SourdoughError | None:
    if isinstance(exc, (McpRugPullError, ForbiddenError, ValidationError)):
        return exc
    if isinstance(exc, BaseExceptionGroup):
        for sub in exc.exceptions:
            found = _unwrap_deterministic_error(sub)
            if found is not None:
                return found
    return None


async def _list_all_tools_bounded(
    session: mcp.ClientSession, *, connector_slug: str
) -> list[mcp.types.Tool]:
    """Collect paginated MCP `tools/list` results with strict page, cycle, and tool count caps."""
    collected: list[mcp.types.Tool] = []
    seen_cursors: set[str] = set()
    cursor: str | None = None
    for _ in range(MAX_MCP_TOOL_PAGES):
        listed = (
            await session.list_tools(cursor=cursor)
            if cursor is not None
            else await session.list_tools()
        )
        collected.extend(listed.tools)
        if len(collected) > MAX_MCP_TOOLS:
            raise ValidationError(
                "mcp_too_many_tools",
                f"MCP connector {connector_slug!r} returned more than {MAX_MCP_TOOLS} tools.",
            )
        next_cursor = listed.nextCursor
        if not next_cursor:
            return collected
        if next_cursor in seen_cursors:
            raise ValidationError(
                "mcp_pagination_loop",
                f"MCP connector {connector_slug!r} repeated pagination cursor {next_cursor!r}.",
            )
        seen_cursors.add(next_cursor)
        cursor = next_cursor
    raise ValidationError(
        "mcp_too_many_tool_pages",
        f"MCP connector {connector_slug!r} exceeded {MAX_MCP_TOOL_PAGES} tools/list pages.",
    )


async def discover_mcp_tools(
    connector: ConnectorRecord,
    *,
    secret_plaintext: str | None,
    ssrf_policy: SsrfPolicy,
    scrubber: SecretScrubber,
    timeout_seconds: float = DEFAULT_MCP_TIMEOUT_SECONDS,
) -> McpDiscoveryResult:
    """Discover external MCP tools over official `mcp` SDK pinned by `PinnedSsrfTransport`."""
    headers = build_auth_headers(connector.auth_injection_json, secret_plaintext)
    async with build_pinned_async_client(
        allowed_hosts=connector.allowed_hosts,
        policy=ssrf_policy,
        timeout_seconds=timeout_seconds,
        headers=headers,
    ) as http_client:
        try:
            async with (
                streamable_http_client(
                    connector.base_url,
                    http_client=http_client,
                ) as (read_stream, write_stream, _get_session_id),
                mcp.ClientSession(read_stream, write_stream) as session,
            ):
                await session.initialize()
                raw_tools = await _list_all_tools_bounded(session, connector_slug=connector.slug)
        except Exception as exc:
            det = _unwrap_deterministic_error(exc)
            if det is not None:
                raise det from exc
            raise ExternalGatewayError(
                "mcp_discovery_failed",
                scrubber.scrub_text(f"MCP discovery failed for {connector.slug!r}: {exc}"),
            ) from exc
    return _filter_and_sanitize_tools(connector, raw_tools, scrubber)


async def call_mcp_tool(
    connector: ConnectorRecord,
    *,
    tool_name: str,
    arguments: Mapping[str, object],
    secret_plaintext: str | None,
    ssrf_policy: SsrfPolicy,
    scrubber: SecretScrubber,
    timeout_seconds: float = DEFAULT_MCP_CALL_TIMEOUT_SECONDS,
) -> dict[str, object]:
    """Invoke one allowlisted, pin-verified external MCP tool via official `mcp` ClientSession."""
    allowed_set = set(connector.allowed_tools)
    if not allowed_set or ("*" not in allowed_set and tool_name not in allowed_set):
        raise ForbiddenError(
            "mcp_tool_not_allowed",
            f"MCP tool {tool_name!r} not in connector {connector.slug!r} allowlist.",
        )
    headers = build_auth_headers(connector.auth_injection_json, secret_plaintext)
    async with build_pinned_async_client(
        allowed_hosts=connector.allowed_hosts,
        policy=ssrf_policy,
        timeout_seconds=timeout_seconds,
        connect_timeout_seconds=DEFAULT_MCP_TIMEOUT_SECONDS,
        headers=headers,
    ) as http_client:
        try:
            async with (
                asyncio.timeout(timeout_seconds),
                streamable_http_client(
                    connector.base_url,
                    http_client=http_client,
                ) as (read_stream, write_stream, _get_session_id),
                mcp.ClientSession(read_stream, write_stream) as session,
            ):
                await session.initialize()
                if connector.pinned_tools_sha256:
                    raw_tools = await _list_all_tools_bounded(
                        session, connector_slug=connector.slug
                    )
                    _filter_and_sanitize_tools(connector, raw_tools, scrubber)
                result = await session.call_tool(tool_name, arguments=dict(arguments))
        except Exception as exc:
            det = _unwrap_deterministic_error(exc)
            if det is not None:
                raise det from exc
            raise ExternalGatewayError(
                "mcp_call_failed",
                scrubber.scrub_text(f"MCP call {connector.slug!r}/{tool_name} failed: {exc}"),
            ) from exc
    blocks = [scrubber.scrub_text(getattr(item, "text", str(item))) for item in result.content]
    return {"is_error": bool(result.isError), "content": blocks}
