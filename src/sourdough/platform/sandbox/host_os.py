"""Local-dev OS `SandboxProvider` (`sandbox-exec` / `bwrap`); hard-rejected in production."""

from __future__ import annotations

import asyncio
import pathlib
import shutil
import sys
from typing import TYPE_CHECKING, Final

from sourdough.domain.errors import ForbiddenError, InvariantError, ValidationError
from sourdough.domain.types import GuestPaths, SandboxCommandResult, SandboxLaunchSpec
from sourdough.platform.host_files import assert_safe_sandbox_path
from sourdough.platform.sandbox.env_policy import (
    SubprocessSandboxProcess,
    build_clean_host_env,
    build_proxy_env_vars,
    clean_argv,
    exec_bounded_command,
)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from sourdough.domain.ports import SandboxProcess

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


def _escape_sbpl_path(path: pathlib.Path) -> str:
    resolved = str(path.resolve())
    if any(c in resolved for c in ("\x00", "\r", "\n")):
        raise ValidationError("invalid_path", "Control chars forbidden in sandbox path.")
    return resolved.replace("\\", "\\\\").replace('"', '\\"')


def _ancestor_literals(company_dir: pathlib.Path, target_dir: pathlib.Path) -> list[str]:
    c_res, t_res = company_dir.resolve(), target_dir.resolve()
    if not t_res.is_relative_to(c_res):
        return []
    out: list[str] = []
    cur = t_res.parent
    while cur != c_res and cur.is_relative_to(c_res):
        out.append(_escape_sbpl_path(cur))
        cur = cur.parent
    out.append(_escape_sbpl_path(c_res))
    return out


def _sensitive_home_paths(keep_paths: Sequence[pathlib.Path]) -> list[pathlib.Path]:
    try:
        home = pathlib.Path.home().resolve()
    except RuntimeError:
        return []
    keep = tuple(p.resolve() for p in keep_paths)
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
    extra_ro: Sequence[pathlib.Path],
    extra_rw: Sequence[pathlib.Path],
) -> str:
    cdir, adir = _escape_sbpl_path(company_dir), _escape_sbpl_path(allowed_dir)
    lines = [
        "(version 1)",
        "(allow default)",
        "(allow network*)" if allow_network else "(deny network*)",
        "(deny file-write*)",
        '(allow file-write* (subpath "/private/tmp") (subpath "/tmp") (literal "/dev/null"))',
        f'(deny file-read* file-write* process-exec* (subpath "{cdir}"))',
    ]
    keep = (company_dir, allowed_dir, *extra_ro, *extra_rw)
    for cred in _sensitive_home_paths(keep):
        esc = _escape_sbpl_path(cred)
        lines.append(f'(deny file-read* file-write* process-exec* (subpath "{esc}"))')
    ancestors: set[str] = set()
    for path in (allowed_dir, *extra_ro, *extra_rw):
        ancestors.update(_ancestor_literals(company_dir, path))
    if ancestors:
        lit = " ".join(f'(literal "{p}")' for p in sorted(ancestors))
        lines.append(f"(allow file-read-metadata {lit})")
    lines.append(f'(allow file-read* process-exec* (subpath "{adir}"))')
    lines.append(
        f'(allow file-write* (subpath "{adir}"))'
        if writable
        else f'(deny file-write* (subpath "{adir}"))'
    )
    for ro in extra_ro:
        esc = _escape_sbpl_path(ro)
        lines.append(f'(allow file-read* (subpath "{esc}"))')
        lines.append(f'(deny file-write* (subpath "{esc}"))')
    for rw in extra_rw:
        esc = _escape_sbpl_path(rw)
        lines.append(f'(allow file-read* file-write* process-exec* (subpath "{esc}"))')
    return "\n".join(lines) + "\n"


def _validate_non_company_root(company_dir: pathlib.Path, path: pathlib.Path) -> pathlib.Path:
    return assert_safe_sandbox_path(company_dir, path)


