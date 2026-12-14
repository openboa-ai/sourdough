"""Swappable `SandboxProvider` adapters (`OciSandboxProvider` and `HostOsSandboxProvider`)."""

from __future__ import annotations

import asyncio
import contextlib
import os
import pathlib
import re
import shutil
import signal
import sys
import time
import uuid
from typing import TYPE_CHECKING, Final

from sourdough.kernel.errors import ForbiddenError, InvariantError, ValidationError
from sourdough.kernel.types import SandboxCommandResult

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

_MAX_OUTPUT_BYTES: Final[int] = 128 * 1024
_DEFAULT_OCI_IMAGE: Final[str] = "python:3.14-slim"
_FALLBACK_OCI_USER: Final[str] = "65532:65532"
_SAFE_ENV_KEYS: Final[tuple[str, ...]] = ("PATH", "LANG", "LC_ALL", "TERM")
_DOCKER_ENV_KEYS: Final[tuple[str, ...]] = (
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


def _default_oci_user() -> str:
    uid, gid = os.getuid(), os.getgid()
    return f"{uid}:{gid}" if (uid > 0 and gid > 0) else _FALLBACK_OCI_USER


def _docker_client_env(extra: Mapping[str, str] | None) -> dict[str, str]:
    base = {k: os.environ[k] for k in _DOCKER_ENV_KEYS if k in os.environ}
    base.setdefault("PATH", "/usr/bin:/bin:/opt/homebrew/bin:/usr/local/bin")
    base.update(_validate_extra_env(extra))
    return base


_OCI_NAME_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\Z")
_OCI_USER_RE: Final[re.Pattern[str]] = re.compile(
    r"^[A-Za-z0-9_][A-Za-z0-9_.-]*(?::[A-Za-z0-9_][A-Za-z0-9_.-]*)?\Z"
)
_OCI_FORBIDDEN_NETS: Final[frozenset[str]] = frozenset({"host", "bridge", "default"})


def _clean_argv(command: Sequence[str]) -> list[str]:
    if not command or not all(isinstance(a, str) and "\x00" not in a for a in command):
        raise ValidationError("invalid_command", "Command must be a non-empty NUL-free argv list.")
    if not command[0].strip():
        raise ValidationError("invalid_command", "Command executable cannot be blank.")
    return list(command)


def _validate_extra_env(extra: Mapping[str, str] | None) -> dict[str, str]:
    out: dict[str, str] = {}
    for k, v in (extra or {}).items():
        if not isinstance(k, str) or not isinstance(v, str):
            raise ValidationError("invalid_env", "Environment keys and values must be strings.")
        up = k.upper()
        bad_ch = any(c in k or c in v for c in ("\x00", "\r", "\n"))
        if (
            not k
            or "=" in k
            or bad_ch
            or up in _FORBIDDEN_ENV_NAMES
            or up.startswith(_FORBIDDEN_ENV_PREFIXES)
        ):
            raise ValidationError("invalid_env", f"Forbidden or invalid env variable: {k!r}")
        out[k] = v
    return out


def _clean_env(extra: Mapping[str, str] | None) -> dict[str, str]:
    base = {k: os.environ[k] for k in _SAFE_ENV_KEYS if k in os.environ}
    base.setdefault("PATH", "/usr/bin:/bin:/opt/homebrew/bin:/usr/local/bin")
    base.update(_validate_extra_env(extra))
    return base


def _validate_oci_token(value: str, label: str) -> str:
    if not isinstance(value, str) or not _OCI_NAME_RE.fullmatch(value):
        raise ValidationError("invalid_oci_arg", f"Invalid OCI {label}: {value!r}")
    return value


def _validate_oci_flag(value: str, label: str) -> str:
    if (
        not isinstance(value, str)
        or not value
        or value.startswith("-")
        or any(c.isspace() or ord(c) < 32 for c in value)
    ):
        raise ValidationError("invalid_oci_arg", f"Invalid OCI {label}: {value!r}")
    return value


def _validate_oci_user(user: str) -> str:
    if not isinstance(user, str) or not _OCI_USER_RE.fullmatch(user):
        raise ValidationError("invalid_oci_user", f"Invalid OCI user spec: {user!r}")
    if any(p.lower() == "root" or (p.isdigit() and int(p) == 0) for p in user.split(":")):
        raise ForbiddenError("oci_root_forbidden", "OCI containers must run as a non-root UID/GID.")
    return user


def _validate_oci_network(network: str) -> str:
    if network == "none":
        return "none"
    low = network.lower()
    if low in _OCI_FORBIDDEN_NETS or low.startswith("container:"):
        raise ForbiddenError("oci_network_forbidden", f"Unsafe OCI network rejected: {network!r}")
    return _validate_oci_token(network, "network")


def _truncate_utf8(raw: bytes) -> str:
    if len(raw) <= _MAX_OUTPUT_BYTES:
        return raw.decode("utf-8", errors="replace")
    return raw[:_MAX_OUTPUT_BYTES].decode("utf-8", errors="replace") + "\n...[truncated]"


def _escape_sbpl_path(path: pathlib.Path) -> str:
    resolved = str(path.resolve())
    if any(c in resolved for c in ("\x00", "\r", "\n")):
        raise ValidationError("invalid_path", "Control characters forbidden in sandbox path.")
    return resolved.replace("\\", "\\\\").replace('"', '\\"')


def _ancestor_literals(company_dir: pathlib.Path, allowed_dir: pathlib.Path) -> list[str]:
    """Return literal ancestor paths from `company_dir` down to `allowed_dir.parent`."""
    c_res, a_res = company_dir.resolve(), allowed_dir.resolve()
    if not a_res.is_relative_to(c_res):
        return []
    out: list[str] = []
    cur = a_res.parent
    while cur != c_res and cur.is_relative_to(c_res):
        out.append(_escape_sbpl_path(cur))
        cur = cur.parent
    out.append(_escape_sbpl_path(c_res))
    return out


def _build_macos_sbpl(
    *,
    company_dir: pathlib.Path,
    allowed_dir: pathlib.Path,
    allow_network: bool,
    writable: bool,
    extra_rw_paths: Sequence[pathlib.Path] = (),
) -> str:
    """Build macOS SBPL where `<company_dir>` deny strictly overrides `/tmp` write rules."""
    cdir, adir = _escape_sbpl_path(company_dir), _escape_sbpl_path(allowed_dir)
    net_rule = "(allow network*)" if allow_network else "(deny network*)"
    tmp_rule = (
        '(allow file-write* (subpath "/private/tmp") (subpath "/tmp") (literal "/dev/null"))'
        if writable
        else '(allow file-write* (literal "/dev/null"))'
    )
    lines = [
        "(version 1)",
        "(allow default)",
        net_rule,
        "(deny file-write*)",
        tmp_rule,
        f'(deny file-read* file-write* process-exec* (subpath "{cdir}"))',
    ]
    ancestors = _ancestor_literals(company_dir, allowed_dir)
    if ancestors:
        lit_expr = " ".join(f'(literal "{p}")' for p in ancestors)
        lines.append(f"(allow file-read-metadata {lit_expr})")
    lines.append(f'(allow file-read* process-exec* (subpath "{adir}"))')
    if writable:
        lines.append(f'(allow file-write* (subpath "{adir}"))')
    for rw in extra_rw_paths:
        rw_esc = _escape_sbpl_path(rw)
        lines.append(f'(allow file-read* file-write* (subpath "{rw_esc}"))')
    return "\n".join(lines) + "\n"


async def _drain_bounded(stream: asyncio.StreamReader | None, buf: bytearray, limit: int) -> None:
    if stream is None:
        return
    while chunk := await stream.read(8192):
        rem = limit - len(buf)
        if rem > 0:
            buf.extend(chunk[:rem])


async def _run_control_cmd(
    argv: Sequence[str], *, timeout: float, env: Mapping[str, str] | None = None
) -> tuple[int, bytes, bytes]:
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


async def _kill_and_reap(
    proc: asyncio.subprocess.Process,
    readers: tuple[asyncio.Task[None], asyncio.Task[None]],
    on_kill_cmd: Sequence[str] | None,
    kill_env: Mapping[str, str] | None,
) -> None:
    with contextlib.suppress(ProcessLookupError, OSError):
        os.killpg(proc.pid, signal.SIGKILL)
    if on_kill_cmd:
        with contextlib.suppress(TimeoutError, OSError):
            await _run_control_cmd(on_kill_cmd, timeout=5.0, env=kill_env)
    try:
        await asyncio.wait_for(proc.wait(), timeout=2.0)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError, OSError):
            proc.kill()
        for t in readers:
            t.cancel()
    await asyncio.gather(*readers, return_exceptions=True)


