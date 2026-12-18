"""Production hardened non-root OCI `SandboxProvider` (`--internal` / `--network=none`)."""

from __future__ import annotations

import asyncio
import contextlib
import os
import pathlib
import shutil
import tempfile
import uuid
from typing import TYPE_CHECKING, Final

from sourdough.domain.errors import ForbiddenError, InvariantError, ValidationError
from sourdough.domain.types import GuestPaths, SandboxCommandResult, SandboxLaunchSpec
from sourdough.platform.host_files import assert_safe_sandbox_path, assert_worker_dir_writable
from sourdough.platform.sandbox.env_policy import (
    SubprocessSandboxProcess,
    build_docker_client_env,
    build_proxy_env_vars,
    clean_argv,
    exec_bounded_command,
    parse_numeric_uid_gid,
    prepare_tree_nofollow,
    run_control_cmd,
    validate_extra_env,
    validate_mount_pair,
    validate_oci_flag,
    validate_oci_network,
    validate_oci_token,
    validate_oci_user,
)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from sourdough.domain.ports import SandboxProcess

DEFAULT_OCI_IMAGE: Final[str] = "sourdough-agent:local"
_FALLBACK_OCI_USER: Final[str] = "65532:65532"


def _default_oci_user() -> str:
    uid, gid = os.getuid(), os.getgid()
    return f"{uid}:{gid}" if (uid > 0 and gid > 0) else _FALLBACK_OCI_USER


def _build_mount(host_path: pathlib.Path, target: str, *, writable: bool) -> str:
    src, dst = validate_mount_pair(host_path, target)
    return f"type=bind,source={src},target={dst}" + ("" if writable else ",readonly")


