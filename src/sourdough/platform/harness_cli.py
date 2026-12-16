"""Native frontier harness CLI argv builders, home/MCP staging, and JSONL usage parsing."""

from __future__ import annotations

import contextlib
import json
import os
import pathlib
import re
import secrets
import shutil
import stat
import tempfile
import urllib.parse
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import TYPE_CHECKING, Final

from sourdough.domain.errors import PolicyDeniedError, ValidationError
from sourdough.platform.host_files import SESSION_ID_RE, write_exclusive_file
from sourdough.platform.llm_codec import (
    DEFAULT_MODEL_RATES,
    MODEL_NAME_RE,
    ProviderName,
    compute_token_cost_micros,
    extract_usage_counts,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from sourdough.domain.types import HarnessKind, WorkerSessionRequest
    from sourdough.platform.llm_codec import ModelRate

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
_TOOL_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9_-]{1,64}\Z")
_SAFE_CODEX_OVERRIDE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "model_reasoning_effort",
        "model_reasoning_summary",
        "model_provider",
        "features.code_mode",
        "features.code_mode_only",
        "features.code_mode_host",
        "features.shell_tool",
        "features.unified_exec",
        "features.hooks",
        "features.apps",
        "features.plugins",
        "features.browser_use",
        "features.computer_use",
    }
)
_MODEL_PROVIDER_OVERRIDE_RE: Final[re.Pattern[str]] = re.compile(
    r"^model_providers\.[A-Za-z0-9_-]{1,64}\.[A-Za-z0-9_-]{1,64}\Z"
)
_MAX_AUTH_FILE_BYTES: Final[int] = 2 * 1024 * 1024


def _validate_http_url(raw: str, *, code: str, label: str) -> None:
    parsed = urllib.parse.urlsplit(raw)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in raw)
    ):
        raise ValidationError(code, f"Invalid {label}: {raw!r}")


def validate_request_fields(request: WorkerSessionRequest) -> None:
    """Validate untrusted worker session identifiers, model, tool allowlist, URLs, and timeout."""
    if not SESSION_ID_RE.fullmatch(request.session_id):
        raise ValidationError("invalid_session_id", f"Invalid session_id: {request.session_id!r}")
    if not MODEL_NAME_RE.fullmatch(request.model):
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


def build_worker_env(request: WorkerSessionRequest, *, for_oci: bool) -> dict[str, str]:
    """Construct scrubbed worker environment injecting Sourdough MCP/LLM proxy bindings last."""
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


class UsageAccumulator:
    """O(1)-memory streaming JSONL usage, per-request cost, and scrubbed summary accumulator."""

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
        """Bind harness kind, pinned model, pricing rate cards, and optional summary scrubber."""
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
    tmp = pathlib.Path(tempfile.gettempdir()) / f"sd-mcp-{secrets.token_hex(8)}.json"
    write_exclusive_file(tmp, json.dumps(payload).encode("utf-8"), mode=0o600, sync=False)
    return tmp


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
    with contextlib.suppress(OSError):
        write_exclusive_file(dst, data, mode=0o600, sync=False)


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
    try:
        cfg_dir.chmod(0o700)
        write_exclusive_file(cfg_path, json.dumps(payload).encode("utf-8"), mode=0o444, sync=False)
    except BaseException:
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


def validate_codex_config_overrides(
    overrides: Sequence[tuple[str, str]],
) -> tuple[tuple[str, str], ...]:
    """Validate strict allowlisted Codex `-c key=value` scalar overrides (never MCP/hooks)."""
    clean: list[tuple[str, str]] = []
    for key, raw_val in overrides:
        if key not in _SAFE_CODEX_OVERRIDE_KEYS and not _MODEL_PROVIDER_OVERRIDE_RE.fullmatch(key):
            raise ValidationError(
                "invalid_codex_override", f"Disallowed Codex override key: {key!r}"
            )
        try:
            parsed = json.loads(raw_val)
        except ValueError as exc:
            raise ValidationError(
                "invalid_codex_override", f"Invalid override JSON for {key!r}."
            ) from exc
        if not isinstance(parsed, (str, int, float, bool)) or (
            isinstance(parsed, str) and any(c in parsed for c in ("\x00", "\r", "\n"))
        ):
            raise ValidationError("invalid_codex_override", f"Invalid override scalar for {key!r}.")
        clean.append((key, json.dumps(parsed)))
    return tuple(clean)


def collect_host_codex_auth_env(
    *, clear_auth_env_vars: Sequence[str] = ()
) -> tuple[dict[str, str], list[str]]:
    """Collect active host OpenAI/Codex API keys (excluding cleared vars) plus secret values."""
    cleared = frozenset(clear_auth_env_vars)
    auth_env: dict[str, str] = {}
    secrets_out: list[str] = []
    for key in ("OPENAI_API_KEY", "CODEX_API_KEY"):
        val = os.environ.get(key, "")
        if not val.strip() or key in cleared:
            continue
        if any(c in val for c in ("\x00", "\r", "\n")):
            raise ValidationError("invalid_env", f"Invalid control char in {key}.")
        auth_env[key] = val
        secrets_out.append(val)
    if "OPENAI_BASE_URL" not in cleared and (
        base_url := os.environ.get("OPENAI_BASE_URL", "").strip()
    ):
        _validate_http_url(base_url, code="invalid_env", label="OPENAI_BASE_URL")
        auth_env["OPENAI_BASE_URL"] = base_url
    return auth_env, secrets_out


def build_harness_argv(
    request: WorkerSessionRequest,
    *,
    for_oci: bool,
    temp_files: list[pathlib.Path],
    extra_env_out: dict[str, str],
    temp_dirs: list[pathlib.Path] | None = None,
    ro_mounts_out: list[tuple[pathlib.Path, str]] | None = None,
    codex_config_overrides: Sequence[tuple[str, str]] = (),
    allow_host_auth_override: bool | None = None,
) -> list[str]:
    """Construct validated native CLI argv (prompt always fed via stdin)."""
    validate_request_fields(request)
    if request.harness == "codex":
        binary = "codex" if for_oci else (shutil.which("codex") or "codex")
        allow_auth = (
            (request.llm_proxy_url is None)
            if allow_host_auth_override is None
            else (allow_host_auth_override and request.llm_proxy_url is None)
        )
        if for_oci:
            extra_env_out["CODEX_HOME"] = "/tmp/sd-codex-home"
        elif temp_dirs is not None:
            extra_env_out["CODEX_HOME"] = _prepare_codex_home(temp_dirs, allow_host_auth=allow_auth)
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
        ]
        for key, val_json in validate_codex_config_overrides(codex_config_overrides):
            argv.extend(["-c", f"{key}={val_json}"])
        argv.extend(
            [
                "-c",
                f"mcp_servers.sourdough.url={json.dumps(request.mcp_url)}",
                "-c",
                'mcp_servers.sourdough.bearer_token_env_var="SOURDOUGH_MCP_TOKEN"',
            ]
        )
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
