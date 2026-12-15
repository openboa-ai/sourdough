"""Swappable `WorkerPort` adapters (`SubprocessHarnessWorker` and `$0` `ScriptedWorker`)."""

from __future__ import annotations

import asyncio
import collections
import contextlib
import json
import os
import pathlib
import re
import shutil
import signal
import stat
import tempfile
import urllib.parse
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import replace
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import TYPE_CHECKING, Final, Protocol

from sourdough.boundary.llm_proxy import (
    DEFAULT_MODEL_RATES,
    ProviderName,
    compute_token_cost_micros,
    extract_usage_counts,
)
from sourdough.boundary.secrets import PemStreamScrubber, SecretScrubber
from sourdough.kernel.errors import InvariantError, PolicyDeniedError, ValidationError
from sourdough.kernel.types import CostBasis, HarnessKind, WorkerSessionRequest, WorkerSessionResult

if TYPE_CHECKING:
    from sourdough.boundary.llm_proxy import ModelRate
    from sourdough.kernel.ports import SandboxProvider

type ScriptedHandler = Callable[[WorkerSessionRequest], Awaitable[WorkerSessionResult]]
_SAFE_CLI_ENV_KEYS: Final[tuple[str, ...]] = ("PATH", "HOME", "LANG", "LC_ALL", "TERM", "USER")
_FORBIDDEN_EXTRA_PREFIXES: Final[tuple[str, ...]] = (
    "LD_",
    "DYLD_",
    "SOURDOUGH_",
    "OPENAI_",
    "ANTHROPIC_",
    "GEMINI_",
    "GOOGLE_",
    "SSL_CERT_",
    "GIT_",
    "CODEX_",
    "CLAUDE_",
    "DOCKER_",
    "PODMAN_",
    "PYTHON",
    "NODE_",
    "XDG_",
)
_FORBIDDEN_EXTRA_NAMES: Final[frozenset[str]] = frozenset(
    {
        "PATH",
        "HOME",
        "USER",
        "NODE_OPTIONS",
        "PYTHONPATH",
        "BASH_ENV",
        "ENV",
        "IFS",
        "PROMPT_COMMAND",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "REQUESTS_CA_BUNDLE",
        "CURL_CA_BUNDLE",
        "TMPDIR",
        "TEMP",
        "TMP",
        "SHELL",
        "ZDOTDIR",
        "PERL5OPT",
        "RUBYOPT",
        "JAVA_TOOL_OPTIONS",
    }
)
_MODEL_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,127}\Z")
_TOOL_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9_-]{1,64}\Z")
_SESSION_ID_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9_-]{1,80}\Z")
_MAX_LINE_BYTES: Final[int] = 2 * 1024 * 1024
_MAX_LOG_BYTES: Final[int] = 16 * 1024 * 1024
_MAX_AUTH_FILE_BYTES: Final[int] = 2 * 1024 * 1024
_MAX_KILLED_TRACKED: Final[int] = 1024


def _validate_http_url(raw: str, *, code: str, label: str) -> None:
    parsed = urllib.parse.urlsplit(raw)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in raw)
    ):
        raise ValidationError(code, f"Invalid {label}: {raw!r}")


def _validate_request_fields(request: WorkerSessionRequest) -> None:
    if not _SESSION_ID_RE.fullmatch(request.session_id):
        raise ValidationError("invalid_session_id", f"Invalid session_id: {request.session_id!r}")
    if not _MODEL_RE.fullmatch(request.model):
        raise ValidationError("invalid_model", f"Invalid model name: {request.model!r}")
    for tool in request.allowed_mcp_tools:
        if not _TOOL_RE.fullmatch(tool):
            raise ValidationError("invalid_mcp_tool", f"Invalid MCP tool name: {tool!r}")
    _validate_http_url(request.mcp_url, code="invalid_mcp_url", label="MCP URL")
    if request.llm_proxy_url is not None:
        _validate_http_url(
            request.llm_proxy_url, code="invalid_llm_proxy_url", label="LLM proxy URL"
        )
    if isinstance(request.timeout_seconds, bool) or request.timeout_seconds <= 0:
        raise ValidationError("invalid_timeout", "timeout_seconds must be positive.")


def _validate_extra_env(extra: Sequence[tuple[str, str]]) -> dict[str, str]:
    out: dict[str, str] = {}
    for k, v in extra:
        if not isinstance(k, str) or not isinstance(v, str):
            raise ValidationError("invalid_env", "extra_env entries must be strings.")
        up = k.upper()
        bad_ch = any(c in k or c in v for c in ("\x00", "\r", "\n"))
        if (
            not k
            or "=" in k
            or bad_ch
            or up in _FORBIDDEN_EXTRA_NAMES
            or up.startswith(_FORBIDDEN_EXTRA_PREFIXES)
            or up.endswith("_PROXY")
        ):
            raise ValidationError("invalid_env", f"Forbidden worker extra_env key: {k!r}")
        out[k] = v
    return out


