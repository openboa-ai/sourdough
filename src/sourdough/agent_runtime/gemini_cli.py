"""Isolated Google Gemini CLI runtime adapter over Sourdough's private UDS OuterToolBroker."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from time import time_ns
from typing import Literal

from ._http import render_context_system_prompt
from .broker_bridge import UdsToolBrokerServer as _UdsToolBrokerServer
from .host_config import (
    default_isolated_gemini_home,
    discover_gemini_executable,
    ensure_private_runtime_dir,
)
from .protocol import (
    PROVIDER_GEMINI_CLI,
    AdapterEvent,
    AdapterManifest,
    AgentProfileBinding,
    AgentProfileMismatch,
    AgentRuntimeRefused,
    AgentTransportInterrupted,
    OuterToolBroker,
    ShiftRequest,
    ShiftResult,
    TokenUsage,
)

_VALID_PROTOCOL_MODES = frozenset({"auto", "gemini_mcp", "shim"})


def _resolve_gemini_cli_path() -> str:
    parts = [
        str(Path(sys.executable).parent),
        "/opt/homebrew/bin",
        "/usr/local/bin",
        *os.defpath.split(os.pathsep),
    ]
    return os.pathsep.join(list(dict.fromkeys(p for p in parts if p)))


def _resolve_gemini_home(explicit: Path | None) -> Path:
    """Strictly resolve Sourdough's isolated Gemini CLI home (NEVER falls back to ~/.gemini)."""
    if explicit is not None:
        return ensure_private_runtime_dir(explicit)
    env_home = os.environ.get("SOURDOUGH_GEMINI_HOME", "").strip()
    if env_home:
        return ensure_private_runtime_dir(Path(env_home))
    return ensure_private_runtime_dir(default_isolated_gemini_home())


