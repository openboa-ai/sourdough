"""Shared sandbox environment hygiene, argument validators, and `SandboxProcess` runtime."""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import signal
import time
from typing import TYPE_CHECKING, Final

from sourdough.domain.errors import ForbiddenError, ValidationError
from sourdough.domain.types import SandboxCommandResult

if TYPE_CHECKING:
    import pathlib
    from collections.abc import AsyncIterator, Callable, Mapping, Sequence

MAX_OUTPUT_BYTES: Final[int] = 128 * 1024
SAFE_BASE_ENV_KEYS: Final[tuple[str, ...]] = ("PATH", "LANG", "LC_ALL", "TERM")
DOCKER_CLIENT_ENV_KEYS: Final[tuple[str, ...]] = (
    "PATH",
    "HOME",
    "LANG",
    "LC_ALL",
    "TERM",
    "DOCKER_HOST",
    "DOCKER_CONTEXT",
    "DOCKER_CONFIG",
    "DOCKER_TLS_VERIFY",
    "DOCKER_CERT_PATH",
)
_FORBIDDEN_ENV_PREFIXES: Final[tuple[str, ...]] = ("LD_", "DYLD_")
_FORBIDDEN_ENV_NAMES: Final[frozenset[str]] = frozenset(
    {"BASH_ENV", "ENV", "IFS", "PROMPT_COMMAND"}
)
_OCI_FORBIDDEN_ENV_PREFIXES: Final[tuple[str, ...]] = (
    "LD_",
    "DYLD_",
    "DOCKER_",
    "PODMAN_",
    "SSL_CERT_",
    "SSH_",
    "XDG_",
)
_OCI_FORBIDDEN_ENV_NAMES: Final[frozenset[str]] = frozenset(
    {
        "BASH_ENV",
        "ENV",
        "IFS",
        "PROMPT_COMMAND",
        "PATH",
        "HOME",
        "USER",
        "TMPDIR",
        "OPENSSL_CONF",
        "SSLKEYLOGFILE",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
    }
)
_OCI_NAME_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\Z")
_OCI_USER_RE: Final[re.Pattern[str]] = re.compile(
    r"^[A-Za-z0-9_][A-Za-z0-9_.-]*(?::[A-Za-z0-9_][A-Za-z0-9_.-]*)?\Z"
)
_OCI_FORBIDDEN_NETS: Final[frozenset[str]] = frozenset({"host", "bridge", "default"})


def clean_argv(command: Sequence[str]) -> list[str]:
    """Validate and return a non-empty NUL-free argv list."""
    if not command or not all(isinstance(a, str) and "\x00" not in a for a in command):
        raise ValidationError("invalid_command", "Command must be a non-empty NUL-free argv list.")
    if not command[0].strip():
        raise ValidationError("invalid_command", "Command executable cannot be blank.")
    return list(command)


def validate_extra_env(
    extra: Mapping[str, str] | None, *, strict_oci: bool = False
) -> dict[str, str]:
    """Reject dangerous dynamic-linker, shell-hook, or proxy env variables."""
    names = _OCI_FORBIDDEN_ENV_NAMES if strict_oci else _FORBIDDEN_ENV_NAMES
    prefixes = _OCI_FORBIDDEN_ENV_PREFIXES if strict_oci else _FORBIDDEN_ENV_PREFIXES
    out: dict[str, str] = {}
    for k, v in (extra or {}).items():
        up = k.upper()
        bad_ch = any(c in k or c in v for c in ("\x00", "\r", "\n"))
        if (
            not k
            or "=" in k
            or bad_ch
            or up in names
            or up.startswith(prefixes)
            or (strict_oci and up.endswith("_PROXY"))
        ):
            raise ValidationError("invalid_env", f"Forbidden or invalid env variable: {k!r}")
        out[k] = v
    return out


def build_clean_host_env(extra: Mapping[str, str] | None = None) -> dict[str, str]:
    """Build minimal safe host environment preserving PATH/locale without secrets."""
    base = {k: os.environ[k] for k in SAFE_BASE_ENV_KEYS if k in os.environ}
    base.setdefault("PATH", "/usr/bin:/bin:/opt/homebrew/bin:/usr/local/bin")
    base.update(validate_extra_env(extra))
    return base


