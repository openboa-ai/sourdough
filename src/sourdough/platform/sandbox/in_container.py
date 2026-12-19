"""Non-production parallel in-container `SandboxProvider` using unprivileged `--worker-user`."""

from __future__ import annotations

import asyncio
import contextlib
import grp
import os
import pwd
import signal
import stat
import threading
from typing import TYPE_CHECKING, Final

from sourdough.domain.errors import ForbiddenError, ValidationError
from sourdough.domain.types import GuestPaths, SandboxCommandResult, SandboxLaunchSpec
from sourdough.platform.host_files import assert_safe_sandbox_path, assert_worker_dir_writable
from sourdough.platform.sandbox.env_policy import (
    DIR_NOFOLLOW_FLAGS,
    FILE_NOFOLLOW_FLAGS,
    SubprocessSandboxProcess,
    build_clean_host_env,
    build_proxy_env_vars,
    clean_argv,
    exec_bounded_command,
    prepare_tree_nofollow,
    validate_oci_user,
)

if TYPE_CHECKING:
    import pathlib
    from collections.abc import Mapping, Sequence

    from sourdough.domain.ports import SandboxProcess

_SENSITIVE_COMPANY_FILES: Final[tuple[str, ...]] = (
    "state.db",
    "state.db-wal",
    "state.db-shm",
    "vault.enc",
    "vault.key",
    "host.token",
    "node.lock",
)
_SENSITIVE_COMPANY_DIRS: Final[tuple[str, ...]] = ("charter", "logs")
_TRAVERSABLE_COMPANY_DIRS: Final[tuple[str, ...]] = ("clones", "sandboxes", "checks")


def _harden_dir_nofollow(parent_fd: int, name: str, *, mode: int, create: bool = False) -> None:
    if create:
        with contextlib.suppress(FileExistsError):
            os.mkdir(name, mode, dir_fd=parent_fd)
    try:
        fd = os.open(name, DIR_NOFOLLOW_FLAGS, dir_fd=parent_fd)
    except OSError:
        return
    try:
        os.fchown(fd, 0, 0)
        os.fchmod(fd, mode)
    finally:
        os.close(fd)


def _harden_company_dir_for_worker(company_dir: pathlib.Path) -> None:
    """Keep `<company_dir>`, `clones/`, `sandboxes/`, `checks/` traversable (`0:0 0711`)."""
    if os.geteuid() != 0 or not company_dir.is_dir():
        return
    try:
        root_fd = os.open(str(company_dir), DIR_NOFOLLOW_FLAGS)
    except OSError:
        return
    try:
        with contextlib.suppress(OSError):
            os.fchown(root_fd, 0, 0)
            os.fchmod(root_fd, 0o711)
        for dname in _TRAVERSABLE_COMPANY_DIRS:
            _harden_dir_nofollow(root_fd, dname, mode=0o711, create=True)
        for dname in _SENSITIVE_COMPANY_DIRS:
            _harden_dir_nofollow(root_fd, dname, mode=0o700, create=(dname == "charter"))
        for fname in _SENSITIVE_COMPANY_FILES:
            try:
                f_fd = os.open(fname, FILE_NOFOLLOW_FLAGS, dir_fd=root_fd)
            except OSError:
                continue
            try:
                if stat.S_ISREG(os.fstat(f_fd).st_mode):
                    os.fchown(f_fd, 0, 0)
                    os.fchmod(f_fd, 0o600)
            except OSError:
                pass
            finally:
                os.close(f_fd)
    finally:
        os.close(root_fd)


def _harden_clones_run_parent(company_dir: pathlib.Path, work_resolved: pathlib.Path) -> None:
    """Set `0:0` `0711` on ancestor dirs strictly inside `<company_dir>/{clones,sandboxes}`."""
    allowed_roots = (
        (company_dir / "clones").resolve(),
        (company_dir / "sandboxes").resolve(),
    )
    ancestors: list[pathlib.Path] = []
    cur = work_resolved.parent
    while cur not in allowed_roots and cur != cur.parent:
        if not any(cur.is_relative_to(root) for root in allowed_roots):
            return
        ancestors.append(cur)
        cur = cur.parent
    if cur not in allowed_roots:
        return
    for anc in reversed(ancestors):
        try:
            fd = os.open(str(anc), DIR_NOFOLLOW_FLAGS)
        except OSError:
            continue
        try:
            os.fchown(fd, 0, 0)
            os.fchmod(fd, 0o711)
        except OSError:
            pass
        finally:
            os.close(fd)


