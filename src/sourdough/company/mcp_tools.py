"""L2 Streamable HTTP JSON-RPC 2.0 `/mcp` server powered by official `mcp.types` + Pydantic v2."""

from __future__ import annotations

import collections
import hashlib
import hmac
import json
import re
import secrets
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta
from types import MappingProxyType
from typing import TYPE_CHECKING, Final, Literal

import mcp.types as mtypes
from pydantic import Field, field_validator
from pydantic import ValidationError as PydanticValidationError

from sourdough.company.session_ops import MODE_TOOLS
from sourdough.company.tasks import parse_stored_owned_paths, spawn_child_task
from sourdough.company.triggers import create_trigger
from sourdough.company.validators import (
    HEX_40_RE,
    NonNegInt,
    StrictModel,
    TaskPriority,
    TriggerTaskTemplate,
    parse_agent_allowed_connectors,
    parse_finite_json,
    policy_from_mapping,
    require_non_blank,
    require_running_worker_tx,
    scrub_json_value,
    strip_if_str,
)
from sourdough.domain.clock import parse_utc
from sourdough.domain.errors import (
    AuthError,
    ForbiddenError,
    NotFoundError,
    SourdoughError,
    ValidationError,
    format_pydantic_errors,
)
from sourdough.domain.ids import SLUG_PATTERN, canonical_json_sha256
from sourdough.domain.types import FindingSeverity, TaskMode, TriggerKind

if TYPE_CHECKING:
    import pathlib
    from collections.abc import Mapping

    from sourdough.company.company import CompanyService
    from sourdough.company.merge_gate import MergeGate
    from sourdough.company.outbound import OutboundExecutor
    from sourdough.company.proposals import ProposalService
    from sourdough.platform.db import ReadSqlTx

_MCP_PROTOCOL_VERSION: Final[str] = "2025-03-26"
_MAX_MCP_BODY_BYTES: Final[int] = 4 * 1024 * 1024
_HEX_64_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}\Z")
_TOOL_FORBIDDEN_CODE: Final[int] = -32003
_EXT_TOOL_PREFIX: Final[str] = "ext__"
_EXT_CALL_ID_PARAM: Final[str] = "_sourdough_call_id"
_UPSTREAM_TOOL_NAME_RE: Final[re.Pattern[str]] = re.compile(r"^[^\x00-\x20\x7f]{1,128}\Z")
_EXT_TOOL_CACHE_TTL: Final[timedelta] = timedelta(seconds=60)
_MAX_EXT_TOOL_CACHE_ENTRIES: Final[int] = 64


class _SubmitArgs(StrictModel):
    summary: str
    expected_update_seq: NonNegInt

    @field_validator("summary")
    @classmethod
    def _v_summary(cls, v: str) -> str:
        return require_non_blank(v)


class _ExternalCallArgs(StrictModel):
    connector_slug: str
    client_call_id: str
    method: str | None = None
    path: str | None = None
    tool_name: str | None = None
    body: object = None
    arguments: dict[str, object] | None = None
    claimed_amount_micros: NonNegInt | None = None

    @field_validator("connector_slug", "client_call_id")
    @classmethod
    def _v_req(cls, v: str) -> str:
        return require_non_blank(v)

    @field_validator("method", "path")
    @classmethod
    def _v_opt_non_blank(cls, v: str | None) -> str | None:
        return require_non_blank(v) if v is not None else None


class _RequestDecisionArgs(StrictModel):
    title: str
    summary: str
    options: list[str] = Field(default_factory=list)
    dedup_key: str | None = None

    @field_validator("title", "summary")
    @classmethod
    def _v_req(cls, v: str) -> str:
        return require_non_blank(v)


class _SpawnTaskArgs(StrictModel):
    agent_slug: str
    title: str
    instructions: str
    mode: TaskMode | None = None
    priority: TaskPriority | None = None
    target_sha: str | None = None
    claim_key: str | None = None
    owned_paths: list[str] | None = None

    @field_validator("mode", mode="before")
    @classmethod
    def _v_mode(cls, v: object) -> object:
        return strip_if_str(v)

    @field_validator("agent_slug", "title", "instructions")
    @classmethod
    def _v_req(cls, v: str) -> str:
        return require_non_blank(v)


class _RecordFindingArgs(StrictModel):
    severity: FindingSeverity
    title: str
    summary: str
    evidence: dict[str, object] | None = None
    dedup_key: str | None = None
    supersedes_finding_id: str | None = None
    reviewed_sha: str | None = None
    outcome: Literal["approved", "changes_requested"] | None = None

    @field_validator("severity", "outcome", mode="before")
    @classmethod
    def _v_enums(cls, v: object) -> object:
        return strip_if_str(v)

    @field_validator("title", "summary")
    @classmethod
    def _v_req(cls, v: str) -> str:
        return require_non_blank(v)


class _ScheduleTriggerArgs(StrictModel):
    kind: TriggerKind
    schedule_expr: str
    next_fire_at: str
    task_template: TriggerTaskTemplate
    precheck_cmd: list[str] | None = None

    @field_validator("kind", mode="before")
    @classmethod
    def _v_kind(cls, v: object) -> object:
        return strip_if_str(v)

    @field_validator("schedule_expr", "next_fire_at")
    @classmethod
    def _v_req(cls, v: str) -> str:
        return require_non_blank(v)