async def _exec_bounded(
    argv: Sequence[str],
    *,
    cwd: pathlib.Path,
    env: Mapping[str, str],
    timeout_seconds: int,
    on_timeout_kill: Sequence[str] | None = None,
    kill_env: Mapping[str, str] | None = None,
) -> SandboxCommandResult:
    if (
        isinstance(timeout_seconds, bool)
        or not isinstance(timeout_seconds, int)
        or timeout_seconds <= 0
    ):
        raise ValidationError("invalid_timeout", "timeout_seconds must be a positive integer.")
    started = time.monotonic()
    proc = await asyncio.create_subprocess_exec(
        *argv,
        cwd=str(cwd),
        env=dict(env),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    limit = _MAX_OUTPUT_BYTES + 1
    out_buf, err_buf = bytearray(), bytearray()
    out_task = asyncio.create_task(_drain_bounded(proc.stdout, out_buf, limit))
    err_task = asyncio.create_task(_drain_bounded(proc.stderr, err_buf, limit))
    readers, timed_out = (out_task, err_task), False
    try:
        async with asyncio.timeout(timeout_seconds):
            await asyncio.gather(out_task, err_task, proc.wait())
    except TimeoutError:
        timed_out = True
        await _kill_and_reap(proc, readers, on_timeout_kill, kill_env)
    except BaseException:
        await asyncio.shield(_kill_and_reap(proc, readers, on_timeout_kill, kill_env))
        raise
    elapsed_ms = max(0, int((time.monotonic() - started) * 1000))
    return SandboxCommandResult(
        exit_code=-9 if timed_out else (proc.returncode if proc.returncode is not None else -1),
        stdout=_truncate_utf8(bytes(out_buf)),
        stderr=_truncate_utf8(bytes(err_buf)),
        duration_ms=elapsed_ms,
        timed_out=timed_out,
    )


class OciSandboxProvider:
    """Hardened non-root OCI `SandboxProvider` (`--network=none` checks, internal-net workers)."""

    def __init__(
        self,
        *,
        company_id: str,
        image: str = _DEFAULT_OCI_IMAGE,
        docker_bin: str = "docker",
        user: str | None = None,
        memory_limit: str = "1g",
        cpu_limit: str = "2",
        pids_limit: int = 256,
    ) -> None:
        """Configure validated OCI sandbox bounds, non-root UID, and labels for orphan reaping."""
        if not shutil.which(docker_bin):
            raise InvariantError("oci_runtime_missing", f"OCI runtime '{docker_bin}' not found.")
        if (
            isinstance(pids_limit, bool)
            or not isinstance(pids_limit, int)
            or not (1 <= pids_limit <= 4096)
        ):
            raise ValidationError("invalid_oci_arg", "pids_limit must be an int in 1..4096.")
        self._company_id = _validate_oci_token(company_id, "company_id")
        self._image = _validate_oci_flag(image, "image")
        self._user = _validate_oci_user(user if user is not None else _default_oci_user())
        self._docker_bin = docker_bin
        self._memory_limit = _validate_oci_flag(memory_limit, "memory_limit")
        self._cpu_limit = _validate_oci_flag(cpu_limit, "cpu_limit")
        self._pids_limit = pids_limit

    def build_worker_argv(
        self,
        *,
        container_name: str,
        clone_dir: pathlib.Path,
        internal_network: str,
        command: Sequence[str],
        writable: bool,
        env: Mapping[str, str] | None = None,
    ) -> list[str]:
        """Construct hardened non-root OCI argv with key-only `-e` env forwarding."""
        cmd = _clean_argv(command)
        cname = _validate_oci_token(container_name, "container_name")
        net = _validate_oci_network(internal_network)
        resolved = str(clone_dir.resolve())
        if any(ch in resolved for ch in (",", ":", "\x00", "\r", "\n")):
            raise ValidationError("invalid_mount_path", "Unsafe character in OCI bind mount path.")
        mount_spec = f"type=bind,source={resolved},target=/workspace" + (
            "" if writable else ",readonly"
        )
        argv = [
            self._docker_bin,
            "run",
            "--rm",
            "-i",
            "--init",
            "--log-driver=none",
            "--user",
            self._user,
            "--name",
            cname,
            "--network",
            net,
            "--read-only",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--pids-limit",
            str(self._pids_limit),
            "--memory",
            self._memory_limit,
            "--cpus",
            self._cpu_limit,
            "--tmpfs",
            "/tmp:rw,noexec,nosuid,nodev,size=256m",
            "--label",
            "sourdough.managed=1",
            "--label",
            f"sourdough.company={self._company_id}",
            "--mount",
            mount_spec,
            "-w",
            "/workspace",
        ]
        for k in _validate_extra_env(env):
            argv.extend(["-e", k])
        return [*argv, self._image, *cmd]

    async def run_airgapped_command(
        self,
        *,
        work_dir: pathlib.Path,
        command: Sequence[str],
        timeout_seconds: int,
        env: Mapping[str, str] | None = None,
    ) -> SandboxCommandResult:
        """Run one standing check or pre-check inside an air-gapped `--network=none` container."""
        cname = f"sd-chk-{uuid.uuid4().hex[:12]}"
        argv = self.build_worker_argv(
            container_name=cname,
            clone_dir=work_dir,
            internal_network="none",
            command=command,
            writable=True,
            env=env,
        )
        docker_env = _docker_client_env(None)
        return await _exec_bounded(
            argv,
            cwd=work_dir,
            env=_docker_client_env(env),
            timeout_seconds=timeout_seconds,
            on_timeout_kill=(self._docker_bin, "kill", "--", cname),
            kill_env=docker_env,
        )

    async def kill_container(self, container_name: str) -> None:
        """Immediately kill a validated managed OCI container by name."""
        cname = _validate_oci_token(container_name, "container_name")
        with contextlib.suppress(TimeoutError, OSError):
            await _run_control_cmd(
                (self._docker_bin, "kill", "--", cname),
                timeout=10.0,
                env=_docker_client_env(None),
            )

    async def _list_managed_container_ids(self, docker_env: Mapping[str, str]) -> list[str]:
        try:
            rc, out_b, err_b = await _run_control_cmd(
                (
                    self._docker_bin,
                    "ps",
                    "-aq",
                    "--filter",
                    "label=sourdough.managed=1",
                    "--filter",
                    f"label=sourdough.company={self._company_id}",
                ),
                timeout=15.0,
                env=docker_env,
            )
        except (OSError, TimeoutError) as exc:
            raise InvariantError(
                "oci_reap_failed", f"Failed listing OCI containers: {exc}"
            ) from exc
        if rc != 0:
            diag = (err_b or out_b).decode("utf-8", "ignore").strip()[:200]
            raise InvariantError(
                "oci_reap_failed", f"docker ps failed while reaping orphans (rc={rc}): {diag}"
            )
        return [
            _validate_oci_token(ln.strip(), "container_id")
            for ln in out_b.decode("utf-8", "ignore").splitlines()
            if ln.strip()
        ]

    async def reap_orphans(self) -> int:
        """Find and remove managed containers left over for this company."""
        docker_env = _docker_client_env(None)
        ids = await self._list_managed_container_ids(docker_env)
        if not ids:
            return 0
        try:
            rm_rc, rm_out, rm_err = await _run_control_cmd(
                (self._docker_bin, "rm", "-f", "--", *ids), timeout=20.0, env=docker_env
            )
        except (OSError, TimeoutError) as exc:
            raise InvariantError("oci_reap_failed", f"Failed removing OCI orphans: {exc}") from exc
        if rm_rc != 0:
            if not await self._list_managed_container_ids(docker_env):
                return len(ids)
            diag = (rm_err or rm_out).decode("utf-8", "ignore").strip()[:200]
            raise InvariantError(
                "oci_reap_failed", f"docker rm failed while reaping orphans (rc={rm_rc}): {diag}"
            )
        return len(ids)


class HostOsSandboxProvider:
    """Local-dev OS `SandboxProvider` (`sandbox-exec` / `bwrap`); hard-rejected in production."""

    def __init__(self, *, company_dir: pathlib.Path, is_production: bool) -> None:
        """Fail closed in `ENV=production` or if the platform OS sandbox binary is unavailable."""
        if is_production:
            raise ForbiddenError(
                "host_sandbox_forbidden_in_production",
                "HostOsSandboxProvider is forbidden when ENV=production; use OciSandboxProvider.",
            )
        self._company_dir = company_dir.resolve()
        if sys.platform == "darwin":
            self._backend, self._bin = "sandbox-exec", "/usr/bin/sandbox-exec"
            if not pathlib.Path(self._bin).is_file():
                raise InvariantError("os_sandbox_missing", "macOS sandbox-exec binary not found.")
        else:
            found = shutil.which("bwrap")
            if not found:
                raise InvariantError("os_sandbox_missing", "Linux bwrap binary not found.")
            self._backend, self._bin = "bwrap", found

    def _validate_extra_paths(
        self, paths: Sequence[pathlib.Path], *, code: str, label: str
    ) -> list[pathlib.Path]:
        safe: list[pathlib.Path] = []
        for raw_p in paths:
            p = raw_p.resolve()
            if (
                p == self._company_dir
                or self._company_dir.is_relative_to(p)
                or p.is_relative_to(self._company_dir)
            ):
                raise ForbiddenError(code, f"{label} cannot overlap with company_dir.")
            safe.append(p)
        return safe

    def wrap_command(
        self,
        *,
        work_dir: pathlib.Path,
        command: Sequence[str],
        allow_network: bool,
        writable: bool,
        extra_ro_paths: Sequence[pathlib.Path] = (),
        extra_rw_paths: Sequence[pathlib.Path] = (),
    ) -> list[str]:
        """Wrap `command` inside OS containment denying `<company_dir>`."""
        cmd = _clean_argv(command)
        if not self._company_dir.is_dir():
            raise InvariantError("company_dir_missing", "Company directory must exist for sandbox.")
        resolved = work_dir.resolve()
        if resolved == self._company_dir or self._company_dir.is_relative_to(resolved):
            raise ForbiddenError(
                "invalid_work_dir", "work_dir cannot equal or enclose company_dir."
            )
        safe_ro = self._validate_extra_paths(
            extra_ro_paths, code="invalid_ro_path", label="extra_ro_paths"
        )
        safe_rw = self._validate_extra_paths(
            extra_rw_paths, code="invalid_rw_path", label="extra_rw_paths"
        )
        if self._backend == "sandbox-exec":
            profile = _build_macos_sbpl(
                company_dir=self._company_dir,
                allowed_dir=resolved,
                allow_network=allow_network,
                writable=writable,
                extra_rw_paths=safe_rw,
            )
            return [self._bin, "-p", profile, "--", *cmd]
        argv = [
            self._bin,
            "--unshare-pid",
            "--unshare-ipc",
            "--unshare-uts",
            "--new-session",
            "--die-with-parent",
            "--ro-bind",
            "/",
            "/",
            "--dev",
            "/dev",
            "--proc",
            "/proc",
            "--tmpfs",
            "/tmp",
            "--tmpfs",
            str(self._company_dir),
            "--bind" if writable else "--ro-bind",
            str(resolved),
            str(resolved),
            "--remount-ro",
            str(self._company_dir),
            "--chdir",
            str(resolved),
        ]
        for ro in safe_ro:
            argv.extend(["--ro-bind", str(ro), str(ro)])
        for rw in safe_rw:
            argv.extend(["--bind", str(rw), str(rw)])
        if not allow_network:
            argv.append("--unshare-net")
        return [*argv, "--", *cmd]

    async def run_airgapped_command(
        self,
        *,
        work_dir: pathlib.Path,
        command: Sequence[str],
        timeout_seconds: int,
        env: Mapping[str, str] | None = None,
    ) -> SandboxCommandResult:
        """Execute one standing check with zero network egress and `<company_dir>` blocked."""
        wrapped = self.wrap_command(
            work_dir=work_dir,
            command=command,
            allow_network=False,
            writable=True,
        )
        return await _exec_bounded(
            wrapped, cwd=work_dir, env=_clean_env(env), timeout_seconds=timeout_seconds
        )

    async def reap_orphans(self) -> int:
        """No-op orphan reaper for process-group-managed host OS sandboxes."""
        return 0
