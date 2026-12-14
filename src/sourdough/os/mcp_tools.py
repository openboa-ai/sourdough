"""L2 Streamable HTTP JSON-RPC 2.0 `/mcp` server and per-session `mcp_token` registry."""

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
from typing import TYPE_CHECKING, Final

from sourdough.kernel.clock import now_utc_str, parse_utc
from sourdough.kernel.errors import (
    AuthError,
    ConflictError,
    ForbiddenError,
    NotFoundError,
    SourdoughError,
    ValidationError,
)
from sourdough.os.session_ops import MODE_TOOLS
from sourdough.os.validators import (
    VALID_FINDING_SEVERITIES,
    VALID_TRIGGER_KINDS,
    policy_from_mapping,
    scrub_json_value,
)

if TYPE_CHECKING:
    import pathlib
    from collections.abc import Mapping

    from sourdough.boundary.db import ReadSqlTx
    from sourdough.kernel.types import FindingSeverity, TaskMode, TriggerKind
    from sourdough.os.company import CompanyService
    from sourdough.os.merge_gate import MergeGate
    from sourdough.os.proposals import ProposalService

_MCP_PROTOCOL_VERSION: Final[str] = "2025-03-26"
_MAX_MCP_BODY_BYTES: Final[int] = 4 * 1024 * 1024
_MAX_JSON_DEPTH: Final[int] = 64
_MAX_TASK_DEPTH: Final[int] = 3
_HEX_64_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}\Z")
_HEX_40_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-fA-F]{40}\Z")
_VALID_TASK_MODES: Final[frozenset[str]] = frozenset({"standard", "review", "blind_research"})
_VALID_TRIGGER_MODES: Final[frozenset[str]] = frozenset({"standard", "blind_research"})
_VALID_REVIEW_OUTCOMES: Final[frozenset[str]] = frozenset({"approved", "changes_requested"})

