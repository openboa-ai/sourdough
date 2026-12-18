"""Thin `codex` CLI `HarnessDriver` (`codex exec --json`, security-denylist `harness_options`)."""

from __future__ import annotations

import json
import math
import os
import pathlib
import re
import stat
from typing import TYPE_CHECKING, Final

from sourdough.domain.errors import ForbiddenError, ValidationError
from sourdough.platform.harnesses.registry import (
    BASE_FORBIDDEN_OPTION_TOKENS,
    HarnessInvocation,
    try_parse_session_id,
    validate_session_id,
)

if TYPE_CHECKING:
    from sourdough.domain.types import GuestPaths, WorkerRunSpec
    from sourdough.platform.harnesses.usage import UsageAccumulator

_TOML_IDENT_RE: Final[re.Pattern[str]] = re.compile(r"^[a-z][a-z0-9_]{0,63}\Z")
_FORBIDDEN_OPTION_PREFIXES: Final[tuple[str, ...]] = (
    "mcp",
    "sandbox",
    "approval",
    "hook",
    "shell",
    "openai_base_url",
    "chatgpt_base_url",
    "model_provider",
    "experimental_use_",
)
_FORBIDDEN_OPTION_TOKENS: Final[frozenset[str]] = BASE_FORBIDDEN_OPTION_TOKENS | {"otel"}
_FORBIDDEN_EXACT_KEYS: Final[frozenset[str]] = frozenset(
    {"model", "profile", "profiles", "forced_login_method", "cli_auth_credentials_store"}
)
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


def _format_toml_value(val: object, *, label: str) -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, int):
        return str(val)
    if isinstance(val, float):
        if not math.isfinite(val):
            raise ValidationError("invalid_harness_option", f"Option {label!r} must be finite.")
        return repr(val)
    if isinstance(val, str):
        return _validate_toml_scalar(val, label=label)
    raise ValidationError(
        "invalid_harness_option", f"Option {label!r} must be str, bool, int, or float."
    )


def _is_forbidden_codex_part(part: str) -> bool:
    return (
        part in _FORBIDDEN_EXACT_KEYS
        or part.startswith(_FORBIDDEN_OPTION_PREFIXES)
        or part.endswith("base_url")
        or bool(set(part.split("_")) & _FORBIDDEN_OPTION_TOKENS)
    )


def _resolve_codex_option_target(raw_key: str, val: object) -> tuple[str | None, str]:
    low = raw_key.strip().lower()
    parts = low.split(".")
    if len(parts) not in {1, 2} or not all(_TOML_IDENT_RE.fullmatch(p) for p in parts):
        raise ValidationError("invalid_harness_option", f"Invalid Codex option key {raw_key!r}.")
    if low in _FORBIDDEN_EXACT_KEYS or any(_is_forbidden_codex_part(p) for p in parts):
        raise ForbiddenError(
            "forbidden_harness_option",
            f"Codex harness option {raw_key!r} overrides a protected security boundary.",
        )
    if low == "reasoning_effort":
        if not isinstance(val, str):
            raise ValidationError("invalid_harness_option", "reasoning_effort must be a str.")
        return None, "model_reasoning_effort"
    if low == "code_mode":
        if not isinstance(val, bool):
            raise ValidationError("invalid_harness_option", "code_mode must be a bool.")
        return "features", "code_mode"
    return (parts[0], parts[1]) if len(parts) == 2 else (None, parts[0])


def _validate_codex_options(
    options: tuple[tuple[str, object], ...],
) -> tuple[dict[str, str], dict[str, dict[str, str]]]:
    top_level: dict[str, str] = {}
    sections: dict[str, dict[str, str]] = {}
    for raw_key, val in options:
        target_sec, target_key = _resolve_codex_option_target(raw_key, val)
        rendered = _format_toml_value(val, label=raw_key)
        dest = top_level if target_sec is None else sections.setdefault(target_sec, {})
        if target_key in dest:
            full_name = target_key if target_sec is None else f"{target_sec}.{target_key}"
            raise ValidationError(
                "invalid_harness_option", f"Duplicate Codex option {full_name!r}."
            )
        dest[target_key] = rendered
    overlap = set(top_level) & set(sections)
    if overlap:
        raise ValidationError(
            "invalid_harness_option",
            f"Codex option key(s) collide with TOML section(s): {sorted(overlap)!r}.",
        )
    return top_level, sections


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
        top_opts, section_opts = _validate_codex_options(spec.harness_options)
        mcp_url = f"{spec.worker_plane_url.rstrip('/')}/mcp"
        config_lines = [
            f"model = {_validate_toml_scalar(spec.model, label='model')}",
        ]
        for key, toml_val in top_opts.items():
            config_lines.append(f"{key} = {toml_val}")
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
        for sec_name, sec_kv in sorted(section_opts.items()):
            config_lines.append(f"[{sec_name}]")
            for key, toml_val in sec_kv.items():
                config_lines.append(f"{key} = {toml_val}")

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
        if spec.resume_session_id:
            session_id = validate_session_id(spec.resume_session_id)
            argv: tuple[str, ...] = (
                "codex",
                "exec",
                "resume",
                "--dangerously-bypass-approvals-and-sandbox",
                "--skip-git-repo-check",
                "--json",
                "--model",
                spec.model,
                session_id,
                "-",
            )
        else:
            ephemeral_flag = () if spec.persistent_home else ("--ephemeral",)
            argv = (
                "codex",
                "exec",
                *ephemeral_flag,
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
        """Extract lossless usage, thread_id, and final agent message from Codex JSONL output."""
        if not line.startswith("{"):
            return
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            return
        if not isinstance(event, dict):
            return
        if acc.session_id is None or event.get("type") == "thread.started":
            parsed_tid = try_parse_session_id(event.get("thread_id"))
            if parsed_tid is not None:
                acc.session_id = parsed_tid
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
