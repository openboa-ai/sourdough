"""Isolated local Gemini CLI adapter routing all tools exclusively through UdsGatewayBridgeServer."""

from __future__ import annotations

import json
import os
import subprocess
import threading
from pathlib import Path

from ...foundation.contracts import (
    CapabilityCatalog,
    DeskHandle,
    GatewayClient,
    RuntimeBinding,
    WakeEnvelope,
)
from ..gateway_client import UdsGatewayBridgeServer
from .host_config import (
    default_gemini_home,
    ensure_isolated_cli_home,
    find_cli_executable,
)
from .protocol import AdapterTurnOutput, estimate_model_cost_minor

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


class GeminiCliAdapter:
    """Stateless local Gemini CLI adapter running inside an isolated 0o700 GEMINI_CLI_HOME."""

    adapter_name = "gemini_cli"

    def __init__(
        self,
        *,
        executable: str | None = None,
        gemini_home: Path | None = None,
        timeout_seconds: float = 180.0,
        socket_dir: Path | None = None,
    ) -> None:
        self._executable = executable
        self._gemini_home = gemini_home
        self._timeout_seconds = timeout_seconds
        self._socket_dir = socket_dir

    def _resolve_executable(self) -> str | None:
        if self._executable:
            return self._executable
        return find_cli_executable("gemini", env_override="SOURDOUGH_GEMINI_EXECUTABLE")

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
                error_code="gemini_cli_not_found",
            )
        home = ensure_isolated_cli_home(self._gemini_home or default_gemini_home())
        env = {k: v for k, v in os.environ.items() if k not in _STRIPPED_ENV_KEYS}
        env["GEMINI_CLI_HOME"] = str(home)
        full_prompt = f"{system_prompt}\n\n{user_prompt}"

        with UdsGatewayBridgeServer(
            gateway, desk, socket_dir=self._socket_dir
        ) as bridge:
            env["SOURDOUGH_GATEWAY_SOCKET"] = str(bridge.socket_path)
            env["SOURDOUGH_GATEWAY_MANIFEST"] = str(bridge.manifest_path)
            cmd = [
                exe,
                "--model",
                binding.model,
                "--output-format",
                "json",
                "-p",
                full_prompt,
            ]
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=str(desk.desk_root),
                env=env,
                text=True,
                encoding="utf-8",
            )
            stdout_chunks: list[str] = []
            stderr_chunks: list[str] = []

            def _drain_out() -> None:
                if proc.stdout is not None:
                    stdout_chunks.append(proc.stdout.read())

            def _drain_err() -> None:
                if proc.stderr is not None:
                    stderr_chunks.append(proc.stderr.read())

            t_out = threading.Thread(target=_drain_out, daemon=True)
            t_err = threading.Thread(target=_drain_err, daemon=True)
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

            raw_out = "".join(stdout_chunks).strip()
            in_tok = cached_tok = out_tok = 0
            final_text = raw_out
            if raw_out:
                try:
                    parsed = json.loads(raw_out)
                    if isinstance(parsed, dict):
                        final_text = str(
                            parsed.get("response") or parsed.get("final_text") or ""
                        )
                        stats = parsed.get("stats") or parsed.get("usage")
                        if isinstance(stats, dict):
                            in_tok = int(stats.get("input_tokens") or 0)
                            cached_tok = int(stats.get("cached_input_tokens") or 0)
                            out_tok = int(stats.get("output_tokens") or 0)
                except json.JSONDecodeError:
                    pass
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
            return AdapterTurnOutput(
                status="completed",
                final_text=final_text,
                input_tokens=in_tok,
                cached_input_tokens=cached_tok,
                output_tokens=out_tok,
                cost_minor=cost_minor,
                tool_calls_made=bridge.tool_calls_made,
            )


__all__ = ["GeminiCliAdapter"]
