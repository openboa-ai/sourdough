"""Thin headless `gemini` CLI `HarnessDriver` (`--output-format stream-json`)."""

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

_FORBIDDEN_GEMINI_PREFIXES: Final[tuple[str, ...]] = (
    "mcp",
    "sandbox",
    "approval",
    "permission",
    "allowed_tools",
    "hook",
    "settings",
    "extension",
)
_FORBIDDEN_GEMINI_TOKENS: Final[frozenset[str]] = BASE_FORBIDDEN_OPTION_TOKENS | {
    "extension",
    "extensions",
    "acp",
    "tools",
    "tool",
}
_FORBIDDEN_GEMINI_KEYS: Final[frozenset[str]] = frozenset(
    {
        "model",
        "output_format",
        "yolo",
        "y",
        "include_directories",
        "prompt",
        "prompt_interactive",
        "resume",
        "continue",
        "r",
        "c",
        "session_id",
    }
)


class GeminiHarnessDriver:
    """Thin adapter for headless Gemini CLI wired to Sourdough's Worker Plane `/mcp`."""

    @property
    def driver_id(self) -> str:
        """Return `gemini`."""
        return "gemini"

    @property
    def default_provider(self) -> str | None:
        """Return `google`."""
        return "google"

    def prepare_invocation(
        self,
        spec: WorkerRunSpec,
        guest_paths: GuestPaths,
    ) -> HarnessInvocation:
        """Stage Gemini MCP settings and build headless `--output-format stream-json` argv."""
        extra_flags = build_cli_option_flags(
            spec.harness_options,
            driver_label="Gemini",
            forbidden_prefixes=_FORBIDDEN_GEMINI_PREFIXES,
            forbidden_keys=_FORBIDDEN_GEMINI_KEYS,
            forbidden_tokens=_FORBIDDEN_GEMINI_TOKENS,
        )
        mcp_url = f"{spec.worker_plane_url.rstrip('/')}/mcp"
        settings = {
            "mcpServers": {
                "sourdough": {
                    "httpUrl": mcp_url,
                    "headers": {"Authorization": f"Bearer {spec.mcp_token}"},
                }
            }
        }
        cfg_dir = guest_paths.config_dir or guest_paths.tmp_dir
        settings_path = f"{cfg_dir}/settings.json"
        env_pairs: list[tuple[str, str]] = [
            ("GEMINI_CLI_SYSTEM_SETTINGS_PATH", settings_path),
            ("GEMINI_CLI_HOME", cfg_dir),
        ]
        if spec.llm_proxy_token:
            env_pairs.append(("GEMINI_API_KEY", spec.llm_proxy_token))
            env_pairs.append(
                ("GOOGLE_GEMINI_BASE_URL", f"{spec.worker_plane_url.rstrip('/')}/llm-proxy/google")
            )
        resume_flags: tuple[str, ...] = (
            (f"--resume={validate_session_id(spec.resume_session_id)}",)
            if spec.resume_session_id
            else ()
        )
        argv = (
            "gemini",
            "--output-format",
            "stream-json",
            "--model",
            spec.model,
            "--yolo",
            *resume_flags,
            *extra_flags,
        )
        return HarnessInvocation(
            command=argv,
            env=tuple(env_pairs),
            staged_files=(("settings.json", json.dumps(settings, indent=2)),),
            stdin_payload=spec.prompt.encode("utf-8"),
            writable_config_dir=True,
        )

    def parse_output_line(self, line: str, acc: UsageAccumulator) -> None:
        """Extract lossless usage, session_id, and response from Gemini stream-json events."""
        if not line.startswith("{"):
            return
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            return
        if not isinstance(event, dict):
            return
        if acc.session_id is None or event.get("type") == "init":
            parsed_sid = try_parse_session_id(event.get("session_id"))
            if parsed_sid is not None:
                acc.session_id = parsed_sid
        stats = event.get("stats") or event.get("usageMetadata")
        if isinstance(stats, dict):
            acc.set_totals(
                input_tokens=int(stats.get("input_tokens") or stats.get("promptTokenCount") or 0),
                cached_input_tokens=int(stats.get("cachedContentTokenCount") or 0),
                output_tokens=int(
                    stats.get("output_tokens") or stats.get("candidatesTokenCount") or 0
                ),
            )
        resp = event.get("response") or event.get("content")
        if isinstance(resp, str) and resp.strip():
            acc.last_summary = resp.strip()[:2000]
