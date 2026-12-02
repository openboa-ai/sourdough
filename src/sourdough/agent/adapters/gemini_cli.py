"""OS-sandboxed local Gemini CLI adapter routing all tools exclusively through UdsGatewayBridgeServer."""

from __future__ import annotations

import json
import os
import shutil
import socket
import sys
import threading
import urllib.parse
from collections.abc import Sequence
from contextlib import nullcontext
from pathlib import Path
from typing import Any

from ...errors import DomainRefused
from ...foundation.contracts import (
    CapabilityCatalog,
    DeskHandle,
    GatewayClient,
    InboxItem,
    RuntimeBinding,
)
from ...foundation.desk_fs import ensure_private_dir
from ..gateway_client import UdsGatewayBridgeServer
from .cli_process import resolve_shift_timeout_seconds, run_sandboxed_cli_process
from .host_config import (
    agent_cli_runtime_dir,
    default_gemini_home,
    ensure_isolated_cli_home,
    find_cli_executable,
    seed_cli_auth_readonly,
)
from .protocol import (
    AdapterTurnOutput,
    estimate_model_cost_minor,
    format_resumed_prompt,
)

_MCP_BRIDGE_SCRIPT = Path(__file__).resolve().with_name("mcp_bridge.py")
_DESK_HOOK_SCRIPT = Path(__file__).resolve().with_name("desk_hook.py")
_ALLOWLISTED_PASSTHROUGH_ENV = ("LANG", "LC_ALL", "LC_CTYPE", "TERM")
_READONLY_NATIVE_DESK_FILE_TOOLS = (
    "read_file",
    "read_many_files",
    "list_directory",
    "glob",
    "search_file_content",
)
_WRITE_NATIVE_DESK_FILE_TOOLS = (
    "write_file",
    "replace",
)
_NATIVE_DESK_FILE_TOOLS = (
    *_READONLY_NATIVE_DESK_FILE_TOOLS,
    *_WRITE_NATIVE_DESK_FILE_TOOLS,
)
_DISABLED_BUILTIN_TOOLS = (
    "run_shell_command",
    "web_fetch",
    "google_web_search",
)
_SEATBELT_BIN = Path("/usr/bin/sandbox-exec")
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost"})
_MAX_CLI_PROMPT_BYTES = 100_000


def _bound_cli_prompt_bytes(
    prompt: str, *, max_bytes: int = _MAX_CLI_PROMPT_BYTES
) -> str:
    """Bound a standalone prompt string below max_bytes without splitting UTF-8 characters."""
    encoded = prompt.encode("utf-8")
    if len(encoded) <= max_bytes:
        return prompt
    marker = "\n[PROMPT_TRUNCATED_FOR_CLI_ARG_LIMIT]\n"
    marker_bytes = marker.encode("utf-8")
    keep = max(0, max_bytes - len(marker_bytes))
    head_len = keep // 2
    tail_len = keep - head_len
    head = encoded[:head_len].decode("utf-8", errors="ignore")
    tail = (
        encoded[len(encoded) - tail_len :].decode("utf-8", errors="ignore")
        if tail_len > 0
        else ""
    )
    return f"{head}{marker}{tail}"


def _build_bounded_cli_prompt(
    *,
    system_prompt: str,
    prior_messages: tuple[dict[str, Any], ...],
    user_prompt: str,
    max_bytes: int = _MAX_CLI_PROMPT_BYTES,
) -> str:
    """Assemble a CLI -p prompt <= max_bytes that ALWAYS preserves the full system_prompt and current request.

    Trims or omits older resumed history first; explicitly raises DomainRefused if the system prompt
    plus complete current request alone exceed max_bytes rather than silently dropping instructions.
    """
    full_resumed = format_resumed_prompt(prior_messages, user_prompt)
    candidate_full = f"{system_prompt}\n\n{full_resumed}"
    if len(candidate_full.encode("utf-8")) <= max_bytes:
        return candidate_full

    current_section = (
        f"## Current Turn\n{user_prompt}" if prior_messages else user_prompt
    )
    mandatory = f"{system_prompt}\n\n{current_section}"
    if len(mandatory.encode("utf-8")) > max_bytes:
        raise DomainRefused("prompt_exceeds_cli_arg_limit")

    if not prior_messages:
        return mandatory

    ref_msgs: list[dict[str, Any]] = []
    hist_msgs: list[dict[str, Any]] = []
    for msg in prior_messages:
        content = str(msg.get("content") or "").strip()
        if msg.get("_sourdough_memory_reference") is True or content.startswith(
            "<!-- sourdough:memory_index_reference -->"
        ):
            ref_msgs.append(msg)
        else:
            hist_msgs.append(msg)

    trim_notice = {
        "role": "system",
        "content": "[PRIOR_HISTORY_TRIMMED_FOR_CLI_ARG_LIMIT]",
    }

    # Try keeping reference blocks + as many newest transcript messages as fit (chronological order).
    for include_refs in (True, False):
        base_refs = ref_msgs if include_refs else []
        kept_tail: list[dict[str, Any]] = []
        for msg in reversed(hist_msgs):
            trial_prior = (*base_refs, trim_notice, *reversed(kept_tail), msg)
            trial_prompt = (
                f"{system_prompt}\n\n{format_resumed_prompt(trial_prior, user_prompt)}"
            )
            if len(trial_prompt.encode("utf-8")) <= max_bytes:
                kept_tail.append(msg)
            else:
                break
        if kept_tail:
            kept_tail.reverse()
            final_prior = (*base_refs, trim_notice, *kept_tail)
            return (
                f"{system_prompt}\n\n{format_resumed_prompt(final_prior, user_prompt)}"
            )
        if include_refs and base_refs:
            trial_refs_only = (*base_refs, trim_notice)
            trial_prompt = f"{system_prompt}\n\n{format_resumed_prompt(trial_refs_only, user_prompt)}"
            if len(trial_prompt.encode("utf-8")) <= max_bytes:
                return trial_prompt

    # Only mandatory current turn + trim notice (if notice fits); never alter system_prompt or user_prompt.
    notice_only = f"{system_prompt}\n\n[PRIOR_HISTORY_TRIMMED_FOR_CLI_ARG_LIMIT]\n\n{current_section}"
    if len(notice_only.encode("utf-8")) <= max_bytes:
        return notice_only
    return mandatory


