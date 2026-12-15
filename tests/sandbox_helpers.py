"""Shared portable `SandboxProvider` stub for CI tests on hosts without `bwrap`."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from sourdough.kernel.types import SandboxCommandResult

if TYPE_CHECKING:
    import pathlib
    from collections.abc import Mapping, Sequence


class LocalSubprocessSandbox:
    """Portable subprocess `SandboxProvider` for tests without container/bwrap runtimes."""

    @property
    def is_oci(self) -> bool:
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
        _ = (session_id, work_dir, writable, internal_network, extra_ro_mounts, extra_rw_paths)
        return list(command), dict(worker_env), None

    async def kill_worker(self, sandbox_id: str) -> None:
        _ = sandbox_id

    async def verify_network(self, internal_network: str) -> None:
        _ = internal_network

    async def run_airgapped_command(
        self,
        *,
        work_dir: pathlib.Path,
        command: Sequence[str],
        timeout_seconds: int,
        env: Mapping[str, str] | None = None,
    ) -> SandboxCommandResult:
        _ = env
        proc = await asyncio.create_subprocess_exec(
            *command,
            cwd=str(work_dir),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=timeout_seconds)
        return SandboxCommandResult(
            exit_code=proc.returncode if proc.returncode is not None else -1,
            stdout=out_b.decode("utf-8", errors="replace"),
            stderr=err_b.decode("utf-8", errors="replace"),
            duration_ms=1,
            timed_out=False,
        )

    async def reap_orphans(self) -> int:
        return 0
