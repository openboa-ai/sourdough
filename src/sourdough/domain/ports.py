"""Three Swappable Infrastructure Ports (`WorkerPort`, `SandboxProvider`, `SecretStore`)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    import pathlib
    from collections.abc import Mapping, Sequence

    from sourdough.domain.types import (
        SandboxCommandResult,
        WorkerSessionRequest,
        WorkerSessionResult,
    )


class WorkerPort(Protocol):
    """Swappable native harness runner executing one isolated agent `Session`."""

    async def run_session(self, request: WorkerSessionRequest) -> WorkerSessionResult:
        """Spawn, stream logs, enforce timeout, and return observed outcome of one session."""

    async def kill_session(self, session_id: str) -> None:
        """Immediately terminate (`SIGKILL` / container kill) an active session."""


class SandboxProvider(Protocol):
    """Swappable isolated compute runtime for worker containment and air-gapped checks."""

    @property
    def is_oci(self) -> bool:
        """Return True when sessions execute inside an isolated OCI container."""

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
        """Prepare sandboxed subprocess `(argv, host_env, sandbox_id)` for one worker session."""

    async def kill_worker(self, sandbox_id: str) -> None:
        """Immediately terminate an active worker sandbox (container kill for OCI, no-op host)."""

    async def verify_network(self, internal_network: str) -> None:
        """Fail-closed verify that `internal_network` is strictly isolated before launch."""

    async def run_airgapped_command(
        self,
        *,
        work_dir: pathlib.Path,
        command: Sequence[str],
        timeout_seconds: int,
        env: Mapping[str, str] | None = None,
    ) -> SandboxCommandResult:
        """Execute one command with zero network egress and zero secret mounts."""

    async def reap_orphans(self) -> int:
        """Reap any orphaned containers or sandboxes left from an interrupted process."""


class SecretStore(Protocol):
    """Swappable server-side encrypted credential store (never mounted in workers)."""

    def put(self, store_ref: str, plaintext: str) -> None:
        """Encrypt and persist `plaintext` under `store_ref` atomically."""

    def get(self, store_ref: str) -> str:
        """Decrypt and return `plaintext` strictly in server memory for outbound injection."""

    def delete(self, store_ref: str) -> bool:
        """Idempotently delete ciphertext at `store_ref`."""