class _CompanyStateArgs(StrictModel):
    pass


_TOOL_REGISTRY: Final[Mapping[str, tuple[str, type[StrictModel]]]] = MappingProxyType(
    {
        "sourdough_submit": (
            "Submit completed workspace changes to the deterministic Merge Gate.",
            _SubmitArgs,
        ),
        "sourdough_external_call": (
            "Execute an allowlisted outbound connector call via OutboundGateway.",
            _ExternalCallArgs,
        ),
        "sourdough_request_decision": (
            "Escalate an unresolvable product or strategic decision to the founder.",
            _RequestDecisionArgs,
        ),
        "sourdough_spawn_task": (
            "Spawn a scoped child task for an active teammate (depth <= 3).",
            _SpawnTaskArgs,
        ),
        "sourdough_record_finding": (
            "Record an evidence-backed Finding or clean-room review outcome.",
            _RecordFindingArgs,
        ),
        "sourdough_schedule_trigger": (
            "Register a $0-idle cron or one-shot timer trigger for this agent.",
            _ScheduleTriggerArgs,
        ),
        "sourdough_company_state": (
            "Strictly read-only snapshot of task updates, children, findings, limits.",
            _CompanyStateArgs,
        ),
    }
)
_TOOL_DEFINITIONS: Final[Mapping[str, mtypes.Tool]] = MappingProxyType(
    {
        name: mtypes.Tool(
            name=name,
            description=desc,
            inputSchema=model_cls.model_json_schema(),
        )
        for name, (desc, model_cls) in _TOOL_REGISTRY.items()
    }
)


@dataclass(frozen=True, slots=True)
class McpSessionBinding:
    """Ephemeral session identity bound to one CSPRNG MCP bearer token."""

    session_id: str
    task_id: str
    agent_id: str
    mode: TaskMode
    clone_dir: pathlib.Path


def _rpc_ok(req_id: str | int, result: dict[str, object]) -> dict[str, object]:
    return mtypes.JSONRPCResponse(jsonrpc="2.0", id=req_id, result=result).model_dump(
        by_alias=True, exclude_none=True
    )


def _rpc_err(req_id: str | int | None, code: int, message: str) -> dict[str, object]:
    if req_id is None:
        return {"jsonrpc": "2.0", "id": None, "error": {"code": code, "message": message}}
    return mtypes.JSONRPCError(
        jsonrpc="2.0", id=req_id, error=mtypes.ErrorData(code=code, message=message)
    ).model_dump(by_alias=True, exclude_none=True)


def _parse_ext_tool_name(name: str) -> tuple[str, str] | None:
    """Parse mediated external MCP tool name `ext__<connector_slug>__<upstream_tool>`."""
    if not name.startswith(_EXT_TOOL_PREFIX):
        return None
    rest = name[len(_EXT_TOOL_PREFIX) :]
    slug, sep, upstream_tool = rest.partition("__")
    if not sep or not SLUG_PATTERN.fullmatch(slug):
        return None
    if not _UPSTREAM_TOOL_NAME_RE.fullmatch(upstream_tool):
        return None
    return slug, upstream_tool


def _tool_result_dict(payload: dict[str, object], *, is_error: bool) -> dict[str, object]:
    res = mtypes.CallToolResult(
        content=[
            mtypes.TextContent(
                type="text", text=json.dumps(payload, sort_keys=True, allow_nan=False)
            )
        ],
        structuredContent=payload,
        isError=is_error,
    )
    return res.model_dump(by_alias=True, exclude_none=True)


