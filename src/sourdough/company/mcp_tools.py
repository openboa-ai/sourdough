"""L2 Streamable HTTP JSON-RPC 2.0 `/mcp` server powered by official `mcp.types` + Pydantic v2."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import math
import re
import secrets
import threading
from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated, Final, Literal

import mcp.types as mtypes
from pydantic import BaseModel, ConfigDict, Field, field_validator
from pydantic import ValidationError as PydanticValidationError

from sourdough.company.session_ops import MODE_TOOLS
from sourdough.company.tasks import insert_task_tx
from sourdough.company.validators import policy_from_mapping, scrub_json_value
from sourdough.domain.clock import now_utc_str, parse_utc
from sourdough.domain.errors import (
    AuthError,
    ConflictError,
    ForbiddenError,
    NotFoundError,
    SourdoughError,
    ValidationError,
    format_pydantic_errors,
)
from sourdough.domain.types import FindingSeverity, TaskMode, TriggerKind

if TYPE_CHECKING:
    import pathlib

    from sourdough.company.company import CompanyService
    from sourdough.company.merge_gate import MergeGate
    from sourdough.company.proposals import ProposalService
    from sourdough.platform.db import ReadSqlTx

_MCP_PROTOCOL_VERSION: Final[str] = "2025-03-26"
_MAX_MCP_BODY_BYTES: Final[int] = 4 * 1024 * 1024
_MAX_JSON_DEPTH: Final[int] = 64
_MAX_TASK_DEPTH: Final[int] = 3
_HEX_64_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}\Z")
_HEX_40_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-fA-F]{40}\Z")
_TOOL_FORBIDDEN_CODE: Final[int] = -32003

NonNegInt = Annotated[int, Field(ge=0)]
TaskPriority = Annotated[int, Field(ge=1, le=3)]


class _StrictToolArgs(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True, allow_inf_nan=False)


def _non_blank(val: str) -> str:
    if not val.strip():
        raise ValueError("Argument must be a non-empty string.")
    return val


def _strip_if_str(val: object) -> object:
    return val.strip() if isinstance(val, str) else val


class _SubmitArgs(_StrictToolArgs):
    summary: str
    expected_update_seq: NonNegInt

    @field_validator("summary")
    @classmethod
    def _v_summary(cls, v: str) -> str:
        return _non_blank(v)


class _ExternalCallArgs(_StrictToolArgs):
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
        return _non_blank(v)

    @field_validator("method", "path")
    @classmethod
    def _v_opt_non_blank(cls, v: str | None) -> str | None:
        return _non_blank(v) if v is not None else None


class _RequestDecisionArgs(_StrictToolArgs):
    title: str
    summary: str
    options: list[str] = Field(default_factory=list)

    @field_validator("title", "summary")
    @classmethod
    def _v_req(cls, v: str) -> str:
        return _non_blank(v)


class _SpawnTaskArgs(_StrictToolArgs):
    agent_slug: str
    title: str
    instructions: str
    mode: TaskMode | None = None
    priority: TaskPriority | None = None
    target_sha: str | None = None

    @field_validator("mode", mode="before")
    @classmethod
    def _v_mode(cls, v: object) -> object:
        return _strip_if_str(v)

    @field_validator("agent_slug", "title", "instructions")
    @classmethod
    def _v_req(cls, v: str) -> str:
        return _non_blank(v)


class _RecordFindingArgs(_StrictToolArgs):
    severity: FindingSeverity
    title: str
    summary: str
    evidence: dict[str, object] | None = None
    dedup_key: str | None = None
    reviewed_sha: str | None = None
    outcome: Literal["approved", "changes_requested"] | None = None

    @field_validator("severity", "outcome", mode="before")
    @classmethod
    def _v_enums(cls, v: object) -> object:
        return _strip_if_str(v)

    @field_validator("title", "summary")
    @classmethod
    def _v_req(cls, v: str) -> str:
        return _non_blank(v)


class _TriggerTemplateArgs(_StrictToolArgs):
    title: str
    instructions: str | None = None
    mode: Literal["standard", "blind_research"] = "standard"
    priority: TaskPriority = 3

    @field_validator("mode", mode="before")
    @classmethod
    def _v_mode(cls, v: object) -> object:
        return _strip_if_str(v)

    @field_validator("title")
    @classmethod
    def _v_title(cls, v: str) -> str:
        return _non_blank(v)


class _ScheduleTriggerArgs(_StrictToolArgs):
    kind: TriggerKind
    schedule_expr: str
    next_fire_at: str
    task_template: _TriggerTemplateArgs
    precheck_cmd: list[str] | None = None

    @field_validator("kind", mode="before")
    @classmethod
    def _v_kind(cls, v: object) -> object:
        return _strip_if_str(v)

    @field_validator("schedule_expr", "next_fire_at")
    @classmethod
    def _v_req(cls, v: str) -> str:
        return _non_blank(v)


class _CompanyStateArgs(_StrictToolArgs):
    pass


_TOOL_REGISTRY: Final[dict[str, tuple[str, type[_StrictToolArgs]]]] = {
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
_TOOL_DEFINITIONS: Final[dict[str, mtypes.Tool]] = {
    name: mtypes.Tool(
        name=name,
        description=desc,
        inputSchema=model_cls.model_json_schema(),
    )
    for name, (desc, model_cls) in _TOOL_REGISTRY.items()
}


@dataclass(frozen=True, slots=True)
class McpSessionBinding:
    """Ephemeral session identity bound to one CSPRNG MCP bearer token."""

    session_id: str
    task_id: str
    agent_id: str
    mode: TaskMode
    clone_dir: pathlib.Path


def _reject_non_finite(token: str) -> object:
    raise ValueError(f"Non-finite JSON constant rejected: {token!r}")


def _parse_finite_float(raw: str) -> float:
    val = float(raw)
    if not math.isfinite(val):
        raise ValueError(f"Non-finite float literal rejected: {raw!r}")
    return val


def _check_json_depth(value: object, *, max_depth: int = _MAX_JSON_DEPTH) -> None:
    stack: list[tuple[object, int]] = [(value, 1)]
    while stack:
        cur, depth = stack.pop()
        if depth > max_depth:
            raise ValueError(f"JSON nesting depth exceeds {max_depth}.")
        if isinstance(cur, dict):
            stack.extend((v, depth + 1) for v in cur.values())
        elif isinstance(cur, list):
            stack.extend((item, depth + 1) for item in cur)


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
    ) -> None:
        """Bind L2 services, initialize `0ms` token registry, and self-register pause hook."""
        self._company = company
        self._merge_gate = merge_gate
        self._proposals = proposals
        self._lock = threading.RLock()
        self._by_hash: dict[str, McpSessionBinding] = {}
        self._by_session: dict[str, str] = {}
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
        ag = tx.fetchone("SELECT status FROM agents WHERE agent_id = ?", (binding.agent_id,))
        if ag is None or str(ag["status"]) != "active":
            raise ConflictError("agent_not_active", "Agent is not active.")
        task = tx.fetchone(
            "SELECT agent_id, mode, status, priority, depth FROM tasks WHERE task_id = ?",
            (binding.task_id,),
        )
        if (
            task is None
            or str(task["status"]) != "running"
            or str(task["agent_id"]) != binding.agent_id
            or str(task["mode"]) != binding.mode
        ):
            raise ConflictError("task_not_running", "Task is not running.")
        ses = tx.fetchone(
            "SELECT task_id, agent_id, status FROM sessions WHERE session_id = ?",
            (binding.session_id,),
        )
        if (
            ses is None
            or str(ses["status"]) != "running"
            or str(ses["task_id"]) != binding.task_id
            or str(ses["agent_id"]) != binding.agent_id
        ):
            raise ConflictError("session_not_running", "Session is not running.")
        return task

    def _parse_jsonrpc_envelope(
        self, raw_body: bytes
    ) -> tuple[dict[str, object] | None, tuple[int, dict[str, object] | None] | None]:
        if len(raw_body) > _MAX_MCP_BODY_BYTES:
            return None, (413, _rpc_err(None, mtypes.INVALID_REQUEST, "MCP request exceeds 4 MiB."))
        try:
            msg = json.loads(
                raw_body.decode("utf-8"),
                parse_constant=_reject_non_finite,
                parse_float=_parse_finite_float,
            )
            _check_json_depth(msg)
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
            return 200, _rpc_ok(req_id, init.model_dump(by_alias=True, exclude_none=True))
        if method == "ping":
            return 200, _rpc_ok(req_id, {})
        if method == "tools/list":
            listed = mtypes.ListToolsResult(
                tools=[_TOOL_DEFINITIONS[name] for name in MODE_TOOLS[binding.mode]]
            )
            return 200, _rpc_ok(req_id, listed.model_dump(by_alias=True, exclude_none=True))
        if method == "tools/call":
            return 200, await self._handle_tool_call(tok_hash, binding, req_id, params)
        safe_method = self._company.scrubber.scrub_text(method)[:64]
        return 200, _rpc_err(req_id, mtypes.METHOD_NOT_FOUND, f"Method not found: {safe_method!r}")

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
            err_obj: dict[str, object] = {
                "error": {
                    "code": exc.code,
                    "message": self._company.scrubber.scrub_text(exc.message),
                }
            }
            return _rpc_ok(req_id, _tool_result_dict(err_obj, is_error=True))
        safe = scrub_json_value(self._company.scrubber, payload)
        safe_dict = safe if isinstance(safe, dict) else {"result": safe}
        return _rpc_ok(req_id, _tool_result_dict(safe_dict, is_error=False))

    async def _dispatch_tool(
        self,
        tok_hash: str,
        binding: McpSessionBinding,
        name: str,
        args: _StrictToolArgs,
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
        try:
            res = await self._proposals.execute_outbound_action(
                session_id=binding.session_id,
                task_id=binding.task_id,
                agent_id=binding.agent_id,
                connector_slug=args.connector_slug,
                client_call_id=args.client_call_id,
                method=args.method if args.method is not None else "POST",
                path=args.path if args.path is not None else "/",
                tool_name=args.tool_name,
                body=args.body,
                arguments=args.arguments,
                claimed_amount_micros=args.claimed_amount_micros,
            )
        except BaseException:
            self._revoke_if_task_stopped(binding)
            raise
        if res.get("status") in {"held_for_approval", "held", "unknown"}:
            self.revoke_session(binding.session_id)
        return res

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
            )
        self.revoke_session(binding.session_id)
        return prop

    async def _resolve_spawn_shas(
        self, mode: TaskMode, target_sha: str | None
    ) -> tuple[str | None, str | None]:
        norm_sha: str | None = None
        if mode == "review":
            if target_sha is None or not _HEX_40_RE.fullmatch(target_sha.strip()):
                raise ValidationError(
                    "invalid_target_sha", "review child task requires a 40-char hex target_sha."
                )
            norm_sha = target_sha.strip().lower()
            try:
                await asyncio.to_thread(self._company.git_ws.list_changed_paths, norm_sha, norm_sha)
            except SourdoughError as exc:
                raise NotFoundError(
                    "commit_not_found", f"Review target_sha not found: {norm_sha}"
                ) from exc
        elif target_sha is not None:
            raise ValidationError("unexpected_target_sha", "target_sha is only valid for review.")
        base_sha: str | None = (
            None
            if mode == "blind_research"
            else await asyncio.to_thread(self._company.git_ws.main_sha)
        )
        return norm_sha, base_sha

    async def _tool_spawn_task(
        self, tok_hash: str, binding: McpSessionBinding, args: _SpawnTaskArgs
    ) -> dict[str, object]:
        mode: TaskMode = args.mode if args.mode is not None else "standard"
        norm_sha, base_sha = await self._resolve_spawn_shas(mode, args.target_sha)
        title = self._company.scrubber.scrub_text(args.title.strip())
        instructions = self._company.scrubber.scrub_text(args.instructions.strip())
        agent_slug = args.agent_slug.strip()
        now, child_id = now_utc_str(self._company.clock), self._company.ids.new_id("task")
        with self._company.db.write_tx() as tx:
            _, policy = self._company.require_active_company(tx)
            parent = self._require_running_session_tx(tx, binding, tok_hash)
            child_depth = int(str(parent["depth"])) + 1
            if child_depth > _MAX_TASK_DEPTH:
                raise ValidationError("max_depth_exceeded", "Task nesting depth cannot exceed 3.")
            parent_prio = int(str(parent["priority"]))
            eff_prio = parent_prio if args.priority is None else args.priority
            if eff_prio < parent_prio:
                raise ValidationError(
                    "invalid_priority", f"Child priority ({eff_prio}) must be in {parent_prio}..3."
                )
            cnt_row = tx.fetchone(
                "SELECT COUNT(*) AS c FROM tasks WHERE parent_task_id = ?", (binding.task_id,)
            )
            if cnt_row is not None and int(str(cnt_row["c"])) >= policy.max_children_per_task:
                raise ConflictError("max_children_exceeded", "Task reached max_children_per_task.")
            ag = tx.fetchone("SELECT agent_id, status FROM agents WHERE slug = ?", (agent_slug,))
            if ag is None:
                raise NotFoundError("agent_not_found", f"Agent not found: {agent_slug!r}")
            if str(ag["status"]) != "active":
                raise ConflictError("agent_not_active", f"Agent {agent_slug!r} is not active.")
            if mode == "review" and str(ag["agent_id"]) == binding.agent_id:
                raise ForbiddenError("self_review_forbidden", "Agent cannot assign review to self.")
            created = insert_task_tx(
                tx,
                task_id=child_id,
                parent_task_id=binding.task_id,
                agent_id=str(ag["agent_id"]),
                mode=mode,
                priority=eff_prio,
                depth=child_depth,
                title=title,
                instructions=instructions,
                target_sha=norm_sha,
                base_sha=base_sha,
                now=now,
            )
            self._company.record_audit(
                tx,
                actor_type="agent",
                actor_id=binding.agent_id,
                event_type="task.spawned",
                resource_type="task",
                resource_id=child_id,
                detail={"parent_task_id": binding.task_id, "mode": mode, "depth": child_depth},
            )
        self._company.emit_event(
            "task.created", {"task_id": child_id, "parent_task_id": binding.task_id}
        )
        return created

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
                clean_sha.lower() if _HEX_40_RE.fullmatch(clean_sha) else clean_sha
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
        with self._company.db.write_tx() as tx:
            task = self._require_running_session_tx(tx, binding, tok_hash)
            parent_prio = int(str(task["priority"]))
            if args.task_template.priority < parent_prio:
                raise ValidationError(
                    "invalid_priority",
                    f"Trigger task priority ({args.task_template.priority}) cannot preempt caller "
                    f"({parent_prio}).",
                )
            return self._company.create_trigger(
                agent_id=binding.agent_id,
                kind=args.kind,
                schedule_expr=args.schedule_expr,
                task_template=tpl,
                next_fire_at=args.next_fire_at,
                precheck_cmd=args.precheck_cmd,
                actor_type="agent",
                actor_id=binding.agent_id,
            )

    def _tool_company_state(self, tok_hash: str, binding: McpSessionBinding) -> dict[str, object]:
        """Strictly read-only snapshot (zero DB mutations, live-session verified)."""
        with self._company.db.read_tx() as tx:
            self._require_running_session_tx(tx, binding, tok_hash)
            comp = self._company.require_company_row(tx)
            policy = policy_from_mapping(json.loads(str(comp["policy_json"])))
            task = tx.fetchone(
                "SELECT task_id, mode, status, priority, depth, latest_update_seq, updates_json, "
                "target_sha, base_sha, head_sha FROM tasks WHERE task_id = ?",
                (binding.task_id,),
            )
            if task is None:
                raise NotFoundError("task_not_found", f"Task not found: {binding.task_id}")
            children, children_trunc = tx.fetch_bounded(
                "SELECT task_id, agent_id, mode, status, title FROM tasks "
                "WHERE parent_task_id = ? ORDER BY created_at ASC",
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
            if binding.mode == "review":
                connectors: list[dict[str, object]] = []
                conn_trunc = False
            else:
                connectors, conn_trunc = tx.fetch_bounded(
                    "SELECT slug, kind, allowed_methods_json, allowed_paths_json, "
                    "allowed_tools_json, operation_rules_json FROM connectors "
                    "WHERE enabled = 1 ORDER BY slug ASC",
                    limit=50,
                )
        return {
            "company_status": comp["status"],
            "policy_limits": {
                "max_children_per_task": policy.max_children_per_task,
                "max_submit_attempts_per_session": policy.max_submit_attempts_per_session,
                "max_triggers_per_agent": policy.max_triggers_per_agent,
                "min_trigger_interval_seconds": policy.min_trigger_interval_seconds,
            },
            "task": {
                "task_id": task["task_id"],
                "mode": task["mode"],
                "status": task["status"],
                "priority": task["priority"],
                "depth": task["depth"],
                "latest_update_seq": task["latest_update_seq"],
                "updates": json.loads(str(task["updates_json"])),
                "target_sha": task["target_sha"],
                "base_sha": task["base_sha"],
                "head_sha": task["head_sha"],
            },
            "children": children,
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