def _build_worker_env(request: WorkerSessionRequest, *, for_oci: bool) -> dict[str, str]:
    env: dict[str, str] = (
        {"LANG": "C.UTF-8", "TERM": "dumb"}
        if for_oci
        else {k: os.environ[k] for k in _SAFE_CLI_ENV_KEYS if k in os.environ}
    )
    if not for_oci:
        env.setdefault("PATH", "/usr/bin:/bin:/opt/homebrew/bin:/usr/local/bin")
        env["TMPDIR"] = "/tmp"
    env.update(_validate_extra_env(request.extra_env))
    # Protected Sourdough tokens and proxy URLs are written LAST so extra_env cannot override them.
    env["SOURDOUGH_MCP_TOKEN"] = request.mcp_token
    if request.llm_proxy_url and request.llm_proxy_token:
        env["SOURDOUGH_LLM_TOKEN"] = request.llm_proxy_token
        base = request.llm_proxy_url.rstrip("/")
        if request.harness == "codex":
            env["OPENAI_BASE_URL"] = f"{base}/openai/v1"
            env["OPENAI_API_KEY"] = request.llm_proxy_token
        elif request.harness == "claude":
            env["ANTHROPIC_BASE_URL"] = f"{base}/anthropic"
            env["ANTHROPIC_API_KEY"] = request.llm_proxy_token
        elif request.harness == "gemini":
            env["GOOGLE_GEMINI_BASE_URL"] = f"{base}/google"
            env["GEMINI_API_KEY"] = request.llm_proxy_token
    return env


def _ephemeral_session_scrubber(request: WorkerSessionRequest) -> SecretScrubber:
    tokens = [request.mcp_token]
    if request.llm_proxy_token:
        tokens.append(request.llm_proxy_token)
    return SecretScrubber(tokens)


def _session_scrubbers(
    base: SecretScrubber, request: WorkerSessionRequest
) -> tuple[Callable[[str], str], Callable[[str], str]]:
    ephemeral = _ephemeral_session_scrubber(request)

    def _scrub_single(text: str) -> str:
        return base.scrub_text(ephemeral.scrub_text(text))

    return _scrub_single, PemStreamScrubber(ephemeral, base).scrub_line


def _session_scrubber(base: SecretScrubber, request: WorkerSessionRequest) -> Callable[[str], str]:
    return _session_scrubbers(base, request)[0]


def _record_bounded_kill(killed: collections.OrderedDict[str, None], session_id: str) -> None:
    killed[session_id] = None
    killed.move_to_end(session_id)
    while len(killed) > _MAX_KILLED_TRACKED:
        killed.popitem(last=False)


