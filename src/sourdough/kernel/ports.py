"""Three Swappable Infrastructure Ports (`WorkerPort`, `SandboxProvider`, `SecretStore`)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    import pathlib
    from collections.abc import Mapping, Sequence

    from sourdough.kernel.types import (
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
