"""Unified AcpAdapter driving codex, claude, and gemini via `acpx --ttl 2` (ADR-17, 18, 45)."""

from __future__ import annotations

import json
import posixpath
from collections.abc import Mapping

from sourdough.agent.receipt import ParsedAgentOutput, parse_acp_ndjson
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
_ACP_IDLE_TTL_SECONDS = "2"

_DRAIN_QUEUES_PY = (
    "import pathlib,time;"
    "q=pathlib.Path('/home/agent/.acpx/queues');"
    "end=time.monotonic()+3.0;"
    "\nwhile q.is_dir() and any(q.iterdir()) and time.monotonic()<end:\n"
    "    time.sleep(0.1)\n"
)

_CLAUDE_SYMLINK_PY = (
    "import os,pathlib,sys;"
    "repo=pathlib.Path(sys.argv[1]);"
    "agent_dir=repo/sys.argv[2];"
    "excl=repo/'.git'/'info'/'exclude';"
    "excl.parent.mkdir(parents=True,exist_ok=True);"
    "existing=excl.read_text(encoding='utf-8') if excl.exists() else '';"
    "sep='\\n' if existing and not existing.endswith('\\n') else '';"
    "excl.write_text(existing+sep+'.claude/\\n',encoding='utf-8') "
    "if '.claude/' not in existing.splitlines() else None;"
    "pairs=[(repo/'.claude'/'skills',repo/'.agents'/'skills'),"
    "(agent_dir/'.claude'/'skills',pathlib.Path('.agents/skills'))];"
    "[("
    "dst.parent.mkdir(parents=True,exist_ok=True),"
    "(dst.unlink() if dst.is_symlink() else None),"
    "(os.symlink(str(src),str(dst)) if not dst.exists() else None)"
    ") for dst,src in pairs]"
)


def _render_codex_config_toml(shift: ShiftExecutionInput) -> bytes:
    proxy_base = f"{shift.gateway_url.rstrip('/')}/v1/llm/openai_codex"
    return (
        f'model = "{shift.model}"\n'
        f'model_reasoning_effort = "{shift.reasoning_effort}"\n'
        'approval_policy = "never"\n'
        'sandbox_mode = "danger-full-access"\n'
        'model_provider = "sourdough"\n\n'
        "[model_providers.sourdough]\n"
        'name = "Sourdough Proxy"\n'
        f'base_url = "{proxy_base}"\n'
        'env_key = "OPENAI_API_KEY"\n'
        'wire_api = "responses"\n'
        "supports_websockets = false\n\n"
        "[memories]\n"
        "enabled = false\n"
    ).encode()


