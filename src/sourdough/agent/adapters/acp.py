"""Unified AcpAdapter driving codex, claude, and gemini via `acpx --ttl 0` (ADR-17, ADR-18)."""

from __future__ import annotations

import json
import posixpath
from collections.abc import Mapping

from sourdough.agent.state_dir import build_layer1_playbooks, render_layer1_system_md
from sourdough.foundation.contracts.execution import ShiftExecutionInput
from sourdough.foundation.contracts.sandbox import ExecRequest
from sourdough.foundation.errors import DomainRefused

_ACP_TARGETS: dict[str, str] = {
    "openai_codex": "codex",
    "anthropic_claude": "claude",
    "google_gemini": "gemini",
}

_AGENT_HOME = "/home/agent"


class AcpAdapter:
    """Single Phase 1 ACP harness adapter (`acpx --ttl 0 --format json`, zero Plane 2 MCP)."""

    adapter_name = "acp"

    def _acp_target(self, provider: str) -> str:
        target = _ACP_TARGETS.get(provider)
        if target is None:
            raise DomainRefused(
                f"Unsupported provider '{provider}' for AcpAdapter.",
                hint="Supported providers: openai_codex, anthropic_claude, google_gemini.",
            )
        return target

    def layer1_files(self, shift: ShiftExecutionInput) -> Mapping[str, bytes]:
        """Return Layer 1 read-only files staged strictly OUTSIDE /repo (REQ-AGT-01, REQ-AGT-07)."""
        system_md = render_layer1_system_md(shift)
        playbooks = build_layer1_playbooks()
        files: dict[str, bytes] = {}

        if shift.provider == "openai_codex":
            files[f"{_AGENT_HOME}/.codex/AGENTS.md"] = system_md
            files[f"{_AGENT_HOME}/.codex/config.toml"] = b"[memories]\nenabled = false\n"
            skill_root = f"{_AGENT_HOME}/.codex/skills"
        elif shift.provider == "anthropic_claude":
            files["/tmp/sourdough/system.md"] = system_md
            skill_root = f"{_AGENT_HOME}/.claude/skills"
        elif shift.provider == "google_gemini":
            files[f"{_AGENT_HOME}/.gemini/GEMINI.md"] = system_md
            files[f"{_AGENT_HOME}/.gemini/settings.json"] = json.dumps(
                {"context": {"fileName": ["AGENTS.md"]}, "memory": {"enabled": False}},
                sort_keys=True,
            ).encode("utf-8")
            skill_root = f"{_AGENT_HOME}/.gemini/skills"
        else:
            raise DomainRefused(f"Unsupported provider '{shift.provider}' for Layer 1 staging.")

        for rel_skill, content in playbooks.items():
            files[f"{skill_root}/{rel_skill}"] = content
        return files

    def _provider_env(self, shift: ShiftExecutionInput) -> dict[str, str]:
        base = shift.gateway_url.rstrip("/")
        env = {
            "SOURDOUGH_GATEWAY_URL": base,
            "SOURDOUGH_SHIFT_TOKEN": shift.shift_token,
            "GIT_TERMINAL_PROMPT": "0",
            "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
        }
        if shift.provider == "openai_codex":
            env["OPENAI_BASE_URL"] = f"{base}/v1/llm/openai_codex/v1"
            env["OPENAI_API_KEY"] = shift.shift_token
        elif shift.provider == "anthropic_claude":
            env["ANTHROPIC_BASE_URL"] = f"{base}/v1/llm/anthropic_claude"
            env["ANTHROPIC_AUTH_TOKEN"] = shift.shift_token
        elif shift.provider == "google_gemini":
            env["GOOGLE_GEMINI_BASE_URL"] = f"{base}/v1/llm/google_gemini"
            env["GEMINI_API_KEY"] = shift.shift_token
        return env

    def build_exec_request(
        self,
        shift: ShiftExecutionInput,
        *,
        prompt_path: str,
        warm_sandbox: bool,
    ) -> ExecRequest:
        """Build explicit-argv no-stdin `acpx --ttl 0` invocation (zero --mcp-config)."""
        target = self._acp_target(shift.provider)
        cwd = posixpath.join(shift.repo_mount.mount_path, shift.repo_mount.agent_dir.strip("/"))
        argv: list[str] = [
            "acpx",
            "--ttl",
            "0",
            "--format",
            "json",
            target,
        ]
        if shift.reset_session or not warm_sandbox:
            argv.extend(["sessions", "new", "-s", "main", "--prompt-file", prompt_path])
        else:
            argv.extend(["prompt", "-s", "main", "--prompt-file", prompt_path])
        if shift.provider == "anthropic_claude":
            argv.extend(["--append-system-prompt-file", "/tmp/sourdough/system.md"])
        return ExecRequest(
            argv=tuple(argv),
            cwd=cwd,
            env=self._provider_env(shift),
            timeout_seconds=shift.shift_timeout_seconds,
        )

    def build_cancel_request(self, shift: ShiftExecutionInput) -> ExecRequest:
        """Build cooperative `acpx <agent> cancel -s main` command for Interrupt & Redirect."""
        target = self._acp_target(shift.provider)
        cwd = posixpath.join(shift.repo_mount.mount_path, shift.repo_mount.agent_dir.strip("/"))
        return ExecRequest(
            argv=("acpx", target, "cancel", "-s", "main"),
            cwd=cwd,
            env=self._provider_env(shift),
            timeout_seconds=15.0,
        )