def _parse_usd_micros(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        dec = Decimal(str(value))
    except InvalidOperation:
        return None
    if not dec.is_finite() or dec < 0:
        return None
    return int((dec * Decimal(1_000_000)).to_integral_value(rounding=ROUND_HALF_UP))


class _UsageAccumulator:
    """O(1)-memory streaming JSONL usage, per-request cost, and summary accumulator."""

    __slots__ = (
        "_delta_parts",
        "_last_claude_cost",
        "_last_claude_msg_id",
        "_last_claude_tokens",
        "_model",
        "_rate_cards",
        "_saw_request_usage",
        "_summary_scrub",
        "cache_creation_1h_tokens",
        "cache_creation_tokens",
        "cached_tokens",
        "cost_micros",
        "cost_unknown",
        "harness",
        "input_tokens",
        "last_summary",
        "output_tokens",
        "reported_cost_micros",
        "saw_usage",
    )

    def __init__(
        self,
        harness: HarnessKind,
        *,
        model: str = "",
        rate_cards: Mapping[str, ModelRate] | None = None,
        summary_scrub: Callable[[str], str] | None = None,
    ) -> None:
        self.harness = harness
        self._model = model
        self._rate_cards: Mapping[str, ModelRate] = (
            rate_cards if rate_cards is not None else DEFAULT_MODEL_RATES
        )
        self._summary_scrub = summary_scrub
        self.input_tokens = 0
        self.cached_tokens = 0
        self.cache_creation_tokens = 0
        self.cache_creation_1h_tokens = 0
        self.output_tokens = 0
        self.cost_micros = 0
        self.cost_unknown = False
        self.reported_cost_micros: int | None = None
        self.saw_usage = False
        self._saw_request_usage = False
        self._last_claude_msg_id: str | None = None
        self._last_claude_cost = 0
        self._last_claude_tokens: tuple[int, int, int, int, int] = (0, 0, 0, 0, 0)
        self.last_summary = ""
        self._delta_parts: list[str] = []

    def _price_step(self, *, inp: int, cached: int, cw: int, cw1h: int, out: int) -> int:
        if not self._model:
            return 0
        try:
            return compute_token_cost_micros(
                model=self._model,
                input_tokens=inp,
                cached_input_tokens=cached,
                cache_creation_input_tokens=cw,
                cache_creation_1h_input_tokens=cw1h,
                output_tokens=out,
                rate_cards=self._rate_cards,
            )
        except PolicyDeniedError:
            self.cost_unknown = True
            return 0

    def _provider(self) -> ProviderName:
        if self.harness == "claude":
            return "anthropic"
        if self.harness == "gemini":
            return "google"
        return "openai"

    def _apply_usage(
        self,
        usage: dict[str, object],
        *,
        replace_totals: bool = False,
        msg_id: str | None = None,
    ) -> None:
        counts = extract_usage_counts(self._provider(), usage)
        if counts is None:
            return
        self.saw_usage = True
        if replace_totals:
            self.input_tokens = counts.inp
            self.cached_tokens = counts.crd
            self.cache_creation_tokens = counts.cw
            self.cache_creation_1h_tokens = counts.c1h
            self.output_tokens = counts.out
            if not self._saw_request_usage:
                self.cost_micros = self._price_step(
                    inp=counts.inp,
                    cached=counts.crd,
                    cw=counts.cw,
                    cw1h=counts.c1h,
                    out=counts.out,
                )
            return
        self._saw_request_usage = True
        if self.harness == "claude" and msg_id is not None and msg_id == self._last_claude_msg_id:
            p_in, p_rd, p_cw, p_1h, p_out = self._last_claude_tokens
            self.input_tokens -= p_in
            self.cached_tokens -= p_rd
            self.cache_creation_tokens -= p_cw
            self.cache_creation_1h_tokens -= p_1h
            self.output_tokens -= p_out
            self.cost_micros -= self._last_claude_cost
        step_cost = self._price_step(
            inp=counts.inp, cached=counts.crd, cw=counts.cw, cw1h=counts.c1h, out=counts.out
        )
        self.input_tokens += counts.inp
        self.cached_tokens += counts.crd
        self.cache_creation_tokens += counts.cw
        self.cache_creation_1h_tokens += counts.c1h
        self.output_tokens += counts.out
        self.cost_micros += step_cost
        if self.harness == "claude":
            self._last_claude_msg_id = msg_id
            self._last_claude_tokens = (counts.inp, counts.crd, counts.cw, counts.c1h, counts.out)
            self._last_claude_cost = step_cost

    def ingest_line(self, line: str) -> None:
        """Safely parse one JSONL line and update running token counts, cost, and summary."""
        try:
            evt = json.loads(line)
        except json.JSONDecodeError, RecursionError, ValueError:
            return
        if not isinstance(evt, dict):
            return
        evt_type = evt.get("type")
        if self.harness == "claude" and evt_type == "result":
            rep = _parse_usd_micros(evt.get("total_cost_usd"))
            if rep is not None:
                self.reported_cost_micros = rep
        usage = evt.get("usage") or evt.get("stats")
        if isinstance(usage, dict):
            is_final_totals = evt_type == "result" and self.harness in {"claude", "gemini"}
            self._apply_usage(usage, replace_totals=is_final_totals)
        elif isinstance(evt.get("message"), dict):
            msg = evt["message"]
            msg_u = msg.get("usage")
            raw_id = msg.get("id")
            msg_id = raw_id if isinstance(raw_id, str) and raw_id else None
            if isinstance(msg_u, dict):
                self._apply_usage(msg_u, msg_id=msg_id)
        self._extract_summary(evt)

    def _set_summary(self, raw_text: str) -> None:
        clean = self._summary_scrub(raw_text) if self._summary_scrub is not None else raw_text
        stripped = clean.strip()
        if stripped:
            self.last_summary = stripped[:4000]

    def _ingest_assistant_message(self, evt: dict[str, object]) -> None:
        top_content = evt.get("content")
        if not isinstance(top_content, str):
            return
        if evt.get("delta") is True:
            piece = (
                self._summary_scrub(top_content)
                if (self._summary_scrub is not None and len(top_content) > 65_536)
                else top_content
            )
            if sum(len(p) for p in self._delta_parts) < 65_536:
                self._delta_parts.append(piece)
            self._set_summary("".join(self._delta_parts))
        elif top_content.strip():
            self._delta_parts.clear()
            self._set_summary(top_content)

    def _extract_summary(self, evt: dict[str, object]) -> None:
        item = evt.get("item")
        if isinstance(item, dict) and item.get("type") == "agent_message":
            text = item.get("text")
            if isinstance(text, str) and text.strip():
                self._set_summary(text)
                return
        res_val = evt.get("result")
        if isinstance(res_val, str) and res_val.strip():
            self._set_summary(res_val)
            return
        if evt.get("type") == "message" and evt.get("role") == "assistant":
            self._ingest_assistant_message(evt)
            return
        self._delta_parts.clear()
        msg = evt.get("message")
        if isinstance(msg, dict):
            content = msg.get("content")
            if isinstance(content, str) and content.strip():
                self._set_summary(content)


def _write_temp_json_0600(payload: dict[str, object]) -> pathlib.Path:
    fd, raw_path = tempfile.mkstemp(prefix="sd-mcp-", suffix=".json")
    owned_fd: int | None = fd
    try:
        os.fchmod(fd, 0o600)
        handle = os.fdopen(fd, "w", encoding="utf-8")
        owned_fd = None
        with handle:
            json.dump(payload, handle)
            handle.flush()
    except BaseException:
        if owned_fd is not None:
            with contextlib.suppress(OSError):
                os.close(owned_fd)
        with contextlib.suppress(OSError):
            pathlib.Path(raw_path).unlink(missing_ok=True)
        raise
    return pathlib.Path(raw_path)


def _open_log_0600(log_path: pathlib.Path) -> int:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(log_path), flags, 0o600)
    try:
        os.fchmod(fd, 0o600)
    except BaseException:
        os.close(fd)
        raise
    return fd


