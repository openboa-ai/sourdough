"""Isolated local Codex CLI adapter routing all tools exclusively through UdsGatewayBridgeServer."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from pathlib import Path
from typing import Literal

from ...foundation.contracts import (
    CapabilityCatalog,
    DeskHandle,
    GatewayClient,
    RuntimeBinding,
    WakeEnvelope,
)
from ..gateway_client import UdsGatewayBridgeServer
from .host_config import (
    default_codex_home,
    ensure_isolated_cli_home,
    find_cli_executable,
)
from .protocol import AdapterTurnOutput, estimate_model_cost_minor

_MCP_BRIDGE_SCRIPT = Path(__file__).resolve().with_name("mcp_bridge.py")
_ISOLATION_PROFILE = "sourdough-agent"
_STRIPPED_ENV_KEYS = frozenset(
    {
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "SOURDOUGH_STORE_PATH",
        "SOURDOUGH_VAULT_SECRET",
    }
)


def _resolve_cli_path() -> str:
    existing = os.environ.get("PATH", "")
    parts = [
        str(Path(sys.executable).parent),
        "/opt/homebrew/bin",
        "/usr/local/bin",
        *(existing.split(os.pathsep) if existing else []),
        *os.defpath.split(os.pathsep),
    ]
    return os.pathsep.join(dict.fromkeys(p for p in parts if p))


def _sanitized_cli_env(*, codex_home: Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in _STRIPPED_ENV_KEYS}
    env["CODEX_HOME"] = str(codex_home)
    env["PATH"] = _resolve_cli_path()
    return env


def _toml_str(value: str) -> str:
    return json.dumps(value)


def confinement_arguments() -> list[str]:
    """Return Codex CLI workspace-confinement flags matching Sourdough's Zone 1 Desk boundary."""
    profile = _ISOLATION_PROFILE
    return [
        "-c",
        f"default_permissions={_toml_str(profile)}",
        "-c",
        f'permissions.{profile}.filesystem={{":root"="deny",":minimal"="read",":workspace_roots"={{"."="read",".desk"="deny"}}}}',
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
        timeout_seconds: float = 180.0,
        socket_dir: Path | None = None,
    ) -> None:
        self._executable = executable
        self._codex_home = codex_home
        self._protocol_mode = protocol_mode
        self._timeout_seconds = timeout_seconds
        self._socket_dir = socket_dir

    def _resolve_executable(self) -> str | None:
        if self._executable:
            return self._executable
        return find_cli_executable("codex", env_override="SOURDOUGH_CODEX_EXECUTABLE")

    def run_shift(
        self,
        *,
        envelope: WakeEnvelope,
        gateway: GatewayClient,
        desk: DeskHandle,
        binding: RuntimeBinding,
        system_prompt: str,
        user_prompt: str,
        capabilities: CapabilityCatalog,
        cancel_event: threading.Event,
    ) -> AdapterTurnOutput:
        _ = capabilities
        exe = self._resolve_executable()
        if not exe:
            return AdapterTurnOutput(
                status="fatal_error",
                error_code="codex_cli_not_found",
            )
        home = ensure_isolated_cli_home(self._codex_home or default_codex_home())
        env = _sanitized_cli_env(codex_home=home)
        full_prompt = f"{system_prompt}\n\n{user_prompt}"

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
                    "--model",
                    binding.model,
                    "--ephemeral",
                    "--skip-git-repo-check",
                    "--cd",
                    str(desk.desk_root),
                    *confinement_arguments(),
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

            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=str(desk.desk_root),
                env=env,
                text=True,
                encoding="utf-8",
            )
            if proc.stdin is not None:
                try:
                    proc.stdin.write(full_prompt)
                    proc.stdin.close()
                except OSError:
                    pass

            stdout_lines: list[str] = []
            stderr_chunks: list[str] = []

            def _drain_stdout() -> None:
                if proc.stdout is None:
                    return
                for line in proc.stdout:
                    stdout_lines.append(line)

            def _drain_stderr() -> None:
                if proc.stderr is None:
                    return
                stderr_chunks.append(proc.stderr.read())

            t_out = threading.Thread(target=_drain_stdout, daemon=True)
            t_err = threading.Thread(target=_drain_stderr, daemon=True)
            t_out.start()
            t_err.start()

            elapsed = 0.0
            step = 0.05
            interrupted = False
            timed_out = False
            while proc.poll() is None:
                if cancel_event.is_set():
                    interrupted = True
                    proc.terminate()
                    break
                if elapsed >= self._timeout_seconds:
                    timed_out = True
                    proc.terminate()
                    break
                cancel_event.wait(step)
                elapsed += step

            try:
                proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=2.0)

            t_out.join(timeout=2.0)
            t_err.join(timeout=2.0)

            in_tok, cached_tok, out_tok, final_text, explicit_status = (
                self._parse_ndjson(stdout_lines)
            )
            cost_minor = estimate_model_cost_minor(
                binding.model,
                input_tokens=in_tok,
                cached_input_tokens=cached_tok,
                output_tokens=out_tok,
            )
            if interrupted:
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
            if timed_out:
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
            if proc.returncode != 0:
                err = ("".join(stderr_chunks).strip() or f"exit_{proc.returncode}")[
                    :200
                ]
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
    def _parse_ndjson(lines: list[str]) -> tuple[int, int, int, str, str | None]:
        input_tokens = 0
        cached_input_tokens = 0
        output_tokens = 0
        final_text = ""
        explicit_status: str | None = None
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
        )


__all__ = ["CodexCliAdapter"]
