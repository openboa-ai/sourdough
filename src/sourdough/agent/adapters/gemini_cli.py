"""OS-sandboxed local Gemini CLI adapter routing all tools exclusively through UdsGatewayBridgeServer."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path

from ...foundation.contracts import (
    CapabilityCatalog,
    DeskHandle,
    GatewayClient,
    InboxItem,
    RuntimeBinding,
)
from ..gateway_client import UdsGatewayBridgeServer
from .host_config import (
    default_gemini_home,
    ensure_isolated_cli_home,
    find_cli_executable,
)
from .protocol import AdapterTurnOutput, estimate_model_cost_minor

_MCP_BRIDGE_SCRIPT = Path(__file__).resolve().with_name("mcp_bridge.py")
_ALLOWLISTED_PASSTHROUGH_ENV = ("LANG", "LC_ALL", "LC_CTYPE", "TERM")
_DISABLED_BUILTIN_TOOLS = (
    "run_shell_command",
    "write_file",
    "replace",
    "read_file",
    "read_many_files",
    "list_directory",
    "glob",
    "search_file_content",
    "web_fetch",
    "google_web_search",
)
_SEATBELT_BIN = Path("/usr/bin/sandbox-exec")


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
) -> str:
    """Build a fail-closed macOS Seatbelt SBPL profile confining filesystem and network access."""
    resolved_desk = desk_root.resolve()
    resolved_drafts = (resolved_desk / ".desk" / "drafts").resolve()
    resolved_scratch = scratch_dir.resolve()
    resolved_home = gemini_home.resolve()
    resolved_socket = bridge_socket.resolve()
    resolved_socket_dir = resolved_socket.parent.resolve()
    resolved_exe = Path(executable).resolve()
    resolved_py_base = Path(sys.base_prefix).resolve()
    resolved_py_prefix = Path(sys.prefix).resolve()
    resolved_bridge_script = _MCP_BRIDGE_SCRIPT.resolve()

    exe_literals = {resolved_exe, Path(executable).absolute()}
    exe_literal_rules = "\n".join(
        f'    (literal "{_escape_sbpl_path(p)}")' for p in sorted(exe_literals)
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
{exe_literal_rules}
)
(allow file-read*
    (subpath "{_escape_sbpl_path(resolved_desk)}")
    (subpath "{_escape_sbpl_path(resolved_socket_dir)}")
)
(allow file-read* file-write*
    (subpath "{_escape_sbpl_path(resolved_scratch)}")
    (subpath "{_escape_sbpl_path(resolved_home)}")
    (literal "/dev/null")
    (literal "/dev/tty")
)
(deny file-read* file-write*
    (subpath "{_escape_sbpl_path(resolved_drafts)}")
)
(deny network*)
(allow network-outbound (literal "{_escape_sbpl_path(resolved_socket)}"))
"""


def _write_isolated_gemini_settings(
    *,
    gemini_home: Path,
    socket_path: Path,
    manifest_path: Path,
) -> None:
    """Restrict Gemini CLI inside its isolated home to the Sourdough MCP bridge only."""
    settings = {
        "tools": {
            "core": [],
            "exclude": list(_DISABLED_BUILTIN_TOOLS),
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
        resolved_drafts = (resolved_desk / ".desk" / "drafts").resolve()
        resolved_scratch = scratch_dir.resolve()
        resolved_home = gemini_home.resolve()
        resolved_sock_dir = bridge_socket.resolve().parent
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
            str(resolved_drafts),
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
            "--chdir",
            str(resolved_desk),
            "--",
            *raw_cmd,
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
        timeout_seconds: float = 180.0,
        socket_dir: Path | None = None,
    ) -> None:
        self._executable = executable
        self._gemini_home = gemini_home
        self._timeout_seconds = timeout_seconds
        self._socket_dir = socket_dir

    def _resolve_executable(self) -> str | None:
        if self._executable:
            return self._executable
        return find_cli_executable("gemini", env_override="SOURDOUGH_GEMINI_EXECUTABLE")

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
    ) -> AdapterTurnOutput:
        _ = (item, capabilities)
        exe = self._resolve_executable()
        if not exe:
            return AdapterTurnOutput(
                status="fatal_error",
                error_code="gemini_cli_not_found",
            )
        home = ensure_isolated_cli_home(self._gemini_home or default_gemini_home())
        raw_scratch = getattr(desk, "scratch_dir", None)
        scratch_dir = ensure_isolated_cli_home(
            raw_scratch
            if isinstance(raw_scratch, Path)
            else (desk.desk_root / ".desk" / "scratch" / item.run_id)
        )
        full_prompt = f"{system_prompt}\n\n{user_prompt}"

        with UdsGatewayBridgeServer(
            gateway, desk, socket_dir=self._socket_dir
        ) as bridge:
            _write_isolated_gemini_settings(
                gemini_home=home,
                socket_path=bridge.socket_path,
                manifest_path=bridge.manifest_path,
            )
            env = build_sanitized_gemini_env(
                gemini_home=home,
                scratch_dir=scratch_dir,
                socket_path=bridge.socket_path,
                manifest_path=bridge.manifest_path,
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
            )
            if sandboxed_cmd is None:
                return AdapterTurnOutput(
                    status="fatal_error",
                    error_code="agent_sandbox_unavailable",
                )
            proc = subprocess.Popen(
                sandboxed_cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=str(desk.desk_root.resolve()),
                env=env,
                text=True,
                encoding="utf-8",
            )
            stdout_chunks: list[str] = []
            stderr_chunks: list[str] = []

            def _drain_out() -> None:
                if proc.stdout is not None:
                    stdout_chunks.append(proc.stdout.read())

            def _drain_err() -> None:
                if proc.stderr is not None:
                    stderr_chunks.append(proc.stderr.read())

            t_out = threading.Thread(target=_drain_out, daemon=True)
            t_err = threading.Thread(target=_drain_err, daemon=True)
            t_out.start()
            t_err.start()

            elapsed = 0.0
            step = 0.05
            interrupted = False
            timed_out = False
            while proc.poll() is None:
                if cancel_event.is_set():
                    interrupted = True
                    proc.terminate()
                    break
                if elapsed >= self._timeout_seconds:
                    timed_out = True
                    proc.terminate()
                    break
                cancel_event.wait(step)
                elapsed += step

            try:
                proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=2.0)
            t_out.join(timeout=2.0)
            t_err.join(timeout=2.0)
            if proc.stdout is not None:
                proc.stdout.close()
            if proc.stderr is not None:
                proc.stderr.close()

            raw_out = "".join(stdout_chunks).strip()
            in_tok = cached_tok = out_tok = 0
            final_text = raw_out
            if raw_out:
                try:
                    parsed = json.loads(raw_out)
                    if isinstance(parsed, dict):
                        final_text = str(
                            parsed.get("response") or parsed.get("final_text") or ""
                        )
                        stats = parsed.get("stats") or parsed.get("usage")
                        if isinstance(stats, dict):
                            in_tok = int(stats.get("input_tokens") or 0)
                            cached_tok = int(stats.get("cached_input_tokens") or 0)
                            out_tok = int(stats.get("output_tokens") or 0)
                except json.JSONDecodeError:
                    pass
            cost_minor = estimate_model_cost_minor(
                binding.model,
                input_tokens=in_tok,
                cached_input_tokens=cached_tok,
                output_tokens=out_tok,
            )
            if interrupted:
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
            if timed_out:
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
            if proc.returncode != 0:
                err = ("".join(stderr_chunks).strip() or f"exit_{proc.returncode}")[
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