def _parse_loopback_proxy_url(url: str) -> tuple[str, int, str]:
    parsed = urllib.parse.urlparse(url)
    if (
        parsed.scheme != "http"
        or parsed.hostname not in _LOOPBACK_HOSTS
        or parsed.port is None
        or not (1 <= int(parsed.port) <= 65535)
    ):
        raise DomainRefused(
            "GeminiCliAdapter proxy_base_url must target loopback http://127.0.0.1:<port> or http://localhost:<port>"
        )
    host = "127.0.0.1" if parsed.hostname == "localhost" else str(parsed.hostname)
    port = int(parsed.port)
    return (host, port, f"http://{host}:{port}")


class _UdsToTcpRelayServer:
    """Host-side 0o600 Unix socket forwarding exclusively to the loopback CompanyLLMProxy TCP port."""

    def __init__(self, uds_path: Path, target_host: str, target_port: int) -> None:
        self.uds_path = uds_path
        self._target_host = target_host
        self._target_port = int(target_port)
        self._stop = threading.Event()
        self._sock: socket.socket | None = None
        self._thread: threading.Thread | None = None

    @staticmethod
    def _pump(a: socket.socket, b: socket.socket) -> None:
        def _pipe(src: socket.socket, dst: socket.socket) -> None:
            try:
                while True:
                    chunk = src.recv(16384)
                    if not chunk:
                        break
                    dst.sendall(chunk)
            except OSError:
                pass
            finally:
                try:
                    dst.shutdown(socket.SHUT_WR)
                except OSError:
                    pass

        t1 = threading.Thread(target=_pipe, args=(a, b), daemon=True)
        t2 = threading.Thread(target=_pipe, args=(b, a), daemon=True)
        t1.start()
        t2.start()
        t1.join()
        t2.join()
        for s in (a, b):
            try:
                s.close()
            except OSError:
                pass

    def __enter__(self) -> _UdsToTcpRelayServer:
        if self.uds_path.exists() or self.uds_path.is_symlink():
            self.uds_path.unlink()
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(self.uds_path))
        os.chmod(self.uds_path, 0o600)
        srv.listen(32)
        srv.settimeout(0.25)
        self._sock = srv

        def _serve() -> None:
            while not self._stop.is_set():
                try:
                    client, _ = srv.accept()
                except TimeoutError:
                    continue
                except OSError:
                    break
                try:
                    upstream = socket.create_connection(
                        (self._target_host, self._target_port), timeout=10.0
                    )
                except OSError:
                    client.close()
                    continue
                threading.Thread(
                    target=self._pump, args=(client, upstream), daemon=True
                ).start()

        self._thread = threading.Thread(
            target=_serve, name="sourdough-gemini-llm-uds-relay", daemon=True
        )
        self._thread.start()
        return self

    def __exit__(self, *_exc: Any) -> None:
        self._stop.set()
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        if self._thread is not None:
            self._thread.join(timeout=1.5)
            self._thread = None
        try:
            if self.uds_path.exists() or self.uds_path.is_symlink():
                self.uds_path.unlink()
        except OSError:
            pass