_FORBIDDEN_WORKER_HOMES: Final[frozenset[str]] = frozenset({"/", "/root", "/var/root"})


def _resolve_safe_worker_home(pw_dir: str, *, uid: int, gid: int) -> str:
    """Return `pw_dir` only when it is a non-symlink directory with `rwx` for `(uid, gid)`."""
    norm = pw_dir.rstrip("/") or "/" if pw_dir else ""
    if not norm or norm in _FORBIDDEN_WORKER_HOMES:
        return "/tmp"
    try:
        st_res = os.lstat(norm)
    except OSError:
        return "/tmp"
    if not stat.S_ISDIR(st_res.st_mode):
        return "/tmp"
    if st_res.st_uid == uid:
        can_rwx = (st_res.st_mode & 0o700) == 0o700
    elif st_res.st_gid == gid:
        can_rwx = (st_res.st_mode & 0o070) == 0o070
    else:
        can_rwx = (st_res.st_mode & 0o007) == 0o007
    return norm if can_rwx else "/tmp"


def _resolve_worker_identity(worker_user: str) -> tuple[int, int, str, str]:
    spec = validate_oci_user(worker_user.strip())
    user_part, sep, group_part = spec.partition(":")
    try:
        pw = pwd.getpwuid(int(user_part)) if user_part.isdigit() else pwd.getpwnam(user_part)
    except KeyError as exc:
        raise ValidationError("invalid_worker_user", f"Unknown worker user: {user_part!r}") from exc
    if pw.pw_uid == 0:
        raise ForbiddenError("worker_user_root_forbidden", "worker_user must be non-root.")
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
    home_dir = _resolve_safe_worker_home(pw.pw_dir, uid=pw.pw_uid, gid=gid)
    return pw.pw_uid, gid, pw.pw_name, home_dir


