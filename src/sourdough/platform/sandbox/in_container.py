"""Non-production parallel in-container `SandboxProvider` using unprivileged `--worker-user`."""

from __future__ import annotations

import asyncio
import contextlib
import grp
import os
import pwd
import signal
import threading
from typing import TYPE_CHECKING

from sourdough.domain.errors import ForbiddenError, ValidationError
from sourdough.domain.types import GuestPaths, SandboxCommandResult, SandboxLaunchSpec
from sourdough.platform.sandbox.env_policy import (
    SubprocessSandboxProcess,
    build_clean_host_env,
    clean_argv,
    exec_bounded_command,
    validate_oci_user,
)

if TYPE_CHECKING:
    import pathlib
    from collections.abc import Mapping, Sequence

    from sourdough.domain.ports import SandboxProcess


def _resolve_worker_identity(worker_user: str) -> tuple[int, int, str]:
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
    return pw.pw_uid, gid, pw.pw_name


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
        self._uid, self._gid, self._username = _resolve_worker_identity(worker_user)
        self._lock = threading.RLock()
        self._active_pids: set[int] = set()

    def resolve_guest_paths(
        self,
        *,
        host_work_dir: pathlib.Path,
        company_clone_dir: pathlib.Path | None = None,
        staged_config_dir: pathlib.Path | None = None,
    ) -> GuestPaths:
        """In-container sandbox shares container filesystem paths directly."""
        return GuestPaths(
            work_dir=str(host_work_dir.resolve()),
            company_dir=str(company_clone_dir.resolve()) if company_clone_dir else None,
            config_dir=str(staged_config_dir.resolve()) if staged_config_dir else None,
            tmp_dir="/tmp",
        )

    async def spawn_worker(self, spec: SandboxLaunchSpec) -> SandboxProcess:
        """Spawn a parallel-safe unprivileged worker process without global concurrency=1 lock."""
        cmd = clean_argv(spec.command)
        env = build_clean_host_env(dict(spec.env))
        env["USER"] = self._username
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(spec.work_dir.resolve()),
            env=env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
            user=self._uid,
            group=self._gid,
            extra_groups=[],
        )
        with self._lock:
            self._active_pids.add(proc.pid)

        def _unregister() -> None:
            with self._lock:
                self._active_pids.discard(proc.pid)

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
        return await exec_bounded_command(
            clean_argv(command),
            cwd=work_dir.resolve(),
            env=build_clean_host_env(env),
            timeout_seconds=timeout_seconds,
            user=self._uid,
            group=self._gid,
        )

    async def verify_network(self, internal_network: str) -> None:
        """No-op for outer-container-isolated non-prod runtime."""
        _ = internal_network

    async def reap_orphans(self) -> int:
        """Terminate any tracked active worker process groups."""
        with self._lock:
            pids = tuple(self._active_pids)
            self._active_pids.clear()
        reaped = 0
        for pid in pids:
            with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                os.killpg(pid, signal.SIGKILL)
                reaped += 1
        return reaped
