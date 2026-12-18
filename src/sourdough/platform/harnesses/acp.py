"""Universal Agent Client Protocol (`acp`) driver built on `agent-client-protocol` SDK."""

from __future__ import annotations

import asyncio
import re
from typing import TYPE_CHECKING, Final

import acp
from acp import schema

from sourdough.domain.errors import ForbiddenError, ValidationError
from sourdough.platform.harnesses.registry import (
    HarnessInvocation,
    try_parse_session_id,
    validate_session_id,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from sourdough.domain.ports import SandboxProcess
    from sourdough.domain.types import GuestPaths, WorkerRunSpec
    from sourdough.platform.harnesses.usage import UsageAccumulator

_SANDBOX_TOOL_KINDS: Final[frozenset[str]] = frozenset(
    {"read", "edit", "delete", "move", "search", "execute", "fetch"}
)
_QUESTION_EXACT_TOKENS: Final[frozenset[str]] = frozenset(
    {
        "ask_question",
        "ask_user_question",
        "ask_user",
        "user_question",
        "request_user_input",
        "clarify",
        "model_confirm",
        "skip_question",
    }
)
_QUESTION_PREFIXES: Final[tuple[str, ...]] = (
    "ask_question",
    "ask_user_question",
    "ask_user",
    "user_question",
    "request_user_input",
    "clarify_",
    "interaction_",
    "model_confirm_",
)
_QUESTION_IDENT_SUBSTRINGS: Final[tuple[str, ...]] = (
    "ask_user_question",
    "request_user_input",
    "ask_question",
    "skip_question",
    "ask_user",
)


def _norm_token(raw: object) -> str:
    if not isinstance(raw, str) or not raw.strip():
        return ""
    split_camel = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", raw)
    split_camel = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", split_camel)
    return re.sub(r"[^a-z0-9]+", "_", split_camel.lower()).strip("_")


def _matches_question_token(token: str, *, allow_ident_substrings: bool) -> bool:
    if not token:
        return False
    if token in _QUESTION_EXACT_TOKENS or token.startswith(_QUESTION_PREFIXES):
        return True
    if allow_ident_substrings:
        return any(sub in token for sub in _QUESTION_IDENT_SUBSTRINGS)
    return "ask_question" in token or "skip_question" in token


def _is_disguised_user_question(
    tool_call: schema.ToolCallUpdate, options: Sequence[schema.PermissionOption]
) -> bool:
    """Detect interactive user questions disguised as tool permission prompts."""
    kind_tok = _norm_token(getattr(tool_call, "kind", None))
    ident_fields: list[object] = [
        getattr(tool_call, "name", None),
        getattr(tool_call, "tool_call_id", None),
        *(getattr(opt, "option_id", None) for opt in options),
    ]
    if any(
        _matches_question_token(_norm_token(raw), allow_ident_substrings=True)
        for raw in ident_fields
    ):
        return True
    if kind_tok in _SANDBOX_TOOL_KINDS:
        return False
    label_fields: list[object] = [
        getattr(tool_call, "title", None),
        *(getattr(opt, "name", None) for opt in options),
    ]
    return any(
        _matches_question_token(_norm_token(raw), allow_ident_substrings=False)
        for raw in label_fields
    )


def _deny_host_callback(method: str) -> ForbiddenError:
    return ForbiddenError(
        "acp_host_callback_denied",
        f"Host-side ACP callback {method!r} is forbidden; execute strictly inside sandbox.",
    )


class _HeadlessAcpClient:
    """Fail-closed headless ACP Client denying host filesystem/terminal escape callbacks."""

    def __init__(
        self,
        acc: UsageAccumulator,
        on_log: Callable[[str], None],
        *,
        allow_sandbox_tools: bool = True,
        on_activity: Callable[[], None] | None = None,
    ) -> None:
        self._acc = acc
        self._on_log = on_log
        self._allow_sandbox_tools = allow_sandbox_tools
        self._on_activity = on_activity
        self._chunks: list[str] = []

    def on_connect(self, conn: acp.Agent) -> None:
        """Accept connection notification without holding mutable global state."""
        _ = conn

    async def session_update(
        self,
        session_id: str,
        update: object,
        **_kwargs: object,
    ) -> None:
        """Record streamed ACP message chunks and signal live progress on every update."""
        _ = session_id
        if self._on_activity is not None:
            self._on_activity()
        if isinstance(update, schema.AgentMessageChunk):
            content = update.content
            if isinstance(content, schema.TextContentBlock) and content.text:
                self._chunks.append(content.text)
                self._acc.last_summary = "".join(self._chunks).strip()[:2000]
                self._on_log(content.text)

    async def request_permission(
        self,
        session_id: str,
        tool_call: schema.ToolCallUpdate,
        options: list[schema.PermissionOption],
        **_kwargs: object,
    ) -> schema.RequestPermissionResponse:
        """Approve strictly inside-sandbox actions when permitted; deny disguised user questions."""
        _ = session_id
        if self._on_activity is not None:
            self._on_activity()
        if self._allow_sandbox_tools and not _is_disguised_user_question(tool_call, options):
            for opt in options:
                if opt.kind in {"allow_once", "allow_always"}:
                    return schema.RequestPermissionResponse(
                        outcome=schema.AllowedOutcome(option_id=opt.option_id)
                    )
        return schema.RequestPermissionResponse(outcome=schema.DeniedOutcome())

    async def mcp_message(
        self,
        server_id: str,
        request_id: str,
        method: str,
        params: dict[str, object] | None = None,
        session_id: str | None = None,
        tool_call_id: str | None = None,
        **_kwargs: object,
    ) -> schema.MessageMcpResponse:
        """Deny client-bridged MCP messages (agents connect directly to Worker Plane `/mcp`)."""
        _ = (server_id, request_id, method, params, session_id, tool_call_id)
        raise _deny_host_callback("mcp_message")

    async def write_text_file(
        self, session_id: str, path: str, content: str, **_kwargs: object
    ) -> schema.WriteTextFileResponse | None:
        """Deny host filesystem writes."""
        _ = (session_id, path, content)
        raise _deny_host_callback("fs/write_text_file")

    async def read_text_file(
        self,
        session_id: str,
        path: str,
        line: int | None = None,
        limit: int | None = None,
        **_kwargs: object,
    ) -> schema.ReadTextFileResponse:
        """Deny host filesystem reads."""
        _ = (session_id, path, line, limit)
        raise _deny_host_callback("fs/read_text_file")

    async def create_terminal(
        self,
        session_id: str,
        command: str,
        args: list[str] | None = None,
        env: list[schema.EnvVariable] | None = None,
        cwd: str | None = None,
        output_byte_limit: int | None = None,
        **_kwargs: object,
    ) -> schema.CreateTerminalResponse:
        """Deny host terminal creation."""
        _ = (session_id, command, args, env, cwd, output_byte_limit)
        raise _deny_host_callback("terminal/create")

    async def terminal_output(
        self, session_id: str, terminal_id: str, **_kwargs: object
    ) -> schema.TerminalOutputResponse:
        """Deny host terminal output access."""
        _ = (session_id, terminal_id)
        raise _deny_host_callback("terminal/output")

    async def release_terminal(
        self, session_id: str, terminal_id: str, **_kwargs: object
    ) -> schema.ReleaseTerminalResponse | None:
        """Deny host terminal release."""
        _ = (session_id, terminal_id)
        raise _deny_host_callback("terminal/release")

    async def wait_for_terminal_exit(
        self, session_id: str, terminal_id: str, **_kwargs: object
    ) -> schema.WaitForTerminalExitResponse:
        """Deny host terminal wait."""
        _ = (session_id, terminal_id)
        raise _deny_host_callback("terminal/wait_for_exit")

    async def kill_terminal(
        self, session_id: str, terminal_id: str, **_kwargs: object
    ) -> schema.KillTerminalResponse | None:
        """Deny host terminal kill."""
        _ = (session_id, terminal_id)
        raise _deny_host_callback("terminal/kill")

    async def create_elicitation(
        self, message: str, mode: schema.ElicitationMode, **_kwargs: object
    ) -> schema.CreateElicitationResponse:
        """Deny interactive host elicitations (use `sourdough_request_decision` instead)."""
        _ = (message, mode)
        raise _deny_host_callback("elicitation/create")

    async def complete_elicitation(self, elicitation_id: str, **_kwargs: object) -> None:
        """Ignore elicitation completion notifications."""
        _ = elicitation_id

    async def auth_status_update(
        self,
        state: str,
        accounts: list[schema.AuthAccount] | None = None,
        **_kwargs: object,
    ) -> None:
        """Ignore auth status notifications."""
        _ = (state, accounts)

    async def ext_method(self, method: str, params: dict[str, object]) -> dict[str, object]:
        """Deny unknown host extension methods."""
        _ = params
        raise _deny_host_callback(f"ext/{method}")

    async def ext_notification(self, method: str, params: dict[str, object]) -> None:
        """Ignore unknown extension notifications."""
        _ = (method, params)


class AcpHarnessDriver:
    """Universal portable ACP driver launching any ACP-compatible binary inside the `Sandbox`."""

    @property
    def driver_id(self) -> str:
        """Return `acp`."""
        return "acp"

    @property
    def default_provider(self) -> str | None:
        """Return None (provider depends on configured ACP agent binary)."""
        return None

    def prepare_invocation(
        self,
        spec: WorkerRunSpec,
        guest_paths: GuestPaths,
    ) -> HarnessInvocation:
        """Read `command` argv from `harness_options` and prepare stdio ACP launch."""
        _ = guest_paths
        opts = dict(spec.harness_options)
        raw_cmd = opts.get("command")
        if (
            not isinstance(raw_cmd, list)
            or not raw_cmd
            or not all(isinstance(part, str) and part.strip() for part in raw_cmd)
        ):
            raise ValidationError(
                "invalid_acp_command",
                "ACP harness requires harness_options['command'] as a non-empty list of strings.",
            )
        env_pairs: list[tuple[str, str]] = [
            ("SOURDOUGH_MCP_TOKEN", spec.mcp_token),
        ]
        if guest_paths.config_dir:
            env_pairs.append(("SOURDOUGH_HARNESS_HOME", guest_paths.config_dir))
        return HarnessInvocation(
            command=tuple(str(p) for p in raw_cmd),
            env=tuple(env_pairs),
            use_acp_stdio=True,
            writable_config_dir=bool(guest_paths.config_dir),
        )

    def parse_output_line(self, line: str, acc: UsageAccumulator) -> None:
        """ACP parses structured RPC notifications directly rather than raw stdout lines."""
        _ = (line, acc)


def _non_neg_int(val: object) -> int | None:
    if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
        return val
    return None


def _record_prompt_usage(
    acc: UsageAccumulator,
    prompt_resp: object,
    *,
    resumed: bool = False,
) -> None:
    usage = getattr(prompt_resp, "usage", None)
    if usage is None:
        return
    in_tok = _non_neg_int(getattr(usage, "input_tokens", None))
    out_tok = _non_neg_int(getattr(usage, "output_tokens", None))
    cached_read_tok = _non_neg_int(getattr(usage, "cached_read_tokens", None))
    cached_write_tok = _non_neg_int(getattr(usage, "cached_write_tokens", None))
    thought_tok = _non_neg_int(getattr(usage, "thought_tokens", None))
    raw_in = in_tok or 0
    cached_read = cached_read_tok or 0
    cached_write = cached_write_tok or 0
    out = (out_tok or 0) + (thought_tok or 0)
    if raw_in == 0 and cached_read == 0 and cached_write == 0 and out == 0:
        return
    if resumed:
        # ACP does not specify whether `load_session` + `prompt` reports per-turn delta or
        # cumulative session usage; refuse to double-count or fabricate cost (LlmBudgetProxy stays
        # authoritative whenever configured).
        acc.usage_priceable = False
        return
    acc.set_totals(
        input_tokens=raw_in,
        cached_input_tokens=cached_read,
        output_tokens=out,
        cache_write_tokens=cached_write,
    )
    if cached_read > 0 or cached_write > 0:
        # ACP `Usage` does not declare whether `input_tokens` is inclusive of or disjoint from
        # `cached_read_tokens` / `cached_write_tokens`; keep raw counts lossless and mark unpriced.
        acc.usage_priceable = False


async def run_acp_session(
    *,
    proc: SandboxProcess,
    spec: WorkerRunSpec,
    guest_paths: GuestPaths,
    acc: UsageAccumulator,
    on_log: Callable[[str], None],
) -> None:
    """Drive one ACP JSON-RPC 2.0 session over the sandboxed process's stdio streams."""
    if proc.stdin is None or proc.stdout is None:
        raise ValidationError("acp_pipes_missing", "SandboxProcess missing stdin/stdout for ACP.")
    client: acp.Client = _HeadlessAcpClient(
        acc,
        on_log,
        on_activity=spec.activity_pulse.beat if spec.activity_pulse is not None else None,
    )
    conn = acp.connect_to_agent(client, proc.stdin, proc.stdout)
    try:
        init_resp = await conn.initialize(protocol_version=acp.PROTOCOL_VERSION)
        caps = getattr(init_resp, "agent_capabilities", None)
        supports_load = getattr(caps, "load_session", None) is not False
        mcp_url = f"{spec.worker_plane_url.rstrip('/')}/mcp"
        mcp_server = schema.HttpMcpServer(
            name="sourdough",
            url=mcp_url,
            headers=[schema.HttpHeader(name="Authorization", value=f"Bearer {spec.mcp_token}")],
        )
        active_session_id: str | None = None
        load_fn = getattr(conn, "load_session", None)
        if spec.resume_session_id:
            if not callable(load_fn):
                raise ValidationError(
                    "acp_resume_unsupported",
                    "ACP connection does not support load_session for session resume.",
                )
            clean_sid = validate_session_id(spec.resume_session_id)
            await load_fn(
                session_id=clean_sid,
                cwd=guest_paths.work_dir,
                mcp_servers=[mcp_server],
            )
            active_session_id = clean_sid
        else:
            new_sess = await conn.new_session(
                cwd=guest_paths.work_dir,
                mcp_servers=[mcp_server],
            )
            parsed_id = try_parse_session_id(new_sess.session_id)
            if parsed_id is None:
                raise ValidationError(
                    "acp_invalid_session_id",
                    "ACP agent returned an invalid session_id.",
                )
            active_session_id = parsed_id
        if spec.resume_session_id or supports_load:
            acc.session_id = active_session_id
        prompt_resp = await conn.prompt(
            session_id=active_session_id,
            prompt=[schema.TextContentBlock(text=spec.prompt)],
        )
        _record_prompt_usage(acc, prompt_resp, resumed=bool(spec.resume_session_id))
    finally:
        with_close = getattr(conn, "close", None)
        if callable(with_close):
            maybe = with_close()
            if asyncio.iscoroutine(maybe):
                await maybe