class ContainerSandboxProvider:
    """Parallel-safe in-container non-prod sandbox dropping to unprivileged `--worker-user`."""

    def __init__(
        self,
        *,
        company_dir: pathlib.Path,
        worker_user: str,
        is_production: bool,
    ) -> None:
        """Fail closed in `ENV=production` and resolve non-root worker UID/GID."""
        if is_production:
            raise ForbiddenError(
                "container_sandbox_forbidden_in_production",
                "ContainerSandboxProvider is forbidden in ENV=production; use OciSandboxProvider.",
            )
        self._company_dir = company_dir.resolve()
        self._uid, self._gid, self._username, self._home_dir = _resolve_worker_identity(worker_user)
        self._lock = threading.RLock()
        self._active_pids: set[int] = set()
        self._active_agent_homes: dict[pathlib.Path, int] = {}

    def _lock_idle_agent_home(self, agent_home: pathlib.Path) -> None:
        if os.geteuid() != 0:
            return
        parent = agent_home.parent
        agents_root = (self._company_dir / "sandboxes" / "agents").resolve()
        if parent.parent != agents_root:
            return
        try:
            fd = os.open(str(parent), DIR_NOFOLLOW_FLAGS)
        except OSError:
            return
        try:
            os.fchown(fd, 0, 0)
            os.fchmod(fd, 0o700)
        except OSError:
            pass
        finally:
            os.close(fd)

    def resolve_guest_paths(
        self,
        *,
        host_work_dir: pathlib.Path,
        company_clone_dir: pathlib.Path | None = None,
        staged_config_dir: pathlib.Path | None = None,
        responses_dir: pathlib.Path | None = None,
        agent_home_dir: pathlib.Path | None = None,
    ) -> GuestPaths:
        """In-container sandbox shares container filesystem paths directly."""
        return GuestPaths(
            work_dir=str(host_work_dir.resolve()),
            company_dir=str(company_clone_dir.resolve()) if company_clone_dir else None,
            config_dir=str(staged_config_dir.resolve()) if staged_config_dir else None,
            responses_dir=str(responses_dir.resolve()) if responses_dir else None,
            agent_home_dir=str(agent_home_dir.resolve()) if agent_home_dir else None,
            tmp_dir="/tmp",
        )

    def _prepare_agent_home_locked(self, agent_home_resolved: pathlib.Path | None) -> None:
        if agent_home_resolved is None or not agent_home_resolved.is_dir():
            return
        with self._lock:
            if self._active_agent_homes.get(agent_home_resolved, 0) <= 0:
                return
            _harden_clones_run_parent(self._company_dir, agent_home_resolved)
            st_home = os.lstat(agent_home_resolved)
            if st_home.st_uid != self._uid or st_home.st_gid != self._gid:
                prepare_tree_nofollow(
                    agent_home_resolved, uid=self._uid, gid=self._gid, writable=True
                )

    def _prepare_container_dirs(
        self,
        *,
        work_resolved: pathlib.Path,
        writable: bool,
        company_resolved: pathlib.Path | None,
        company_clone_writable: bool,
        agent_home_resolved: pathlib.Path | None,
        safe_ro: Sequence[pathlib.Path],
        safe_rw: Sequence[pathlib.Path],
    ) -> None:
        if os.geteuid() != 0:
            return
        if work_resolved.is_relative_to(self._company_dir):
            _harden_clones_run_parent(self._company_dir, work_resolved)
            prepare_tree_nofollow(work_resolved, uid=self._uid, gid=self._gid, writable=writable)
        elif writable:
            assert_worker_dir_writable(work_resolved, uid=self._uid, gid=self._gid)
        if company_resolved is not None:
            _harden_clones_run_parent(self._company_dir, company_resolved)
            prepare_tree_nofollow(
                company_resolved,
                uid=self._uid,
                gid=self._gid,
                writable=company_clone_writable,
            )
        self._prepare_agent_home_locked(agent_home_resolved)
        for mounts, is_rw in ((safe_ro, False), (safe_rw, True)):
            for hp in mounts:
                if hp.is_dir():
                    _harden_clones_run_parent(self._company_dir, hp)
                    prepare_tree_nofollow(hp, uid=self._uid, gid=self._gid, writable=is_rw)

    async def spawn_worker(self, spec: SandboxLaunchSpec) -> SandboxProcess:
        """Spawn a parallel-safe unprivileged worker process without global concurrency=1 lock."""
        cmd = clean_argv(spec.command)
        _harden_company_dir_for_worker(self._company_dir)
        work_resolved = assert_safe_sandbox_path(self._company_dir, spec.work_dir)
        company_resolved = (
            assert_safe_sandbox_path(self._company_dir, spec.company_clone_dir)
            if spec.company_clone_dir is not None
            else None
        )
        safe_ro = tuple(
            assert_safe_sandbox_path(self._company_dir, p) for p, _ in spec.extra_ro_mounts
        )
        safe_rw = tuple(
            assert_safe_sandbox_path(self._company_dir, p) for p, _ in spec.extra_rw_mounts
        )
        agent_home_resolved = (
            assert_safe_sandbox_path(self._company_dir, spec.agent_home_dir)
            if spec.agent_home_dir is not None
            else None
        )
        if agent_home_resolved is not None:
            with self._lock:
                self._active_agent_homes[agent_home_resolved] = (
                    self._active_agent_homes.get(agent_home_resolved, 0) + 1
                )

        def _release_agent_home() -> None:
            if agent_home_resolved is None:
                return
            with self._lock:
                rem = self._active_agent_homes.get(agent_home_resolved, 0) - 1
                if rem > 0:
                    self._active_agent_homes[agent_home_resolved] = rem
                    return
                self._active_agent_homes.pop(agent_home_resolved, None)
                self._lock_idle_agent_home(agent_home_resolved)

        try:
            await asyncio.to_thread(
                self._prepare_container_dirs,
                work_resolved=work_resolved,
                writable=spec.writable,
                company_resolved=company_resolved,
                company_clone_writable=spec.company_clone_writable,
                agent_home_resolved=agent_home_resolved,
                safe_ro=safe_ro,
                safe_rw=safe_rw,
            )
            env = build_clean_host_env(dict(spec.env))
            env["USER"] = self._username
            env.setdefault(
                "HOME",
                str(agent_home_resolved) if agent_home_resolved is not None else self._home_dir,
            )
            env.update(build_proxy_env_vars(spec.web_proxy_url, spec.no_proxy))
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=str(work_resolved),
                env=env,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
                user=self._uid,
                group=self._gid,
                extra_groups=[],
            )
        except BaseException:
            _release_agent_home()
            raise
        with self._lock:
            self._active_pids.add(proc.pid)

        def _unregister() -> None:
            with self._lock:
                self._active_pids.discard(proc.pid)
            _release_agent_home()

        return SubprocessSandboxProcess(
            sandbox_id=f"ctr-{spec.run_id[-12:]}",
            proc=proc,
            on_cleanup=_unregister,
        )

    async def run_airgapped_command(
        self,
        *,
        work_dir: pathlib.Path,
        command: Sequence[str],
        timeout_seconds: int,
        env: Mapping[str, str] | None = None,
    ) -> SandboxCommandResult:
        """Execute a bounded check command as the unprivileged worker UID/GID."""
        _harden_company_dir_for_worker(self._company_dir)
        resolved = assert_safe_sandbox_path(self._company_dir, work_dir)
        if os.geteuid() == 0:
            prepare_tree_nofollow(resolved, uid=self._uid, gid=self._gid, writable=True)
        run_env = build_clean_host_env(env)
        run_env["USER"] = self._username
        run_env.setdefault("HOME", self._home_dir)
        return await exec_bounded_command(
            clean_argv(command),
            cwd=resolved,
            env=run_env,
            timeout_seconds=timeout_seconds,
            user=self._uid,
            group=self._gid,
        )

    async def verify_network(self, internal_network: str) -> None:
        """No-op for outer-container-isolated non-prod runtime."""
        _ = internal_network

    async def provision_sandbox(self, sandbox_key: str) -> None:
        """No-op for in-container non-prod sandbox (workspace dir managed by `CompanyRuntime`)."""
        _ = sandbox_key

    async def hibernate_sandbox(self, sandbox_key: str) -> None:
        """Lock hibernated `<company_dir>/sandboxes/<sandbox_key>` to `0:0 0700` against peers."""
        if (
            os.geteuid() != 0
            or not sandbox_key
            or sandbox_key in {".", ".."}
            or "/" in sandbox_key
            or "\\" in sandbox_key
        ):
            return
        sb_dir = self._company_dir / "sandboxes" / sandbox_key
        try:
            fd = os.open(str(sb_dir), DIR_NOFOLLOW_FLAGS)
        except OSError:
            return
        try:
            os.fchown(fd, 0, 0)
            os.fchmod(fd, 0o700)
        except OSError:
            pass
        finally:
            os.close(fd)

    async def destroy_sandbox(self, sandbox_key: str) -> None:
        """No-op for in-container non-prod sandbox (workspace dir purged by `CompanyRuntime`)."""
        _ = sandbox_key

    async def reap_orphans(self) -> int:
        """Terminate tracked worker process groups and lock idle `sandboxes/agents/*` dirs."""
        with self._lock:
            pids = tuple(self._active_pids)
            self._active_pids.clear()
            active_homes = set(self._active_agent_homes.keys())
            agents_root = self._company_dir / "sandboxes" / "agents"
            if os.geteuid() == 0 and agents_root.is_dir() and not agents_root.is_symlink():
                for child in list(agents_root.iterdir()):
                    if child.is_dir() and not child.is_symlink():
                        home_path = (child / "home").resolve()
                        if home_path not in active_homes:
                            self._lock_idle_agent_home(home_path)
        reaped = 0
        for pid in pids:
            with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                os.killpg(pid, signal.SIGKILL)
                reaped += 1
        return reaped
