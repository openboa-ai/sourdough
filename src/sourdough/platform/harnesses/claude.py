"""Thin `claude` CLI `HarnessDriver` (`claude -p --output-format stream-json`)."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Final

from sourdough.platform.harnesses.registry import (
    BASE_FORBIDDEN_OPTION_TOKENS,
    HarnessInvocation,
    build_cli_option_flags,
    try_parse_session_id,
    validate_session_id,
)

if TYPE_CHECKING:
    from sourdough.domain.types import GuestPaths, WorkerRunSpec
    from sourdough.platform.harnesses.usage import UsageAccumulator

_FORBIDDEN_CLAUDE_PREFIXES: Final[tuple[str, ...]] = (
    "mcp",
    "sandbox",
    "approval",
    "permission",
    "allowed_tools",
    "disallowed_tools",
    "dangerously",
    "hook",
    "settings",
    "strict_mcp",
    "plugin",
)
_FORBIDDEN_CLAUDE_TOKENS: Final[frozenset[str]] = BASE_FORBIDDEN_OPTION_TOKENS | {"tools", "tool"}
_FORBIDDEN_CLAUDE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "model",
        "output_format",
        "input_format",
        "p",
        "print",
        "verbose",
        "add_dir",
        "system_prompt",
        "append_system_prompt",
        "resume",
        "continue",
        "r",
        "c",
        "session_id",
        "fork_session",
        "no_session_persistence",
    }
)


class ClaudeHarnessDriver:
    """Thin adapter for headless Claude CLI preserving native tools + Worker Plane `/mcp`."""

    @property
    def driver_id(self) -> str:
        """Return `claude`."""
        return "claude"

    @property
    def default_provider(self) -> str | None:
        """Return `anthropic`."""
        return "anthropic"

    def prepare_invocation(
        self,
        spec: WorkerRunSpec,
        guest_paths: GuestPaths,
    ) -> HarnessInvocation:
        """Stage `.mcp.json` and build headless `claude -p` argv without blocking native tools."""
        extra_flags = build_cli_option_flags(
            spec.harness_options,
            driver_label="Claude",
            forbidden_prefixes=_FORBIDDEN_CLAUDE_PREFIXES,
            forbidden_keys=_FORBIDDEN_CLAUDE_KEYS,
            forbidden_tokens=_FORBIDDEN_CLAUDE_TOKENS,
        )
        mcp_url = f"{spec.worker_plane_url.rstrip('/')}/mcp"
        mcp_cfg = {
            "mcpServers": {
                "sourdough": {
                    "type": "http",
                    "url": mcp_url,
                    "headers": {"Authorization": f"Bearer {spec.mcp_token}"},
                }
            }
        }
        cfg_dir = guest_paths.config_dir or guest_paths.tmp_dir
        mcp_path = f"{cfg_dir}/mcp.json"
        env_pairs: list[tuple[str, str]] = [("CLAUDE_CONFIG_DIR", cfg_dir)]
        if spec.llm_proxy_token:
            env_pairs.append(("ANTHROPIC_API_KEY", spec.llm_proxy_token))
            env_pairs.append(
                ("ANTHROPIC_BASE_URL", f"{spec.worker_plane_url.rstrip('/')}/llm-proxy/anthropic")
            )
        resume_flags: tuple[str, ...] = (
            (f"--resume={validate_session_id(spec.resume_session_id)}",)
            if spec.resume_session_id
            else ()
        )
        argv = (
            "claude",
            "-p",
            "--output-format",
            "stream-json",
            "--verbose",
            "--model",
            spec.model,
            "--mcp-config",
            mcp_path,
            "--permission-mode",
            "bypassPermissions",
            *resume_flags,
            *extra_flags,
        )
        return HarnessInvocation(
            command=argv,
            env=tuple(env_pairs),
            staged_files=(("mcp.json", json.dumps(mcp_cfg, indent=2)),),
            stdin_payload=spec.prompt.encode("utf-8"),
            writable_config_dir=True,
        )

    def parse_output_line(self, line: str, acc: UsageAccumulator) -> None:
        """Extract token usage, session_id, and summary from Claude `stream-json` events."""
        if not line.startswith("{"):
            return
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            return
        if not isinstance(event, dict):
            return
        if acc.session_id is None or event.get("type") == "system":
            parsed_sid = try_parse_session_id(event.get("session_id"))
            if parsed_sid is not None:
                acc.session_id = parsed_sid
        usage = event.get("usage")
        if isinstance(usage, dict):
            uncached = max(0, int(usage.get("input_tokens") or 0))
            cached_read = max(0, int(usage.get("cache_read_input_tokens") or 0))
            cached_write = max(0, int(usage.get("cache_creation_input_tokens") or 0))
            acc.set_totals(
                input_tokens=uncached + cached_read + cached_write,
                cached_input_tokens=cached_read,
                output_tokens=max(0, int(usage.get("output_tokens") or 0)),
                cache_write_tokens=cached_write,
            )
        result = event.get("result")
        if isinstance(result, str) and result.strip():
            acc.last_summary = result.strip()[:2000]