class OciSandboxProvider:
    """Hardened non-root OCI container `SandboxProvider` (Docker / Podman / gVisor `runsc`)."""

    def __init__(
        self,
        *,
        company_id: str,
        company_dir: pathlib.Path | None = None,
        image: str = DEFAULT_OCI_IMAGE,
        docker_bin: str = "docker",
        runtime: str | None = None,
        user: str | None = None,
        memory_limit: str = "4g",
        cpu_limit: str = "4",
        pids_limit: int = 1024,
    ) -> None:
        """Validate OCI runtime, limits, non-root user, and optional OCI runtime (e.g. `runsc`)."""
        resolved_bin = shutil.which(docker_bin)
        if not resolved_bin:
            raise InvariantError("oci_runtime_missing", f"OCI runtime '{docker_bin}' not found.")
        if not (1 <= pids_limit <= 4096):
            raise ValidationError("invalid_oci_arg", "pids_limit must be in 1..4096.")
        self._company_id = validate_oci_token(company_id, "company_id")
        self._company_dir = company_dir.resolve() if company_dir is not None else None
        self._image = validate_oci_flag(image, "image")
        self._runtime = validate_oci_token(runtime, "runtime") if runtime else None
        self._user = validate_oci_user(user if user is not None else _default_oci_user())
        self._docker_bin = resolved_bin
        self._memory_limit = validate_oci_flag(memory_limit, "memory_limit")
        self._cpu_limit = validate_oci_flag(cpu_limit, "cpu_limit")
        self._pids_limit = pids_limit

    def resolve_guest_paths(
        self,
        *,
        host_work_dir: pathlib.Path,
        company_clone_dir: pathlib.Path | None = None,
        staged_config_dir: pathlib.Path | None = None,
        responses_dir: pathlib.Path | None = None,
        agent_home_dir: pathlib.Path | None = None,
    ) -> GuestPaths:
        """Map host clone and config paths to container mount targets."""
        _ = host_work_dir
        return GuestPaths(
            work_dir="/workspace",
            company_dir="/company" if company_clone_dir is not None else None,
            config_dir="/run/sourdough" if staged_config_dir is not None else None,
            responses_dir="/run/sourdough-responses" if responses_dir is not None else None,
            agent_home_dir="/home/agent" if agent_home_dir is not None else None,
            tmp_dir="/tmp",
        )

    def _safe_path(self, path: pathlib.Path) -> pathlib.Path:
        if self._company_dir is not None:
            return assert_safe_sandbox_path(self._company_dir, path)
        return path.resolve()

    def build_run_argv(
        self,
        *,
        container_name: str,
        work_dir: pathlib.Path,
        command: Sequence[str],
        writable: bool,
        network: str,
        env: Mapping[str, str] | None = None,
        company_clone_dir: pathlib.Path | None = None,
        company_clone_writable: bool = False,
        extra_ro_mounts: Sequence[tuple[pathlib.Path, str]] = (),
        extra_rw_mounts: Sequence[tuple[pathlib.Path, str]] = (),
        agent_home_dir: pathlib.Path | None = None,
        env_file: pathlib.Path | None = None,
        work_id: str | None = None,
    ) -> list[str]:
        """Construct hardened non-root OCI `docker run` argv with key-only `-e` env forwarding."""
        cmd = clean_argv(command)
        cname = validate_oci_token(container_name, "container_name")
        net = validate_oci_network(network)
        work_dir = self._safe_path(work_dir)
        company_clone_dir = self._safe_path(company_clone_dir) if company_clone_dir else None
        agent_home_safe = self._safe_path(agent_home_dir) if agent_home_dir else None
        extra_ro_mounts = tuple((self._safe_path(src), dst) for src, dst in extra_ro_mounts)
        extra_rw_mounts = tuple((self._safe_path(src), dst) for src, dst in extra_rw_mounts)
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
            "--shm-size=256m",
            "--tmpfs",
            "/tmp:rw,nosuid,nodev,size=1g",
            "--label",
            "sourdough.managed=1",
            "--label",
            f"sourdough.company={self._company_id}",
            "--mount",
            _build_mount(work_dir, "/workspace", writable=writable),
            "-w",
            "/workspace",
        ]
        if self._runtime:
            argv.extend(["--runtime", self._runtime])
        if work_id:
            argv.extend(["--label", f"sourdough.work={validate_oci_token(work_id, 'work_id')}"])
        if company_clone_dir is not None:
            argv.extend(
                [
                    "--mount",
                    _build_mount(company_clone_dir, "/company", writable=company_clone_writable),
                ]
            )
        if agent_home_safe is not None:
            argv.extend(["--mount", _build_mount(agent_home_safe, "/home/agent", writable=True)])
        for src, dst in extra_ro_mounts:
            argv.extend(["--mount", _build_mount(src, dst, writable=False)])
        for src, dst in extra_rw_mounts:
            argv.extend(["--mount", _build_mount(src, dst, writable=True)])
        if env_file is not None:
            safe_ef = self._safe_path(env_file)
            ef_str = str(safe_ef)
            if (
                not ef_str
                or ef_str.startswith("-")
                or any(c in ef_str for c in ("\x00", "\r", "\n"))
            ):
                raise ValidationError("invalid_oci_arg", f"Invalid OCI env_file: {ef_str!r}")
            argv.extend(["--env-file", ef_str])
        for key in validate_extra_env(env, strict_oci=True):
            argv.extend(["-e", key])
        return [*argv, self._image, *cmd]

    def _prepare_oci_mounts(
        self,
        *,
        work_dir: pathlib.Path,
        writable: bool,
        company_dir_mount: pathlib.Path | None,
        company_clone_writable: bool,
        agent_home_mount: pathlib.Path | None,
        extra_ro: Sequence[tuple[pathlib.Path, str]],
        extra_rw: Sequence[tuple[pathlib.Path, str]],
    ) -> None:
        if os.geteuid() != 0 or (uid_gid := parse_numeric_uid_gid(self._user)) is None:
            return
        uid, gid = uid_gid
        if self._company_dir is None or work_dir.is_relative_to(self._company_dir):
            prepare_tree_nofollow(work_dir, uid=uid, gid=gid, writable=writable)
        elif writable:
            assert_worker_dir_writable(work_dir, uid=uid, gid=gid)
        if company_dir_mount is not None:
            prepare_tree_nofollow(
                company_dir_mount, uid=uid, gid=gid, writable=company_clone_writable
            )
        if agent_home_mount is not None:
            st_home = os.lstat(agent_home_mount)
            if st_home.st_uid != uid or st_home.st_gid != gid:
                prepare_tree_nofollow(agent_home_mount, uid=uid, gid=gid, writable=True)
        for mounts, is_rw in ((extra_ro, False), (extra_rw, True)):
            for hp, _ in mounts:
                if hp.is_dir():
                    prepare_tree_nofollow(hp, uid=uid, gid=gid, writable=is_rw)

    def _write_server_env_file(
        self, *, has_agent_home: bool, web_proxy_url: str | None, no_proxy: str | None
    ) -> pathlib.Path | None:
        server_env = build_proxy_env_vars(web_proxy_url, no_proxy)
        if has_agent_home:
            server_env["HOME"] = "/home/agent"
        if not server_env:
            return None
        tmp_dir: str | None = None
        if self._company_dir is not None:
            clones_dir = self._company_dir / "clones"
            clones_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            tmp_dir = str(clones_dir)
        fd, raw_path = tempfile.mkstemp(prefix="sd-env-", dir=tmp_dir)
        env_file_path = pathlib.Path(raw_path)
        fd_owned = True
        try:
            os.fchmod(fd, 0o600)
            fd_owned = False
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write("\n".join(f"{k}={v}" for k, v in server_env.items()) + "\n")
        except BaseException:
            if fd_owned:
                with contextlib.suppress(OSError):
                    os.close(fd)
            with contextlib.suppress(OSError):
                env_file_path.unlink()
            raise
        return env_file_path

    async def spawn_worker(self, spec: SandboxLaunchSpec) -> SandboxProcess:
        """Spawn a hardened OCI container running the worker harness."""
        work_dir = self._safe_path(spec.work_dir)
        company_dir_mount = (
            self._safe_path(spec.company_clone_dir) if spec.company_clone_dir is not None else None
        )
        agent_home_mount = (
            self._safe_path(spec.agent_home_dir) if spec.agent_home_dir is not None else None
        )
        extra_ro = tuple((self._safe_path(src), dst) for src, dst in spec.extra_ro_mounts)
        extra_rw = tuple((self._safe_path(src), dst) for src, dst in spec.extra_rw_mounts)
        await asyncio.to_thread(
            self._prepare_oci_mounts,
            work_dir=work_dir,
            writable=spec.writable,
            company_dir_mount=company_dir_mount,
            company_clone_writable=spec.company_clone_writable,
            agent_home_mount=agent_home_mount,
            extra_ro=extra_ro,
            extra_rw=extra_rw,
        )
        cname = f"sd-wrk-{spec.run_id[-12:]}"
        env_map = dict(spec.env)
        env_file_path = self._write_server_env_file(
            has_agent_home=agent_home_mount is not None,
            web_proxy_url=spec.web_proxy_url,
            no_proxy=spec.no_proxy,
        )

        def _cleanup_env_file() -> None:
            if env_file_path is not None:
                with contextlib.suppress(OSError):
                    env_file_path.unlink()

        try:
            argv = self.build_run_argv(
                container_name=cname,
                work_dir=work_dir,
                command=spec.command,
                writable=spec.writable,
                network=spec.internal_network,
                env=env_map,
                company_clone_dir=company_dir_mount,
                company_clone_writable=spec.company_clone_writable,
                extra_ro_mounts=extra_ro,
                extra_rw_mounts=extra_rw,
                agent_home_dir=agent_home_mount,
                env_file=env_file_path,
                work_id=spec.work_id,
            )
            client_env = build_docker_client_env(env_map)
            proc = await asyncio.create_subprocess_exec(
                *argv,
                env=client_env,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
        except BaseException:
            _cleanup_env_file()
            raise
        return SubprocessSandboxProcess(
            sandbox_id=cname,
            proc=proc,
            on_kill_cmd=(self._docker_bin, "kill", "--", cname),
            kill_env=build_docker_client_env(),
            on_cleanup=_cleanup_env_file,
        )

    async def run_airgapped_command(
        self,
        *,
        work_dir: pathlib.Path,
        command: Sequence[str],
        timeout_seconds: int,
        env: Mapping[str, str] | None = None,
    ) -> SandboxCommandResult:
        """Execute a trigger precheck inside an unconditionally `--network=none` container."""
        safe_work_dir = self._safe_path(work_dir)
        if os.geteuid() == 0 and (uid_gid := parse_numeric_uid_gid(self._user)) is not None:
            uid, gid = uid_gid
            prepare_tree_nofollow(safe_work_dir, uid=uid, gid=gid, writable=True)
        cname = f"sd-chk-{uuid.uuid4().hex[:12]}"
        argv = self.build_run_argv(
            container_name=cname,
            work_dir=safe_work_dir,
            command=command,
            writable=True,
            network="none",
            env=env,
        )
        return await exec_bounded_command(
            argv,
            cwd=safe_work_dir,
            env=build_docker_client_env(env),
            timeout_seconds=timeout_seconds,
            on_timeout_kill=(self._docker_bin, "kill", "--", cname),
            kill_env=build_docker_client_env(),
        )

    async def verify_network(self, internal_network: str) -> None:
        """Fail-closed verify that a non-`none` OCI network is marked `--internal`."""
        net = validate_oci_network(internal_network)
        if net == "none":
            return
        rc, out_b, err_b = await run_control_cmd(
            (self._docker_bin, "network", "inspect", "--format", "{{.Internal}}", "--", net),
            timeout=10.0,
            env=build_docker_client_env(),
        )
        if rc != 0:
            detail = (err_b or out_b).decode("utf-8", errors="replace").strip()[:200]
            raise InvariantError("oci_network_inspect_failed", f"inspect {net!r} failed: {detail}")
        if out_b.decode("utf-8", errors="replace").strip().lower() != "true":
            raise ForbiddenError("oci_network_not_internal", f"Network {net!r} is not --internal.")

    async def provision_sandbox(self, sandbox_key: str) -> None:
        """Validate `sandbox_key` for work-scoped OCI execution (bind-mounted storage)."""
        validate_oci_token(sandbox_key, "sandbox_key")

    async def hibernate_sandbox(self, sandbox_key: str) -> None:
        """Stop any running containers for `sandbox_key` to `$0` while keeping host volume state."""
        await self._rm_containers_for_work(sandbox_key)

    async def destroy_sandbox(self, sandbox_key: str) -> None:
        """Force-remove any OCI containers labelled for `sandbox_key`."""
        await self._rm_containers_for_work(sandbox_key)

    async def _rm_containers_for_work(self, sandbox_key: str) -> None:
        safe_key = validate_oci_token(sandbox_key, "sandbox_key")
        rc, out_b, _ = await run_control_cmd(
            (
                self._docker_bin,
                "ps",
                "-aq",
                "--filter",
                "label=sourdough.managed=1",
                "--filter",
                f"label=sourdough.company={self._company_id}",
                "--filter",
                f"label=sourdough.work={safe_key}",
            ),
            timeout=10.0,
            env=build_docker_client_env(),
        )
        if rc != 0:
            return
        ids = [
            line.strip() for line in out_b.decode("utf-8", errors="replace").splitlines() if line
        ]
        if ids:
            await run_control_cmd(
                (self._docker_bin, "rm", "-f", "--", *ids),
                timeout=20.0,
                env=build_docker_client_env(),
            )

    async def reap_orphans(self) -> int:
        """Kill and remove orphaned containers labelled for this company on startup recovery."""
        rc, out_b, _ = await run_control_cmd(
            (
                self._docker_bin,
                "ps",
                "-aq",
                "--filter",
                "label=sourdough.managed=1",
                "--filter",
                f"label=sourdough.company={self._company_id}",
            ),
            timeout=10.0,
            env=build_docker_client_env(),
        )
        if rc != 0:
            return 0
        ids = [
            line.strip() for line in out_b.decode("utf-8", errors="replace").splitlines() if line
        ]
        if not ids:
            return 0
        await run_control_cmd(
            (self._docker_bin, "rm", "-f", "--", *ids),
            timeout=20.0,
            env=build_docker_client_env(),
        )
        return len(ids)