class AcpAdapter:
    """Single Phase 1 ACP harness adapter (`acpx --ttl 2 --format json`, zero Plane 2 MCP)."""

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
            files[f"{_AGENT_HOME}/.codex/config.toml"] = _render_codex_config_toml(shift)
            skill_root = f"{_AGENT_HOME}/.codex/skills"
        elif shift.provider == "anthropic_claude":
            skill_root = f"{_AGENT_HOME}/.claude/skills"
        elif shift.provider == "google_gemini":
            files[f"{_AGENT_HOME}/.gemini/GEMINI.md"] = system_md
            files[f"{_AGENT_HOME}/.gemini/settings.json"] = json.dumps(
                {"context": {"fileName": ["GEMINI.md", "AGENTS.md"]}, "memory": {"enabled": False}},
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
        author_name = shift.repo_mount.git_author_name or shift.display_name or shift.agent_id
        author_email = (
            shift.repo_mount.git_author_email or f"{shift.agent_id}@{shift.instance_id}.sourdough"
        )
        agent_dir = shift.repo_mount.agent_dir.strip("/")
        env = {
            "SOURDOUGH_GATEWAY_URL": base,
            "SOURDOUGH_SHIFT_TOKEN": shift.shift_token,
            "SOURDOUGH_REPO_ROOT": shift.repo_mount.mount_path,
            "SOURDOUGH_AGENT_DIR": posixpath.join(shift.repo_mount.mount_path, agent_dir),
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": f"http.{shift.repo_mount.proxy_url}.extraheader",
            "GIT_CONFIG_VALUE_0": f"AUTHORIZATION: Bearer {shift.shift_token}",
            "GIT_AUTHOR_NAME": author_name,
            "GIT_AUTHOR_EMAIL": author_email,
            "GIT_COMMITTER_NAME": author_name,
            "GIT_COMMITTER_EMAIL": author_email,
            "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
        }
        if shift.provider == "openai_codex":
            env["OPENAI_BASE_URL"] = f"{base}/v1/llm/openai_codex"
            env["OPENAI_API_KEY"] = shift.shift_token
            env["CODEX_API_KEY"] = shift.shift_token
        elif shift.provider == "anthropic_claude":
            env["ANTHROPIC_BASE_URL"] = f"{base}/v1/llm/anthropic_claude"
            env["ANTHROPIC_AUTH_TOKEN"] = shift.shift_token
        elif shift.provider == "google_gemini":
            env["GOOGLE_GEMINI_BASE_URL"] = f"{base}/v1/llm/google_gemini"
            env["GEMINI_API_KEY"] = shift.shift_token
        return env

    def build_prepare_requests(
        self,
        shift: ShiftExecutionInput,
        *,
        warm_sandbox: bool,
    ) -> tuple[ExecRequest, ...]:
        """Create (`sessions new`) or resume (`sessions ensure`) scoped ACP session."""
        target = self._acp_target(shift.provider)
        agent_dir = shift.repo_mount.agent_dir.strip("/")
        cwd = posixpath.join(shift.repo_mount.mount_path, agent_dir)
        env = self._provider_env(shift)
        scope = shift.session_scope or "main"
        action = "new" if (shift.reset_session or not warm_sandbox) else "ensure"
        reqs: list[ExecRequest] = [
            ExecRequest(
                argv=(
                    "acpx",
                    "--ttl",
                    _ACP_IDLE_TTL_SECONDS,
                    "--approve-all",
                    "--model",
                    shift.model,
                    target,
                    "sessions",
                    action,
                    "--name",
                    scope,
                ),
                cwd=cwd,
                env=env,
                timeout_seconds=30.0,
            )
        ]
        # Plane 2 container already enforces kernel/network isolation; disable nested codex seccomp
        # so `sd` CLI can reach Plane 1 :8000 and avoid extra auto-review model calls.
        if shift.provider == "openai_codex":
            reqs.append(
                ExecRequest(
                    argv=(
                        "acpx",
                        "--ttl",
                        _ACP_IDLE_TTL_SECONDS,
                        "--approve-all",
                        target,
                        "set-mode",
                        "-s",
                        scope,
                        "agent-full-access",
                    ),
                    cwd=cwd,
                    env=env,
                    timeout_seconds=15.0,
                )
            )
        elif shift.provider == "anthropic_claude":
            reqs.append(
                ExecRequest(
                    argv=(
                        "python3",
                        "-c",
                        _CLAUDE_SYMLINK_PY,
                        shift.repo_mount.mount_path,
                        agent_dir,
                    ),
                    cwd=shift.repo_mount.mount_path,
                    env=env,
                    timeout_seconds=10.0,
                )
            )
        return tuple(reqs)

    def build_exec_request(
        self,
        shift: ShiftExecutionInput,
        *,
        prompt_path: str,
        warm_sandbox: bool,
    ) -> ExecRequest:
        """Build explicit-argv no-stdin `acpx --ttl 2` invocation (zero --mcp-config)."""
        del warm_sandbox
        target = self._acp_target(shift.provider)
        cwd = posixpath.join(shift.repo_mount.mount_path, shift.repo_mount.agent_dir.strip("/"))
        scope = shift.session_scope or "main"
        argv: list[str] = [
            "acpx",
            "--ttl",
            _ACP_IDLE_TTL_SECONDS,
            "--approve-all",
            "--format",
            "json",
            "--model",
            shift.model,
        ]
        if shift.provider == "anthropic_claude":
            argv.extend(["--append-system-prompt", render_layer1_system_md(shift).decode("utf-8")])
        argv.extend([target, "prompt", "-s", scope, "--file", prompt_path])
        return ExecRequest(
            argv=tuple(argv),
            cwd=cwd,
            env=self._provider_env(shift),
            timeout_seconds=shift.shift_timeout_seconds,
        )

    def build_drain_request(self, shift: ShiftExecutionInput) -> ExecRequest:
        """Wait briefly for `--ttl 2` queue owner to flush session snapshot & exit before reuse."""
        return ExecRequest(
            argv=("python3", "-c", _DRAIN_QUEUES_PY),
            cwd=shift.repo_mount.mount_path,
            env={},
            timeout_seconds=5.0,
        )

    def build_cancel_request(self, shift: ShiftExecutionInput) -> ExecRequest:
        """Build cooperative `acpx <agent> cancel -s <scope>` command for Interrupt & Redirect."""
        target = self._acp_target(shift.provider)
        cwd = posixpath.join(shift.repo_mount.mount_path, shift.repo_mount.agent_dir.strip("/"))
        scope = shift.session_scope or "main"
        return ExecRequest(
            argv=("acpx", target, "cancel", "-s", scope),
            cwd=cwd,
            env=self._provider_env(shift),
            timeout_seconds=15.0,
        )

    def parse_output(self, stdout: bytes, stderr: bytes = b"") -> ParsedAgentOutput:
        """Parse ACP NDJSON stream once at adapter boundary into scrubbed text/errors (ADR-36)."""
        return parse_acp_ndjson(stdout, stderr)
