"""Shared sandbox environment hygiene, argument validators, and `SandboxProcess` runtime."""

from __future__ import annotations

import asyncio
import contextlib
import errno
import os
import posixpath
import re
import signal
import stat
import time
from typing import TYPE_CHECKING, Final

from sourdough.domain.errors import ForbiddenError, ValidationError
from sourdough.domain.types import SandboxCommandResult

if TYPE_CHECKING:
    import pathlib
    from collections.abc import AsyncIterator, Callable, Mapping, Sequence

MAX_OUTPUT_BYTES: Final[int] = 128 * 1024
MAX_STREAM_LINE_BYTES: Final[int] = 2 * 1024 * 1024
_STREAM_READ_CHUNK_BYTES: Final[int] = 65_536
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


def build_proxy_env_vars(web_proxy_url: str | None, no_proxy: str | None) -> dict[str, str]:
    """Validate and expand server-owned proxy env vars (`HTTP_PROXY`/`HTTPS_PROXY`/`NO_PROXY`)."""
    if not web_proxy_url:
        return {}
    if any(ch in web_proxy_url for ch in ("\r", "\n", "\x00")):
        raise ValidationError("invalid_proxy_url", "Proxy URL contains control chars.")
    out: dict[str, str] = dict.fromkeys(
        ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"),
        web_proxy_url,
    )
    if no_proxy:
        if any(ch in no_proxy for ch in ("\r", "\n", "\x00")):
            raise ValidationError("invalid_no_proxy", "NO_PROXY contains control chars.")
        out["NO_PROXY"] = no_proxy
        out["no_proxy"] = no_proxy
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


def validate_mount_pair(host_path: pathlib.Path, target: str) -> tuple[str, str]:
    """Validate an OCI/MicroVM bind mount `(host_path, target)` against delimiter injection."""
    resolved = host_path.resolve()
    if not resolved.exists():
        raise ValidationError("invalid_mount_path", f"Mount source missing: {resolved}")
    src = str(resolved)
    if any(ch in src for ch in (",", ":", "\x00", "\r", "\n")):
        raise ValidationError("invalid_mount_path", f"Unsafe mount source: {src!r}")
    if (
        not target.startswith("/")
        or posixpath.normpath(target) != target
        or any(ch in {",", ":"} or ord(ch) < 32 or ch.isspace() for ch in target)
    ):
        raise ValidationError("invalid_mount_path", f"Unsafe mount target: {target!r}")
    return src, target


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


def _append_bounded_bytes(buf: bytearray, part: bytes, max_bytes: int) -> bool:
    if not part:
        return False
    remaining = max_bytes - len(buf)
    if remaining <= 0:
        return True
    if len(part) <= remaining:
        buf.extend(part)
        return False
    buf.extend(part[:remaining])
    return True


def _decode_stream_line(buf: bytearray, *, truncated: bool) -> str:
    text = buf.decode("utf-8", errors="replace").rstrip("\r")
    return f"{text}...[truncated]" if truncated else text


async def _iter_bounded_stream_lines(
    stream: asyncio.StreamReader | None,
    *,
    max_line_bytes: int = MAX_STREAM_LINE_BYTES,
    chunk_size: int = _STREAM_READ_CHUNK_BYTES,
) -> AsyncIterator[str]:
    """Drain an asyncio stream line-by-line via chunk reads without StreamReader limit errors."""
    if stream is None:
        return
    buf = bytearray()
    truncated = False
    while chunk := await stream.read(chunk_size):
        start = 0
        while (nl := chunk.find(b"\n", start)) != -1:
            if not truncated:
                truncated = _append_bounded_bytes(buf, chunk[start:nl], max_line_bytes)
            yield _decode_stream_line(buf, truncated=truncated)
            buf.clear()
            truncated = False
            start = nl + 1
        tail = chunk[start:]
        if tail and not truncated:
            truncated = _append_bounded_bytes(buf, tail, max_line_bytes)
    if buf or truncated:
        yield _decode_stream_line(buf, truncated=truncated)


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
        """Yield decoded UTF-8 stdout lines as they arrive without failing on >64 KiB lines."""
        async for line in _iter_bounded_stream_lines(self._proc.stdout):
            yield line

    async def iter_stderr_lines(self) -> AsyncIterator[str]:
        """Yield decoded UTF-8 stderr lines as they arrive without failing on >64 KiB lines."""
        async for line in _iter_bounded_stream_lines(self._proc.stderr):
            yield line

    async def wait(self) -> int:
        """Wait for exit and return process exit code."""
        code = await self._proc.wait()
        return int(code)

    async def kill(self) -> None:
        """Terminate process group and optional container/VM immediately."""
        await _kill_proc_group(self._proc, self._on_kill_cmd, self._kill_env)

    async def cleanup(self) -> None:
        """Ensure process is reaped and invoke cleanup callback once even on cancellation."""
        try:
            if self._proc.returncode is None:
                await self.kill()
        finally:
            if not self._cleaned:
                self._cleaned = True
                if self._on_cleanup is not None:
                    self._on_cleanup()


