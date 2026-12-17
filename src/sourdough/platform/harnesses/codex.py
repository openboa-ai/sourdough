"""Thin `codex` CLI `HarnessDriver` (`codex exec --json`, allowlisted `harness_options`)."""

from __future__ import annotations

import json
import os
import pathlib
import stat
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
_MAX_AUTH_JSON_BYTES: Final[int] = 2 * 1024 * 1024
_DIR_OPEN_FLAGS: Final[int] = (
    os.O_RDONLY
    | getattr(os, "O_DIRECTORY", 0)
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_CLOEXEC", 0)
)
_AUTH_OPEN_FLAGS: Final[int] = (
    os.O_RDONLY
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_NONBLOCK", 0)
    | getattr(os, "O_CLOEXEC", 0)
)
_AUTH_SECRET_KEY_PARTS: Final[tuple[str, ...]] = ("token", "key", "secret", "password")


def _extract_auth_secrets(raw_json: str) -> tuple[str, ...]:
    """Extract sensitive token strings from host `auth.json` so `SecretScrubber` tracks them."""
    try:
        parsed = json.loads(raw_json)
    except json.JSONDecodeError:
        return ()
    found: set[str] = set()
    stack: list[tuple[str, object]] = [("", parsed)]
    while stack:
        key_hint, node = stack.pop()
        if isinstance(node, dict):
            for k, v in node.items():
                stack.append((str(k).lower(), v))
        elif isinstance(node, list):
            stack.extend((key_hint, item) for item in node)
        elif (
            isinstance(node, str)
            and len(node) >= 8
            and (
                any(part in key_hint for part in _AUTH_SECRET_KEY_PARTS)
                or node.startswith(("sk-", "eyJ"))
            )
        ):
            found.add(node)
    return tuple(sorted(found, key=len, reverse=True))


def _read_nonprod_host_codex_auth(*, is_production: bool, allow_host_auth: bool) -> str | None:
    """Read local Codex CLI `auth.json` only in non-prod when no vault provider secret exists."""
    if (
        is_production
        or not allow_host_auth
        or os.environ.get("ENV", "").strip().lower() == "production"
    ):
        return None
    raw_home = os.environ.get("CODEX_HOME", "").strip()
    src_dir = pathlib.Path(raw_home) if raw_home else (pathlib.Path.home() / ".codex")
    try:
        dir_fd = os.open(str(src_dir), _DIR_OPEN_FLAGS)
    except OSError:
        return None
    try:
        fd = os.open("auth.json", _AUTH_OPEN_FLAGS, dir_fd=dir_fd)
    except OSError:
        os.close(dir_fd)
        return None
    os.close(dir_fd)
    try:
        st_res = os.fstat(fd)
        if not stat.S_ISREG(st_res.st_mode) or st_res.st_size > _MAX_AUTH_JSON_BYTES:
            return None
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > _MAX_AUTH_JSON_BYTES:
                return None
            chunks.append(chunk)
        return b"".join(chunks).decode("utf-8")
    except OSError, UnicodeDecodeError:
        return None
    finally:
        os.close(fd)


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
        proxy_base: str | None = None
        if spec.llm_proxy_token:
            proxy_base = f"{spec.worker_plane_url.rstrip('/')}/llm-proxy/openai/v1"
            # Modern Codex CLI (>= 0.118) reads openai_base_url from config.toml (ignores env var).
            config_lines.append(
                f"openai_base_url = {_validate_toml_scalar(proxy_base, label='worker_plane_url')}"
            )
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
        staged: list[tuple[str, str]] = [("config.toml", "\n".join(config_lines) + "\n")]
        ephemeral_secrets: tuple[str, ...] = ()
        if spec.llm_proxy_token and proxy_base is not None:
            env_pairs.append(("OPENAI_API_KEY", spec.llm_proxy_token))
            env_pairs.append(("CODEX_API_KEY", spec.llm_proxy_token))
            env_pairs.append(("OPENAI_BASE_URL", proxy_base))
        else:
            host_auth = _read_nonprod_host_codex_auth(
                is_production=spec.is_production,
                allow_host_auth=spec.allow_host_auth,
            )
            if host_auth is not None:
                staged.append(("auth.json", host_auth))
                ephemeral_secrets = _extract_auth_secrets(host_auth)

        # Sourdough enforces outer OCI/OS/container containment; nested inner sandbox fails EPERM.
        argv = (
            "codex",
            "exec",
            "--ephemeral",
            "--dangerously-bypass-approvals-and-sandbox",
            "--skip-git-repo-check",
            "--color",
            "never",
            "--json",
            "--model",
            spec.model,
            "-",
        )
        return HarnessInvocation(
            command=argv,
            env=tuple(env_pairs),
            staged_files=tuple(staged),
            stdin_payload=spec.prompt.encode("utf-8"),
            writable_config_dir=True,
            ephemeral_secrets=ephemeral_secrets,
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