class McpToolServer:
    """L2 Streamable HTTP JSON-RPC 2.0 `/mcp` server implementing `McpSessionRegistry`."""

    def __init__(
        self,
        *,
        company: CompanyService,
        merge_gate: MergeGate,
        proposals: ProposalService,
        outbound: OutboundExecutor,
    ) -> None:
        """Bind L2 services, initialize `0ms` token registry, and self-register pause hook."""
        self._company = company
        self._merge_gate = merge_gate
        self._proposals = proposals
        self._outbound = outbound
        self._lock = threading.RLock()
        self._by_hash: dict[str, McpSessionBinding] = {}
        self._by_session: dict[str, str] = {}
        self._ext_tool_cache: collections.OrderedDict[
            tuple[str, str], tuple[datetime, tuple[mtypes.Tool, ...]]
        ] = collections.OrderedDict()
        self._company.register_pause_hook(self.revoke_all, urgent=True)

    def issue_session_token(
        self,
        *,
        session_id: str,
        task_id: str,
        agent_id: str,
        mode: TaskMode,
        clone_dir: pathlib.Path,
    ) -> str:
        """Issue one ephemeral CSPRNG MCP token bound to the running session."""
        if mode not in MODE_TOOLS:
            raise ValidationError("invalid_mode", f"Unsupported MCP session mode: {mode!r}")
        tok = secrets.token_hex(32)
        tok_hash = hashlib.sha256(tok.encode("ascii")).hexdigest()
        binding = McpSessionBinding(session_id, task_id, agent_id, mode, clone_dir)
        with self._lock:
            old_hash = self._by_session.pop(session_id, None)
            if old_hash is not None:
                self._by_hash.pop(old_hash, None)
            self._by_session[session_id] = tok_hash
            self._by_hash[tok_hash] = binding
        return tok

    def revoke_session(self, session_id: str) -> None:
        """Revoke one session MCP token immediately (`0ms`)."""
        with self._lock:
            old_hash = self._by_session.pop(session_id, None)
            if old_hash is not None:
                self._by_hash.pop(old_hash, None)

    def revoke_all(self) -> int:
        """Revoke ALL active session MCP tokens (`0ms` Company Pause)."""
        with self._lock:
            n = len(self._by_session)
            self._by_session.clear()
            self._by_hash.clear()
        return n

    def _authenticate(self, bearer_token: str) -> tuple[str, McpSessionBinding]:
        if not isinstance(bearer_token, str) or not _HEX_64_RE.fullmatch(bearer_token):
            raise AuthError("invalid_mcp_token", "Invalid or revoked MCP session token.")
        tok_hash = hashlib.sha256(bearer_token.encode("ascii")).hexdigest()
        with self._lock:
            for stored_hash, binding in self._by_hash.items():
                if hmac.compare_digest(stored_hash, tok_hash):
                    return tok_hash, binding
        raise AuthError("invalid_mcp_token", "Invalid or revoked MCP session token.")

    def verify_session_token(self, bearer_token: str) -> None:
        """Fail closed with `401` before reading HTTP request bodies."""
        self._authenticate(bearer_token)

    def _is_token_active(self, session_id: str, tok_hash: str) -> bool:
        with self._lock:
            cur_hash = self._by_session.get(session_id)
            return cur_hash is not None and hmac.compare_digest(cur_hash, tok_hash)

    def _require_running_session_tx(
        self, tx: ReadSqlTx, binding: McpSessionBinding, tok_hash: str
    ) -> dict[str, object]:
        if not self._is_token_active(binding.session_id, tok_hash):
            raise AuthError("invalid_mcp_token", "MCP session token was revoked.")
        self._company.require_active_company(tx)
        return require_running_worker_tx(
            tx,
            session_id=binding.session_id,
            task_id=binding.task_id,
            agent_id=binding.agent_id,
            expected_mode=binding.mode,
            missing_as_not_found=False,
        )

    def _parse_jsonrpc_envelope(
        self, raw_body: bytes
    ) -> tuple[dict[str, object] | None, tuple[int, dict[str, object] | None] | None]:
        if len(raw_body) > _MAX_MCP_BODY_BYTES:
            return None, (413, _rpc_err(None, mtypes.INVALID_REQUEST, "MCP request exceeds 4 MiB."))
        try:
            msg = parse_finite_json(raw_body)
        except UnicodeDecodeError, json.JSONDecodeError, RecursionError, ValueError:
            return None, (
                400,
                _rpc_err(None, mtypes.PARSE_ERROR, "Parse error: expected finite JSON."),
            )
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
            return None, (
                400,
                _rpc_err(None, mtypes.INVALID_REQUEST, "Invalid JSON-RPC 2.0 envelope."),
            )
        method = msg.get("method")
        if not isinstance(method, str) or not method.strip():
            return None, (
                400,
                _rpc_err(None, mtypes.INVALID_REQUEST, "JSON-RPC method must be non-empty str."),
            )
        if method.startswith("notifications/"):
            if "id" in msg:
                return None, (
                    400,
                    _rpc_err(None, mtypes.INVALID_REQUEST, "Notifications must not include id."),
                )
            return msg, None
        rid = msg.get("id")
        if "id" not in msg or isinstance(rid, bool) or not isinstance(rid, (str, int)):
            return None, (
                400,
                _rpc_err(None, mtypes.INVALID_REQUEST, "JSON-RPC requests require string/int id."),
            )
        return msg, None

    async def handle_jsonrpc(
        self, *, bearer_token: str, raw_body: bytes
    ) -> tuple[int, dict[str, object] | None]:
        """Handle one Streamable HTTP JSON-RPC 2.0 POST `/mcp` request."""
        tok_hash, binding = self._authenticate(bearer_token)
        msg, err_resp = self._parse_jsonrpc_envelope(raw_body)
        if err_resp is not None or msg is None:
            return err_resp or (400, _rpc_err(None, mtypes.INVALID_REQUEST, "Bad request."))
        method = str(msg["method"])
        if method.startswith("notifications/"):
            return 202, None
        raw_id = msg["id"]
        req_id: str | int = raw_id if isinstance(raw_id, (str, int)) else str(raw_id)
        params = msg.get("params")
        if (
            method in {"initialize", "ping", "tools/list"}
            and params is not None
            and not isinstance(params, dict)
        ):
            return 200, _rpc_err(req_id, mtypes.INVALID_PARAMS, "params must be a JSON object.")
        if method == "initialize":
            init = mtypes.InitializeResult(
                protocolVersion=_MCP_PROTOCOL_VERSION,
                capabilities=mtypes.ServerCapabilities(tools=mtypes.ToolsCapability()),
                serverInfo=mtypes.Implementation(name="sourdough-os", version="3.0.0"),
            )
            return 200, _rpc_ok(
                req_id, init.model_dump(mode="json", by_alias=True, exclude_none=True)
            )
        if method == "ping":
            return 200, _rpc_ok(req_id, {})
        if method == "tools/list":
            tools = [_TOOL_DEFINITIONS[name] for name in MODE_TOOLS[binding.mode]]
            tools.extend(await self._discover_proxied_tools(tok_hash, binding))
            listed = mtypes.ListToolsResult(tools=tools)
            return 200, _rpc_ok(
                req_id, listed.model_dump(mode="json", by_alias=True, exclude_none=True)
            )
        if method == "tools/call":
            return 200, await self._handle_tool_call(tok_hash, binding, req_id, params)
        safe_method = self._company.scrubber.scrub_text(method)[:64]
        return 200, _rpc_err(req_id, mtypes.METHOD_NOT_FOUND, f"Method not found: {safe_method!r}")

    async def _get_or_fetch_connector_tools(
        self, conn: Mapping[str, object], *, now: datetime
    ) -> tuple[mtypes.Tool, ...]:
        cache_key = (str(conn["connector_id"]), str(conn["updated_at"]))
        with self._lock:
            entry = self._ext_tool_cache.get(cache_key)
            if entry is not None and timedelta(0) <= (now - entry[0]) < _EXT_TOOL_CACHE_TTL:
                self._ext_tool_cache.move_to_end(cache_key)
                return entry[1]
        try:
            res = await self._outbound.list_connector_mcp_tools(conn)
        except SourdoughError, OSError, ValueError:
            return ()
        if res is None or res.error_code is not None:
            return ()
        with self._lock:
            self._ext_tool_cache[cache_key] = (now, res.tools)
            self._ext_tool_cache.move_to_end(cache_key)
            while len(self._ext_tool_cache) > _MAX_EXT_TOOL_CACHE_ENTRIES:
                self._ext_tool_cache.popitem(last=False)
        return res.tools

    def _append_proxied_connector_tools(
        self, slug: str, tools: tuple[mtypes.Tool, ...], out: list[mtypes.Tool]
    ) -> None:
        for tool in tools:
            if not _UPSTREAM_TOOL_NAME_RE.fullmatch(tool.name):
                continue
            if (
                self._company.scrubber.contains_secret(tool.name)
                or self._company.scrubber.scrub_text(tool.name) != tool.name
            ):
                continue
            desc = f"[{slug}] {tool.description}" if tool.description else f"[{slug}] {tool.name}"
            schema: dict[str, object] = dict(tool.inputSchema)
            if schema.get("type") == "object" or isinstance(schema.get("properties"), dict):
                raw_props = schema.get("properties")
                props: dict[str, object] = dict(raw_props) if isinstance(raw_props, dict) else {}
                if _EXT_CALL_ID_PARAM not in props:
                    props[_EXT_CALL_ID_PARAM] = {
                        "type": "string",
                        "description": (
                            "Optional stable idempotency key preserved across task retries and "
                            "session recovery (stripped before forwarding upstream)."
                        ),
                    }
                    schema["properties"] = props
            out.append(
                mtypes.Tool(
                    name=f"{_EXT_TOOL_PREFIX}{slug}__{tool.name}",
                    description=desc[:2048],
                    inputSchema=schema,
                )
            )

    async def _discover_proxied_tools(
        self, tok_hash: str, binding: McpSessionBinding
    ) -> list[mtypes.Tool]:
        if "sourdough_external_call" not in MODE_TOOLS[binding.mode]:
            return []
        with self._company.db.read_tx() as tx:
            if not self._is_token_active(binding.session_id, tok_hash):
                raise AuthError("invalid_mcp_token", "MCP session token was revoked.")
            self._company.require_active_company(tx)
            if (
                tx.fetchone(
                    "SELECT 1 FROM sessions WHERE session_id = ? AND status = 'running'",
                    (binding.session_id,),
                )
                is None
            ):
                return []
            connectors, _ = self._load_visible_connectors_tx(
                tx, agent_id=binding.agent_id, mode=binding.mode, kind_filter="mcp"
            )
        if not connectors:
            return []
        now = self._company.clock.now_utc()
        proxied: list[mtypes.Tool] = []
        for conn in connectors:
            if not self._is_token_active(binding.session_id, tok_hash):
                raise AuthError("invalid_mcp_token", "MCP session token was revoked.")
            slug = str(conn["slug"])
            tools = await self._get_or_fetch_connector_tools(conn, now=now)
            self._append_proxied_connector_tools(slug, tools, proxied)
        if not self._is_token_active(binding.session_id, tok_hash):
            raise AuthError("invalid_mcp_token", "MCP session token was revoked.")
        return proxied

    def _sourdough_error_result(self, req_id: str | int, exc: SourdoughError) -> dict[str, object]:
        err_obj: dict[str, object] = {
            "error": {
                "code": exc.code,
                "message": self._company.scrubber.scrub_text(exc.message),
            }
        }
        return _rpc_ok(req_id, _tool_result_dict(err_obj, is_error=True))

    async def _execute_mediated_outbound(
        self,
        binding: McpSessionBinding,
        *,
        connector_slug: str,
        client_call_id: str,
        read_client_call_id: str | None = None,
        method: str,
        path: str,
        tool_name: str | None = None,
        body: object = None,
        arguments: dict[str, object] | None = None,
        claimed_amount_micros: int | None = None,
    ) -> dict[str, object]:
        try:
            res = await self._outbound.execute_outbound_action(
                session_id=binding.session_id,
                task_id=binding.task_id,
                agent_id=binding.agent_id,
                connector_slug=connector_slug,
                client_call_id=client_call_id,
                read_client_call_id=read_client_call_id,
                method=method,
                path=path,
                tool_name=tool_name,
                body=body,
                arguments=arguments,
                claimed_amount_micros=claimed_amount_micros,
            )
        except BaseException:
            self._revoke_if_task_stopped(binding)
            raise
        if res.get("status") in {"held_for_approval", "held", "unknown"}:
            self.revoke_session(binding.session_id)
        return res

    def _format_ext_tool_result(self, payload: dict[str, object]) -> dict[str, object]:
        status = payload.get("status")
        if status == "succeeded":
            summary = payload.get("response_summary")
            if isinstance(summary, dict) and isinstance(summary.get("body"), str):
                try:
                    raw_obj = parse_finite_json(summary["body"].encode("utf-8"))
                except ValueError, RecursionError:
                    raw_obj = None
                if isinstance(raw_obj, dict) and "content" in raw_obj:
                    try:
                        parsed = mtypes.CallToolResult.model_validate(raw_obj)
                    except PydanticValidationError:
                        parsed = None
                    if parsed is not None:
                        dumped = parsed.model_dump(mode="json", by_alias=True, exclude_none=True)
                        scrubbed = scrub_json_value(self._company.scrubber, dumped)
                        if isinstance(scrubbed, dict):
                            return scrubbed
        safe = scrub_json_value(self._company.scrubber, payload)
        safe_dict = safe if isinstance(safe, dict) else {"result": safe}
        return _tool_result_dict(safe_dict, is_error=(status in {"failed", "unknown"}))

    async def _handle_ext_tool_call(
        self,
        tok_hash: str,
        binding: McpSessionBinding,
        req_id: str | int,
        *,
        slug: str,
        upstream_tool: str,
        raw_args: dict[str, object],
    ) -> dict[str, object]:
        forwarded_args = dict(raw_args)
        explicit_call_id = forwarded_args.pop(_EXT_CALL_ID_PARAM, None)
        read_client_call_id: str | None = None
        if explicit_call_id is not None:
            if not isinstance(explicit_call_id, str):
                return self._sourdough_error_result(
                    req_id,
                    ValidationError(
                        "invalid_client_call_id", f"{_EXT_CALL_ID_PARAM} must be a string."
                    ),
                )
            client_call_id = explicit_call_id
        else:
            try:
                op_digest = canonical_json_sha256(
                    {"tool_name": upstream_tool, "arguments": forwarded_args}
                )[:32]
            except (TypeError, ValueError) as exc:
                return self._sourdough_error_result(
                    req_id,
                    ValidationError(
                        "invalid_outbound_payload", f"Outbound payload must be finite JSON: {exc}"
                    ),
                )
            client_call_id = f"ext-op-{op_digest}"
            req_seed = f"{binding.session_id}:{type(req_id).__name__}:{req_id}"
            req_digest = hashlib.sha256(req_seed.encode()).hexdigest()[:16]
            read_client_call_id = f"ext-read-{binding.session_id}-{req_digest}"
        try:
            with self._company.db.read_tx() as tx:
                self._require_running_session_tx(tx, binding, tok_hash)
            res = await self._execute_mediated_outbound(
                binding,
                connector_slug=slug,
                client_call_id=client_call_id,
                read_client_call_id=read_client_call_id,
                method="POST",
                path="/",
                tool_name=upstream_tool,
                arguments=forwarded_args,
            )
        except AuthError:
            raise
        except SourdoughError as exc:
            return self._sourdough_error_result(req_id, exc)
        return _rpc_ok(req_id, self._format_ext_tool_result(res))

    async def _route_ext_tool_call(
        self,
        tok_hash: str,
        binding: McpSessionBinding,
        req_id: str | int,
        *,
        name: str,
        raw_args: dict[str, object],
    ) -> dict[str, object]:
        if "sourdough_external_call" not in MODE_TOOLS[binding.mode]:
            safe_name = self._company.scrubber.scrub_text(name)[:64]
            return _rpc_err(
                req_id,
                _TOOL_FORBIDDEN_CODE,
                f"Tool {safe_name!r} forbidden in mode {binding.mode!r}.",
            )
        parsed_ext = _parse_ext_tool_name(name)
        if parsed_ext is None:
            safe_name = self._company.scrubber.scrub_text(name)[:64]
            return _rpc_err(
                req_id,
                _TOOL_FORBIDDEN_CODE,
                f"Malformed external MCP tool name {safe_name!r}.",
            )
        return await self._handle_ext_tool_call(
            tok_hash,
            binding,
            req_id,
            slug=parsed_ext[0],
            upstream_tool=parsed_ext[1],
            raw_args=raw_args,
        )

    async def _handle_tool_call(
        self, tok_hash: str, binding: McpSessionBinding, req_id: str | int, params: object
    ) -> dict[str, object]:
        if not isinstance(params, dict):
            return _rpc_err(req_id, mtypes.INVALID_PARAMS, "tools/call params must be an object.")
        name = params.get("name")
        raw_args = params.get("arguments", {})
        if not isinstance(name, str) or not isinstance(raw_args, dict):
            return _rpc_err(
                req_id, mtypes.INVALID_PARAMS, "tools/call requires string name and object args."
            )
        if name.startswith(_EXT_TOOL_PREFIX):
            return await self._route_ext_tool_call(
                tok_hash, binding, req_id, name=name, raw_args=raw_args
            )
        if name not in MODE_TOOLS[binding.mode]:
            safe_name = self._company.scrubber.scrub_text(name)[:64]
            return _rpc_err(
                req_id,
                _TOOL_FORBIDDEN_CODE,
                f"Tool {safe_name!r} forbidden in mode {binding.mode!r}.",
            )
        _, model_cls = _TOOL_REGISTRY[name]
        unknown_keys = set(raw_args) - set(model_cls.model_fields)
        if unknown_keys:
            safe_keys = [self._company.scrubber.scrub_text(k)[:64] for k in sorted(unknown_keys)]
            return _rpc_err(
                req_id, mtypes.INVALID_PARAMS, f"Unexpected tool arguments: {safe_keys}"
            )
        try:
            try:
                parsed_args = model_cls.model_validate(raw_args)
            except PydanticValidationError as exc:
                raise ValidationError("invalid_argument", format_pydantic_errors(exc)) from exc
            payload = await self._dispatch_tool(tok_hash, binding, name, parsed_args)
        except AuthError:
            raise
        except SourdoughError as exc:
            return self._sourdough_error_result(req_id, exc)
        safe = scrub_json_value(self._company.scrubber, payload)
        safe_dict = safe if isinstance(safe, dict) else {"result": safe}
        return _rpc_ok(req_id, _tool_result_dict(safe_dict, is_error=False))

    async def _dispatch_tool(
        self,
        tok_hash: str,
        binding: McpSessionBinding,
        name: str,
        args: StrictModel,
    ) -> dict[str, object]:
        if isinstance(args, _CompanyStateArgs):
            return self._tool_company_state(tok_hash, binding)
        with self._company.db.read_tx() as tx:
            self._require_running_session_tx(tx, binding, tok_hash)
        if isinstance(args, _SubmitArgs):
            return await self._tool_submit(binding, args)
        if isinstance(args, _ExternalCallArgs):
            return await self._tool_external_call(binding, args)
        if isinstance(args, _RequestDecisionArgs):
            return self._tool_request_decision(tok_hash, binding, args)
        if isinstance(args, _SpawnTaskArgs):
            return await self._tool_spawn_task(tok_hash, binding, args)
        if isinstance(args, _RecordFindingArgs):
            return self._tool_record_finding(tok_hash, binding, args)
        if isinstance(args, _ScheduleTriggerArgs):
            return self._tool_schedule_trigger(tok_hash, binding, args)
        raise ForbiddenError("unknown_tool", f"Unknown tool: {name!r}")

    async def _tool_submit(
        self, binding: McpSessionBinding, args: _SubmitArgs
    ) -> dict[str, object]:
        res = await self._merge_gate.submit_from_worker(
            session_id=binding.session_id,
            task_id=binding.task_id,
            clone_dir=binding.clone_dir,
            summary=args.summary,
            expected_update_seq=args.expected_update_seq,
        )
        if res.status in {"merged", "proposal_opened", "review_requested"} or any(
            c.get("name") == "merge_conflict" for c in res.failed_checks
        ):
            self.revoke_session(binding.session_id)
        return {
            "status": res.status,
            "checked_sha": res.checked_sha,
            "merge_sha": res.merge_sha,
            "proposal_id": res.proposal_id,
            "review_task_id": res.review_task_id,
            "message": res.message,
            "latest_update_seq": res.latest_update_seq,
            "missed_updates": list(res.missed_updates),
            "failed_checks": list(res.failed_checks),
        }

    def _revoke_if_task_stopped(self, binding: McpSessionBinding) -> None:
        with self._company.db.read_tx() as tx:
            task = tx.fetchone("SELECT status FROM tasks WHERE task_id = ?", (binding.task_id,))
            ext = tx.fetchone(
                "SELECT 1 FROM external_actions "
                "WHERE task_id = ? AND status IN ('held', 'unknown')",
                (binding.task_id,),
            )
        if task is None or str(task["status"]) != "running" or ext is not None:
            self.revoke_session(binding.session_id)

    async def _tool_external_call(
        self, binding: McpSessionBinding, args: _ExternalCallArgs
    ) -> dict[str, object]:
        return await self._execute_mediated_outbound(
            binding,
            connector_slug=args.connector_slug,
            client_call_id=args.client_call_id,
            method=args.method if args.method is not None else "POST",
            path=args.path if args.path is not None else "/",
            tool_name=args.tool_name,
            body=args.body,
            arguments=args.arguments,
            claimed_amount_micros=args.claimed_amount_micros,
        )

    def _tool_request_decision(
        self, tok_hash: str, binding: McpSessionBinding, args: _RequestDecisionArgs
    ) -> dict[str, object]:
        with self._company.db.write_tx() as tx:
            self._require_running_session_tx(tx, binding, tok_hash)
            prop = self._proposals.request_decision(
                session_id=binding.session_id,
                task_id=binding.task_id,
                agent_id=binding.agent_id,
                title=args.title,
                summary=args.summary,
                options=tuple(args.options),
                dedup_key=args.dedup_key,
            )
        self.revoke_session(binding.session_id)
        return prop

    async def _tool_spawn_task(
        self, tok_hash: str, binding: McpSessionBinding, args: _SpawnTaskArgs
    ) -> dict[str, object]:
        mode: TaskMode = args.mode if args.mode is not None else "standard"
        return await spawn_child_task(
            self._company,
            parent_task_id=binding.task_id,
            caller_agent_id=binding.agent_id,
            agent_slug=args.agent_slug,
            mode=mode,
            priority=args.priority,
            target_sha=args.target_sha,
            title=args.title,
            instructions=args.instructions,
            verify_parent_tx=lambda tx: self._require_running_session_tx(tx, binding, tok_hash),
            claim_key=args.claim_key,
            owned_paths=args.owned_paths,
        )

    def _tool_record_finding(
        self, tok_hash: str, binding: McpSessionBinding, args: _RecordFindingArgs
    ) -> dict[str, object]:
        evidence: dict[str, object] = dict(args.evidence) if args.evidence is not None else {}
        if args.reviewed_sha is not None:
            evidence["reviewed_sha"] = args.reviewed_sha
        raw_rsha = evidence.get("reviewed_sha")
        if isinstance(raw_rsha, str):
            clean_sha = raw_rsha.strip()
            evidence["reviewed_sha"] = (
                clean_sha.lower() if HEX_40_RE.fullmatch(clean_sha) else clean_sha
            )
        if args.outcome is not None:
            evidence["outcome"] = args.outcome
        with self._company.db.write_tx() as tx:
            self._require_running_session_tx(tx, binding, tok_hash)
            result = self._company.record_finding_tx(
                tx,
                severity=args.severity,
                title=args.title,
                summary=args.summary,
                evidence=evidence,
                task_id=binding.task_id,
                session_id=binding.session_id,
                agent_id=binding.agent_id,
                dedup_key=args.dedup_key,
                supersedes_finding_id=args.supersedes_finding_id,
            )
        self._company.emit_event(
            "finding.recorded",
            {
                "finding_id": str(result["finding_id"]),
                "severity": str(result["severity"]),
                "task_id": binding.task_id,
            },
        )
        return result

    def _tool_schedule_trigger(
        self, tok_hash: str, binding: McpSessionBinding, args: _ScheduleTriggerArgs
    ) -> dict[str, object]:
        now_dt = self._company.clock.now_utc()
        if args.kind == "cron":
            try:
                fire_dt = parse_utc(args.next_fire_at)
            except ValueError as exc:
                raise ValidationError("invalid_trigger", "next_fire_at must be valid UTC.") from exc
            if fire_dt < now_dt:
                raise ValidationError(
                    "invalid_trigger", "Agent cron trigger next_fire_at cannot be in the past."
                )
        tpl = args.task_template.model_dump(exclude_none=True)
        eff_prio = 3 if args.task_template.priority is None else args.task_template.priority
        with self._company.db.write_tx() as tx:
            task = self._require_running_session_tx(tx, binding, tok_hash)
            parent_prio = int(str(task["priority"]))
            if eff_prio < parent_prio:
                raise ValidationError(
                    "invalid_priority",
                    f"Trigger task priority ({eff_prio}) cannot preempt caller ({parent_prio}).",
                )
            return create_trigger(
                self._company,
                agent_id=binding.agent_id,
                kind=args.kind,
                schedule_expr=args.schedule_expr,
                task_template=tpl,
                next_fire_at=args.next_fire_at,
                precheck_cmd=args.precheck_cmd,
                actor_type="agent",
                actor_id=binding.agent_id,
            )

    def _load_visible_connectors_tx(
        self, tx: ReadSqlTx, *, agent_id: str, mode: TaskMode, kind_filter: str | None = None
    ) -> tuple[list[dict[str, object]], bool]:
        if mode == "review":
            return [], False
        ag = tx.fetchone(
            "SELECT allowed_connectors_json FROM agents WHERE agent_id = ?", (agent_id,)
        )
        if ag is None:
            raise NotFoundError("agent_not_found", f"Agent not found: {agent_id}")
        allowed = parse_agent_allowed_connectors(ag["allowed_connectors_json"])
        cols = (
            "connector_id, slug, kind, base_url, allowed_hosts_json, allowed_methods_json, "
            "allowed_paths_json, allowed_tools_json, operation_rules_json, secret_id, "
            "auth_injection_json, updated_at"
        )
        where = "enabled = 1 AND kind = ?" if kind_filter else "enabled = 1"
        base_params: tuple[object, ...] = (kind_filter,) if kind_filter else ()
        if allowed is None:
            return tx.fetch_bounded(
                f"SELECT {cols} FROM connectors WHERE {where} ORDER BY slug ASC",
                base_params,
                limit=50,
            )
        if not allowed:
            return [], False
        sorted_slugs = sorted(allowed)
        placeholders = ", ".join("?" for _ in sorted_slugs)
        return tx.fetch_bounded(
            f"SELECT {cols} FROM connectors WHERE {where} AND slug IN ({placeholders}) "
            "ORDER BY slug ASC",
            (*base_params, *sorted_slugs),
            limit=50,
        )

    def _tool_company_state(self, tok_hash: str, binding: McpSessionBinding) -> dict[str, object]:
        """Strictly read-only snapshot (zero DB mutations, live-session verified)."""
        with self._company.db.read_tx() as tx:
            self._require_running_session_tx(tx, binding, tok_hash)
            comp = self._company.require_company_row(tx)
            policy = policy_from_mapping(json.loads(str(comp["policy_json"])))
            task = tx.fetchone(
                "SELECT task_id, mode, status, priority, depth, claim_key, owned_paths_json, "
                "latest_update_seq, updates_json, target_sha, base_sha, head_sha "
                "FROM tasks WHERE task_id = ?",
                (binding.task_id,),
            )
            if task is None:
                raise NotFoundError("task_not_found", f"Task not found: {binding.task_id}")
            children, children_trunc = tx.fetch_bounded(
                "SELECT task_id, agent_id, mode, status, title, claim_key, owned_paths_json "
                "FROM tasks WHERE parent_task_id = ? ORDER BY created_at ASC",
                (binding.task_id,),
                limit=50,
            )
            unknown_ext, unk_trunc = tx.fetch_bounded(
                "SELECT external_action_id, connector_id, action_risk, method, path, status "
                "FROM external_actions WHERE task_id = ? AND status = 'unknown'",
                (binding.task_id,),
                limit=50,
            )
            if binding.mode in {"blind_research", "review"}:
                findings, findings_trunc = tx.fetch_bounded(
                    "SELECT finding_id, severity, title, summary, evidence_json, status, "
                    "created_at FROM findings WHERE status = 'open' AND task_id = ? "
                    "ORDER BY created_at DESC",
                    (binding.task_id,),
                    limit=30,
                )
            else:
                findings, findings_trunc = tx.fetch_bounded(
                    "SELECT finding_id, severity, title, summary, evidence_json, status, "
                    "created_at FROM findings WHERE status = 'open' ORDER BY created_at DESC",
                    limit=30,
                )
            connectors, conn_trunc = self._load_visible_connectors_tx(
                tx, agent_id=binding.agent_id, mode=binding.mode
            )
            task_owned = list(parse_stored_owned_paths(task["owned_paths_json"]))
            parsed_children = [
                {
                    "task_id": c["task_id"],
                    "agent_id": c["agent_id"],
                    "mode": c["mode"],
                    "status": c["status"],
                    "title": c["title"],
                    "claim_key": c["claim_key"],
                    "owned_paths": list(parse_stored_owned_paths(c["owned_paths_json"])),
                }
                for c in children
            ]
        return {
            "company_status": comp["status"],
            "policy_limits": {
                "max_children_per_task": policy.max_children_per_task,
                "max_submit_attempts_per_session": policy.max_submit_attempts_per_session,
                "max_triggers_per_agent": policy.max_triggers_per_agent,
                "min_trigger_interval_seconds": policy.min_trigger_interval_seconds,
                "max_review_rounds_per_task": policy.max_review_rounds_per_task,
                "review_budget_cap_bps": policy.review_budget_cap_bps,
                "max_pending_decision_proposals": policy.max_pending_decision_proposals,
            },
            "task": {
                "task_id": task["task_id"],
                "mode": task["mode"],
                "status": task["status"],
                "priority": task["priority"],
                "depth": task["depth"],
                "claim_key": task["claim_key"],
                "owned_paths": task_owned,
                "latest_update_seq": task["latest_update_seq"],
                "updates": json.loads(str(task["updates_json"])),
                "target_sha": task["target_sha"],
                "base_sha": task["base_sha"],
                "head_sha": task["head_sha"],
            },
            "children": parsed_children,
            "unknown_external_actions": unknown_ext,
            "open_findings": findings,
            "connectors": [
                {
                    "slug": c["slug"],
                    "kind": c["kind"],
                    "allowed_methods": json.loads(str(c["allowed_methods_json"])),
                    "allowed_paths": json.loads(str(c["allowed_paths_json"])),
                    "allowed_tools": json.loads(str(c["allowed_tools_json"])),
                    "operation_rules": json.loads(str(c["operation_rules_json"])),
                }
                for c in connectors
            ],
            "truncated": {
                "children": children_trunc,
                "unknown_external_actions": unk_trunc,
                "open_findings": findings_trunc,
                "connectors": conn_trunc,
            },
        }


__all__ = ("McpSessionBinding", "McpToolServer")
