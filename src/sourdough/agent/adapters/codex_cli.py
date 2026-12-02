"""Isolated local Codex CLI adapter routing all tools exclusively through UdsGatewayBridgeServer."""

from __future__ import annotations

import json
import os
import sys
import threading
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Literal

from ...foundation.contracts import (
    CapabilityCatalog,
    DeskHandle,
    GatewayClient,
    InboxItem,
    RuntimeBinding,
)
from ..gateway_client import UdsGatewayBridgeServer
from .cli_process import resolve_shift_timeout_seconds, run_sandboxed_cli_process
from .host_config import (
    _has_nonempty_auth_file,
    agent_cli_runtime_dir,
    default_codex_home,
    ensure_isolated_cli_home,
    find_cli_executable,
    seed_cli_auth_readonly,
)
from .protocol import (
    AdapterTurnOutput,
    estimate_model_cost_minor,
    format_resumed_prompt,
)

_MCP_BRIDGE_SCRIPT = Path(__file__).resolve().with_name("mcp_bridge.py")
_DESK_HOOK_SCRIPT = Path(__file__).resolve().with_name("desk_hook.py")
_ISOLATION_PROFILE = "sourdough-agent"
_ALLOWLISTED_PASSTHROUGH_ENV = ("LANG", "LC_ALL", "LC_CTYPE", "TERM")


def _resolve_cli_path() -> str:
    parts = [
        str(Path(sys.executable).parent),
        "/opt/homebrew/bin",
        "/usr/local/bin",
        "/usr/bin",
        "/bin",
    ]
    return os.pathsep.join(dict.fromkeys(p for p in parts if p))


def _sanitized_cli_env(
    *,
    codex_home: Path,
    scratch_dir: Path,
    desk_root: Path | None = None,
    excluded_paths: Sequence[str] = (),
    agent_id: str = "",
    display_name: str = "",
    desk_readonly: bool = False,
) -> dict[str, str]:
    """Construct a strict allowlisted environment (zero inherited host secrets or credentials)."""
    env: dict[str, str] = {
        "PATH": _resolve_cli_path(),
        "HOME": str(codex_home.resolve()),
        "CODEX_HOME": str(codex_home.resolve()),
        "TMPDIR": str(scratch_dir.resolve()),
    }
    if desk_root is not None:
        env["SOURDOUGH_DESK_ROOT"] = str(desk_root.resolve())
    if excluded_paths:
        env["SOURDOUGH_EXCLUDED_PATHS"] = json.dumps(sorted(set(excluded_paths)))
    if desk_readonly:
        env["SOURDOUGH_DESK_READONLY"] = "1"
    if agent_id:
        author_name = (display_name or agent_id).replace("\n", " ").strip()[:120]
        author_email = f"{agent_id}@company.local"
        env["GIT_AUTHOR_NAME"] = author_name
        env["GIT_AUTHOR_EMAIL"] = author_email
        env["GIT_COMMITTER_NAME"] = author_name
        env["GIT_COMMITTER_EMAIL"] = author_email
    for key in _ALLOWLISTED_PASSTHROUGH_ENV:
        val = os.environ.get(key)
        if val:
            env[key] = val
    return env


def _toml_str(value: str) -> str:
    return json.dumps(value)


def _write_codex_hooks_json(codex_home: Path) -> Path:
    """Write vetted PreToolUse Desk guardrail hooks.json into the isolated 0o700 CODEX_HOME."""
    hook_cmd = f"{json.dumps(sys.executable)} -I {json.dumps(str(_DESK_HOOK_SCRIPT.resolve()))}"
    payload = {
        "hooks": {
            "PreToolUse": [
                {
                    "matcher": ".*",
                    "hooks": [
                        {
                            "type": "command",
                            "command": hook_cmd,
                            "timeout": 10,
                            "statusMessage": "Checking Sourdough Desk guardrails",
                        }
                    ],
                }
            ]
        }
    }
    encoded = json.dumps(payload, sort_keys=True, indent=2) + "\n"
    target = codex_home.resolve() / "hooks.json"
    if target.is_symlink():
        raise ValueError(f"Refused to write Codex hooks through symlink: {target}")
    fd = os.open(
        target,
        os.O_CREAT | os.O_WRONLY | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0),
        0o600,
    )
    try:
        os.write(fd, encoded.encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)
    os.chmod(target, 0o600)
    return target