class GeminiCliAdapter:
    """Subprocess Google Gemini CLI adapter mediating all tools through Sourdough's OuterToolBroker."""

    def __init__(
        self,
        *,
        executable: tuple[str, ...] = ("gemini",),
        protocol_mode: Literal["auto", "gemini_mcp", "shim"] = "auto",
        gemini_home: Path | None = None,
    ) -> None:
        if not executable or not all(
            isinstance(part, str) and part for part in executable
        ):
            raise AgentRuntimeRefused(
                "GeminiCliAdapter requires a non-empty executable"
            )
        if protocol_mode not in _VALID_PROTOCOL_MODES:
            raise AgentRuntimeRefused(
                f"Unsupported GeminiCliAdapter protocol_mode: {protocol_mode}"
            )
        self._executable = tuple(executable)
        self._protocol_mode = protocol_mode
        self._gemini_home = gemini_home
        self._manifest = AdapterManifest(
            provider=PROVIDER_GEMINI_CLI,
            adapter_revision="gemini-cli-mcp-v1",
            transport="local_cli",
            supports_tool_mediation=True,
            supports_usage_accounting=True,
            supports_sandbox_desk=True,
        )

    @property
    def manifest(self) -> AdapterManifest:
        return self._manifest

    def _is_gemini_mcp_mode(self) -> bool:
        if self._protocol_mode == "gemini_mcp":
            return True
        if self._protocol_mode == "shim":
            return False
        exe0 = Path(self._executable[0]).name
        return exe0 == "gemini"

    def run_shift(
        self,
        profile: AgentProfileBinding,
        request: ShiftRequest,
        broker: OuterToolBroker,
    ) -> ShiftResult:
        if profile.provider != PROVIDER_GEMINI_CLI:
            raise AgentProfileMismatch(
                f"GeminiCliAdapter cannot run provider '{profile.provider}'"
            )

        events: list[AdapterEvent] = [
            AdapterEvent(
                kind="started",
                recorded_at_ns=time_ns(),
                payload={"provider": PROVIDER_GEMINI_CLI, "model": profile.model},
            )
        ]

        gemini_mcp = self._is_gemini_mcp_mode()
        sock_dir = Path(tempfile.mkdtemp(prefix="sd-gcli-", dir="/tmp"))
        os.chmod(sock_dir, 0o700)
        sock_path = sock_dir / "broker.sock"
        server = _UdsToolBrokerServer(sock_path, broker)
        server.start()
        try:
            iso_home = _resolve_gemini_home(self._gemini_home)
            has_isolated_tools = any(
                spec.requires_desk_isolation() for spec in request.tools
            )
            if request.desk_path is not None and not has_isolated_tools:
                request.desk_path.mkdir(parents=True, exist_ok=True)
                os.chmod(request.desk_path, 0o700)
                cwd = str(request.desk_path)
            else:
                cwd = str(sock_dir)

            env: dict[str, str] = {
                "PATH": _resolve_gemini_cli_path(),
                "HOME": str(iso_home),
                "GEMINI_CLI_HOME": str(iso_home),
                "XDG_CONFIG_HOME": str(iso_home / ".config"),
                "SOURDOUGH_BROKER_SOCKET": str(sock_path),
                "SOURDOUGH_MODEL": profile.model,
                "SOURDOUGH_RUN_ID": request.run_id,
                "SOURDOUGH_TURN_ID": request.turn_id,
                "NO_COLOR": "1",
            }
            py_path = os.environ.get("PYTHONPATH", "").strip()
            if py_path:
                env["PYTHONPATH"] = py_path

            if gemini_mcp:
                tools_manifest_path = sock_dir / "mcp_tools.json"
                tools_manifest = [
                    {
                        "name": spec.name,
                        "description": spec.description,
                        "inputSchema": spec.parameters,
                    }
                    for spec in request.tools
                ]
                tools_manifest_path.write_text(
                    json.dumps(tools_manifest, sort_keys=True, separators=(",", ":")),
                    encoding="utf-8",
                )
                os.chmod(tools_manifest_path, 0o600)

                bridge_entry = str(
                    (Path(__file__).resolve().parent / "_mcp_bridge.py").resolve()
                )
                mcp_args = [
                    "-I",
                    bridge_entry,
                    "--mcp-bridge",
                    str(sock_path),
                    str(tools_manifest_path),
                ]
                # Write scoped workspace MCP settings into the isolated shift directory.
                dot_gemini = Path(cwd) / ".gemini"
                dot_gemini.mkdir(parents=True, exist_ok=True)
                settings_path = dot_gemini / "settings.json"
                settings_path.write_text(
                    json.dumps(
                        {
                            "mcpServers": {
                                "sourdough": {
                                    "command": sys.executable,
                                    "args": mcp_args,
                                    "cwd": str(sock_dir),
                                    "trust": True,
                                }
                            }
                        },
                        sort_keys=True,
                    ),
                    encoding="utf-8",
                )

                exe0 = self._executable[0]
                is_explicit_path = "/" in exe0 or os.sep in exe0 or Path(exe0).is_file()
                if Path(exe0).name == "gemini":
                    if is_explicit_path:
                        gemini_bin = exe0
                    else:
                        detected = discover_gemini_executable()
                        if not detected.path:
                            raise AgentRuntimeRefused(
                                "Google Gemini CLI is not installed; install it or configure its path in Sourdough Settings"
                            )
                        gemini_bin = detected.path
                    prefix_cmd = [gemini_bin]
                else:
                    prefix_cmd = list(self._executable)

                prompt = (
                    f"{render_context_system_prompt(request)}\n\n"
                    f"Instruction:\n{request.instruction}\n"
                )
                command = [
                    *prefix_cmd,
                    "--model",
                    profile.model,
                    "--output-format",
                    "stream-json",
                    "--yolo",
                    "-p",
                    prompt,
                ]
                stdin_payload = ""
            else:
                command = list(self._executable)
                stdin_payload = json.dumps(
                    {
                        "model": profile.model,
                        "system": render_context_system_prompt(request),
                        "instruction": request.instruction,
                        "broker_socket": str(sock_path),
                        "tools": [
                            {
                                "name": spec.name,
                                "description": spec.description,
                                "parameters": spec.parameters,
                            }
                            for spec in request.tools
                        ],
                    },
                    sort_keys=True,
                    separators=(",", ":"),
                )

            try:
                proc = subprocess.run(
                    command,
                    input=stdin_payload,
                    capture_output=True,
                    text=True,
                    timeout=request.timeout_seconds,
                    cwd=cwd,
                    env=env,
                    check=False,
                )
            except subprocess.TimeoutExpired as error:
                raise AgentTransportInterrupted("Gemini CLI shift timed out") from error
            except OSError as error:
                raise AgentTransportInterrupted(
                    f"Gemini CLI failed to launch ({type(error).__name__})"
                ) from error

            explicit_output_text = ""
            messages: list[str] = []
            failed_message = ""
            total_usage = TokenUsage(0, 0)
            parsed_any = False

            for raw_line in proc.stdout.splitlines():
                stripped = raw_line.strip()
                if not stripped:
                    continue
                try:
                    event_obj = json.loads(stripped)
                except json.JSONDecodeError:
                    continue
                if not isinstance(event_obj, dict):
                    continue
                parsed_any = True
                event_type = str(event_obj.get("type") or "")

                usage_obj = event_obj.get("usage") or event_obj.get("stats")
                if isinstance(usage_obj, dict):
                    in_tok = int(
                        usage_obj.get("input_tokens")
                        or usage_obj.get("promptTokenCount")
                        or 0
                    )
                    out_tok = int(
                        usage_obj.get("output_tokens")
                        or usage_obj.get("candidatesTokenCount")
                        or 0
                    )
                    cached_tok = int(
                        usage_obj.get("cached_input_tokens")
                        or usage_obj.get("cached")
                        or usage_obj.get("cachedContentTokenCount")
                        or 0
                    )
                    if in_tok or out_tok:
                        round_usage = TokenUsage(
                            input_tokens=in_tok,
                            output_tokens=out_tok,
                            cached_input_tokens=cached_tok,
                        )
                        total_usage = total_usage + round_usage
                        broker.record_usage(round_usage)
                        events.append(
                            AdapterEvent(
                                kind="usage",
                                recorded_at_ns=time_ns(),
                                payload={
                                    "input_tokens": round_usage.input_tokens,
                                    "cached_input_tokens": round_usage.cached_input_tokens,
                                    "output_tokens": round_usage.output_tokens,
                                },
                            )
                        )

                if event_type in ("message", "assistant") and isinstance(
                    event_obj.get("content"), str
                ):
                    if event_obj.get("role", "assistant") == "assistant":
                        messages.append(event_obj["content"])
                elif isinstance(event_obj.get("response"), str):
                    explicit_output_text = event_obj["response"]
                elif isinstance(event_obj.get("output_text"), str):
                    explicit_output_text = event_obj["output_text"]
                elif (
                    event_type in ("error", "result")
                    and event_obj.get("status") == "error"
                ):
                    err_val = event_obj.get("error") or event_obj.get("message")
                    failed_message = str(err_val or "Gemini CLI error")

            if server.last_fatal_error is not None:
                raise server.last_fatal_error
            if server.last_refusal is not None:
                raise server.last_refusal

            if proc.returncode != 0:
                detail = failed_message or (proc.stderr or "").strip()[:200]
                raise AgentTransportInterrupted(
                    f"Gemini CLI exited with status {proc.returncode}: {detail}"
                )

            if explicit_output_text:
                output_text = explicit_output_text
            elif messages:
                output_text = "".join(messages).strip()
            elif not parsed_any:
                output_text = proc.stdout.strip()
            else:
                output_text = ""

            events.extend(broker.events)
            events.append(
                AdapterEvent(
                    kind="terminal",
                    recorded_at_ns=time_ns(),
                    payload={"output_chars": len(output_text)},
                )
            )
            return ShiftResult(
                provider=PROVIDER_GEMINI_CLI,
                model=profile.model,
                run_id=request.run_id,
                turn_id=request.turn_id,
                output_text=output_text,
                usage=total_usage,
                tool_calls_executed=broker.call_count,
                events=tuple(events),
            )
        finally:
            server.stop()
            shutil.rmtree(sock_dir, ignore_errors=True)


__all__ = ["GeminiCliAdapter"]