_TOOL_SCHEMAS: Final[dict[str, dict[str, object]]] = {
    "sourdough_submit": {
        "name": "sourdough_submit",
        "description": "Submit completed workspace changes to the deterministic Merge Gate.",
        "inputSchema": {
            "type": "object",
            "required": ["summary", "expected_update_seq"],
            "properties": {
                "summary": {"type": "string", "minLength": 1},
                "expected_update_seq": {"type": "integer", "minimum": 0},
            },
            "additionalProperties": False,
        },
    },
    "sourdough_external_call": {
        "name": "sourdough_external_call",
        "description": "Execute an allowlisted outbound connector call via OutboundGateway.",
        "inputSchema": {
            "type": "object",
            "required": ["connector_slug", "client_call_id"],
            "properties": {
                "connector_slug": {"type": "string", "minLength": 1},
                "client_call_id": {"type": "string", "minLength": 1},
                "method": {"type": "string"},
                "path": {"type": "string"},
                "tool_name": {"type": "string"},
                "body": {},
                "arguments": {"type": "object"},
                "claimed_amount_micros": {"type": "integer", "minimum": 0},
            },
            "additionalProperties": False,
        },
    },
    "sourdough_request_decision": {
        "name": "sourdough_request_decision",
        "description": "Escalate an unresolvable product or strategic decision to the founder.",
        "inputSchema": {
            "type": "object",
            "required": ["title", "summary"],
            "properties": {
                "title": {"type": "string", "minLength": 1},
                "summary": {"type": "string", "minLength": 1},
                "options": {"type": "array", "items": {"type": "string"}},
            },
            "additionalProperties": False,
        },
    },
    "sourdough_spawn_task": {
        "name": "sourdough_spawn_task",
        "description": "Spawn a scoped child task for an active teammate (depth <= 3).",
        "inputSchema": {
            "type": "object",
            "required": ["agent_slug", "title", "instructions"],
            "properties": {
                "agent_slug": {"type": "string", "minLength": 1},
                "title": {"type": "string", "minLength": 1},
                "instructions": {"type": "string", "minLength": 1},
                "mode": {"type": "string", "enum": ["standard", "review", "blind_research"]},
                "priority": {"type": "integer", "enum": [1, 2, 3]},
                "target_sha": {"type": "string"},
            },
            "additionalProperties": False,
        },
    },
    "sourdough_record_finding": {
        "name": "sourdough_record_finding",
        "description": "Record an evidence-backed Finding or clean-room review outcome.",
        "inputSchema": {
            "type": "object",
            "required": ["severity", "title", "summary"],
            "properties": {
                "severity": {"type": "string", "enum": ["info", "warning", "critical"]},
                "title": {"type": "string", "minLength": 1},
                "summary": {"type": "string", "minLength": 1},
                "evidence": {"type": "object"},
                "dedup_key": {"type": "string"},
                "reviewed_sha": {"type": "string"},
                "outcome": {"type": "string", "enum": ["approved", "changes_requested"]},
            },
            "additionalProperties": False,
        },
    },
    "sourdough_schedule_trigger": {
        "name": "sourdough_schedule_trigger",
        "description": "Register a $0-idle cron or one-shot timer trigger for this agent.",
        "inputSchema": {
            "type": "object",
            "required": ["kind", "schedule_expr", "next_fire_at", "task_template"],
            "properties": {
                "kind": {"type": "string", "enum": ["cron", "timer"]},
                "schedule_expr": {"type": "string", "minLength": 1},
                "next_fire_at": {"type": "string", "minLength": 1},
                "task_template": {"type": "object"},
                "precheck_cmd": {"type": "array", "items": {"type": "string"}},
            },
            "additionalProperties": False,
        },
    },
    "sourdough_company_state": {
        "name": "sourdough_company_state",
        "description": "Strictly read-only snapshot of task updates, children, findings, limits.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
}

_TOOL_ALLOWED_KEYS: Final[dict[str, frozenset[str]]] = {
    "sourdough_submit": frozenset({"summary", "expected_update_seq"}),
    "sourdough_external_call": frozenset(
        {
            "connector_slug",
            "client_call_id",
            "method",
            "path",
            "tool_name",
            "body",
            "arguments",
            "claimed_amount_micros",
        }
    ),
    "sourdough_request_decision": frozenset({"title", "summary", "options"}),
    "sourdough_spawn_task": frozenset(
        {"agent_slug", "title", "instructions", "mode", "priority", "target_sha"}
    ),
    "sourdough_record_finding": frozenset(
        {"severity", "title", "summary", "evidence", "dedup_key", "reviewed_sha", "outcome"}
    ),
    "sourdough_schedule_trigger": frozenset(
        {"kind", "schedule_expr", "next_fire_at", "task_template", "precheck_cmd"}
    ),
    "sourdough_company_state": frozenset(),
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


def _jsonrpc_ok(req_id: object, result: dict[str, object]) -> dict[str, object]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _jsonrpc_err(req_id: object, code: int, message: str) -> dict[str, object]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def _req_str(args: Mapping[str, object], key: str) -> str:
    val = args.get(key)
    if not isinstance(val, str) or not val.strip():
        raise ValidationError("invalid_argument", f"Argument {key!r} must be a non-empty string.")
    return val


def _opt_str(args: Mapping[str, object], key: str) -> str | None:
    val = args.get(key)
    if val is None:
        return None
    if not isinstance(val, str):
        raise ValidationError("invalid_argument", f"Argument {key!r} must be a string.")
    return val


def _req_int(args: Mapping[str, object], key: str) -> int:
    val = args.get(key)
    if isinstance(val, bool) or not isinstance(val, int):
        raise ValidationError("invalid_argument", f"Argument {key!r} must be an integer.")
    return val


def _opt_int(args: Mapping[str, object], key: str) -> int | None:
    val = args.get(key)
    if val is None:
        return None
    if isinstance(val, bool) or not isinstance(val, int):
        raise ValidationError("invalid_argument", f"Argument {key!r} must be an integer.")
    return val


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
        self._company.register_pause_hook(self.revoke_all)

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
            return None, (413, _jsonrpc_err(None, -32600, "MCP request exceeds 4 MiB limit."))
        try:
            msg = json.loads(
                raw_body.decode("utf-8"),
                parse_constant=_reject_non_finite,
                parse_float=_parse_finite_float,
            )
            _check_json_depth(msg)
        except UnicodeDecodeError, json.JSONDecodeError, RecursionError, ValueError:
            return None, (400, _jsonrpc_err(None, -32700, "Parse error: expected finite JSON."))
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
            return None, (400, _jsonrpc_err(None, -32600, "Invalid JSON-RPC 2.0 envelope."))
        method = msg.get("method")
        if not isinstance(method, str) or not method.strip():
            return None, (400, _jsonrpc_err(None, -32600, "JSON-RPC method must be non-empty str."))
        is_notif = method.startswith("notifications/")
        if is_notif:
            if "id" in msg:
                return None, (400, _jsonrpc_err(None, -32600, "Notifications must not include id."))
            return msg, None
        if "id" not in msg:
            return None, (400, _jsonrpc_err(None, -32600, "JSON-RPC requests require an id."))
        rid = msg.get("id")
        if isinstance(rid, bool) or not isinstance(rid, (str, int)):
            return None, (400, _jsonrpc_err(None, -32600, "JSON-RPC id must be string or int."))
        return msg, None

    async def handle_jsonrpc(
        self, *, bearer_token: str, raw_body: bytes
    ) -> tuple[int, dict[str, object] | None]:
        """Handle one Streamable HTTP JSON-RPC 2.0 POST `/mcp` request."""
        tok_hash, binding = self._authenticate(bearer_token)
        msg, err_resp = self._parse_jsonrpc_envelope(raw_body)
        if err_resp is not None or msg is None:
            return err_resp if err_resp is not None else (400, _jsonrpc_err(None, -32600, "Bad"))
        method = str(msg["method"])
        if method.startswith("notifications/"):
            return 202, None
        req_id = msg["id"]
        params = msg.get("params")
        if (
            method in {"initialize", "ping", "tools/list"}
            and params is not None
            and not isinstance(params, dict)
        ):
            return 200, _jsonrpc_err(req_id, -32602, "params must be a JSON object.")
        if method == "initialize":
            return 200, _jsonrpc_ok(
                req_id,
                {
                    "protocolVersion": _MCP_PROTOCOL_VERSION,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "sourdough-os", "version": "3.0.0"},
                },
            )
        if method == "ping":
            return 200, _jsonrpc_ok(req_id, {})
        if method == "tools/list":
            tools = [_TOOL_SCHEMAS[name] for name in MODE_TOOLS[binding.mode]]
            return 200, _jsonrpc_ok(req_id, {"tools": tools})
        if method == "tools/call":
            return 200, await self._handle_tool_call(tok_hash, binding, req_id, params)
        safe_method = self._company.scrubber.scrub_text(method)[:64]
        return 200, _jsonrpc_err(req_id, -32601, f"Method not found: {safe_method!r}")

    async def _handle_tool_call(
        self, tok_hash: str, binding: McpSessionBinding, req_id: object, params: object
    ) -> dict[str, object]:
        if not isinstance(params, dict):
            return _jsonrpc_err(req_id, -32602, "tools/call params must be an object.")
        name = params.get("name")
        raw_args = params.get("arguments", {})
        if not isinstance(name, str) or not isinstance(raw_args, dict):
            return _jsonrpc_err(req_id, -32602, "tools/call requires string name and object args.")
        if name not in MODE_TOOLS[binding.mode]:
            return _jsonrpc_err(
                req_id, -32003, f"Tool {name!r} forbidden in mode {binding.mode!r}."
            )
        unknown_keys = set(raw_args) - _TOOL_ALLOWED_KEYS[name]
        if unknown_keys:
            return _jsonrpc_err(
                req_id, -32602, f"Unexpected tool arguments: {sorted(unknown_keys)}"
            )
        try:
            payload = await self._dispatch_tool(tok_hash, binding, name, raw_args)
        except AuthError:
            raise
        except SourdoughError as exc:
            err_obj: dict[str, object] = {
                "error": {
                    "code": exc.code,
                    "message": self._company.scrubber.scrub_text(exc.message),
                }
            }
            return _jsonrpc_ok(
                req_id,
                {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(err_obj, sort_keys=True, allow_nan=False),
                        }
                    ],
                    "structuredContent": err_obj,
                    "isError": True,
                },
            )
        safe = scrub_json_value(self._company.scrubber, payload)
        safe_dict = safe if isinstance(safe, dict) else {"result": safe}
        return _jsonrpc_ok(
            req_id,
            {
                "content": [
                    {"type": "text", "text": json.dumps(safe_dict, sort_keys=True, allow_nan=False)}
                ],
                "structuredContent": safe_dict,
                "isError": False,
            },
        )

    async def _dispatch_tool(
        self,
        tok_hash: str,
        binding: McpSessionBinding,
        name: str,
        args: Mapping[str, object],
    ) -> dict[str, object]:
        if name == "sourdough_company_state":
            return self._tool_company_state(tok_hash, binding)
        with self._company.db.read_tx() as tx:
            self._require_running_session_tx(tx, binding, tok_hash)
        if name == "sourdough_submit":
            return await self._tool_submit(binding, args)
        if name == "sourdough_external_call":
            return await self._tool_external_call(binding, args)
        if name == "sourdough_request_decision":
            return self._tool_request_decision(tok_hash, binding, args)
        if name == "sourdough_spawn_task":
            return await self._tool_spawn_task(tok_hash, binding, args)
        if name == "sourdough_record_finding":
            return self._tool_record_finding(tok_hash, binding, args)
        if name == "sourdough_schedule_trigger":
            return self._tool_schedule_trigger(tok_hash, binding, args)
        raise ForbiddenError("unknown_tool", f"Unknown tool: {name!r}")

    async def _tool_submit(
        self, binding: McpSessionBinding, args: Mapping[str, object]
    ) -> dict[str, object]:
        summary = _req_str(args, "summary")
        expected_seq = _req_int(args, "expected_update_seq")
        if expected_seq < 0:
            raise ValidationError("invalid_argument", "expected_update_seq must be >= 0.")
        res = await self._merge_gate.submit_from_worker(
            session_id=binding.session_id,
            task_id=binding.task_id,
            clone_dir=binding.clone_dir,
            summary=summary,
            expected_update_seq=expected_seq,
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
        self, binding: McpSessionBinding, args: Mapping[str, object]
    ) -> dict[str, object]:
        raw_mcp_args = args.get("arguments")
        if raw_mcp_args is not None and not isinstance(raw_mcp_args, dict):
            raise ValidationError("invalid_argument", "arguments must be a JSON object.")
        raw_method = _opt_str(args, "method")
        if raw_method is not None and not raw_method.strip():
            raise ValidationError("invalid_argument", "method cannot be empty.")
        raw_path = _opt_str(args, "path")
        if raw_path is not None and not raw_path.strip():
            raise ValidationError("invalid_argument", "path cannot be empty.")
        claimed = _opt_int(args, "claimed_amount_micros")
        if claimed is not None and claimed < 0:
            raise ValidationError("invalid_argument", "claimed_amount_micros must be >= 0.")
        try:
            res = await self._proposals.execute_outbound_action(
                session_id=binding.session_id,
                task_id=binding.task_id,
                agent_id=binding.agent_id,
                connector_slug=_req_str(args, "connector_slug"),
                client_call_id=_req_str(args, "client_call_id"),
                method=raw_method if raw_method is not None else "POST",
                path=raw_path if raw_path is not None else "/",
                tool_name=_opt_str(args, "tool_name"),
                body=args.get("body"),
                arguments=raw_mcp_args,
                claimed_amount_micros=claimed,
            )
        except BaseException:
            self._revoke_if_task_stopped(binding)
            raise
        if res.get("status") in {"held_for_approval", "held", "unknown"}:
            self.revoke_session(binding.session_id)
        return res

    def _tool_request_decision(
        self, tok_hash: str, binding: McpSessionBinding, args: Mapping[str, object]
    ) -> dict[str, object]:
        raw_opts = args.get("options", ())
        if isinstance(raw_opts, (str, bytes)) or not isinstance(raw_opts, (list, tuple)):
            raise ValidationError("invalid_argument", "options must be a list of strings.")
        if not all(isinstance(o, str) for o in raw_opts):
            raise ValidationError("invalid_argument", "options entries must be strings.")
        opts = tuple(str(o) for o in raw_opts)
        with self._company.db.write_tx() as tx:
            self._require_running_session_tx(tx, binding, tok_hash)
            prop = self._proposals.request_decision(
                session_id=binding.session_id,
                task_id=binding.task_id,
                agent_id=binding.agent_id,
                title=_req_str(args, "title"),
                summary=_req_str(args, "summary"),
                options=opts,
            )
        self.revoke_session(binding.session_id)
        return prop

    def _validate_spawn_args(
        self, args: Mapping[str, object]
    ) -> tuple[str, str, str, TaskMode, str | None, int | None]:
        agent_slug = _req_str(args, "agent_slug").strip()
        title = self._company.scrubber.scrub_text(_req_str(args, "title").strip())
        instructions = self._company.scrubber.scrub_text(_req_str(args, "instructions").strip())
        raw_mode = _opt_str(args, "mode")
        if raw_mode is None:
            mode: TaskMode = "standard"
        else:
            clean_mode = raw_mode.strip()
            if clean_mode not in _VALID_TASK_MODES:
                raise ValidationError("invalid_mode", f"Unsupported task mode: {raw_mode!r}")
            mode = (
                "review"
                if clean_mode == "review"
                else ("blind_research" if clean_mode == "blind_research" else "standard")
            )
        raw_sha = _opt_str(args, "target_sha")
        norm_sha: str | None = None
        if mode == "review":
            if raw_sha is None or not _HEX_40_RE.fullmatch(raw_sha.strip()):
                raise ValidationError(
                    "invalid_target_sha", "review child task requires a 40-char hex target_sha."
                )
            norm_sha = raw_sha.strip().lower()
        elif raw_sha is not None:
            raise ValidationError("unexpected_target_sha", "target_sha is only valid for review.")
        return agent_slug, title, instructions, mode, norm_sha, _opt_int(args, "priority")

    async def _tool_spawn_task(
        self, tok_hash: str, binding: McpSessionBinding, args: Mapping[str, object]
    ) -> dict[str, object]:
        agent_slug, title, instructions, mode, norm_sha, req_prio = self._validate_spawn_args(args)
        if mode == "review" and norm_sha is not None:
            try:
                await asyncio.to_thread(self._company.git_ws.list_changed_paths, norm_sha, norm_sha)
            except SourdoughError as exc:
                raise NotFoundError(
                    "commit_not_found", f"Review target_sha not found: {norm_sha}"
                ) from exc
        base_sha: str | None = (
            None
            if mode == "blind_research"
            else await asyncio.to_thread(self._company.git_ws.main_sha)
        )
        now, child_id = now_utc_str(self._company.clock), self._company.ids.new_id("task")
        with self._company.db.write_tx() as tx:
            _, policy = self._company.require_active_company(tx)
            parent = self._require_running_session_tx(tx, binding, tok_hash)
            child_depth = int(str(parent["depth"])) + 1
            if child_depth > _MAX_TASK_DEPTH:
                raise ValidationError("max_depth_exceeded", "Task nesting depth cannot exceed 3.")
            parent_prio = int(str(parent["priority"]))
            eff_prio = parent_prio if req_prio is None else req_prio
            if eff_prio not in {1, 2, 3} or eff_prio < parent_prio:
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
            tx.execute(
                "INSERT INTO tasks (task_id, parent_task_id, agent_id, mode, priority, depth, "
                "title, instructions, target_sha, base_sha, status, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?)",
                (
                    child_id,
                    binding.task_id,
                    str(ag["agent_id"]),
                    mode,
                    eff_prio,
                    child_depth,
                    title,
                    instructions,
                    norm_sha,
                    base_sha,
                    now,
                    now,
                ),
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
            created = tx.fetchone("SELECT * FROM tasks WHERE task_id = ?", (child_id,))
        self._company.emit_event(
            "task.created", {"task_id": child_id, "parent_task_id": binding.task_id}
        )
        return dict(created) if created is not None else {"task_id": child_id}

    def _tool_record_finding(
        self, tok_hash: str, binding: McpSessionBinding, args: Mapping[str, object]
    ) -> dict[str, object]:
        raw_sev = _req_str(args, "severity").strip()
        if raw_sev not in VALID_FINDING_SEVERITIES:
            raise ValidationError("invalid_finding", f"Invalid severity: {raw_sev!r}")
        severity: FindingSeverity = (
            "critical" if raw_sev == "critical" else ("warning" if raw_sev == "warning" else "info")
        )
        raw_ev = args.get("evidence")
        if raw_ev is not None and not isinstance(raw_ev, dict):
            raise ValidationError("invalid_finding", "evidence must be an object.")
        evidence: dict[str, object] = dict(raw_ev) if isinstance(raw_ev, dict) else {}
        reviewed_sha = _opt_str(args, "reviewed_sha")
        outcome = _opt_str(args, "outcome")
        if reviewed_sha is not None:
            clean_sha = reviewed_sha.strip()
            evidence["reviewed_sha"] = (
                clean_sha.lower() if _HEX_40_RE.fullmatch(clean_sha) else clean_sha
            )
        if outcome is not None:
            if outcome.strip() not in _VALID_REVIEW_OUTCOMES:
                raise ValidationError("invalid_finding", f"Invalid review outcome: {outcome!r}")
            evidence["outcome"] = outcome.strip()
        with self._company.db.write_tx() as tx:
            self._require_running_session_tx(tx, binding, tok_hash)
            return self._company.record_finding(
                severity=severity,
                title=_req_str(args, "title"),
                summary=_req_str(args, "summary"),
                evidence=evidence,
                task_id=binding.task_id,
                session_id=binding.session_id,
                agent_id=binding.agent_id,
                dedup_key=_opt_str(args, "dedup_key"),
            )

    def _validate_trigger_args(
        self, args: Mapping[str, object]
    ) -> tuple[TriggerKind, dict[str, object], int, str, list[str] | None]:
        raw_kind = _req_str(args, "kind").strip()
        if raw_kind not in VALID_TRIGGER_KINDS:
            raise ValidationError("invalid_trigger", f"Unsupported trigger kind: {raw_kind!r}")
        kind: TriggerKind = "cron" if raw_kind == "cron" else "timer"
        tpl = args.get("task_template")
        if not isinstance(tpl, dict):
            raise ValidationError("invalid_trigger", "task_template must be a JSON object.")
        raw_tpl_mode = tpl.get("mode", "standard")
        if not isinstance(raw_tpl_mode, str) or raw_tpl_mode not in _VALID_TRIGGER_MODES:
            raise ValidationError(
                "invalid_trigger", "task_template.mode must be 'standard' or 'blind_research'."
            )
        raw_prio = tpl.get("priority", 3)
        if isinstance(raw_prio, bool) or not isinstance(raw_prio, int) or raw_prio not in {1, 2, 3}:
            raise ValidationError("invalid_trigger", "task_template.priority must be 1, 2, or 3.")
        next_fire = _req_str(args, "next_fire_at")
        raw_pre = args.get("precheck_cmd")
        pre_cmd: list[str] | None = None
        if raw_pre is not None:
            if isinstance(raw_pre, (str, bytes)) or not isinstance(raw_pre, list):
                raise ValidationError("invalid_precheck_cmd", "precheck_cmd must be list of str.")
            if not all(isinstance(x, str) for x in raw_pre):
                raise ValidationError("invalid_precheck_cmd", "precheck_cmd entries must be str.")
            pre_cmd = list(raw_pre)
        return kind, tpl, raw_prio, next_fire, pre_cmd

    def _tool_schedule_trigger(
        self, tok_hash: str, binding: McpSessionBinding, args: Mapping[str, object]
    ) -> dict[str, object]:
        kind, tpl, raw_prio, next_fire, pre_cmd = self._validate_trigger_args(args)
        now_dt = self._company.clock.now_utc()
        if kind == "cron":
            try:
                fire_dt = parse_utc(next_fire)
            except ValueError as exc:
                raise ValidationError("invalid_trigger", "next_fire_at must be valid UTC.") from exc
            if fire_dt < now_dt:
                raise ValidationError(
                    "invalid_trigger", "Agent cron trigger next_fire_at cannot be in the past."
                )
        with self._company.db.write_tx() as tx:
            task = self._require_running_session_tx(tx, binding, tok_hash)
            parent_prio = int(str(task["priority"]))
            if raw_prio < parent_prio:
                raise ValidationError(
                    "invalid_priority",
                    f"Trigger task priority ({raw_prio}) cannot preempt caller ({parent_prio}).",
                )
            return self._company.create_trigger(
                agent_id=binding.agent_id,
                kind=kind,
                schedule_expr=_req_str(args, "schedule_expr"),
                task_template=tpl,
                next_fire_at=next_fire,
                precheck_cmd=pre_cmd,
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