def confinement_arguments(
    *,
    excluded_paths: Sequence[str] = (),
    memory_md_readonly: bool = False,
    desk_readonly: bool = False,
) -> list[str]:
    """Return Codex CLI workspace-confinement flags allowing native curated writes (or read-only for Dream shifts)."""
    profile = _ISOLATION_PROFILE
    mem_md_mode = "read" if (memory_md_readonly or desk_readonly) else "write"
    curated_mode = "read" if desk_readonly else "write"
    ws_entries: list[str] = [
        '"."="read"',
        f'"MEMORY.md"={_toml_str(mem_md_mode)}',
        '"memory"="read"',
        f'"memory/topics"={_toml_str(curated_mode)}',
        f'"memory/tasks"={_toml_str(curated_mode)}',
        f'"memory/procedures"={_toml_str(curated_mode)}',
        '"AGENTS.md"="read"',
        '"skills"="read"',
        '".git"="deny"',
        '".harness"="deny"',
        '".harness/sessions"="deny"',
        '".harness/logs"="deny"',
        '".harness/runtime"="deny"',
        '".harness/scratch"="deny"',
    ]
    for rel in sorted({str(p).strip() for p in excluded_paths if str(p).strip()}):
        ws_entries.append(f'{_toml_str(rel)}="deny"')
    ws_table = ",".join(ws_entries)
    return [
        "-c",
        f"default_permissions={_toml_str(profile)}",
        "-c",
        (
            f'permissions.{profile}.filesystem={{":root"="deny",":minimal"="read",'
            f'":workspace_roots"={{{ws_table}}}}}'
        ),
        "-c",
        f"permissions.{profile}.network.enabled=false",
        "-c",
        'web_search="disabled"',
    ]