def _extract_gemini_cli_usage(
    parsed: dict[str, Any], default_model: str
) -> tuple[int, int, int, int]:
    """Aggregate real Gemini CLI telemetry (stats.models[model].tokens) and compute cost_minor."""
    stats = parsed.get("stats") or parsed.get("usage")
    if not isinstance(stats, dict):
        return (0, 0, 0, 0)

    models_obj = stats.get("models")
    if isinstance(models_obj, dict) and models_obj:
        total_in = 0
        total_cached = 0
        total_out = 0
        total_cost = 0
        for model_name, entry in models_obj.items():
            if not isinstance(entry, dict):
                continue
            tokens = entry.get("tokens")
            if not isinstance(tokens, dict):
                continue
            m_in = max(
                0,
                int(
                    tokens.get("prompt")
                    or tokens.get("input")
                    or tokens.get("input_tokens")
                    or 0
                ),
            )
            m_cached = max(
                0,
                int(tokens.get("cached") or tokens.get("cached_input_tokens") or 0),
            )
            m_cand = max(
                0,
                int(
                    tokens.get("candidates")
                    or tokens.get("output")
                    or tokens.get("output_tokens")
                    or 0
                ),
            )
            m_thoughts = max(
                0,
                int(tokens.get("thoughts") or tokens.get("thinking") or 0),
            )
            m_out = m_cand + m_thoughts
            total_in += m_in
            total_cached += m_cached
            total_out += m_out
            total_cost += estimate_model_cost_minor(
                str(model_name or default_model),
                input_tokens=m_in,
                cached_input_tokens=m_cached,
                output_tokens=m_out,
            )
        return (total_in, total_cached, total_out, total_cost)

    in_tok = max(
        0,
        int(
            stats.get("input_tokens") or stats.get("prompt") or stats.get("input") or 0
        ),
    )
    cached_tok = max(
        0,
        int(stats.get("cached_input_tokens") or stats.get("cached") or 0),
    )
    cand_tok = max(
        0,
        int(
            stats.get("output_tokens")
            or stats.get("candidates")
            or stats.get("output")
            or 0
        ),
    )
    thoughts_tok = max(0, int(stats.get("thoughts") or stats.get("thinking") or 0))
    out_tok = cand_tok + thoughts_tok
    cost_minor = estimate_model_cost_minor(
        default_model,
        input_tokens=in_tok,
        cached_input_tokens=cached_tok,
        output_tokens=out_tok,
    )
    return (in_tok, cached_tok, out_tok, cost_minor)


def _resolve_cli_path() -> str:
    parts = [
        str(Path(sys.executable).parent),
        "/opt/homebrew/bin",
        "/usr/local/bin",
        "/usr/bin",
        "/bin",
    ]
    return os.pathsep.join(dict.fromkeys(p for p in parts if p))


def build_sanitized_gemini_env(
    *,
    gemini_home: Path,
    scratch_dir: Path,
    socket_path: Path,
    manifest_path: Path,
    gemini_base_url: str | None = None,
    proxy_auth_token: str | None = None,
    desk_root: Path | None = None,
    excluded_paths: Sequence[str] = (),
    agent_id: str = "",
    display_name: str = "",
    desk_readonly: bool = False,
) -> dict[str, str]:
    """Construct a strict allowlisted environment (zero inherited host secrets or credentials)."""
    env: dict[str, str] = {
        "PATH": _resolve_cli_path(),
        "HOME": str(gemini_home.resolve()),
        "GEMINI_CLI_HOME": str(gemini_home.resolve()),
        "TMPDIR": str(scratch_dir.resolve()),
        "SOURDOUGH_GATEWAY_SOCKET": str(socket_path.resolve()),
        "SOURDOUGH_GATEWAY_MANIFEST": str(manifest_path.resolve()),
    }
    if desk_root is not None:
        env["SOURDOUGH_DESK_ROOT"] = str(desk_root.resolve())
    if excluded_paths:
        env["SOURDOUGH_EXCLUDED_PATHS"] = json.dumps(sorted(set(excluded_paths)))
    if desk_readonly:
        env["SOURDOUGH_DESK_READONLY"] = "1"
    if agent_id:
        author_name = (display_name or agent_id).replace("\n", " ").strip()[:120]
        author_email = f"{agent_id}@company.local"
        env["GIT_AUTHOR_NAME"] = author_name
        env["GIT_AUTHOR_EMAIL"] = author_email
        env["GIT_COMMITTER_NAME"] = author_name
        env["GIT_COMMITTER_EMAIL"] = author_email
    if gemini_base_url:
        env["GOOGLE_GEMINI_BASE_URL"] = gemini_base_url
        env["GEMINI_API_BASE_URL"] = gemini_base_url
    if proxy_auth_token:
        # Ephemeral per-process CompanyLLMProxy token only; real Vault API keys never enter Zone 1.
        env["GEMINI_API_KEY"] = proxy_auth_token
    for key in _ALLOWLISTED_PASSTHROUGH_ENV:
        val = os.environ.get(key)
        if val:
            env[key] = val
    return env


def _escape_sbpl_path(path: Path) -> str:
    raw = str(path)
    if "\n" in raw or "\r" in raw or "\x00" in raw:
        raise ValueError(f"Invalid control character in sandbox path: {raw!r}")
    return raw.replace("\\", "\\\\").replace('"', '\\"')


