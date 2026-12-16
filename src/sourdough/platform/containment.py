"""Swappable `SandboxProvider` adapters (`Oci`, `HostOs`, and `Container`)."""

from __future__ import annotations

import asyncio
import contextlib
import grp
import hashlib
import os
import pathlib
import posixpath
import pwd
import re
import shutil
import signal
import stat
import sys
import threading
import time
import uuid
from typing import TYPE_CHECKING, Final

from sourdough.domain.errors import ForbiddenError, InvariantError, ValidationError
from sourdough.domain.types import SandboxCommandResult

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

_MAX_OUTPUT_BYTES: Final[int] = 128 * 1024
_DEFAULT_OCI_IMAGE: Final[str] = "sourdough-agent:local"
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
        "GODEBUG",
        "GOMAXPROCS",
        "GOTRACEBACK",
        "GOGC",
        "GOMEMLIMIT",
        "GOROOT",
        "GOPATH",
        "GOBIN",
        "GOCACHE",
        "GOFLAGS",
        "GOENV",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
    }
)


def _default_oci_user() -> str:
    uid, gid = os.getuid(), os.getgid()
    return f"{uid}:{gid}" if (uid > 0 and gid > 0) else _FALLBACK_OCI_USER


def _docker_client_env(extra: Mapping[str, str] | None) -> dict[str, str]:
    base = {k: os.environ[k] for k in _DOCKER_ENV_KEYS if k in os.environ}
    base.setdefault("PATH", "/usr/bin:/bin:/opt/homebrew/bin:/usr/local/bin")
    base.update(_validate_extra_env(extra, for_oci=True))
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


def _validate_extra_env(
    extra: Mapping[str, str] | None, *, for_oci: bool = False
) -> dict[str, str]:
    names = _OCI_FORBIDDEN_ENV_NAMES if for_oci else _FORBIDDEN_ENV_NAMES
    prefixes = _OCI_FORBIDDEN_ENV_PREFIXES if for_oci else _FORBIDDEN_ENV_PREFIXES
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
            or up in names
            or up.startswith(prefixes)
            or (for_oci and up.endswith("_PROXY"))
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


_SENSITIVE_HOME_DIRS: Final[tuple[str, ...]] = (
    ".ssh",
    ".aws",
    ".kube",
    ".gnupg",
    ".docker",
    ".config/gh",
    ".codex",
    ".claude",
    ".gemini",
)


def _sensitive_home_paths(
    company_dir: pathlib.Path,
    allowed_dir: pathlib.Path,
    extra_ro: Sequence[pathlib.Path],
    extra_rw: Sequence[pathlib.Path],
) -> list[pathlib.Path]:
    """Return existing `$HOME` credential dirs safe to deny without colliding with active mounts."""
    try:
        home = pathlib.Path.home().resolve()
    except RuntimeError:
        return []
    keep = (
        company_dir.resolve(),
        allowed_dir.resolve(),
        *(p.resolve() for p in extra_ro),
        *(p.resolve() for p in extra_rw),
    )
    out: list[pathlib.Path] = []
    for name in _SENSITIVE_HOME_DIRS:
        cand = (home / name).resolve()
        if not cand.exists() or cand == home or home.is_relative_to(cand):
            continue
        if any(k == cand or k.is_relative_to(cand) or cand.is_relative_to(k) for k in keep):
            continue
        out.append(cand)
    return out


