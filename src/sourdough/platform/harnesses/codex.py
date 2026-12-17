"""Thin `codex` CLI `HarnessDriver` (`codex exec --json`, allowlisted `harness_options`)."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Final

from sourdough.domain.errors import ForbiddenError, ValidationError
from sourdough.platform.harnesses.registry import HarnessInvocation

if TYPE_CHECKING:
    from sourdough.domain.types import GuestPaths, WorkerRunSpec
    from sourdough.platform.harnesses.usage import UsageAccumulator

_ALLOWED_OPTION_KEYS: Final[frozenset[str]] = frozenset(
    {"reasoning_effort", "code_mode", "verbosity"}
)
_FORBIDDEN_OPTION_PREFIXES: Final[tuple[str, ...]] = ("mcp", "sandbox", "approval", "hook", "shell")


def _validate_toml_scalar(value: str, *, label: str) -> str:
    if not value or any(ord(ch) < 32 for ch in value):
        raise ValidationError(f"invalid_{label}", f"Control chars forbidden in {label}.")
    return json.dumps(value)


def _validate_codex_options(options: tuple[tuple[str, object], ...]) -> dict[str, str | bool]:
    validated: dict[str, str | bool] = {}
    for key, val in options:
        low = key.lower()
        if low.startswith(_FORBIDDEN_OPTION_PREFIXES) or low not in _ALLOWED_OPTION_KEYS:
            raise ForbiddenError(
                "forbidden_harness_option",
                f"Codex harness option {key!r} is not allowlisted.",
            )
        if not isinstance(val, (str, bool)):
            raise ValidationError("invalid_harness_option", f"Option {key!r} must be str or bool.")
        if isinstance(val, str) and any(ord(ch) < 32 for ch in val):
            raise ValidationError("invalid_harness_option", f"Control chars forbidden in {key!r}.")
        validated[low] = val
    return validated


class CodexHarnessDriver:
    """Thin adapter for `codex exec --json` wired to Sourdough's Worker Plane `/mcp`."""

    @property
    def driver_id(self) -> str:
        """Return `codex`."""
        return "codex"

    @property
    def default_provider(self) -> str | None:
        """Return `openai`."""
        return "openai"

    def prepare_invocation(
        self,
        spec: WorkerRunSpec,
        guest_paths: GuestPaths,
    ) -> HarnessInvocation:
        """Build `codex exec --json` argv, isolated `CODEX_HOME`, and Worker Plane `/mcp` config."""
        opts = _validate_codex_options(spec.harness_options)
        mcp_url = f"{spec.worker_plane_url.rstrip('/')}/mcp"
        config_lines = [
            f"model = {_validate_toml_scalar(spec.model, label='model')}",
        ]
        if "reasoning_effort" in opts:
            effort = opts["reasoning_effort"]
            if not isinstance(effort, str):
                raise ValidationError("invalid_harness_option", "reasoning_effort must be a str.")
            effort_toml = _validate_toml_scalar(effort, label="reasoning_effort")
            config_lines.append(f"model_reasoning_effort = {effort_toml}")
        config_lines.extend(
            [
                "[mcp_servers.sourdough]",
                f"url = {_validate_toml_scalar(mcp_url, label='worker_plane_url')}",
                'bearer_token_env_var = "SOURDOUGH_MCP_TOKEN"',
            ]
        )
        if opts.get("code_mode") is True:
            config_lines.extend(["[features]", "code_mode = true"])

        env_pairs: list[tuple[str, str]] = [
            ("SOURDOUGH_MCP_TOKEN", spec.mcp_token),
            ("CODEX_HOME", guest_paths.config_dir or f"{guest_paths.tmp_dir}/codex-home"),
        ]
        if spec.llm_proxy_token:
            proxy_base = f"{spec.worker_plane_url.rstrip('/')}/llm-proxy/openai/v1"
            env_pairs.append(("OPENAI_API_KEY", spec.llm_proxy_token))
            env_pairs.append(("OPENAI_BASE_URL", proxy_base))

        argv = (
            "codex",
            "exec",
            "--json",
            "--skip-git-repo-check",
            "--model",
            spec.model,
            "-",
        )
        return HarnessInvocation(
            command=argv,
            env=tuple(env_pairs),
            staged_files=(("config.toml", "\n".join(config_lines) + "\n"),),
            stdin_payload=spec.prompt.encode("utf-8"),
        )

    def parse_output_line(self, line: str, acc: UsageAccumulator) -> None:
        """Extract lossless usage and final agent message from Codex JSONL output."""
        if not line.startswith("{"):
            return
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            return
        if not isinstance(event, dict):
            return
        usage = event.get("usage")
        if isinstance(usage, dict):
            acc.add(
                input_tokens=int(usage.get("input_tokens") or 0),
                cached_input_tokens=int(usage.get("cached_input_tokens") or 0),
                output_tokens=int(usage.get("output_tokens") or 0),
            )
        item = event.get("item")
        if isinstance(item, dict) and item.get("type") == "agent_message":
            text = item.get("text")
            if isinstance(text, str) and text.strip():
                acc.last_summary = text.strip()[:2000]