DIR_NOFOLLOW_FLAGS: Final[int] = (
    os.O_RDONLY
    | getattr(os, "O_DIRECTORY", 0)
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_CLOEXEC", 0)
)
FILE_NOFOLLOW_FLAGS: Final[int] = (
    os.O_RDONLY
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_NONBLOCK", 0)
    | getattr(os, "O_CLOEXEC", 0)
)


def parse_numeric_uid_gid(user_spec: str) -> tuple[int, int] | None:
    """Parse numeric `uid:gid` string (non-root) or return None for named users."""
    user_part, sep, group_part = user_spec.partition(":")
    if not sep or not (user_part.isdigit() and group_part.isdigit()):
        return None
    uid, gid = int(user_part), int(group_part)
    if uid <= 0 or gid <= 0:
        return None
    return uid, gid


def _chmod_file_nofollow(
    dir_fd: int, name: str, *, owner_uid: int, gid: int, writable: bool
) -> None:
    try:
        f_fd = os.open(name, FILE_NOFOLLOW_FLAGS, dir_fd=dir_fd)
    except OSError as exc:
        if exc.errno in {errno.ENOENT, errno.ENOTDIR, errno.ELOOP}:
            return
        raise
    try:
        f_st = os.fstat(f_fd)
        if not stat.S_ISREG(f_st.st_mode):
            return
        os.fchown(f_fd, owner_uid, gid)
        exec_bit = bool(f_st.st_mode & stat.S_IXUSR)
        f_mode = (0o700 if exec_bit else 0o600) if writable else (0o550 if exec_bit else 0o440)
        os.fchmod(f_fd, f_mode)
    finally:
        os.close(f_fd)


def _open_prepare_subdir_nofollow(cur_fd: int, name: str) -> tuple[int, list[str]] | None:
    try:
        child_fd = os.open(name, DIR_NOFOLLOW_FLAGS, dir_fd=cur_fd)
    except OSError as exc:
        if exc.errno in {errno.ENOENT, errno.ENOTDIR, errno.ELOOP}:
            return None
        raise
    try:
        with os.scandir(child_fd) as child_entries:
            return child_fd, [entry.name for entry in child_entries]
    except BaseException:
        os.close(child_fd)
        raise


def prepare_tree_nofollow(
    root: pathlib.Path,
    *,
    uid: int,
    gid: int,
    writable: bool,
) -> None:
    """Assign ownership/permissions bottom-up using `dir_fd` + `O_NOFOLLOW` (`O(depth)` FDs)."""
    if os.geteuid() != 0 or not root.exists():
        return
    owner_uid = uid if writable else 0
    dir_mode = 0o700 if writable else 0o550
    root_fd = os.open(str(root), DIR_NOFOLLOW_FLAGS)
    try:
        with os.scandir(root_fd) as entries:
            root_names = [entry.name for entry in entries]
    except BaseException:
        os.close(root_fd)
        raise
    stack: list[tuple[int, list[str], int]] = [(root_fd, root_names, 0)]
    try:
        while stack:
            cur_fd, names, idx = stack[-1]
            if idx >= len(names):
                stack.pop()
                try:
                    os.fchown(cur_fd, owner_uid, gid)
                    os.fchmod(cur_fd, dir_mode)
                finally:
                    os.close(cur_fd)
                continue
            stack[-1] = (cur_fd, names, idx + 1)
            name = names[idx]
            try:
                st_res = os.lstat(name, dir_fd=cur_fd)
            except FileNotFoundError:
                continue
            if stat.S_ISDIR(st_res.st_mode):
                opened = _open_prepare_subdir_nofollow(cur_fd, name)
                if opened is not None:
                    stack.append((opened[0], opened[1], 0))
            elif stat.S_ISREG(st_res.st_mode):
                _chmod_file_nofollow(cur_fd, name, owner_uid=owner_uid, gid=gid, writable=writable)
    finally:
        for leftover_fd, _, _ in stack:
            os.close(leftover_fd)