def _build_macos_sbpl(
    *,
    company_dir: pathlib.Path,
    allowed_dir: pathlib.Path,
    allow_network: bool,
    writable: bool,
    extra_ro_paths: Sequence[pathlib.Path] = (),
    extra_rw_paths: Sequence[pathlib.Path] = (),
) -> str:
    """Build macOS SBPL where `<company_dir>` and `$HOME` creds stay denied while `/tmp` works."""
    cdir, adir = _escape_sbpl_path(company_dir), _escape_sbpl_path(allowed_dir)
    net_rule = "(allow network*)" if allow_network else "(deny network*)"
    lines = [
        "(version 1)",
        "(allow default)",
        net_rule,
        "(deny file-write*)",
        '(allow file-write* (subpath "/private/tmp") (subpath "/tmp") (literal "/dev/null"))',
        f'(deny file-read* file-write* process-exec* (subpath "{cdir}"))',
    ]
    for cred_dir in _sensitive_home_paths(company_dir, allowed_dir, extra_ro_paths, extra_rw_paths):
        cred_esc = _escape_sbpl_path(cred_dir)
        lines.append(f'(deny file-read* file-write* process-exec* (subpath "{cred_esc}"))')
    ancestors = _ancestor_literals(company_dir, allowed_dir)
    if ancestors:
        lit_expr = " ".join(f'(literal "{p}")' for p in ancestors)
        lines.append(f"(allow file-read-metadata {lit_expr})")
    lines.append(f'(allow file-read* process-exec* (subpath "{adir}"))')
    if writable:
        lines.append(f'(allow file-write* (subpath "{adir}"))')
    else:
        lines.append(f'(deny file-write* (subpath "{adir}"))')
    for ro in extra_ro_paths:
        ro_esc = _escape_sbpl_path(ro)
        lines.append(f'(deny file-write* (subpath "{ro_esc}"))')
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
    if on_kill_cmd:
        with contextlib.suppress(TimeoutError, OSError):
            await _run_control_cmd(on_kill_cmd, timeout=5.0, env=kill_env)
    with contextlib.suppress(ProcessLookupError, OSError):
        os.killpg(proc.pid, signal.SIGKILL)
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
    user: int | None = None,
    group: int | None = None,
    on_pid: tuple[Callable[[int], None], Callable[[int], None]] | None = None,
) -> SandboxCommandResult:
    if (
        isinstance(timeout_seconds, bool)
        or not isinstance(timeout_seconds, int)
        or timeout_seconds <= 0
    ):
        raise ValidationError("invalid_timeout", "timeout_seconds must be a positive integer.")
    started = time.monotonic()
    drop_creds = user is not None and group is not None
    proc = await asyncio.create_subprocess_exec(
        *argv,
        cwd=str(cwd),
        env=dict(env),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
        user=user if drop_creds else None,
        group=group if drop_creds else None,
        extra_groups=[] if drop_creds else None,
    )
    if on_pid is not None:
        on_pid[0](proc.pid)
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
    finally:
        if on_pid is not None:
            with contextlib.suppress(ProcessLookupError, OSError):
                os.killpg(proc.pid, signal.SIGKILL)
            on_pid[1](proc.pid)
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
        resolved_docker = shutil.which(docker_bin)
        if not resolved_docker:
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
        self._docker_bin = resolved_docker
        self._memory_limit = _validate_oci_flag(memory_limit, "memory_limit")
        self._cpu_limit = _validate_oci_flag(cpu_limit, "cpu_limit")
        self._pids_limit = pids_limit

    @property
    def is_oci(self) -> bool:
        """Return True (`OciSandboxProvider` runs inside an isolated OCI container)."""
        return True

    def _validate_mount_spec(
        self,
        host_path: pathlib.Path,
        target: str,
        *,
        writable: bool,
        require_sourdough_prefix: bool = False,
    ) -> str:
        resolved_path = host_path.resolve()
        if not resolved_path.exists():
            raise ValidationError("invalid_mount_path", "OCI bind mount source does not exist.")
        resolved = str(resolved_path)
        if any(ch in resolved for ch in (",", ":", "\x00", "\r", "\n")):
            raise ValidationError("invalid_mount_path", "Unsafe character in OCI bind mount path.")
        bad_target = (
            not target.startswith("/")
            or posixpath.normpath(target) != target
            or any(ch in {",", ":"} or ord(ch) < 32 or ch.isspace() for ch in target)
            or (
                require_sourdough_prefix
                and (not target.startswith("/run/sourdough/") or len(target) <= 15)
            )
        )
        if bad_target:
            raise ValidationError("invalid_mount_path", f"Unsafe OCI mount target: {target!r}")
        return f"type=bind,source={resolved},target={target}" + ("" if writable else ",readonly")

    def build_worker_argv(
        self,
        *,
        container_name: str,
        clone_dir: pathlib.Path,
        internal_network: str,
        command: Sequence[str],
        writable: bool,
        env: Mapping[str, str] | None = None,
        extra_ro_mounts: Sequence[tuple[pathlib.Path, str]] = (),
    ) -> list[str]:
        """Construct hardened non-root OCI argv with key-only `-e` env forwarding."""
        cmd = _clean_argv(command)
        cname = _validate_oci_token(container_name, "container_name")
        net = _validate_oci_network(internal_network)
        mount_spec = self._validate_mount_spec(clone_dir, "/workspace", writable=writable)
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
        seen_targets: set[str] = {"/workspace"}
        for src_path, dst_path in extra_ro_mounts:
            if dst_path in seen_targets:
                raise ValidationError(
                    "duplicate_mount_target", f"Duplicate OCI mount target: {dst_path!r}"
                )
            seen_targets.add(dst_path)
            argv.extend(
                [
                    "--mount",
                    self._validate_mount_spec(
                        src_path, dst_path, writable=False, require_sourdough_prefix=True
                    ),
                ]
            )
        for k in _validate_extra_env(env, for_oci=True):
            argv.extend(["-e", k])
        return [*argv, self._image, *cmd]

    def prepare_worker_launch(
        self,
        *,
        session_id: str,
        work_dir: pathlib.Path,
        command: Sequence[str],
        worker_env: Mapping[str, str],
        writable: bool,
        internal_network: str = "none",
        extra_ro_mounts: Sequence[tuple[pathlib.Path, str]] = (),
        extra_rw_paths: Sequence[pathlib.Path] = (),
    ) -> tuple[list[str], dict[str, str], str | None]:
        """Build OCI worker container argv + host docker env and return container name."""
        _ = extra_rw_paths
        cname = f"sd-wrk-{session_id[-12:]}"
        argv = self.build_worker_argv(
            container_name=cname,
            clone_dir=work_dir,
            internal_network=internal_network,
            command=command,
            writable=writable,
            env=worker_env,
            extra_ro_mounts=extra_ro_mounts,
        )
        return argv, _docker_client_env(worker_env), cname

    async def kill_worker(self, sandbox_id: str) -> None:
        """Immediately kill a validated managed OCI worker container by name."""
        cname = _validate_oci_token(sandbox_id, "container_name")
        with contextlib.suppress(TimeoutError, OSError):
            await _run_control_cmd(
                (self._docker_bin, "kill", "--", cname),
                timeout=10.0,
                env=_docker_client_env(None),
            )

    async def verify_network(self, internal_network: str) -> None:
        """Fail-closed verify that a non-`none` OCI network has Docker `Internal=true`."""
        net = _validate_oci_network(internal_network)
        if net == "none":
            return
        try:
            rc, out_b, err_b = await _run_control_cmd(
                (self._docker_bin, "network", "inspect", "--format", "{{.Internal}}", "--", net),
                timeout=10.0,
                env=_docker_client_env(None),
            )
        except (TimeoutError, OSError) as exc:
            raise InvariantError(
                "oci_network_inspect_failed",
                f"Failed to verify OCI network {net!r}: {exc}",
            ) from exc
        if rc != 0:
            detail = (err_b or out_b).decode("utf-8", errors="replace").strip()[:300]
            raise InvariantError(
                "oci_network_inspect_failed",
                f"docker network inspect {net!r} failed (rc={rc}): {detail}",
            )
        if out_b.decode("utf-8", errors="replace").strip().lower() != "true":
            raise ForbiddenError(
                "oci_network_not_internal",
                f"OCI network {net!r} is not marked --internal; refusing to launch worker.",
            )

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
            on_timeout_kill=(self._docker_bin, "rm", "-f", "--", cname),
            kill_env=docker_env,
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