def build_docker_client_env(extra: Mapping[str, str] | None = None) -> dict[str, str]:
    """Build safe environment for invoking the OCI CLI client."""
    base = {k: os.environ[k] for k in DOCKER_CLIENT_ENV_KEYS if k in os.environ}
    base.setdefault("PATH", "/usr/bin:/bin:/opt/homebrew/bin:/usr/local/bin")
    base.update(validate_extra_env(extra, strict_oci=True))
    return base


def validate_oci_token(value: str, label: str) -> str:
    """Validate an OCI container/network/company token."""
    if _OCI_NAME_RE.fullmatch(value) is None:
        raise ValidationError("invalid_oci_arg", f"Invalid OCI {label}: {value!r}")
    return value


def validate_oci_flag(value: str, label: str) -> str:
    """Validate a non-flag OCI argument such as image or resource limit."""
    if not value or value.startswith("-") or any(c.isspace() or ord(c) < 32 for c in value):
        raise ValidationError("invalid_oci_arg", f"Invalid OCI {label}: {value!r}")
    return value


def validate_oci_user(user: str) -> str:
    """Validate a non-root OCI `uid[:gid]` or `user[:group]` spec."""
    if _OCI_USER_RE.fullmatch(user) is None:
        raise ValidationError("invalid_oci_user", f"Invalid OCI user spec: {user!r}")
    if any(p.lower() == "root" or (p.isdigit() and int(p) == 0) for p in user.split(":")):
        raise ForbiddenError("oci_root_forbidden", "OCI containers must run as non-root.")
    return user


def validate_oci_network(network: str) -> str:
    """Allow `none` or validated non-default/non-host OCI network names."""
    if network == "none":
        return "none"
    low = network.lower()
    if low in _OCI_FORBIDDEN_NETS or low.startswith("container:"):
        raise ForbiddenError("oci_network_forbidden", f"Unsafe OCI network rejected: {network!r}")
    return validate_oci_token(network, "network")


def truncate_utf8(raw: bytes, limit: int = MAX_OUTPUT_BYTES) -> str:
    """Decode bounded UTF-8 bytes with deterministic truncation marker."""
    if len(raw) <= limit:
        return raw.decode("utf-8", errors="replace")
    return raw[:limit].decode("utf-8", errors="replace") + "\n...[truncated]"


