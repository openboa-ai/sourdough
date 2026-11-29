"""Legacy ScopedWorkflow/ScopedRun facade re-exporting canonical sandbox primitives."""

import json
import re
from collections.abc import Callable
from contextlib import closing
from dataclasses import asdict, dataclass
from hashlib import sha256

from .agent_desk import (
    LEGACY_DESK_LIMITS,
    PRODUCTION_DESK_LIMITS,
    DeskLimits,
    resolve_desk,
)
from .company import _connect
from .employment import DutyRefused, ExecutionClaim, WorkRunClaim
from .runtime.work_kernel import WorkKernelRefused, assert_run_fencing
from .sandbox import (
    DEFAULT_OFFLOAD_THRESHOLD_BYTES as DEFAULT_OFFLOAD_THRESHOLD_BYTES,
    _O_NOFOLLOW as _O_NOFOLLOW,
    _SAFE_ID as _SAFE_ID,
    _SANDBOX_EXEC as _SANDBOX_EXEC,
    AgentSession as AgentSession,
    DeskCommandLimits as DeskCommandLimits,
    _append_trace_event as _append_trace_event,
    _ensure_private_directory as _ensure_private_directory,
    _read_stream_bounded as _read_stream_bounded,
    _safe_segment as _safe_segment,
    _sbpl_quote as _sbpl_quote,
    build_desk_sandbox_profile as build_desk_sandbox_profile,
    create_agent_session as create_agent_session,
    has_desk_exec_grant as has_desk_exec_grant,
    offload_large_output as offload_large_output,
    run_desk_command_sandboxed as run_desk_command_sandboxed,
    run_in_desk_sandbox as run_in_desk_sandbox,
    session_trace_path as session_trace_path,
    traces_root as traces_root,
)
from .writer_lease import WriterLease


def tool(name: str, description: str, properties: dict) -> dict:
    return {
        "name": name,
        "description": description,
        "inputSchema": {
            "type": "object",
            "properties": properties,
            "required": sorted(properties),
            "additionalProperties": False,
        },
    }


@dataclass(frozen=True)
class ScopedWorkflow:
    purpose: str
    instruction: str
    tools: tuple[dict, ...]
    terminal_tool: str | tuple[str, ...]


class ScopedRun:
    """Outer Capability Broker exposing only company-selected tools for one AgentSession."""

    def __init__(
        self,
        writer: WriterLease,
        claim: ExecutionClaim,
        workflow: ScopedWorkflow,
        invoke: Callable[[str, dict], dict],
        *,
        context_current: Callable[[], bool] | None = None,
        offload_threshold_bytes: int | None = None,
        limits: DeskLimits | None = None,
    ):
        definitions = {item["name"]: item["inputSchema"] for item in workflow.tools}
        terminal = workflow.terminal_tool
        terminal_names = (terminal,) if isinstance(terminal, str) else terminal
        if (
            not 1 <= len(definitions) <= 24
            or len(definitions) != len(workflow.tools)
            or not terminal_names
            or any(name not in definitions for name in terminal_names)
            or len(set(terminal_names)) != len(terminal_names)
            or any(
                not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", name) for name in definitions
            )
            or not workflow.instruction.strip()
            or len(workflow.instruction.encode()) > 16_000
        ):
            raise DutyRefused("Invalid scoped workflow manifest")
        self._writer = writer
        self._claim = claim
        self._purpose = workflow.purpose
        self._invoke = invoke
        self._context_current = context_current
        self._offload_threshold_bytes = offload_threshold_bytes
        self._limits = (
            limits
            if limits is not None
            else (
                PRODUCTION_DESK_LIMITS
                if isinstance(claim, WorkRunClaim)
                else LEGACY_DESK_LIMITS
            )
        )
        self._call_seq = 0
        self._desk_revision, drafts = resolve_desk(
            writer,
            claim,
            workflow.purpose,
            include_drafts=True,
            limits=self._limits,
        )
        self._session = create_agent_session(writer, claim, workflow.purpose)
        manifest = {
            "run_id": claim.run_id,
            "desk_revision": self._desk_revision,
            "drafts": [asdict(draft) for draft in drafts],
            "instruction": workflow.instruction,
            "tools": workflow.tools,
            "terminal_tool": workflow.terminal_tool,
        }
        self._manifest = json.dumps(manifest, sort_keys=True, separators=(",", ":"))
        manifest_cap = 262_144 if isinstance(claim, WorkRunClaim) else 32_000
        if len(self._manifest.encode()) > manifest_cap:
            raise DutyRefused("Scoped workflow manifest exceeds the run budget")
        self._definitions = {
            item["name"]: item["inputSchema"]
            for item in json.loads(self._manifest)["tools"]
        }

    def _current_desk(self) -> str:
        revision, _ = resolve_desk(
            self._writer, self._claim, self._purpose, limits=self._limits
        )
        return revision

    def _verify_kernel_fencing(self) -> None:
        with closing(_connect(self._writer.store, "ro")) as database:
            database.execute("BEGIN")
            exists = database.execute(
                "SELECT 1 FROM work_runs WHERE run_id = ?", (self._session.run_id,)
            ).fetchone()
            if exists is None:
                return
            try:
                assert_run_fencing(
                    database,
                    self._session.run_id,
                    self._session.fencing_token,
                )
            except WorkKernelRefused as error:
                raise DutyRefused(
                    f"Run is fenced and no longer current: {error}"
                ) from error

    @property
    def claim(self) -> ExecutionClaim:
        return self._claim

    @property
    def session(self) -> AgentSession:
        return self._session

    def manifest(self) -> dict:
        if self._current_desk() != self._desk_revision:
            raise DutyRefused("The Agent Desk changed after the context was prepared")
        if self._context_current is not None and not self._context_current():
            raise DutyRefused("Scoped context changed before disclosure")
        return json.loads(self._manifest) | {
            "revision": sha256(self._manifest.encode()).hexdigest()
        }

    def call(self, name: str, arguments: dict) -> dict:
        self._call_seq += 1
        seq = self._call_seq
        arg_keys = sorted(arguments.keys()) if isinstance(arguments, dict) else []
        try:
            if not isinstance(name, str) or name not in self._definitions:
                raise DutyRefused("Tool is not available to this run")
            schema = self._definitions[name]
            if (
                not isinstance(arguments, dict)
                or not set(schema["required"])
                <= arguments.keys()
                <= schema["properties"].keys()
            ):
                raise DutyRefused("Tool request does not match the scoped manifest")
            if self._desk_revision != self._current_desk():
                raise DutyRefused(
                    "The Agent Desk changed after the context was prepared"
                )
            self._verify_kernel_fencing()
            result = self._invoke(name, arguments)
            if self._offload_threshold_bytes is not None:
                result = offload_large_output(
                    self._writer.store,
                    self._session,
                    name,
                    result,
                    seq=seq,
                    max_inline_bytes=self._offload_threshold_bytes,
                )
        except Exception as error:
            _append_trace_event(
                self._writer.store,
                self._session,
                seq=seq,
                tool_name=name if isinstance(name, str) else "<invalid>",
                status="refused",
                arg_keys=arg_keys,
                error_kind=type(error).__name__,
            )
            raise
        encoded = json.dumps(result, sort_keys=True, separators=(",", ":")).encode(
            "utf-8"
        )
        _append_trace_event(
            self._writer.store,
            self._session,
            seq=seq,
            tool_name=name,
            status="ok",
            arg_keys=arg_keys,
            result_sha256=sha256(encoded).hexdigest(),
        )
        return result