class HostOsSandboxProvider:
    """Fail-closed local-dev OS sandbox (`sandbox-exec` on macOS, `bwrap` on Linux)."""

    def __init__(self, *, company_dir: pathlib.Path, is_production: bool) -> None:
        """Fail closed in `ENV=production` or if the OS sandbox binary is unavailable."""
        if is_production:
            raise ForbiddenError(
                "host_sandbox_forbidden_in_production",
                "HostOsSandboxProvider is forbidden when ENV=production; use OciSandboxProvider.",
            )
        self._company_dir = company_dir.resolve()
        if sys.platform == "darwin":
            self._backend, self._bin = "sandbox-exec", "/usr/bin/sandbox-exec"
            if not pathlib.Path(self._bin).is_file():
                raise InvariantError("os_sandbox_missing", "macOS sandbox-exec not found.")
        else:
            found = shutil.which("bwrap")
            if not found:
                raise InvariantError("os_sandbox_missing", "Linux bwrap binary not found.")
            self._backend, self._bin = "bwrap", found

    def resolve_guest_paths(
        self,
        *,
        host_work_dir: pathlib.Path,
        company_clone_dir: pathlib.Path | None = None,
        staged_config_dir: pathlib.Path | None = None,
        responses_dir: pathlib.Path | None = None,
        agent_home_dir: pathlib.Path | None = None,
    ) -> GuestPaths:
        """Host OS sandbox shares host path namespace directly."""
        return GuestPaths(
            work_dir=str(host_work_dir.resolve()),
            company_dir=str(company_clone_dir.resolve()) if company_clone_dir else None,
            config_dir=str(staged_config_dir.resolve()) if staged_config_dir else None,
            responses_dir=str(responses_dir.resolve()) if responses_dir else None,
            agent_home_dir=str(agent_home_dir.resolve()) if agent_home_dir else None,
            tmp_dir="/tmp",
        )

    def _wrap_command(
        self,
        *,
        work_dir: pathlib.Path,
        command: Sequence[str],
        allow_network: bool,
        writable: bool,
        extra_ro: Sequence[pathlib.Path] = (),
        extra_rw: Sequence[pathlib.Path] = (),
    ) -> list[str]:
        cmd = clean_argv(command)
        resolved = _validate_non_company_root(self._company_dir, work_dir)
        safe_ro = tuple(_validate_non_company_root(self._company_dir, p) for p in extra_ro)
        safe_rw = tuple(_validate_non_company_root(self._company_dir, p) for p in extra_rw)
        if self._backend == "sandbox-exec":
            profile = _build_macos_sbpl(
                company_dir=self._company_dir,
                allowed_dir=resolved,
                allow_network=allow_network,
                writable=writable,
                extra_ro=safe_ro,
                extra_rw=safe_rw,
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
            "--chdir",
            str(resolved),
        ]
        keep = (self._company_dir, resolved, *safe_ro, *safe_rw)
        for cred in _sensitive_home_paths(keep):
            if cred.is_dir():
                argv.extend(["--tmpfs", str(cred), "--remount-ro", str(cred)])
        for ro in safe_ro:
            argv.extend(["--ro-bind", str(ro), str(ro)])
        for rw in safe_rw:
            argv.extend(["--bind", str(rw), str(rw)])
        argv.extend(["--remount-ro", str(self._company_dir)])
        if not allow_network:
            argv.append("--unshare-net")
        return [*argv, "--", *cmd]

    async def spawn_worker(self, spec: SandboxLaunchSpec) -> SandboxProcess:
        """Spawn an OS-contained worker process denying `<company_dir>`."""
        extra_ro = [src for src, _ in spec.extra_ro_mounts]
        extra_rw = [src for src, _ in spec.extra_rw_mounts]
        if spec.agent_home_dir is not None:
            extra_rw.append(spec.agent_home_dir)
        if spec.company_clone_dir is not None:
            if spec.company_clone_writable:
                extra_rw.append(spec.company_clone_dir)
            else:
                extra_ro.append(spec.company_clone_dir)
        argv = self._wrap_command(
            work_dir=spec.work_dir,
            command=spec.command,
            allow_network=True,
            writable=spec.writable,
            extra_ro=extra_ro,
            extra_rw=extra_rw,
        )
        host_env = dict(spec.env)
        host_env.setdefault("TMPDIR", "/tmp")
        if spec.agent_home_dir is not None and "HOME" not in host_env:
            host_env["HOME"] = str(spec.agent_home_dir.resolve())
        host_env.update(build_proxy_env_vars(spec.web_proxy_url, spec.no_proxy))
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=str(spec.work_dir.resolve()),
            env=build_clean_host_env(host_env),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        return SubprocessSandboxProcess(sandbox_id=f"host-{spec.run_id[-12:]}", proc=proc)

    async def run_airgapped_command(
        self,
        *,
        work_dir: pathlib.Path,
        command: Sequence[str],
        timeout_seconds: int,
        env: Mapping[str, str] | None = None,
    ) -> SandboxCommandResult:
        """Execute one trigger precheck with zero network egress."""
        argv = self._wrap_command(
            work_dir=work_dir,
            command=command,
            allow_network=False,
            writable=True,
        )
        host_env = dict(env or {})
        host_env.setdefault("TMPDIR", "/tmp")
        return await exec_bounded_command(
            argv,
            cwd=work_dir.resolve(),
            env=build_clean_host_env(host_env),
            timeout_seconds=timeout_seconds,
        )

    async def verify_network(self, internal_network: str) -> None:
        """No-op for local-dev host OS sandboxes."""
        _ = internal_network

    async def provision_sandbox(self, sandbox_key: str) -> None:
        """No-op for local-dev host OS sandboxes (filesystem managed by `CompanyRuntime`)."""
        _ = sandbox_key

    async def hibernate_sandbox(self, sandbox_key: str) -> None:
        """No-op for local-dev host OS sandboxes (process exits to `$0`, workspace kept)."""
        _ = sandbox_key

    async def destroy_sandbox(self, sandbox_key: str) -> None:
        """No-op for local-dev host OS sandboxes (filesystem purged by `CompanyRuntime`)."""
        _ = sandbox_key

    async def reap_orphans(self) -> int:
        """No-op for process-group-managed host OS sandboxes."""
        return 0
