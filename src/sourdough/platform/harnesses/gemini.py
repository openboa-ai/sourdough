"""Thin headless `gemini` CLI `HarnessDriver` (`--output-format stream-json`)."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from sourdough.platform.harnesses.registry import HarnessInvocation

if TYPE_CHECKING:
    from sourdough.domain.types import GuestPaths, WorkerRunSpec
    from sourdough.platform.harnesses.usage import UsageAccumulator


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
        ]
        if spec.llm_proxy_token:
            env_pairs.append(("GEMINI_API_KEY", spec.llm_proxy_token))
            env_pairs.append(
                ("GOOGLE_GEMINI_BASE_URL", f"{spec.worker_plane_url.rstrip('/')}/llm-proxy/google")
            )
        argv = (
            "gemini",
            "--output-format",
            "stream-json",
            "--model",
            spec.model,
            "--yolo",
        )
        return HarnessInvocation(
            command=argv,
            env=tuple(env_pairs),
            staged_files=(("settings.json", json.dumps(settings, indent=2)),),
            stdin_payload=spec.prompt.encode("utf-8"),
        )

    def parse_output_line(self, line: str, acc: UsageAccumulator) -> None:
        """Extract lossless usage and final response from Gemini stream-json events."""
        if not line.startswith("{"):
            return
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            return
        if not isinstance(event, dict):
            return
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