def _validate_non_overlapping_paths(
    company_dir: pathlib.Path, paths: Sequence[pathlib.Path], *, code: str, label: str
) -> list[pathlib.Path]:
    safe: list[pathlib.Path] = []
    for raw_p in paths:
        p = raw_p.resolve()
        if p == company_dir or company_dir.is_relative_to(p) or p.is_relative_to(company_dir):
            raise ForbiddenError(code, f"{label} cannot overlap with company_dir.")
        safe.append(p)
    return safe


def _validate_work_dir(company_dir: pathlib.Path, work_dir: pathlib.Path) -> pathlib.Path:
    if not company_dir.is_dir():
        raise InvariantError("company_dir_missing", "Company directory must exist for sandbox.")
    resolved = work_dir.resolve()
    if resolved == company_dir or company_dir.is_relative_to(resolved):
        raise ForbiddenError("invalid_work_dir", "work_dir cannot equal or enclose company_dir.")
    return resolved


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
        resolved = _validate_work_dir(self._company_dir, work_dir)
        safe_ro = _validate_non_overlapping_paths(
            self._company_dir, extra_ro_paths, code="invalid_ro_path", label="extra_ro_paths"
        )
        safe_rw = _validate_non_overlapping_paths(
            self._company_dir, extra_rw_paths, code="invalid_rw_path", label="extra_rw_paths"
        )
        if self._backend == "sandbox-exec":
            profile = _build_macos_sbpl(
                company_dir=self._company_dir,
                allowed_dir=resolved,
                allow_network=allow_network,
                writable=writable,
                extra_ro_paths=safe_ro,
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
        for cred_dir in _sensitive_home_paths(self._company_dir, resolved, safe_ro, safe_rw):
            if cred_dir.is_dir():
                argv.extend(["--tmpfs", str(cred_dir), "--remount-ro", str(cred_dir)])
        for ro in safe_ro:
            argv.extend(["--ro-bind", str(ro), str(ro)])
        for rw in safe_rw:
            argv.extend(["--bind", str(rw), str(rw)])
        if not allow_network:
            argv.append("--unshare-net")
        return [*argv, "--", *cmd]

    @property
    def is_oci(self) -> bool:
        """Return False (`HostOsSandboxProvider` wraps local host subprocesses)."""
        return False

    def prepare_worker_launch(
        self,
        *,
        session_id: str,
        work_dir: pathlib.Path,
        command: Sequence[str],
        worker_env: Mapping[str, str],
        writable: bool,
        internal_network: str = "none",
        extra_ro_mounts: Sequence[tuple[pathlib.Path, str]] = (),
        extra_rw_paths: Sequence[pathlib.Path] = (),
    ) -> tuple[list[str], dict[str, str], str | None]:
        """Wrap local-dev worker command with OS containment denying `<company_dir>`."""
        _ = (session_id, internal_network)
        argv = self.wrap_command(
            work_dir=work_dir,
            command=command,
            allow_network=True,
            writable=writable,
            extra_ro_paths=tuple(src for src, _ in extra_ro_mounts),
            extra_rw_paths=extra_rw_paths,
        )
        return argv, dict(worker_env), None

    async def kill_worker(self, sandbox_id: str) -> None:
        """No-op for host OS workers terminated via process-group `SIGKILL`."""
        _ = sandbox_id

    async def verify_network(self, internal_network: str) -> None:
        """No-op for local-dev host OS sandboxes."""
        _ = internal_network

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


def _resolve_worker_identity(worker_user: str) -> tuple[int, int, str, str]:
    """Resolve non-root `user[:group]` spec via POSIX passwd/group into `(uid, gid, name, home)`."""
    spec = _validate_oci_user(worker_user.strip())
    user_part, sep, group_part = spec.partition(":")
    try:
        pw = pwd.getpwuid(int(user_part)) if user_part.isdigit() else pwd.getpwnam(user_part)
    except KeyError as exc:
        raise ValidationError("invalid_worker_user", f"Unknown worker user: {user_part!r}") from exc
    if pw.pw_uid == 0:
        raise ForbiddenError("worker_user_root_forbidden", "worker_user must be a non-root UID.")
    if sep:
        try:
            gr = grp.getgrgid(int(group_part)) if group_part.isdigit() else grp.getgrnam(group_part)
        except KeyError as exc:
            raise ValidationError(
                "invalid_worker_user", f"Unknown worker group: {group_part!r}"
            ) from exc
        gid = gr.gr_gid
    else:
        gid = pw.pw_gid
    if gid == 0:
        raise ForbiddenError("worker_user_root_forbidden", "worker_user group must be non-root.")
    return pw.pw_uid, gid, pw.pw_name, pw.pw_dir


_DIR_OPEN_FLAGS: Final[int] = (
    os.O_RDONLY
    | getattr(os, "O_DIRECTORY", 0)
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_CLOEXEC", 0)
)
_FILE_OPEN_FLAGS: Final[int] = (
    os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
)


def _open_rel_dir_nofollow(
    root_fd: int, rel_parts: tuple[str, ...], *, unlock_on_eacces: bool
) -> int:
    cur = os.dup(root_fd)
    try:
        for part in rel_parts:
            try:
                nxt = os.open(part, _DIR_OPEN_FLAGS, dir_fd=cur)
            except PermissionError:
                if not unlock_on_eacces:
                    raise
                os.chmod(part, 0o700, dir_fd=cur)
                nxt = os.open(part, _DIR_OPEN_FLAGS, dir_fd=cur)
            os.close(cur)
            cur = nxt
    except BaseException:
        os.close(cur)
        raise
    else:
        return cur


def _walk_dirfd_nofollow(
    dfd: int,
    *,
    on_dir: Callable[[int], None],
    on_entry: Callable[[int, str, os.stat_result], None] | None = None,
    top_down: bool = False,
    unlock_on_eacces: bool = False,
) -> None:
    """Iteratively walk a directory tree with O(1) open fds and O_NOFOLLOW at every step."""
    stack: list[tuple[tuple[str, ...], bool]] = [((), False)]
    while stack:
        rel_parts, post_visit = stack.pop()
        cur_fd = _open_rel_dir_nofollow(dfd, rel_parts, unlock_on_eacces=unlock_on_eacces)
        try:
            if post_visit:
                on_dir(cur_fd)
                continue
            if top_down:
                on_dir(cur_fd)
            else:
                stack.append((rel_parts, True))
            subdirs: list[tuple[str, ...]] = []
            with os.scandir(cur_fd) as it:
                names = [entry.name for entry in it]
            for name in names:
                st = os.stat(name, dir_fd=cur_fd, follow_symlinks=False)
                if stat.S_ISLNK(st.st_mode):
                    continue
                if stat.S_ISDIR(st.st_mode):
                    subdirs.append((*rel_parts, name))
                elif on_entry is not None:
                    on_entry(cur_fd, name, st)
            stack.extend((child_parts, False) for child_parts in reversed(subdirs))
        finally:
            os.close(cur_fd)


def make_tree_writable_nofollow(root: pathlib.Path) -> None:
    """Restore owner `0700` strictly on non-symlink directories inside `root` via `dir_fd`."""
    dfd = os.open(str(root), _DIR_OPEN_FLAGS)
    try:
        _walk_dirfd_nofollow(
            dfd,
            on_dir=lambda fd: os.fchmod(fd, 0o700),
            top_down=True,
            unlock_on_eacces=True,
        )
    finally:
        os.close(dfd)


def _chown_tree_nofollow(
    root: pathlib.Path, uid: int, gid: int, *, root_mode: int | None = None
) -> None:
    try:
        st = root.lstat()
    except FileNotFoundError:
        return
    if stat.S_ISLNK(st.st_mode):
        return
    if stat.S_ISDIR(st.st_mode):
        dfd = os.open(str(root), _DIR_OPEN_FLAGS)

        def _chown_dir(fd: int) -> None:
            if root_mode is not None and os.path.samestat(os.fstat(fd), root_st):
                os.fchmod(fd, root_mode)
            os.fchown(fd, uid, gid)

        def _chown_entry(pfd: int, name: str, _st: os.stat_result) -> None:
            os.chown(name, uid, gid, dir_fd=pfd, follow_symlinks=False)

        try:
            root_st = os.fstat(dfd)
            _walk_dirfd_nofollow(dfd, on_dir=_chown_dir, on_entry=_chown_entry)
        finally:
            os.close(dfd)
        return
    fd = os.open(str(root), _FILE_OPEN_FLAGS)
    try:
        if root_mode is not None:
            os.fchmod(fd, root_mode)
        os.fchown(fd, uid, gid)
    finally:
        os.close(fd)


def _set_file_ro_dirfd(pfd: int, name: str, st: os.stat_result) -> None:
    if not stat.S_ISREG(st.st_mode):
        return
    ffd = os.open(name, _FILE_OPEN_FLAGS, dir_fd=pfd)
    try:
        fst = os.fstat(ffd)
        if stat.S_ISREG(fst.st_mode):
            os.fchmod(ffd, 0o555 if (fst.st_mode & 0o111) else 0o444)
    finally:
        os.close(ffd)


def _set_tree_readonly_nofollow(root: pathlib.Path) -> None:
    try:
        st = root.lstat()
    except FileNotFoundError:
        return
    if stat.S_ISLNK(st.st_mode):
        return
    if stat.S_ISDIR(st.st_mode):
        dfd = os.open(str(root), _DIR_OPEN_FLAGS)
        try:
            _walk_dirfd_nofollow(
                dfd, on_dir=lambda fd: os.fchmod(fd, 0o555), on_entry=_set_file_ro_dirfd
            )
        finally:
            os.close(dfd)
    elif stat.S_ISREG(st.st_mode):
        fd = os.open(str(root), _FILE_OPEN_FLAGS)
        try:
            if stat.S_ISREG(os.fstat(fd).st_mode):
                os.fchmod(fd, 0o444)
        finally:
            os.close(fd)


def _chmod_and_chown_ro_file(path: pathlib.Path, uid: int, gid: int) -> None:
    try:
        fd = os.open(str(path), _FILE_OPEN_FLAGS)
    except OSError:
        return
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            raise ForbiddenError("unsafe_ro_mount", f"Refusing unsafe read-only mount: {path}")
        os.fchmod(fd, 0o400)
        os.fchown(fd, uid, gid)
    finally:
        os.close(fd)


_CONTAINER_MARKER_ENV: Final[str] = "SOURDOUGH_CONTAINER_COMPANY_ID"
_CONTAINER_PIDS_FILE: Final[str] = "container_workers.pids"
_PROC_ROOT: Final[pathlib.Path] = pathlib.Path("/proc")


def _read_proc_uids(proc_dir: pathlib.Path) -> set[int] | None:
    try:
        text = (proc_dir / "status").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    for line in text.splitlines():
        if line.startswith("Uid:"):
            parts = line.split()[1:]
            return {int(tok) for tok in parts if tok.isdigit()}
    return None


def _read_proc_starttime(proc_dir: pathlib.Path) -> int | None:
    try:
        raw = (proc_dir / "stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    rparen = raw.rfind(")")
    if rparen < 0:
        return None
    fields = raw[rparen + 1 :].split()
    # Field 22 (starttime) is index 19 after the closing ')' of comm (field 2).
    if len(fields) <= 19 or not fields[19].isdigit():
        return None
    return int(fields[19])


def _kill_pid_or_pgid(pid: int) -> bool:
    if pid <= 1 or pid == os.getpid():
        return False
    killed = False
    with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
        pgid = os.getpgid(pid)
        if pgid > 1 and pgid != os.getpgid(0):
            os.killpg(pgid, signal.SIGKILL)
            killed = True
    with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
        os.kill(pid, signal.SIGKILL)
        killed = True
    return killed


def _append_git_safe_directory(env: dict[str, str], repo_dir: pathlib.Path) -> None:
    """Grant Git read trust strictly for one server-owned read-only review clone."""
    raw_count = env.get("GIT_CONFIG_COUNT", "0").strip()
    try:
        count = int(raw_count) if raw_count else 0
    except ValueError:
        count = 0
    if count < 0:
        count = 0
    env[f"GIT_CONFIG_KEY_{count}"] = "safe.directory"
    env[f"GIT_CONFIG_VALUE_{count}"] = str(repo_dir)
    env["GIT_CONFIG_COUNT"] = str(count + 1)


class ContainerSandboxProvider:
    """In-container `SandboxProvider` using POSIX UID/GID privilege drop and process groups.

    Designed for running Sourdough inside an already-isolated non-production Linux container
    where nested user/mount namespaces (`bwrap` / Docker-in-Docker) are unavailable.
    Requires a distinct unprivileged `--worker-user` (server running as root) so POSIX
    permissions enforce `<company_dir>` isolation, read-only review clones, and a separate
    unprivileged UID/GID for standing checks. Hard-rejected in `ENV=production`.
    """

    def __init__(
        self,
        *,
        company_dir: pathlib.Path,
        is_production: bool,
        worker_user: str | None = None,
    ) -> None:
        """Fail closed in production and require a distinct unprivileged worker identity."""
        if is_production:
            raise ForbiddenError(
                "container_sandbox_forbidden_in_production",
                "ContainerSandboxProvider is forbidden when ENV=production; "
                "use OciSandboxProvider.",
            )
        if worker_user is None or not worker_user.strip():
            raise ValidationError(
                "container_worker_user_required",
                "ContainerSandboxProvider requires a distinct non-root --worker-user.",
            )
        uid, gid, name, home = _resolve_worker_identity(worker_user)
        if uid == os.geteuid():
            raise ForbiddenError(
                "container_distinct_worker_uid_required",
                "ContainerSandboxProvider requires a worker UID distinct from the server UID.",
            )
        if os.geteuid() != 0:
            raise ForbiddenError(
                "container_worker_user_requires_root",
                "Dropping to a distinct --worker-user requires running sourdough as root.",
            )
        self._company_dir = company_dir.resolve()
        self._worker_uid = uid
        self._worker_gid = gid
        self._check_uid = 65534 if uid != 65534 else 65533
        self._check_gid = 65534 if gid != 65534 else 65533
        self._worker_name = name
        self._worker_home = home
        self._company_marker = hashlib.sha256(str(self._company_dir).encode("utf-8")).hexdigest()[
            :16
        ]
        self._session_lock = threading.Lock()
        self._active_session_id: str | None = None
        self._tracked_pids: dict[int, int] = {}

    @property
    def is_oci(self) -> bool:
        """Return False (`ContainerSandboxProvider` runs local in-container subprocesses)."""
        return False

    @property
    def max_concurrent_sessions(self) -> int:
        """Cap concurrency to 1 active worker session so sessions never share a live UID."""
        return 1

    def release_session(self, session_id: str) -> None:
        """Release the single active worker session slot after process reap and temp cleanup."""
        with self._session_lock:
            if self._active_session_id == session_id:
                self._active_session_id = None

    @property
    def subprocess_user_group(self) -> tuple[int, int]:
        """Return distinct non-root `(uid, gid)` for worker subprocess privilege drop."""
        return (self._worker_uid, self._worker_gid)

    @property
    def check_user_group(self) -> tuple[int, int]:
        """Return non-root `(uid, gid)` for standing checks distinct from both root and worker."""
        return (self._check_uid, self._check_gid)

    def _pids_file(self) -> pathlib.Path:
        return self._company_dir / _CONTAINER_PIDS_FILE

    def _persist_tracked_pids(self) -> None:
        if not self._company_dir.is_dir():
            return
        pfile = self._pids_file()
        payload = "".join(f"{pid} {st}\n" for pid, st in sorted(self._tracked_pids.items()))
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
        with contextlib.suppress(OSError):
            fd = os.open(str(pfile), flags, 0o600)
            try:
                os.fchmod(fd, 0o600)
                os.write(fd, payload.encode("ascii"))
            finally:
                os.close(fd)

    def register_worker_pid(self, pid: int) -> None:
        """Record active worker/check `(pid, starttime)` in `0600` server state for crash reap."""
        if pid > 1:
            start = _read_proc_starttime(_PROC_ROOT / str(pid)) if _PROC_ROOT.is_dir() else None
            self._tracked_pids[pid] = start if start is not None else 0
            self._persist_tracked_pids()

    def unregister_worker_pid(self, pid: int) -> None:
        """Remove a terminated worker/check PID from persisted crash-reap tracking."""
        if pid in self._tracked_pids:
            self._tracked_pids.pop(pid, None)
            self._persist_tracked_pids()

    def _harden_company_dir(self) -> None:
        if not self._company_dir.is_dir():
            return
        server_uid = os.geteuid()
        dfd = os.open(str(self._company_dir), _DIR_OPEN_FLAGS)
        try:
            root_st = os.fstat(dfd)
            if root_st.st_uid != server_uid:
                raise ForbiddenError(
                    "company_dir_ownership_mismatch",
                    f"Company directory {self._company_dir} must be owned by server UID "
                    f"{server_uid}, found UID {root_st.st_uid}.",
                )
            os.fchmod(dfd, 0o711)
            with os.scandir(dfd) as it:
                child_names = [entry.name for entry in it]
            for name in child_names:
                st = os.stat(name, dir_fd=dfd, follow_symlinks=False)
                if stat.S_ISLNK(st.st_mode):
                    continue
                if st.st_uid != server_uid:
                    raise ForbiddenError(
                        "company_dir_ownership_mismatch",
                        f"Company entry {name!r} must be owned by server UID {server_uid}, "
                        f"found UID {st.st_uid}.",
                    )
                if stat.S_ISDIR(st.st_mode):
                    cfd = os.open(name, _DIR_OPEN_FLAGS, dir_fd=dfd)
                    try:
                        os.fchmod(cfd, 0o711 if name in {"clones", "staging"} else 0o700)
                    finally:
                        os.close(cfd)
                elif stat.S_ISREG(st.st_mode):
                    ffd = os.open(name, _FILE_OPEN_FLAGS, dir_fd=dfd)
                    try:
                        os.fchmod(ffd, 0o600)
                    finally:
                        os.close(ffd)
        finally:
            os.close(dfd)

    def _apply_worker_permissions(
        self,
        *,
        resolved: pathlib.Path,
        writable: bool,
        safe_ro: Sequence[pathlib.Path],
        safe_rw: Sequence[pathlib.Path],
        env: dict[str, str],
    ) -> None:
        uid, gid = self.subprocess_user_group
        if writable:
            _chown_tree_nofollow(resolved, uid, gid, root_mode=0o700)
        else:
            _set_tree_readonly_nofollow(resolved)
            _append_git_safe_directory(env, resolved)
        for rw_path in safe_rw:
            _chown_tree_nofollow(rw_path, uid, gid)
        for ro_path in safe_ro:
            _chmod_and_chown_ro_file(ro_path, uid, gid)
        if self._worker_home:
            env["HOME"] = self._worker_home
        if self._worker_name:
            env["USER"] = self._worker_name
        env[_CONTAINER_MARKER_ENV] = self._company_marker

    def prepare_worker_launch(
        self,
        *,
        session_id: str,
        work_dir: pathlib.Path,
        command: Sequence[str],
        worker_env: Mapping[str, str],
        writable: bool,
        internal_network: str = "none",
        extra_ro_mounts: Sequence[tuple[pathlib.Path, str]] = (),
        extra_rw_paths: Sequence[pathlib.Path] = (),
    ) -> tuple[list[str], dict[str, str], str | None]:
        """Prepare one serialized in-container worker launch with POSIX UID/GID drop."""
        _ = internal_network
        with self._session_lock:
            if self._active_session_id is not None and self._active_session_id != session_id:
                raise ForbiddenError(
                    "container_concurrent_session_forbidden",
                    "ContainerSandboxProvider allows at most one active worker session at a time "
                    "to prevent cross-session credential and clone exposure.",
                )
            self._active_session_id = session_id
        try:
            cmd = _clean_argv(command)
            resolved = _validate_work_dir(self._company_dir, work_dir)
            safe_ro = _validate_non_overlapping_paths(
                self._company_dir,
                tuple(src for src, _ in extra_ro_mounts),
                code="invalid_ro_path",
                label="extra_ro_mounts",
            )
            safe_rw = _validate_non_overlapping_paths(
                self._company_dir, extra_rw_paths, code="invalid_rw_path", label="extra_rw_paths"
            )
            self._harden_company_dir()
            env = dict(worker_env)
            self._apply_worker_permissions(
                resolved=resolved, writable=writable, safe_ro=safe_ro, safe_rw=safe_rw, env=env
            )
        except BaseException:
            self.release_session(session_id)
            raise
        return cmd, env, None

    async def kill_worker(self, sandbox_id: str) -> None:
        """No-op for in-container workers terminated via process-group `SIGKILL`."""
        _ = sandbox_id

    async def verify_network(self, internal_network: str) -> None:
        """No-op for in-container sandboxes where outer container enforces network boundary."""
        _ = internal_network

    async def run_airgapped_command(
        self,
        *,
        work_dir: pathlib.Path,
        command: Sequence[str],
        timeout_seconds: int,
        env: Mapping[str, str] | None = None,
    ) -> SandboxCommandResult:
        """Execute one standing check in-container with clean env and optional UID/GID drop."""
        cmd = _clean_argv(command)
        resolved = _validate_work_dir(self._company_dir, work_dir)
        self._harden_company_dir()
        check_uid, check_gid = self.check_user_group
        proc_env = _clean_env(env)
        proc_env["HOME"] = "/tmp"
        proc_env[_CONTAINER_MARKER_ENV] = self._company_marker
        _chown_tree_nofollow(resolved, check_uid, check_gid, root_mode=0o700)
        return await _exec_bounded(
            cmd,
            cwd=resolved,
            env=proc_env,
            timeout_seconds=timeout_seconds,
            user=check_uid,
            group=check_gid,
            on_pid=(self.register_worker_pid, self.unregister_worker_pid),
        )

    def _read_tracked_orphan_pids(
        self, proc_root: pathlib.Path, allowed_uids: set[int]
    ) -> set[int]:
        out: set[int] = set()
        pfile = self._pids_file()
        if not (pfile.is_file() and not pfile.is_symlink()):
            return out
        marker = f"{_CONTAINER_MARKER_ENV}={self._company_marker}\x00".encode("ascii")
        with contextlib.suppress(OSError):
            for line in pfile.read_text(encoding="ascii", errors="ignore").splitlines():
                parts = line.split()
                if not parts or not parts[0].isdigit():
                    continue
                pid = int(parts[0])
                recorded_start = int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else 0
                if not proc_root.is_dir():
                    out.add(pid)
                    continue
                entry = proc_root / str(pid)
                uids = _read_proc_uids(entry)
                if uids is None or not (uids & allowed_uids):
                    continue
                cur_start = _read_proc_starttime(entry)
                if recorded_start > 0 and cur_start == recorded_start:
                    out.add(pid)
                    continue
                with contextlib.suppress(OSError):
                    if marker in (entry / "environ").read_bytes():
                        out.add(pid)
        return out

    def _scan_proc_marked_pids(self, proc_root: pathlib.Path, allowed_uids: set[int]) -> set[int]:
        out: set[int] = set()
        if not proc_root.is_dir():
            return out
        marker = f"{_CONTAINER_MARKER_ENV}={self._company_marker}\x00".encode("ascii")
        for entry in proc_root.iterdir():
            if not entry.name.isdigit():
                continue
            pid = int(entry.name)
            if pid <= 1 or pid == os.getpid():
                continue
            uids = _read_proc_uids(entry)
            if uids is None or not (uids & allowed_uids):
                continue
            with contextlib.suppress(OSError):
                if marker in (entry / "environ").read_bytes():
                    out.add(pid)
        return out

    def _collect_orphan_candidates(self, proc_root: pathlib.Path) -> set[int]:
        allowed_uids = {self._worker_uid, self._check_uid}
        return self._read_tracked_orphan_pids(
            proc_root, allowed_uids
        ) | self._scan_proc_marked_pids(proc_root, allowed_uids)

    async def reap_orphans(self) -> int:
        """Reap surviving company-scoped worker/check processes from prior crashed server runs."""
        candidates = self._collect_orphan_candidates(_PROC_ROOT)
        reaped = sum(1 for pid in sorted(candidates) if _kill_pid_or_pgid(pid))
        self._tracked_pids.clear()
        with contextlib.suppress(OSError):
            self._pids_file().unlink(missing_ok=True)
        return reaped