async def run_control_cmd(
    argv: Sequence[str], *, timeout: float, env: Mapping[str, str] | None = None
) -> tuple[int, bytes, bytes]:
    """Run a short host control-plane CLI command (`docker kill`, etc.) with timeout."""
    proc = await asyncio.create_subprocess_exec(
        *argv,
        env=dict(env) if env is not None else None,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except TimeoutError, asyncio.CancelledError:
        with contextlib.suppress(ProcessLookupError, OSError):
            proc.kill()
        with contextlib.suppress(TimeoutError, OSError):
            await asyncio.wait_for(proc.wait(), timeout=2.0)
        raise
    return proc.returncode if proc.returncode is not None else -1, out_b, err_b


async def _drain_bounded(stream: asyncio.StreamReader | None, buf: bytearray, limit: int) -> None:
    if stream is None:
        return
    while chunk := await stream.read(8192):
        rem = limit - len(buf)
        if rem > 0:
            buf.extend(chunk[:rem])


async def exec_bounded_command(
    argv: Sequence[str],
    *,
    cwd: pathlib.Path,
    env: Mapping[str, str],
    timeout_seconds: int,
    on_timeout_kill: Sequence[str] | None = None,
    kill_env: Mapping[str, str] | None = None,
    user: int | None = None,
    group: int | None = None,
) -> SandboxCommandResult:
    """Run a bounded air-gapped check/precheck subprocess with process-group SIGKILL on timeout."""
    if timeout_seconds <= 0:
        raise ValidationError("invalid_timeout", "timeout_seconds must be positive.")
    started = time.monotonic()
    drop = user is not None and group is not None
    proc = await asyncio.create_subprocess_exec(
        *argv,
        cwd=str(cwd),
        env=dict(env),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
        user=user if drop else None,
        group=group if drop else None,
        extra_groups=[] if drop else None,
    )
    out_buf, err_buf = bytearray(), bytearray()
    out_t = asyncio.create_task(_drain_bounded(proc.stdout, out_buf, MAX_OUTPUT_BYTES + 1))
    err_t = asyncio.create_task(_drain_bounded(proc.stderr, err_buf, MAX_OUTPUT_BYTES + 1))
    timed_out = False
    try:
        async with asyncio.timeout(timeout_seconds):
            await asyncio.gather(out_t, err_t, proc.wait())
    except TimeoutError:
        timed_out = True
        await _kill_proc_group(proc, on_timeout_kill, kill_env)
        await asyncio.gather(out_t, err_t, return_exceptions=True)
    except BaseException:
        await asyncio.shield(_kill_proc_group(proc, on_timeout_kill, kill_env))
        await asyncio.gather(out_t, err_t, return_exceptions=True)
        raise
    elapsed_ms = max(0, int((time.monotonic() - started) * 1000))
    return SandboxCommandResult(
        exit_code=-9 if timed_out else (proc.returncode if proc.returncode is not None else -1),
        stdout=truncate_utf8(bytes(out_buf)),
        stderr=truncate_utf8(bytes(err_buf)),
        duration_ms=elapsed_ms,
        timed_out=timed_out,
    )


async def _kill_proc_group(
    proc: asyncio.subprocess.Process,
    on_kill_cmd: Sequence[str] | None,
    kill_env: Mapping[str, str] | None,
) -> None:
    if on_kill_cmd:
        with contextlib.suppress(TimeoutError, OSError):
            await run_control_cmd(on_kill_cmd, timeout=5.0, env=kill_env)
    with contextlib.suppress(ProcessLookupError, OSError):
        os.killpg(proc.pid, signal.SIGKILL)
    with contextlib.suppress(TimeoutError, OSError):
        await asyncio.wait_for(proc.wait(), timeout=2.0)


class SubprocessSandboxProcess:
    """`SandboxProcess` backed by an isolated subprocess/container CLI process group."""

    def __init__(
        self,
        *,
        sandbox_id: str,
        proc: asyncio.subprocess.Process,
        on_kill_cmd: Sequence[str] | None = None,
        kill_env: Mapping[str, str] | None = None,
        on_cleanup: Callable[[], None] | None = None,
    ) -> None:
        """Bind to a spawned process with optional container kill and cleanup hooks."""
        self._sandbox_id = sandbox_id
        self._proc = proc
        self._on_kill_cmd = tuple(on_kill_cmd) if on_kill_cmd else None
        self._kill_env = dict(kill_env) if kill_env else None
        self._on_cleanup = on_cleanup
        self._cleaned = False

    @property
    def sandbox_id(self) -> str:
        """Return unique sandbox identifier."""
        return self._sandbox_id

    @property
    def stdin(self) -> asyncio.StreamWriter | None:
        """Return writable stdin pipe."""
        return self._proc.stdin

    @property
    def stdout(self) -> asyncio.StreamReader | None:
        """Return readable stdout pipe."""
        return self._proc.stdout

    @property
    def stderr(self) -> asyncio.StreamReader | None:
        """Return readable stderr pipe."""
        return self._proc.stderr

    async def write_stdin_and_close(self, data: bytes) -> None:
        """Write prompt bytes to stdin and close stdin cleanly."""
        if self._proc.stdin is None:
            return
        try:
            self._proc.stdin.write(data)
            await self._proc.stdin.drain()
        except BrokenPipeError, ConnectionResetError:
            pass
        finally:
            self._proc.stdin.close()

    async def iter_stdout_lines(self) -> AsyncIterator[str]:
        """Yield decoded UTF-8 stdout lines as they arrive."""
        if self._proc.stdout is None:
            return
        while raw := await self._proc.stdout.readline():
            yield raw.decode("utf-8", errors="replace").rstrip("\r\n")

    async def iter_stderr_lines(self) -> AsyncIterator[str]:
        """Yield decoded UTF-8 stderr lines as they arrive."""
        if self._proc.stderr is None:
            return
        while raw := await self._proc.stderr.readline():
            yield raw.decode("utf-8", errors="replace").rstrip("\r\n")

    async def wait(self) -> int:
        """Wait for exit and return process exit code."""
        code = await self._proc.wait()
        return int(code)

    async def kill(self) -> None:
        """Terminate process group and optional container/VM immediately."""
        await _kill_proc_group(self._proc, self._on_kill_cmd, self._kill_env)

    async def cleanup(self) -> None:
        """Ensure process is reaped and invoke cleanup callback once."""
        if self._proc.returncode is None:
            await self.kill()
        if not self._cleaned:
            self._cleaned = True
            if self._on_cleanup is not None:
                self._on_cleanup()