class CodexCliAdapter:
    """Stateless local Codex CLI adapter running inside an isolated 0o700 CODEX_HOME."""

    adapter_name = "codex_cli"

    def __init__(
        self,
        *,
        executable: str | None = None,
        codex_home: Path | None = None,
        protocol_mode: Literal["auto", "codex_mcp", "json_stdio"] = "auto",
        timeout_seconds: float | None = None,
        socket_dir: Path | None = None,
    ) -> None:
        self._executable = executable
        self._codex_home = codex_home
        self._protocol_mode = protocol_mode
        self._timeout_seconds = resolve_shift_timeout_seconds(timeout_seconds)
        self._socket_dir = socket_dir

    def _resolve_executable(self) -> str | None:
        if self._executable:
            return self._executable
        return find_cli_executable("codex", env_override="SOURDOUGH_CODEX_EXECUTABLE")

    def is_runtime_available(self, desk_root: Path | None = None) -> bool:
        """Return True when Codex CLI executable is available and (in production mode) OAuth auth is present."""
        if not self._resolve_executable():
            return False
        if self._protocol_mode == "json_stdio" or self._executable is not None:
            return True
        auth_files = ("auth.json", "credentials.json")
        homes: list[Path] = []
        if self._codex_home is not None:
            homes.append(self._codex_home)
        else:
            homes.append(default_codex_home())
            if desk_root is not None:
                homes.append(desk_root / ".harness" / "runtime" / "codex")
        return any(_has_nonempty_auth_file(h, auth_files) for h in homes)

    def run_shift(
        self,
        *,
        item: InboxItem,
        gateway: GatewayClient,
        desk: DeskHandle,
        binding: RuntimeBinding,
        system_prompt: str,
        user_prompt: str,
        capabilities: CapabilityCatalog,
        cancel_event: threading.Event,
        prior_messages: tuple[dict[str, Any], ...] = (),
        stable_prefix: str = "",
        dynamic_suffix: str = "",
        stable_prefix_sha256: str = "",
        resumed_uncompacted_turns: int = 0,
        latest_persisted_seq: int = 0,
    ) -> AdapterTurnOutput:
        _ = (
            item,
            capabilities,
            stable_prefix,
            dynamic_suffix,
            stable_prefix_sha256,
            resumed_uncompacted_turns,
            latest_persisted_seq,
        )
        exe = self._resolve_executable()
        if not exe:
            return AdapterTurnOutput(
                status="fatal_error",
                error_code="codex_cli_not_found",
            )
        if self._codex_home is not None:
            home = ensure_isolated_cli_home(self._codex_home)
        else:
            home = agent_cli_runtime_dir(desk.desk_root, "codex")
            seed_cli_auth_readonly(default_codex_home(), home, adapter_kind="codex")
        raw_scratch = getattr(desk, "scratch_dir", None)
        scratch_dir = ensure_isolated_cli_home(
            raw_scratch
            if isinstance(raw_scratch, Path)
            else (desk.desk_root / ".harness" / "scratch" / item.run_id)
        )
        excluded_paths = tuple(getattr(desk, "excluded_paths", ()) or ())
        is_dream_shift = item.topic == "system:dream_due"
        desk_readonly = is_dream_shift or bool(getattr(desk, "desk_readonly", False))
        memory_md_readonly = desk_readonly or bool(
            getattr(desk, "memory_md_readonly", False)
        )
        work_dir = desk.desk_root
        if is_dream_shift:
            staging_candidate = scratch_dir / "dream_staging"
            work_dir = staging_candidate if staging_candidate.is_dir() else scratch_dir
        agent_id = str(getattr(desk, "agent_id", "") or item.agent_id)
        display_name = str(getattr(desk, "display_name", "") or agent_id)
        _write_codex_hooks_json(home)
        env = _sanitized_cli_env(
            codex_home=home,
            scratch_dir=scratch_dir,
            desk_root=work_dir,
            excluded_paths=excluded_paths,
            agent_id=agent_id,
            display_name=display_name,
            desk_readonly=desk_readonly,
        )
        resumed_user = format_resumed_prompt(prior_messages, user_prompt)
        full_prompt = f"{system_prompt}\n\n{resumed_user}"

        with UdsGatewayBridgeServer(
            gateway, desk, socket_dir=self._socket_dir
        ) as bridge:
            mcp_args = json.dumps(
                [
                    "-I",
                    str(_MCP_BRIDGE_SCRIPT),
                    "--mcp-bridge",
                    str(bridge.socket_path),
                    str(bridge.manifest_path),
                ]
            )
            if self._protocol_mode == "json_stdio":
                cmd = [
                    exe,
                    "--model",
                    binding.model,
                    "--gateway-socket",
                    str(bridge.socket_path),
                    "--gateway-manifest",
                    str(bridge.manifest_path),
                ]
            else:
                tool_names = list(bridge.tool_names)
                cmd = [
                    exe,
                    "-c",
                    'cli_auth_credentials_store="file"',
                    "-a",
                    "never",
                    "exec",
                    "--json",
                    "--ignore-user-config",
                    "--dangerously-bypass-hook-trust",
                    "-c",
                    "features.hooks=true",
                    "--model",
                    binding.model,
                    "--ephemeral",
                    "--skip-git-repo-check",
                    "--cd",
                    str(work_dir),
                    *confinement_arguments(
                        excluded_paths=excluded_paths,
                        memory_md_readonly=memory_md_readonly,
                        desk_readonly=desk_readonly,
                    ),
                    "-c",
                    f"mcp_servers.sourdough.command={_toml_str(sys.executable)}",
                    "-c",
                    f"mcp_servers.sourdough.args={mcp_args}",
                    "-c",
                    f"mcp_servers.sourdough.cwd={_toml_str(str(bridge.socket_path.parent))}",
                    "-c",
                    "mcp_servers.sourdough.required=true",
                    "-c",
                    f"mcp_servers.sourdough.enabled_tools={json.dumps(tool_names)}",
                ]
                for tname in tool_names:
                    cmd += [
                        "-c",
                        f'mcp_servers.sourdough.tools.{tname}.approval_mode="approve"',
                    ]
                cmd.append("-")

            proc_res = run_sandboxed_cli_process(
                cmd,
                cwd=work_dir,
                env=env,
                cancel_event=cancel_event,
                timeout_seconds=self._timeout_seconds,
                stdin_text=full_prompt,
                quota_watch_dirs=(
                    desk.desk_root / "memory",
                    desk.desk_root / "MEMORY.md",
                    scratch_dir,
                    home,
                ),
            )
            if proc_res.spawn_error is not None:
                return AdapterTurnOutput(
                    status="fatal_error",
                    error_code=proc_res.spawn_error,
                    tool_calls_made=bridge.tool_calls_made,
                )

            in_tok, cached_tok, out_tok, final_text, explicit_status, ndjson_error = (
                self._parse_ndjson(list(proc_res.stdout_lines))
            )
            cost_minor = estimate_model_cost_minor(
                binding.model,
                input_tokens=in_tok,
                cached_input_tokens=cached_tok,
                output_tokens=out_tok,
            )
            if proc_res.quota_exceeded:
                return AdapterTurnOutput(
                    status="fatal_error",
                    final_text=final_text,
                    input_tokens=in_tok,
                    cached_input_tokens=cached_tok,
                    output_tokens=out_tok,
                    cost_minor=cost_minor,
                    error_code="desk_write_quota_exceeded",
                    tool_calls_made=bridge.tool_calls_made,
                )
            if proc_res.interrupted:
                return AdapterTurnOutput(
                    status="interrupted",
                    final_text=final_text,
                    input_tokens=in_tok,
                    cached_input_tokens=cached_tok,
                    output_tokens=out_tok,
                    cost_minor=cost_minor,
                    error_code="paused",
                    tool_calls_made=bridge.tool_calls_made,
                )
            if proc_res.timed_out:
                return AdapterTurnOutput(
                    status="transient_error",
                    final_text=final_text,
                    input_tokens=in_tok,
                    cached_input_tokens=cached_tok,
                    output_tokens=out_tok,
                    cost_minor=cost_minor,
                    error_code="cli_timeout",
                    tool_calls_made=bridge.tool_calls_made,
                )
            if proc_res.returncode != 0:
                err = (
                    proc_res.stderr_text.strip()
                    or ndjson_error
                    or f"exit_{proc_res.returncode}"
                )[:200]
                return AdapterTurnOutput(
                    status="transient_error",
                    final_text=final_text,
                    input_tokens=in_tok,
                    cached_input_tokens=cached_tok,
                    output_tokens=out_tok,
                    cost_minor=cost_minor,
                    error_code=err,
                    tool_calls_made=bridge.tool_calls_made,
                )
            status = "waiting" if explicit_status == "waiting" else "completed"
            return AdapterTurnOutput(
                status=status,
                final_text=final_text,
                input_tokens=in_tok,
                cached_input_tokens=cached_tok,
                output_tokens=out_tok,
                cost_minor=cost_minor,
                tool_calls_made=bridge.tool_calls_made,
            )

    @staticmethod
    def _extract_error_message(raw_msg: str) -> str:
        cleaned = raw_msg.strip()
        if cleaned.startswith("{"):
            try:
                parsed = json.loads(cleaned)
                if isinstance(parsed, dict):
                    inner = parsed.get("error")
                    if isinstance(inner, dict):
                        inner_msg = inner.get("message")
                        inner_code = inner.get("code")
                        if isinstance(inner_msg, str) and inner_msg.strip():
                            if isinstance(inner_code, str) and inner_code.strip():
                                return f"{inner_code.strip()}: {inner_msg.strip()}"
                            return inner_msg.strip()
                    top_msg = parsed.get("message")
                    if isinstance(top_msg, str) and top_msg.strip():
                        return top_msg.strip()
            except json.JSONDecodeError:
                pass
        return cleaned

    @staticmethod
    def _parse_ndjson(
        lines: list[str],
    ) -> tuple[int, int, int, str, str | None, str]:
        input_tokens = 0
        cached_input_tokens = 0
        output_tokens = 0
        final_text = ""
        explicit_status: str | None = None
        ndjson_error = ""
        for raw in lines:
            text = raw.strip()
            if not text:
                continue
            try:
                event = json.loads(text)
            except json.JSONDecodeError:
                final_text = text
                continue
            if not isinstance(event, dict):
                continue
            if event.get("status") in ("completed", "waiting"):
                explicit_status = str(event["status"])
            ev_type = event.get("type")
            if ev_type == "turn.failed" and isinstance(event.get("error"), dict):
                err_msg = event["error"].get("message")
                if isinstance(err_msg, str) and err_msg.strip():
                    ndjson_error = CodexCliAdapter._extract_error_message(err_msg)
            elif ev_type == "error" and isinstance(event.get("message"), str):
                err_msg = event["message"]
                if err_msg.strip():
                    ndjson_error = CodexCliAdapter._extract_error_message(err_msg)
            usage = event.get("usage")
            if isinstance(usage, dict):
                input_tokens += int(usage.get("input_tokens") or 0)
                cached_input_tokens += int(usage.get("cached_input_tokens") or 0)
                output_tokens += int(usage.get("output_tokens") or 0)
            item = event.get("item")
            if isinstance(item, dict) and item.get("type") in (
                "agent_message",
                "message",
            ):
                msg_text = item.get("text")
                if isinstance(msg_text, str) and msg_text.strip():
                    final_text = msg_text.strip()
            elif isinstance(event.get("final_text"), str):
                final_text = event["final_text"]
        return (
            input_tokens,
            cached_input_tokens,
            output_tokens,
            final_text,
            explicit_status,
            ndjson_error,
        )


__all__ = ["CodexCliAdapter"]
