"""Optional macOS `Apple container` CLI MicroVM `SandboxProvider` adapter."""

from __future__ import annotations

import asyncio
import os
import pathlib
import shutil
import tempfile
import uuid
from typing import TYPE_CHECKING

from sourdough.domain.errors import ForbiddenError, InvariantError
from sourdough.domain.types import GuestPaths, SandboxCommandResult, SandboxLaunchSpec
from sourdough.platform.host_files import atomic_write_bytes
from sourdough.platform.sandbox.env_policy import (
    SubprocessSandboxProcess,
    build_clean_host_env,
    clean_argv,
    exec_bounded_command,
    validate_extra_env,
    validate_mount_pair,
    validate_oci_flag,
    validate_oci_network,
    validate_oci_token,
)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from sourdough.domain.ports import SandboxProcess


def _build_volume_arg(host_path: pathlib.Path, target: str, *, writable: bool) -> str:
    src, dst = validate_mount_pair(host_path, target)
    return f"{src}:{dst}" + ("" if writable else ":ro")


def _write_env_file(env: Mapping[str, str] | None) -> pathlib.Path | None:
    validated = validate_extra_env(env, strict_oci=True)
    if not validated:
        return None
    fd, tmp_name = tempfile.mkstemp(prefix="sd-vm-env-")
    os.close(fd)
    env_path = pathlib.Path(tmp_name)
    body = "".join(f"{k}={v}\n" for k, v in validated.items()).encode("utf-8")
    atomic_write_bytes(env_path, body, mode=0o600)
    return env_path


class AppleContainerSandboxProvider:
    """Per-container hardware MicroVM sandbox using the macOS `container` CLI."""

    def __init__(
        self,
        *,
        company_id: str,
        image: str = "sourdough-agent:local",
        container_bin: str = "container",
        cpus: int = 2,
        memory: str = "1G",
        is_production: bool = False,
    ) -> None:
        """Verify macOS `container` CLI availability and validate VM resource bounds."""
        if is_production:
            raise ForbiddenError(
                "apple_sandbox_forbidden_in_production",
                "AppleContainerSandboxProvider is forbidden when ENV=production; "
                "use OciSandboxProvider.",
            )
        resolved = shutil.which(container_bin)
        if not resolved:
            raise InvariantError(
                "apple_container_missing",
                f"macOS '{container_bin}' CLI not found on PATH.",
            )
        self._bin = resolved
        self._company_id = validate_oci_token(company_id, "company_id")
        self._image = validate_oci_flag(image, "image")
        self._cpus = max(1, cpus)
        self._memory = validate_oci_flag(memory, "memory")

    def resolve_guest_paths(
        self,
        *,
        host_work_dir: pathlib.Path,
        company_clone_dir: pathlib.Path | None = None,
        staged_config_dir: pathlib.Path | None = None,
    ) -> GuestPaths:
        """Map host clone and config paths to MicroVM guest paths."""
        _ = host_work_dir
        return GuestPaths(
            work_dir="/workspace",
            company_dir="/company" if company_clone_dir is not None else None,
            config_dir="/run/sourdough" if staged_config_dir is not None else None,
            tmp_dir="/tmp",
        )

    def _build_argv(
        self,
        *,
        name: str,
        work_dir: pathlib.Path,
        command: Sequence[str],
        writable: bool,
        network: str,
        env_file: pathlib.Path | None = None,
        company_clone_dir: pathlib.Path | None = None,
        company_clone_writable: bool = False,
        extra_ro_mounts: Sequence[tuple[pathlib.Path, str]] = (),
        extra_rw_mounts: Sequence[tuple[pathlib.Path, str]] = (),
    ) -> list[str]:
        cmd = clean_argv(command)
        cname = validate_oci_token(name, "container_name")
        net = validate_oci_network(network)
        argv = [
            self._bin,
            "run",
            "--rm",
            "-i",
            "--name",
            cname,
            "--cpus",
            str(self._cpus),
            "--memory",
            self._memory,
            "--network",
            net,
            "--volume",
            _build_volume_arg(work_dir, "/workspace", writable=writable),
            "--workdir",
            "/workspace",
        ]
        if company_clone_dir is not None:
            argv.extend(
                [
                    "--volume",
                    _build_volume_arg(
                        company_clone_dir, "/company", writable=company_clone_writable
                    ),
                ]
            )
        for src, dst in extra_ro_mounts:
            argv.extend(["--volume", _build_volume_arg(src, dst, writable=False)])
        for src, dst in extra_rw_mounts:
            argv.extend(["--volume", _build_volume_arg(src, dst, writable=True)])
        if env_file is not None:
            argv.extend(["--env-file", str(env_file)])
        return [*argv, self._image, *cmd]

    async def spawn_worker(self, spec: SandboxLaunchSpec) -> SandboxProcess:
        """Spawn a per-run Apple MicroVM container without exposing secret values in `argv`."""
        cname = f"sd-vm-{spec.run_id[-12:]}"
        env_file = _write_env_file(dict(spec.env))
        try:
            argv = self._build_argv(
                name=cname,
                work_dir=spec.work_dir,
                command=spec.command,
                writable=spec.writable,
                network=spec.internal_network,
                env_file=env_file,
                company_clone_dir=spec.company_clone_dir,
                company_clone_writable=spec.company_clone_writable,
                extra_ro_mounts=spec.extra_ro_mounts,
                extra_rw_mounts=spec.extra_rw_mounts,
            )
            proc = await asyncio.create_subprocess_exec(
                *argv,
                env=build_clean_host_env(),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
        except BaseException:
            if env_file is not None:
                env_file.unlink(missing_ok=True)
            raise

        def _cleanup() -> None:
            if env_file is not None:
                env_file.unlink(missing_ok=True)

        return SubprocessSandboxProcess(
            sandbox_id=cname,
            proc=proc,
            on_kill_cmd=(self._bin, "stop", cname),
            kill_env=build_clean_host_env(),
            on_cleanup=_cleanup,
        )

    async def run_airgapped_command(
        self,
        *,
        work_dir: pathlib.Path,
        command: Sequence[str],
        timeout_seconds: int,
        env: Mapping[str, str] | None = None,
    ) -> SandboxCommandResult:
        """Execute one air-gapped check command inside a `--network none` MicroVM."""
        cname = f"sd-vmchk-{uuid.uuid4().hex[:10]}"
        env_file = _write_env_file(env)
        try:
            argv = self._build_argv(
                name=cname,
                work_dir=work_dir,
                command=command,
                writable=True,
                network="none",
                env_file=env_file,
            )
            return await exec_bounded_command(
                argv,
                cwd=work_dir.resolve(),
                env=build_clean_host_env(),
                timeout_seconds=timeout_seconds,
                on_timeout_kill=(self._bin, "stop", cname),
                kill_env=build_clean_host_env(),
            )
        finally:
            if env_file is not None:
                env_file.unlink(missing_ok=True)

    async def verify_network(self, internal_network: str) -> None:
        """Validate requested Apple container network name via strict OCI network policy."""
        validate_oci_network(internal_network)

    async def reap_orphans(self) -> int:
        """Return 0 (per-run MicroVMs use `--rm` and `stop` on kill)."""
        return 0