def build_seatbelt_profile(
    *,
    executable: str,
    desk_root: Path,
    scratch_dir: Path,
    gemini_home: Path,
    bridge_socket: Path,
    proxy_port: int | None = None,
    excluded_paths: Sequence[str] = (),
    memory_md_readonly: bool = False,
    desk_readonly: bool = False,
) -> str:
    """Build a fail-closed macOS Seatbelt SBPL profile allowing native curated memory writes (or read-only for Dream shifts)."""
    resolved_desk = desk_root.resolve()
    resolved_memory_md = (resolved_desk / "MEMORY.md").resolve()
    resolved_memory_dir = (resolved_desk / "memory").resolve()
    resolved_topics_dir = (resolved_desk / "memory" / "topics").resolve()
    resolved_tasks_dir = (resolved_desk / "memory" / "tasks").resolve()
    resolved_procedures_dir = (resolved_desk / "memory" / "procedures").resolve()
    resolved_agents_md = (resolved_desk / "AGENTS.md").resolve()
    resolved_skills_dir = (resolved_desk / "skills").resolve()
    resolved_git_dir = (resolved_desk / ".git").resolve()
    resolved_harness_dir = (resolved_desk / ".harness").resolve()
    resolved_scratch = scratch_dir.resolve()
    resolved_home = gemini_home.resolve()
    resolved_socket = bridge_socket.resolve()
    resolved_socket_dir = resolved_socket.parent.resolve()
    resolved_exe = Path(executable).resolve()
    resolved_py_base = Path(sys.base_prefix).resolve()
    resolved_py_prefix = Path(sys.prefix).resolve()
    resolved_bridge_script = _MCP_BRIDGE_SCRIPT.resolve()
    resolved_hook_script = _DESK_HOOK_SCRIPT.resolve()

    exe_literals = {resolved_exe, Path(executable).absolute()}
    exe_literal_rules = "\n".join(
        f'    (literal "{_escape_sbpl_path(p)}")' for p in sorted(exe_literals)
    )
    proxy_net_rule = ""
    if proxy_port is not None:
        port_int = int(proxy_port)
        if not (1 <= port_int <= 65535):
            raise ValueError(f"Invalid proxy port for Seatbelt profile: {proxy_port!r}")
        proxy_net_rule = (
            f'\n(allow network-outbound (remote tcp "localhost:{port_int}"))'
        )

    excluded_rules_lines: list[str] = []
    for rel in sorted({str(p).strip() for p in excluded_paths if str(p).strip()}):
        cand = (resolved_desk / rel).resolve()
        try:
            cand.relative_to(resolved_desk)
        except ValueError:
            continue
        excluded_rules_lines.append(f'    (literal "{_escape_sbpl_path(cand)}")')
    excluded_block = ""
    if excluded_rules_lines:
        excluded_joined = "\n".join(excluded_rules_lines)
        excluded_block = f"\n(deny file-read* file-write*\n{excluded_joined}\n)"

    # Allow stat()/realpath() traversal along intermediate .harness/ ancestors of scratch_dir & gemini_home
    # without allowing readdir/file-read-data or write access on .harness/ internals.
    harness_meta_ancestors: set[Path] = set()
    for target_dir in (resolved_scratch, resolved_home):
        try:
            target_dir.relative_to(resolved_harness_dir)
        except ValueError:
            continue
        cur = target_dir.parent
        while True:
            harness_meta_ancestors.add(cur)
            if cur == resolved_harness_dir or cur == cur.parent:
                break
            cur = cur.parent
    harness_meta_block = ""
    if harness_meta_ancestors:
        meta_lines = "\n".join(
            f'    (literal "{_escape_sbpl_path(p)}")'
            for p in sorted(harness_meta_ancestors)
        )
        harness_meta_block = f"\n(allow file-read-metadata\n{meta_lines}\n)"

    effective_mem_md_ro = memory_md_readonly or desk_readonly
    mem_md_write_rule = (
        ""
        if effective_mem_md_ro
        else f'\n    (literal "{_escape_sbpl_path(resolved_memory_md)}")'
    )
    curated_write_rules = (
        ""
        if desk_readonly
        else (
            f'\n    (subpath "{_escape_sbpl_path(resolved_topics_dir)}")'
            f'\n    (subpath "{_escape_sbpl_path(resolved_tasks_dir)}")'
            f'\n    (subpath "{_escape_sbpl_path(resolved_procedures_dir)}")'
        )
    )
    mem_md_deny_write_rule = (
        f'\n    (literal "{_escape_sbpl_path(resolved_memory_md)}")'
        if effective_mem_md_ro
        else ""
    )
    memory_dir_deny_write_rule = (
        f'\n    (subpath "{_escape_sbpl_path(resolved_memory_dir)}")'
        if desk_readonly
        else ""
    )

    return f"""(version 1)
(deny default)
(allow process-exec* process-fork process-info* sysctl-read mach-lookup file-ioctl file-read-metadata)
(allow signal (target self))
(allow file-read-data (literal "/"))
(allow file-read* file-map-executable
    (subpath "/System")
    (subpath "/usr")
    (subpath "/bin")
    (subpath "/Library/Frameworks")
    (subpath "/Library/Apple")
    (subpath "/opt/homebrew")
    (subpath "/usr/local")
    (subpath "/private/var/db")
    (subpath "/private/etc")
    (subpath "/dev")
    (subpath "{_escape_sbpl_path(resolved_py_base)}")
    (subpath "{_escape_sbpl_path(resolved_py_prefix)}")
    (literal "{_escape_sbpl_path(resolved_bridge_script)}")
    (literal "{_escape_sbpl_path(resolved_hook_script)}")
{exe_literal_rules}
)
(allow file-read*
    (subpath "{_escape_sbpl_path(resolved_desk)}")
    (subpath "{_escape_sbpl_path(resolved_socket_dir)}")
)
(deny file-read* file-write*
    (subpath "{_escape_sbpl_path(resolved_git_dir)}")
    (require-all
        (subpath "{_escape_sbpl_path(resolved_harness_dir)}")
        (require-not (subpath "{_escape_sbpl_path(resolved_scratch)}"))
        (require-not (subpath "{_escape_sbpl_path(resolved_home)}"))
    )
){harness_meta_block}
(allow file-read* file-write*{mem_md_write_rule}{curated_write_rules}
    (subpath "{_escape_sbpl_path(resolved_scratch)}")
    (subpath "{_escape_sbpl_path(resolved_home)}")
    (literal "/dev/null")
    (literal "/dev/tty")
)
(deny file-write*
    (literal "{_escape_sbpl_path(resolved_agents_md)}")
    (subpath "{_escape_sbpl_path(resolved_skills_dir)}"){mem_md_deny_write_rule}{memory_dir_deny_write_rule}
){excluded_block}
(deny network*)
(allow network-outbound (literal "{_escape_sbpl_path(resolved_socket)}")){proxy_net_rule}
"""