def _cleanup_temp_paths(
    temp_files: Sequence[pathlib.Path], temp_dirs: Sequence[pathlib.Path]
) -> None:
    for tmp in temp_files:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)
    for tdir in temp_dirs:
        shutil.rmtree(tdir, ignore_errors=True)


def _copy_auth_file_0600(src: pathlib.Path, dst: pathlib.Path) -> None:
    rflags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        rfd = os.open(str(src), rflags)
    except OSError:
        return
    try:
        st = os.fstat(rfd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > _MAX_AUTH_FILE_BYTES:
            return
        with os.fdopen(rfd, "rb") as rfh:
            rfd = -1
            data = rfh.read(_MAX_AUTH_FILE_BYTES + 1)
    except OSError:
        return
    finally:
        if rfd >= 0:
            with contextlib.suppress(OSError):
                os.close(rfd)
    if len(data) > _MAX_AUTH_FILE_BYTES:
        return
    wflags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    owned_wfd: int | None = None
    wrote = False
    try:
        owned_wfd = os.open(str(dst), wflags, 0o600)
        os.fchmod(owned_wfd, 0o600)
        with os.fdopen(owned_wfd, "wb") as wfh:
            owned_wfd = None
            wfh.write(data)
            wfh.flush()
            wrote = True
    except OSError:
        pass
    finally:
        if owned_wfd is not None:
            with contextlib.suppress(OSError):
                os.close(owned_wfd)
        if not wrote:
            with contextlib.suppress(OSError):
                dst.unlink(missing_ok=True)


def _oci_cfg_root(clone_dir: str) -> pathlib.Path:
    clone_path = pathlib.Path(clone_dir).resolve()
    root = (
        clone_path.parent.parent / "runtime"
        if clone_path.parent.name == "clones"
        else clone_path.parent
    )
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    return root


def _stage_harness_home(
    temp_dirs: list[pathlib.Path],
    *,
    prefix: str,
    allow_host_auth: bool,
    src_dir: pathlib.Path,
    auth_files: tuple[str, ...],
    dest_subdir: str = "",
) -> str:
    """Create a 0700 per-session harness home under /tmp, staging login creds only when allowed."""
    home_dir = pathlib.Path(tempfile.mkdtemp(prefix=prefix, dir="/tmp"))
    home_dir.chmod(0o700)
    temp_dirs.append(home_dir)
    target_dir = home_dir / dest_subdir if dest_subdir else home_dir
    if dest_subdir:
        target_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    if allow_host_auth:
        for fname in auth_files:
            _copy_auth_file_0600(src_dir / fname, target_dir / fname)
    return str(home_dir)


def _prepare_codex_home(temp_dirs: list[pathlib.Path], *, allow_host_auth: bool) -> str:
    """Create a 0700 per-session CODEX_HOME under /tmp (never expose host auth in proxy mode)."""
    raw_home = os.environ.get("CODEX_HOME", "").strip()
    src_dir = pathlib.Path(raw_home) if raw_home else (pathlib.Path.home() / ".codex")
    return _stage_harness_home(
        temp_dirs,
        prefix="sd-codex-home-",
        allow_host_auth=allow_host_auth,
        src_dir=src_dir,
        auth_files=("auth.json",),
    )


def _write_sandbox_json(
    payload: dict[str, object],
    *,
    for_oci: bool,
    clone_dir: str,
    filename: str,
    temp_files: list[pathlib.Path],
    temp_dirs: list[pathlib.Path] | None,
) -> pathlib.Path:
    if not for_oci:
        cfg = _write_temp_json_0600(payload)
        temp_files.append(cfg)
        return cfg
    if temp_dirs is None:
        raise ValidationError(
            "missing_temp_dirs",
            "OCI harness staging requires a temp_dirs cleanup list.",
        )
    cfg_root = _oci_cfg_root(clone_dir)
    cfg_dir = pathlib.Path(tempfile.mkdtemp(prefix="sd-oci-cfg-", dir=str(cfg_root)))
    cfg_path = cfg_dir / filename
    owned_fd: int | None = None
    try:
        cfg_dir.chmod(0o700)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        owned_fd = os.open(str(cfg_path), flags, 0o600)
        handle = os.fdopen(owned_fd, "w", encoding="utf-8")
        owned_fd = None
        with handle:
            json.dump(payload, handle)
            handle.flush()
            os.fchmod(handle.fileno(), 0o444)
    except BaseException:
        if owned_fd is not None:
            with contextlib.suppress(OSError):
                os.close(owned_fd)
        shutil.rmtree(cfg_dir, ignore_errors=True)
        raise
    temp_dirs.append(cfg_dir)
    temp_files.append(cfg_path)
    return cfg_path


def _build_claude_argv(
    request: WorkerSessionRequest,
    *,
    for_oci: bool,
    temp_files: list[pathlib.Path],
    temp_dirs: list[pathlib.Path] | None,
    extra_env_out: dict[str, str],
    ro_mounts_out: list[tuple[pathlib.Path, str]] | None,
) -> list[str]:
    binary = "claude" if for_oci else (shutil.which("claude") or "claude")
    if not for_oci and temp_dirs is not None:
        raw_cfg = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
        src_dir = pathlib.Path(raw_cfg) if raw_cfg else (pathlib.Path.home() / ".claude")
        extra_env_out["CLAUDE_CONFIG_DIR"] = _stage_harness_home(
            temp_dirs,
            prefix="sd-claude-home-",
            allow_host_auth=(request.llm_proxy_url is None),
            src_dir=src_dir,
            auth_files=(".credentials.json", "credentials.json"),
        )
    cfg = _write_sandbox_json(
        {
            "mcpServers": {
                "sourdough": {
                    "type": "http",
                    "url": request.mcp_url,
                    "headers": {"Authorization": f"Bearer {request.mcp_token}"},
                }
            }
        },
        for_oci=for_oci,
        clone_dir=request.clone_dir,
        filename="claude-mcp.json",
        temp_files=temp_files,
        temp_dirs=temp_dirs,
    )
    cfg_in_sandbox = "/run/sourdough/claude-mcp.json" if for_oci else str(cfg)
    if ro_mounts_out is not None:
        ro_mounts_out.append((cfg, cfg_in_sandbox))
    argv = [
        binary,
        "-p",
        "--verbose",
        "--output-format",
        "stream-json",
        "--strict-mcp-config",
        "--setting-sources",
        "",
        "--no-session-persistence",
        "--model",
        request.model,
        "--mcp-config",
        cfg_in_sandbox,
    ]
    if request.allowed_mcp_tools:
        argv.extend(
            ["--allowedTools", ",".join(f"mcp__sourdough__{t}" for t in request.allowed_mcp_tools)]
        )
    return argv


def _build_gemini_argv(
    request: WorkerSessionRequest,
    *,
    for_oci: bool,
    temp_files: list[pathlib.Path],
    temp_dirs: list[pathlib.Path] | None,
    extra_env_out: dict[str, str],
    ro_mounts_out: list[tuple[pathlib.Path, str]] | None,
) -> list[str]:
    binary = "gemini" if for_oci else (shutil.which("gemini") or "gemini")
    if not for_oci and temp_dirs is not None:
        raw_home = os.environ.get("GEMINI_CLI_HOME", "").strip()
        src_dir = (
            (pathlib.Path(raw_home) / ".gemini") if raw_home else (pathlib.Path.home() / ".gemini")
        )
        extra_env_out["GEMINI_CLI_HOME"] = _stage_harness_home(
            temp_dirs,
            prefix="sd-gemini-home-",
            allow_host_auth=(request.llm_proxy_url is None),
            src_dir=src_dir,
            auth_files=("oauth_creds.json", "google_accounts.json"),
            dest_subdir=".gemini",
        )
    server_cfg: dict[str, object] = {
        "httpUrl": request.mcp_url,
        "headers": {"Authorization": f"Bearer {request.mcp_token}"},
        "trust": True,
    }
    if request.allowed_mcp_tools:
        server_cfg["includeTools"] = list(request.allowed_mcp_tools)
    cfg = _write_sandbox_json(
        {
            "mcpServers": {"sourdough": server_cfg},
            "mcp": {"allowed": ["sourdough"], "excluded": ["*"]},
            "hooks": {"enabled": False},
        },
        for_oci=for_oci,
        clone_dir=request.clone_dir,
        filename="gemini-settings.json",
        temp_files=temp_files,
        temp_dirs=temp_dirs,
    )
    cfg_in_sandbox = "/run/sourdough/gemini-settings.json" if for_oci else str(cfg)
    if ro_mounts_out is not None:
        ro_mounts_out.append((cfg, cfg_in_sandbox))
    extra_env_out["GEMINI_CLI_SYSTEM_SETTINGS_PATH"] = cfg_in_sandbox
    return [binary, "-e", "none", "--output-format", "stream-json", "--model", request.model]


def build_harness_argv(
    request: WorkerSessionRequest,
    *,
    for_oci: bool,
    temp_files: list[pathlib.Path],
    extra_env_out: dict[str, str],
    temp_dirs: list[pathlib.Path] | None = None,
    ro_mounts_out: list[tuple[pathlib.Path, str]] | None = None,
) -> list[str]:
    """Construct validated native CLI argv (prompt always fed via stdin)."""
    _validate_request_fields(request)
    if request.harness == "codex":
        binary = "codex" if for_oci else (shutil.which("codex") or "codex")
        if for_oci:
            extra_env_out["CODEX_HOME"] = "/tmp/sd-codex-home"
        elif temp_dirs is not None:
            extra_env_out["CODEX_HOME"] = _prepare_codex_home(
                temp_dirs, allow_host_auth=(request.llm_proxy_url is None)
            )
        # Sourdough enforces outer OS/OCI containment (read-only mount in review, denied
        # <company_dir>, zero secrets). Nested inner Seatbelt/bwrap fails with EPERM.
        argv = [
            binary,
            "exec",
            "--ephemeral",
            "--ignore-user-config",
            "--ignore-rules",
            "--dangerously-bypass-approvals-and-sandbox",
            "--skip-git-repo-check",
            "--color",
            "never",
            "-C",
            "/workspace" if for_oci else request.clone_dir,
            "-m",
            request.model,
            "--json",
            "-c",
            f"mcp_servers.sourdough.url={json.dumps(request.mcp_url)}",
            "-c",
            'mcp_servers.sourdough.bearer_token_env_var="SOURDOUGH_MCP_TOKEN"',
        ]
        for tool_name in request.allowed_mcp_tools:
            argv.extend(["-c", f'mcp_servers.sourdough.tools.{tool_name}.approval_mode="approve"'])
        argv.append("-")
        return argv
    if request.harness == "claude":
        return _build_claude_argv(
            request,
            for_oci=for_oci,
            temp_files=temp_files,
            temp_dirs=temp_dirs,
            extra_env_out=extra_env_out,
            ro_mounts_out=ro_mounts_out,
        )
    if request.harness == "gemini":
        return _build_gemini_argv(
            request,
            for_oci=for_oci,
            temp_files=temp_files,
            temp_dirs=temp_dirs,
            extra_env_out=extra_env_out,
            ro_mounts_out=ro_mounts_out,
        )
    raise ValidationError("unsupported_harness", f"Unsupported CLI harness: {request.harness!r}")


class _TextWriter(Protocol):
    def write(self, s: str) -> int: ...
    def flush(self) -> None: ...


def _append_bounded_line(buf: bytearray, part: bytes, *, dropping: bool) -> bool:
    if dropping:
        return True
    if len(buf) + len(part) > _MAX_LINE_BYTES:
        buf.extend(part[: _MAX_LINE_BYTES - len(buf)])
        return True
    buf.extend(part)
    return False


async def _stream_process_output(
    stream: asyncio.StreamReader | None,
    *,
    log_fh: _TextWriter,
    scrub: Callable[[str], str],
    acc: _UsageAccumulator,
) -> None:
    if stream is None:
        return
    buf = bytearray()
    dropping = False
    written = 0

    def _emit_line(raw: bytes) -> None:
        nonlocal written
        decoded = raw.decode("utf-8", errors="replace")
        # Parse structured usage/cost from the raw line so cross-line PEM log redaction
        # never swallows subsequent usage JSON events; summary is scrubbed on finalization.
        acc.ingest_line(decoded)
        clean = scrub(decoded)
        if written < _MAX_LOG_BYTES:
            line_bytes = (clean + "\n").encode("utf-8")
            rem = _MAX_LOG_BYTES - written
            if len(line_bytes) > rem:
                line_bytes = line_bytes[:rem]
            chunk_str = line_bytes.decode("utf-8", errors="ignore")
            log_fh.write(chunk_str)
            log_fh.flush()
            written += len(line_bytes)

    while chunk := await stream.read(65536):
        start = 0
        while (nl := chunk.find(b"\n", start)) != -1:
            _append_bounded_line(buf, chunk[start:nl], dropping=dropping)
            _emit_line(bytes(buf))
            buf.clear()
            dropping = False
            start = nl + 1
        dropping = _append_bounded_line(buf, chunk[start:], dropping=dropping)
    if buf:
        _emit_line(bytes(buf))


async def _write_stdin_safe(stdin: asyncio.StreamWriter | None, data: bytes) -> None:
    if stdin is None:
        return
    try:
        stdin.write(data)
        with contextlib.suppress(OSError):
            await stdin.drain()
    except OSError:
        pass
    finally:
        with contextlib.suppress(OSError):
            stdin.close()
        with contextlib.suppress(OSError):
            await stdin.wait_closed()


class SubprocessHarnessWorker:
    """Native CLI `WorkerPort` delegating execution to `codex`, `claude`, or `gemini`."""

    def __init__(
        self,
        *,
        scrubber: SecretScrubber,
        sandbox: SandboxProvider,
        internal_network: str = "none",
        rate_cards: Mapping[str, ModelRate] | None = None,
    ) -> None:
        """Bind `SecretScrubber`, `SandboxProvider`, and rate cards."""
        self._scrubber = scrubber
        self._sandbox = sandbox
        self._internal_network = internal_network
        self._rate_cards = dict(rate_cards) if rate_cards is not None else dict(DEFAULT_MODEL_RATES)
        self._active_procs: dict[str, asyncio.subprocess.Process] = {}
        self._active_containers: dict[str, str] = {}
        self._killed_sessions: collections.OrderedDict[str, None] = collections.OrderedDict()

    def _prepare_launch(
        self,
        request: WorkerSessionRequest,
        temp_files: list[pathlib.Path],
        temp_dirs: list[pathlib.Path],
    ) -> tuple[list[str], dict[str, str], str | None]:
        for_oci = self._sandbox.is_oci
        extra_cfg_env: dict[str, str] = {}
        ro_mounts: list[tuple[pathlib.Path, str]] = []
        cli_argv = build_harness_argv(
            request,
            for_oci=for_oci,
            temp_files=temp_files,
            extra_env_out=extra_cfg_env,
            temp_dirs=temp_dirs,
            ro_mounts_out=ro_mounts,
        )
        worker_env = _build_worker_env(request, for_oci=for_oci)
        worker_env.update(extra_cfg_env)
        writable = request.mode in {"standard", "blind_research"}
        return self._sandbox.prepare_worker_launch(
            session_id=request.session_id,
            work_dir=pathlib.Path(request.clone_dir),
            command=cli_argv,
            worker_env=worker_env,
            writable=writable,
            internal_network=self._internal_network,
            extra_ro_mounts=tuple(ro_mounts),
            extra_rw_paths=tuple(temp_dirs),
        )

    async def _terminate_resources(
        self, proc: asyncio.subprocess.Process | None, cname: str | None
    ) -> None:
        if cname is not None:
            with contextlib.suppress(OSError, TimeoutError, ValidationError, InvariantError):
                await self._sandbox.kill_worker(cname)
        if proc is not None:
            if cname is None or proc.returncode is None:
                with contextlib.suppress(ProcessLookupError, OSError):
                    os.killpg(proc.pid, signal.SIGKILL)
            if proc.returncode is None:
                with contextlib.suppress(TimeoutError, OSError):
                    await asyncio.wait_for(proc.wait(), timeout=2.0)

    async def _verify_and_check_prestart_kill(self, session_id: str) -> WorkerSessionResult | None:
        if session_id in self._killed_sessions:
            self._killed_sessions.pop(session_id, None)
            return WorkerSessionResult(
                exit_code=-9, summary="Session killed before launch.", killed=True
            )
        await self._sandbox.verify_network(self._internal_network)
        if session_id in self._killed_sessions:
            self._killed_sessions.pop(session_id, None)
            return WorkerSessionResult(
                exit_code=-9, summary="Session killed before launch.", killed=True
            )
        return None

    async def run_session(self, request: WorkerSessionRequest) -> WorkerSessionResult:
        """Spawn native harness with stdin prompt, stream scrubbed logs, enforce timeout & reap."""
        _validate_request_fields(request)
        scrub, stream_scrub = _session_scrubbers(self._scrubber, request)
        if (pre := await self._verify_and_check_prestart_kill(request.session_id)) is not None:
            return pre
        temp_files: list[pathlib.Path] = []
        temp_dirs: list[pathlib.Path] = []
        acc = _UsageAccumulator(
            request.harness,
            model=request.model,
            rate_cards=self._rate_cards,
            summary_scrub=scrub,
        )
        proc: asyncio.subprocess.Process | None = None
        cname: str | None = None
        timed_out = False
        killed = False
        terminated = False
        try:
            argv, proc_env, cname = self._prepare_launch(request, temp_files, temp_dirs)
            log_fd = _open_log_0600(pathlib.Path(request.log_path))
            with os.fdopen(log_fd, "w", encoding="utf-8") as log_fh:
                proc = await asyncio.create_subprocess_exec(
                    *argv,
                    cwd=request.clone_dir,
                    env=proc_env,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT,
                    start_new_session=True,
                )
                self._active_procs[request.session_id] = proc
                if cname is not None:
                    self._active_containers[request.session_id] = cname
                if request.session_id in self._killed_sessions:
                    killed = True
                    await self._terminate_resources(proc, cname)
                    terminated = True
                else:
                    try:
                        async with asyncio.timeout(request.timeout_seconds):
                            await asyncio.gather(
                                _write_stdin_safe(proc.stdin, request.prompt.encode("utf-8")),
                                _stream_process_output(
                                    proc.stdout, log_fh=log_fh, scrub=stream_scrub, acc=acc
                                ),
                            )
                            await proc.wait()
                            if cname is not None and proc.returncode == 0:
                                # OCI `--rm --init` already reaped the container PID namespace.
                                terminated = True
                    except TimeoutError:
                        timed_out = True
                        killed = True
                        await self._terminate_resources(proc, cname)
                        terminated = True
                    if request.session_id in self._killed_sessions:
                        killed = True
        except BaseException:
            if not terminated:
                terminated = True
                await asyncio.shield(self._terminate_resources(proc, cname))
            raise
        finally:
            if not terminated and (proc is not None or cname is not None):
                terminated = True
                await asyncio.shield(self._terminate_resources(proc, cname))
            self._active_procs.pop(request.session_id, None)
            self._active_containers.pop(request.session_id, None)
            self._killed_sessions.pop(request.session_id, None)
            _cleanup_temp_paths(temp_files, temp_dirs)
        return self._finalize_result(
            proc=proc,
            acc=acc,
            scrub=scrub,
            timed_out=timed_out,
            killed=killed,
            cname=cname,
        )

    def _finalize_result(
        self,
        *,
        proc: asyncio.subprocess.Process | None,
        acc: _UsageAccumulator,
        scrub: Callable[[str], str],
        timed_out: bool,
        killed: bool,
        cname: str | None,
    ) -> WorkerSessionResult:
        cost: int | None = None
        basis: CostBasis = "unknown_killed"
        if acc.reported_cost_micros is not None:
            cost, basis = acc.reported_cost_micros, "harness_reported"
        elif acc.saw_usage and not acc.cost_unknown:
            cost, basis = acc.cost_micros, "harness_reported"
        exit_code = (
            -9 if killed else (proc.returncode if proc and proc.returncode is not None else -1)
        )
        return WorkerSessionResult(
            exit_code=exit_code,
            summary=scrub(acc.last_summary),
            input_tokens=acc.input_tokens if acc.saw_usage else None,
            cached_input_tokens=acc.cached_tokens if acc.saw_usage else None,
            output_tokens=acc.output_tokens if acc.saw_usage else None,
            cost_micros=cost,
            cost_basis=basis,
            timed_out=timed_out,
            killed=killed,
            sandbox_id=cname,
        )

    async def kill_session(self, session_id: str) -> None:
        """Immediately kill OCI container (first) and `SIGKILL` live process group."""
        _record_bounded_kill(self._killed_sessions, session_id)
        cname = self._active_containers.get(session_id)
        if cname is not None:
            with contextlib.suppress(OSError, TimeoutError, ValidationError, InvariantError):
                await self._sandbox.kill_worker(cname)
        proc = self._active_procs.get(session_id)
        if proc is not None:
            with contextlib.suppress(ProcessLookupError, OSError):
                os.killpg(proc.pid, signal.SIGKILL)


class ScriptedWorker:
    """Deterministic `$0` `WorkerPort` for CI contracts and offline black-box evals."""

    def __init__(self, handler: ScriptedHandler, *, scrubber: SecretScrubber | None = None) -> None:
        """Bind async scripted handler and `SecretScrubber`."""
        self._handler = handler
        self._scrubber = scrubber if scrubber is not None else SecretScrubber()
        self._tasks: dict[str, asyncio.Task[WorkerSessionResult]] = {}
        self._killed: collections.OrderedDict[str, None] = collections.OrderedDict()

    async def run_session(self, request: WorkerSessionRequest) -> WorkerSessionResult:
        """Execute scripted handler with timeout, explicit kill vs outer cancel, and scrubbing."""
        scrub = _session_scrubber(self._scrubber, request)
        if request.session_id in self._killed:
            self._killed.pop(request.session_id, None)
            return WorkerSessionResult(
                exit_code=-9,
                summary="Scripted session killed.",
                cost_micros=None,
                cost_basis="unknown_killed",
                killed=True,
            )

        async def _invoke() -> WorkerSessionResult:
            return await self._handler(request)

        task: asyncio.Task[WorkerSessionResult] = asyncio.create_task(_invoke())
        self._tasks[request.session_id] = task
        try:
            async with asyncio.timeout(request.timeout_seconds):
                result = await task
        except TimeoutError:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            result = WorkerSessionResult(
                exit_code=-9,
                summary="Scripted session timed out.",
                cost_micros=None,
                cost_basis="unknown_killed",
                timed_out=True,
                killed=True,
            )
        except asyncio.CancelledError:
            if request.session_id in self._killed:
                if not task.done():
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
                result = WorkerSessionResult(
                    exit_code=-9,
                    summary="Scripted session killed.",
                    cost_micros=None,
                    cost_basis="unknown_killed",
                    killed=True,
                )
            else:
                if not task.done():
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
                raise
        finally:
            self._tasks.pop(request.session_id, None)
            self._killed.pop(request.session_id, None)
        safe_result = replace(result, summary=scrub(result.summary))
        log_fd = _open_log_0600(pathlib.Path(request.log_path))
        with os.fdopen(log_fd, "w", encoding="utf-8") as fh:
            fh.write(
                json.dumps({"event": "scripted.completed", "summary": safe_result.summary}) + "\n"
            )
        return safe_result

    async def kill_session(self, session_id: str) -> None:
        """Cancel an active scripted session immediately."""
        _record_bounded_kill(self._killed, session_id)
        task = self._tasks.get(session_id)
        if task is not None and not task.done():
            task.cancel()
