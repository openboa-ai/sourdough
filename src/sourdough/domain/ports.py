"""Three Swappable Infrastructure Ports: `WorkerPort`, `SandboxProvider`, and `SecretStore`."""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    import asyncio
    import pathlib
    from collections.abc import AsyncIterator, Mapping, Sequence

    from sourdough.domain.types import (
        GuestPaths,
        SandboxCommandResult,
        SandboxLaunchSpec,
        WorkerRunResult,
        WorkerRunSpec,
    )


class SandboxProcess(Protocol):
    """Handle to one running isolated worker process/container/MicroVM."""

    @property
    def sandbox_id(self) -> str:
        """Return unique identifier for the running sandbox instance."""

    @property
    def stdin(self) -> asyncio.StreamWriter | None:
        """Return writable stdin pipe (for prompt delivery or ACP JSON-RPC)."""

    @property
    def stdout(self) -> asyncio.StreamReader | None:
        """Return readable stdout pipe."""

    @property
    def stderr(self) -> asyncio.StreamReader | None:
        """Return readable stderr pipe."""

    async def write_stdin_and_close(self, data: bytes) -> None:
        """Deliver bytes to worker stdin and close stdin cleanly."""

    def iter_stdout_lines(self) -> AsyncIterator[str]:
        """Yield decoded UTF-8 stdout lines as they arrive."""

    def iter_stderr_lines(self) -> AsyncIterator[str]:
        """Yield decoded UTF-8 stderr lines as they arrive."""

    async def wait(self) -> int:
        """Wait for sandbox exit and return process exit code."""

    async def kill(self) -> None:
        """Terminate the sandbox immediately (`0ms` kill switch)."""

    async def cleanup(self) -> None:
        """Release any temporary mounts, runtime handles, or concurrency slots."""


class SandboxProvider(Protocol):
    """Port 1: Inverted compute isolation owning worker spawn, guest paths, and checks."""

    def resolve_guest_paths(
        self,
        *,
        host_work_dir: pathlib.Path,
        company_clone_dir: pathlib.Path | None = None,
        staged_config_dir: pathlib.Path | None = None,
        responses_dir: pathlib.Path | None = None,
        agent_home_dir: pathlib.Path | None = None,
    ) -> GuestPaths:
        """Translate host clone/config directories into guest-visible paths."""

    async def spawn_worker(self, spec: SandboxLaunchSpec) -> SandboxProcess:
        """Spawn one isolated worker inside this sandbox provider."""

    async def run_airgapped_command(
        self,
        *,
        work_dir: pathlib.Path,
        command: Sequence[str],
        timeout_seconds: int,
        env: Mapping[str, str] | None = None,
    ) -> SandboxCommandResult:
        """Execute a trigger precheck with zero network egress."""

    async def verify_network(self, internal_network: str) -> None:
        """Fail-closed verify that `internal_network` blocks direct internet egress."""

    async def provision_sandbox(self, sandbox_key: str) -> None:
        """Idempotently prepare work-scoped persistent sandbox state for `sandbox_key`."""

    async def hibernate_sandbox(self, sandbox_key: str) -> None:
        """Stop active compute to `$0` while retaining persistent state for `sandbox_key`."""

    async def destroy_sandbox(self, sandbox_key: str) -> None:
        """Permanently destroy compute and runtime state associated with `sandbox_key`."""

    async def reap_orphans(self) -> int:
        """Reap orphaned managed sandboxes from prior crashed runs and return count reaped."""


class WorkerPort(Protocol):
    """Port 2: Execute one bounded agent `Run` via open `HarnessRegistry` or scripted driver."""

    def default_provider_for_harness(self, harness: str) -> str | None:
        """Return default LLM provider slug for `harness`, or `None` if external/scripted."""

    async def run(self, spec: WorkerRunSpec) -> WorkerRunResult:
        """Run one isolated agent invocation and return lossless token/cost telemetry."""

    def is_run_active(self, run_id: str) -> bool:
        """Return whether `run_id` is currently executing inside this worker."""

    async def kill_run(self, run_id: str) -> None:
        """Immediately terminate one active run by `run_id`."""

    async def wait_or_kill_run(self, run_id: str, *, grace_seconds: float = 10.0) -> None:
        """Wait up to `grace_seconds` for `run_id` to exit cleanly, then force-kill."""

    async def kill_all(self) -> None:
        """Immediately terminate all active runs (`0ms` Company Pause)."""


class SecretStore(Protocol):
    """Port 3: Server-side encrypted secret custody with rotation and revocation."""

    def put(self, secret_id: str, version: int, plaintext: str) -> None:
        """Encrypt and persist plaintext for `(secret_id, version)`."""

    def get(self, secret_id: str, version: int | None = None) -> str:
        """Decrypt and return plaintext for `secret_id` (latest version if `version` is None)."""

    def delete(self, secret_id: str) -> None:
        """Permanently purge all encrypted versions of `secret_id`."""

    def list_versions(self, secret_id: str) -> tuple[int, ...]:
        """Return sorted persisted version numbers for `secret_id`."""

    def active_plaintexts(self) -> tuple[str, ...]:
        """Return all persisted plaintexts for server-side scrubbing initialization."""