def _write_isolated_gemini_settings(
    *,
    gemini_home: Path,
    socket_path: Path,
    manifest_path: Path,
    desk_readonly: bool = False,
) -> None:
    """Configure isolated Gemini CLI home with native Desk file tools, BeforeTool hook guardrail, and Sourdough MCP bridge."""
    hook_cmd = f"{json.dumps(sys.executable)} -I {json.dumps(str(_DESK_HOOK_SCRIPT.resolve()))}"
    core_tools = (
        list(_READONLY_NATIVE_DESK_FILE_TOOLS)
        if desk_readonly
        else list(_NATIVE_DESK_FILE_TOOLS)
    )
    excluded_tools = (
        [*_DISABLED_BUILTIN_TOOLS, *_WRITE_NATIVE_DESK_FILE_TOOLS]
        if desk_readonly
        else list(_DISABLED_BUILTIN_TOOLS)
    )
    settings = {
        "tools": {
            "core": core_tools,
            "exclude": excluded_tools,
        },
        "hooks": {
            "BeforeTool": [
                {
                    "matcher": ".*",
                    "hooks": [
                        {
                            "type": "command",
                            "command": hook_cmd,
                            "timeout": 10000,
                        }
                    ],
                }
            ]
        },
        "mcpServers": {
            "sourdough": {
                "command": sys.executable,
                "args": [
                    "-I",
                    str(_MCP_BRIDGE_SCRIPT.resolve()),
                    "--mcp-bridge",
                    str(socket_path.resolve()),
                    str(manifest_path.resolve()),
                ],
            }
        },
    }
    encoded = json.dumps(settings, sort_keys=True, indent=2) + "\n"
    dot_gemini = ensure_isolated_cli_home(gemini_home / ".gemini")
    for target in (gemini_home / "settings.json", dot_gemini / "settings.json"):
        if target.is_symlink():
            raise ValueError(
                f"Refused to write Gemini settings through symlink: {target}"
            )
        fd = os.open(
            target,
            os.O_CREAT | os.O_WRONLY | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
        try:
            os.write(fd, encoded.encode("utf-8"))
            os.fsync(fd)
        finally:
            os.close(fd)
        os.chmod(target, 0o600)


def _wrap_sandboxed_command(
    *,
    raw_cmd: list[str],
    executable: str,
    desk_root: Path,
    scratch_dir: Path,
    gemini_home: Path,
    bridge_socket: Path,
    proxy_port: int | None = None,
    llm_uds_socket: Path | None = None,
    llm_path_prefix: str | None = None,
    excluded_paths: Sequence[str] = (),
    memory_md_readonly: bool = False,
    desk_readonly: bool = False,
    chdir: Path | None = None,
) -> list[str] | None:
    """Wrap command in a fail-closed OS sandbox (macOS Seatbelt or Linux bubblewrap)."""
    if sys.platform == "darwin":
        if not _SEATBELT_BIN.is_file():
            return None
        profile = build_seatbelt_profile(
            executable=executable,
            desk_root=desk_root,
            scratch_dir=scratch_dir,
            gemini_home=gemini_home,
            bridge_socket=bridge_socket,
            proxy_port=proxy_port,
            excluded_paths=excluded_paths,
            memory_md_readonly=memory_md_readonly,
            desk_readonly=desk_readonly,
        )
        profile_path = scratch_dir.resolve() / "gemini-sandbox.sb"
        fd = os.open(
            profile_path,
            os.O_CREAT | os.O_WRONLY | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
        try:
            os.write(fd, profile.encode("utf-8"))
            os.fsync(fd)
        finally:
            os.close(fd)
        return [str(_SEATBELT_BIN), "-f", str(profile_path), *raw_cmd]

    if sys.platform.startswith("linux"):
        bwrap = shutil.which("bwrap")
        if not bwrap:
            return None
        resolved_desk = desk_root.resolve()
        resolved_memory = ensure_private_dir(resolved_desk / "memory").resolve()
        curated_memory_dirs = [
            ensure_private_dir(resolved_memory / sub).resolve()
            for sub in ("topics", "tasks", "procedures")
        ]
        resolved_harness = ensure_private_dir(resolved_desk / ".harness").resolve()
        resolved_git = (resolved_desk / ".git").resolve()
        resolved_memory_md = (resolved_desk / "MEMORY.md").resolve()
        resolved_scratch = scratch_dir.resolve()
        resolved_home = gemini_home.resolve()
        resolved_sock_dir = bridge_socket.resolve().parent
        inner_cmd = list(raw_cmd)
        if llm_uds_socket is not None and llm_path_prefix is not None:
            # Keep --unshare-net intact: relay in-namespace loopback HTTP solely over host llm.sock.
            inner_cmd = [
                sys.executable,
                "-I",
                str(_MCP_BRIDGE_SCRIPT.resolve()),
                "--uds-http-relay",
                str(llm_uds_socket.resolve()),
                llm_path_prefix,
                "--",
                *raw_cmd,
            ]
        wrapped: list[str] = [
            bwrap,
            "--die-with-parent",
            "--new-session",
            "--unshare-net",
            "--proc",
            "/proc",
            "--dev",
            "/dev",
            "--ro-bind",
            "/usr",
            "/usr",
            "--ro-bind",
            "/bin",
            "/bin",
        ]
        for sys_dir in ("/lib", "/lib64", "/etc"):
            if Path(sys_dir).exists():
                wrapped += ["--ro-bind", sys_dir, sys_dir]
        wrapped += [
            "--ro-bind",
            str(resolved_desk),
            str(resolved_desk),
            "--tmpfs",
            str(resolved_harness),
        ]
        if resolved_git.is_dir():
            wrapped += ["--tmpfs", str(resolved_git)]
        if (
            not desk_readonly
            and not memory_md_readonly
            and resolved_memory_md.is_file()
            and not resolved_memory_md.is_symlink()
        ):
            wrapped += ["--bind", str(resolved_memory_md), str(resolved_memory_md)]
        if not desk_readonly:
            for curated_dir in curated_memory_dirs:
                wrapped += ["--bind", str(curated_dir), str(curated_dir)]
        for rel in sorted({str(p).strip() for p in excluded_paths if str(p).strip()}):
            cand = (resolved_desk / rel).resolve()
            try:
                cand.relative_to(resolved_desk)
            except ValueError:
                continue
            if cand.is_file() and not cand.is_symlink():
                wrapped += ["--ro-bind", "/dev/null", str(cand)]
        wrapped += [
            "--bind",
            str(resolved_scratch),
            str(resolved_scratch),
            "--bind",
            str(resolved_home),
            str(resolved_home),
            "--ro-bind",
            str(resolved_sock_dir),
            str(resolved_sock_dir),
            "--ro-bind",
            str(_MCP_BRIDGE_SCRIPT.resolve()),
            str(_MCP_BRIDGE_SCRIPT.resolve()),
            "--ro-bind",
            str(_DESK_HOOK_SCRIPT.resolve()),
            str(_DESK_HOOK_SCRIPT.resolve()),
            "--chdir",
            str((chdir or resolved_desk).resolve()),
            "--",
            *inner_cmd,
        ]
        return wrapped

    return None


class GeminiCliAdapter:
    """Stateless local Gemini CLI adapter confined inside an OS filesystem/network sandbox and allowlisted env."""

    adapter_name = "gemini_cli"

    def __init__(
        self,
        *,
        executable: str | None = None,
        gemini_home: Path | None = None,
        timeout_seconds: float | None = None,
        socket_dir: Path | None = None,
        proxy_base_url: str | None = None,
        proxy_auth_token: str | None = None,
    ) -> None:
        self._executable = executable
        self._gemini_home = gemini_home
        self._timeout_seconds = resolve_shift_timeout_seconds(timeout_seconds)
        self._socket_dir = socket_dir
        self._proxy_host: str | None = None
        self._proxy_port: int | None = None
        self._proxy_base_url: str | None = None
        if proxy_base_url is not None:
            host, port, normalized = _parse_loopback_proxy_url(proxy_base_url)
            self._proxy_host = host
            self._proxy_port = port
            self._proxy_base_url = normalized
        self._proxy_auth_token = (proxy_auth_token or "").strip() or None

    def set_proxy_base_url(
        self, proxy_base_url: str, *, auth_token: str | None = None
    ) -> None:
        host, port, normalized = _parse_loopback_proxy_url(proxy_base_url)
        self._proxy_host = host
        self._proxy_port = port
        self._proxy_base_url = normalized
        if auth_token is not None:
            self._proxy_auth_token = auth_token.strip() or None

    def _resolve_executable(self) -> str | None:
        if self._executable:
            return self._executable
        return find_cli_executable("gemini", env_override="SOURDOUGH_GEMINI_EXECUTABLE")

    def is_runtime_available(self, desk_root: Path | None = None) -> bool:
        """Return True when Gemini CLI executable and loopback CompanyLLMProxy config are ready."""
        _ = desk_root
        return bool(
            self._resolve_executable()
            and self._proxy_base_url
            and self._proxy_host is not None
            and self._proxy_port is not None
            and self._proxy_auth_token
        )

    def run_shift(
        self,
        *,
        item: InboxItem,
        gateway: GatewayClient,
        desk: DeskHandle,
        binding: RuntimeBinding,
        system_prompt: str,
        user_prompt: str,
        capabilities: CapabilityCatalog,
        cancel_event: threading.Event,
        prior_messages: tuple[dict[str, Any], ...] = (),
        stable_prefix: str = "",
        dynamic_suffix: str = "",
        stable_prefix_sha256: str = "",
        resumed_uncompacted_turns: int = 0,
        latest_persisted_seq: int = 0,
    ) -> AdapterTurnOutput:
        _ = (
            capabilities,
            stable_prefix,
            dynamic_suffix,
            stable_prefix_sha256,
            resumed_uncompacted_turns,
            latest_persisted_seq,
        )
        exe = self._resolve_executable()
        if not exe:
            return AdapterTurnOutput(
                status="fatal_error",
                error_code="gemini_cli_not_found",
            )
        if (
            not self._proxy_base_url
            or self._proxy_host is None
            or self._proxy_port is None
            or not self._proxy_auth_token
        ):
            return AdapterTurnOutput(
                status="fatal_error",
                error_code="llm_proxy_not_configured",
            )
        if self._gemini_home is not None:
            home = ensure_isolated_cli_home(self._gemini_home)
        else:
            home = agent_cli_runtime_dir(desk.desk_root, "gemini")
            seed_cli_auth_readonly(default_gemini_home(), home, adapter_kind="gemini")
        raw_scratch = getattr(desk, "scratch_dir", None)
        scratch_dir = ensure_isolated_cli_home(
            raw_scratch
            if isinstance(raw_scratch, Path)
            else (desk.desk_root / ".harness" / "scratch" / item.run_id)
        )
        try:
            full_prompt = _build_bounded_cli_prompt(
                system_prompt=system_prompt,
                prior_messages=prior_messages,
                user_prompt=user_prompt,
            )
        except DomainRefused as exc:
            return AdapterTurnOutput(
                status="fatal_error",
                error_code=str(exc) or "prompt_exceeds_cli_arg_limit",
            )
        scoped_prefix = (
            f"/v1/gemini/{urllib.parse.quote(item.company_id, safe='')}"
            f"/{urllib.parse.quote(item.agent_id, safe='')}"
            f"/{urllib.parse.quote(item.run_id, safe='')}"
            f"/{int(item.fencing_token)}"
        )

        is_dream_shift = item.topic == "system:dream_due"
        desk_readonly = is_dream_shift or bool(getattr(desk, "desk_readonly", False))
        work_dir = desk.desk_root
        if is_dream_shift:
            staging_candidate = scratch_dir / "dream_staging"
            work_dir = staging_candidate if staging_candidate.is_dir() else scratch_dir

        with UdsGatewayBridgeServer(
            gateway, desk, socket_dir=self._socket_dir
        ) as bridge:
            _write_isolated_gemini_settings(
                gemini_home=home,
                socket_path=bridge.socket_path,
                manifest_path=bridge.manifest_path,
                desk_readonly=desk_readonly,
            )
            use_linux_uds_relay = sys.platform.startswith("linux")
            llm_uds_path = (
                bridge.socket_path.parent / "llm.sock" if use_linux_uds_relay else None
            )
            relay_cm = (
                _UdsToTcpRelayServer(llm_uds_path, self._proxy_host, self._proxy_port)
                if llm_uds_path is not None
                else nullcontext()
            )
            excluded_paths = tuple(getattr(desk, "excluded_paths", ()) or ())
            memory_md_readonly = desk_readonly or bool(
                getattr(desk, "memory_md_readonly", False)
            )
            agent_id = str(getattr(desk, "agent_id", "") or item.agent_id)
            display_name = str(getattr(desk, "display_name", "") or agent_id)
            with relay_cm:
                env = build_sanitized_gemini_env(
                    gemini_home=home,
                    scratch_dir=scratch_dir,
                    socket_path=bridge.socket_path,
                    manifest_path=bridge.manifest_path,
                    gemini_base_url=(
                        None
                        if use_linux_uds_relay
                        else f"{self._proxy_base_url}{scoped_prefix}"
                    ),
                    proxy_auth_token=self._proxy_auth_token,
                    desk_root=work_dir,
                    excluded_paths=excluded_paths,
                    agent_id=agent_id,
                    display_name=display_name,
                    desk_readonly=desk_readonly,
                )
                raw_cmd = [
                    exe,
                    "--model",
                    binding.model,
                    "--output-format",
                    "json",
                    "-p",
                    full_prompt,
                ]
                sandboxed_cmd = _wrap_sandboxed_command(
                    raw_cmd=raw_cmd,
                    executable=exe,
                    desk_root=desk.desk_root,
                    scratch_dir=scratch_dir,
                    gemini_home=home,
                    bridge_socket=bridge.socket_path,
                    proxy_port=self._proxy_port,
                    llm_uds_socket=llm_uds_path,
                    llm_path_prefix=scoped_prefix if use_linux_uds_relay else None,
                    excluded_paths=excluded_paths,
                    memory_md_readonly=memory_md_readonly,
                    desk_readonly=desk_readonly,
                    chdir=work_dir,
                )
                if sandboxed_cmd is None:
                    return AdapterTurnOutput(
                        status="fatal_error",
                        error_code="agent_sandbox_unavailable",
                    )
                proc_res = run_sandboxed_cli_process(
                    sandboxed_cmd,
                    cwd=work_dir.resolve(),
                    env=env,
                    cancel_event=cancel_event,
                    timeout_seconds=self._timeout_seconds,
                    quota_watch_dirs=(
                        desk.desk_root / "memory",
                        desk.desk_root / "MEMORY.md",
                        scratch_dir,
                        home,
                    ),
                )
                if proc_res.spawn_error is not None:
                    return AdapterTurnOutput(
                        status="fatal_error",
                        error_code=proc_res.spawn_error,
                        tool_calls_made=bridge.tool_calls_made,
                    )

            raw_out = proc_res.stdout_text.strip()
            in_tok = cached_tok = out_tok = cost_minor = 0
            final_text = raw_out
            if raw_out:
                try:
                    parsed = json.loads(raw_out)
                    if isinstance(parsed, dict):
                        final_text = str(
                            parsed.get("response") or parsed.get("final_text") or ""
                        )
                        in_tok, cached_tok, out_tok, cost_minor = (
                            _extract_gemini_cli_usage(parsed, binding.model)
                        )
                except json.JSONDecodeError:
                    pass
            if proc_res.quota_exceeded:
                return AdapterTurnOutput(
                    status="fatal_error",
                    final_text=final_text,
                    input_tokens=in_tok,
                    cached_input_tokens=cached_tok,
                    output_tokens=out_tok,
                    cost_minor=cost_minor,
                    error_code="desk_write_quota_exceeded",
                    tool_calls_made=bridge.tool_calls_made,
                )
            if proc_res.interrupted:
                return AdapterTurnOutput(
                    status="interrupted",
                    final_text=final_text,
                    input_tokens=in_tok,
                    cached_input_tokens=cached_tok,
                    output_tokens=out_tok,
                    cost_minor=cost_minor,
                    error_code="paused",
                    tool_calls_made=bridge.tool_calls_made,
                )
            if proc_res.timed_out:
                return AdapterTurnOutput(
                    status="transient_error",
                    final_text=final_text,
                    input_tokens=in_tok,
                    cached_input_tokens=cached_tok,
                    output_tokens=out_tok,
                    cost_minor=cost_minor,
                    error_code="cli_timeout",
                    tool_calls_made=bridge.tool_calls_made,
                )
            if proc_res.returncode != 0:
                err = (proc_res.stderr_text.strip() or f"exit_{proc_res.returncode}")[
                    :200
                ]
                return AdapterTurnOutput(
                    status="transient_error",
                    final_text=final_text,
                    input_tokens=in_tok,
                    cached_input_tokens=cached_tok,
                    output_tokens=out_tok,
                    cost_minor=cost_minor,
                    error_code=err,
                    tool_calls_made=bridge.tool_calls_made,
                )
            return AdapterTurnOutput(
                status="completed",
                final_text=final_text,
                input_tokens=in_tok,
                cached_input_tokens=cached_tok,
                output_tokens=out_tok,
                cost_minor=cost_minor,
                tool_calls_made=bridge.tool_calls_made,
            )


__all__ = [
    "GeminiCliAdapter",
    "build_sanitized_gemini_env",
    "build_seatbelt_profile",
]
