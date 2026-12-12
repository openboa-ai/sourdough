"""Deterministic `$0` in-process `SandboxProvider` fake with real filesystem CBSE & blob bridges."""

from __future__ import annotations

import asyncio
import os
import shutil
import time
from dataclasses import dataclass, field
from decimal import Decimal
from typing import TYPE_CHECKING

from sourdough.adapters.sandbox_fs import (
    _assert_path_confined_no_symlinks,
    _drain_process_bounded,
    capture_workspace_diff_from_dir,
    compute_profile_billing_factor,
    export_files_from_sandbox_roots,
    sync_workspace_tree_files,
)
from sourdough.foundation.errors import ValidationError
from sourdough.foundation.ports import (
    BlobMount,
    ExecResult,
    ExportedFile,
    SandboxHandle,
    SandboxSpec,
    WorkspaceDiff,
)

if TYPE_CHECKING:
    import pathlib
    from collections.abc import Callable, Mapping, Sequence

    from sourdough.foundation.types import CancellationToken


@dataclass(slots=True)
class _FakeSandbox:
    handle: SandboxHandle
    root_dir: pathlib.Path
    workspace_dir: pathlib.Path
    blobs_dir: pathlib.Path
    tmp_dir: pathlib.Path
    created_monotonic: float = field(default_factory=time.monotonic)
    synced_modes: dict[str, int] = field(default_factory=dict)


def _resolve_sandbox_cwd(rec: _FakeSandbox, cwd: str) -> pathlib.Path:
    """Map `/workspace[/sub]` or `/tmp[/sub]` to a confined sandbox directory."""
    clean = cwd.rstrip("/") or "/"
    if clean == "/workspace":
        return rec.workspace_dir
    if clean.startswith("/workspace/"):
        sub = _assert_path_confined_no_symlinks(rec.workspace_dir, clean[len("/workspace/") :])
        if not sub.is_dir():
            raise ValidationError("invalid_sandbox_cwd", f"Sandbox cwd does not exist: '{cwd}'.")
        return sub
    if clean == "/tmp":
        return rec.tmp_dir
    if clean.startswith("/tmp/"):
        sub = _assert_path_confined_no_symlinks(rec.tmp_dir, clean[len("/tmp/") :])
        if not sub.is_dir():
            raise ValidationError("invalid_sandbox_cwd", f"Sandbox cwd does not exist: '{cwd}'.")
        return sub
    raise ValidationError(
        "invalid_sandbox_cwd",
        f"Unsupported sandbox cwd '{cwd}'; must be under /workspace or /tmp.",
    )


class InProcessSandboxProvider:
    """Deterministic local temp-dir `SandboxProvider` fake enforcing CBSE/blob/reap contracts."""

    def __init__(self, work_root: pathlib.Path) -> None:
        """Initialize fake sandbox provider anchored at `work_root`."""
        self._work_root = work_root
        self._sandboxes: dict[str, _FakeSandbox] = {}
        self.destroyed_ids: list[str] = []

    def profile_billing_factor(self, spec: SandboxSpec) -> Decimal:
        """Return exact deterministic `>= 1` profile billing multiplier."""
        return compute_profile_billing_factor(spec)

    async def create(
        self,
        sandbox_id: str,
        company_id: str,
        session_id: str,
        spec: SandboxSpec,
    ) -> SandboxHandle:
        """Provision isolated temporary `/workspace`, `/blobs`, and `/tmp` directories."""
        root = self._work_root / sandbox_id
        ws = root / "workspace"
        blobs = root / "blobs"
        tmp = root / "tmp"
        for d in (ws, blobs, tmp):
            d.mkdir(parents=True, exist_ok=True)
        handle = SandboxHandle(sandbox_id, company_id, session_id, spec)
        self._sandboxes[sandbox_id] = _FakeSandbox(handle, root, ws, blobs, tmp)
        return handle

    def workspace_path(self, sandbox_id: str) -> pathlib.Path:
        """Return host temp path for `/workspace` (for test assertions)."""
        return self._sandboxes[sandbox_id].workspace_dir

    def tmp_path_for(self, sandbox_id: str) -> pathlib.Path:
        """Return host temp path for `/tmp` (for test assertions)."""
        return self._sandboxes[sandbox_id].tmp_dir

    async def sync_in(
        self,
        handle: SandboxHandle,
        files: Mapping[str, bytes],
        deleted_paths: Sequence[str],
        *,
        target_head_sha: str,
        readonly_blobs: Sequence[BlobMount] = (),
        file_modes: Mapping[str, int] | None = None,
    ) -> None:
        """Apply `.git`-free regular files (preserving executable bits) and `/blobs/<id>` mounts."""
        _ = target_head_sha
        rec = self._sandboxes[handle.sandbox_id]
        sync_workspace_tree_files(
            rec.workspace_dir,
            rec.synced_modes,
            files=files,
            deleted_paths=deleted_paths,
            file_modes=file_modes,
        )
        for mount in readonly_blobs:
            bp = rec.blobs_dir / mount.blob_id
            if bp.exists():
                bp.chmod(0o644)
            bp.write_bytes(mount.data)
            bp.chmod(0o444)

    async def exec(
        self,
        handle: SandboxHandle,
        argv: Sequence[str],
        *,
        cwd: str = "/workspace",
        env_non_secret: Mapping[str, str] | None = None,
        timeout_seconds: int = 120,
        max_output_bytes: int = 1024 * 1024,
        cancel_token: CancellationToken | None = None,
    ) -> ExecResult:
        """Execute `argv` directly in isolated temp dir with `/workspace`, `/tmp`, and `/blobs`."""
        rec = self._sandboxes[handle.sandbox_id]
        real_cwd = _resolve_sandbox_cwd(rec, cwd)
        clean_env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "SOURDOUGH_WORKSPACE": str(rec.workspace_dir),
            "SOURDOUGH_BLOBS": str(rec.blobs_dir),
            "SOURDOUGH_TMP": str(rec.tmp_dir),
        }
        if env_non_secret is not None:
            clean_env.update(env_non_secret)

        started = time.monotonic()
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=str(real_cwd),
            env=clean_env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        out_b, err_b, timed_out, cancelled = await _drain_process_bounded(
            proc,
            timeout_seconds=timeout_seconds,
            max_output_bytes=max_output_bytes,
            cancel_token=cancel_token,
            kill_process_group=True,
        )
        elapsed = Decimal(str(max(0.01, time.monotonic() - started)))
        billed = (elapsed * self.profile_billing_factor(handle.spec)).quantize(Decimal("0.001"))
        return ExecResult(
            exit_code=int(proc.returncode or 0),
            stdout=out_b.decode("utf-8", errors="replace"),
            stderr=err_b.decode("utf-8", errors="replace"),
            timed_out=timed_out,
            cancelled=cancelled,
            billed_compute_seconds=billed,
        )

    async def capture_diff(
        self,
        handle: SandboxHandle,
        baseline_files: Mapping[str, str],
        *,
        baseline_modes: Mapping[str, int] | None = None,
        ignore_patterns: Sequence[str] = (),
        max_file_bytes: int = 16 * 1024 * 1024,
        max_commit_diff_bytes: int = 32 * 1024 * 1024,
        max_diff_entries: int = 2048,
        max_scan_entries: int = 10_000,
    ) -> WorkspaceDiff:
        """Capture CBSE-hardened diff directly from sandbox `/workspace`."""
        rec = self._sandboxes[handle.sandbox_id]
        eff_modes = baseline_modes if baseline_modes is not None else rec.synced_modes
        return capture_workspace_diff_from_dir(
            rec.workspace_dir,
            baseline_files,
            baseline_modes=eff_modes,
            ignore_patterns=ignore_patterns,
            max_file_bytes=max_file_bytes,
            max_commit_diff_bytes=max_commit_diff_bytes,
            max_diff_entries=max_diff_entries,
            max_scan_entries=max_scan_entries,
        )

    async def export_blobs(
        self,
        handle: SandboxHandle,
        paths: Sequence[str],
        *,
        max_blob_bytes: int = 128 * 1024 * 1024,
    ) -> tuple[ExportedFile, ...]:
        """Export declared regular files from `/workspace` or `/tmp`."""
        rec = self._sandboxes[handle.sandbox_id]
        return export_files_from_sandbox_roots(
            workspace_dir=rec.workspace_dir,
            tmp_dir=rec.tmp_dir,
            paths=paths,
            max_blob_bytes=max_blob_bytes,
        )

    async def destroy(self, sandbox_id: str) -> None:
        """Idempotently destroy sandbox directory."""
        rec = self._sandboxes.pop(sandbox_id, None)
        if rec is not None:
            self.destroyed_ids.append(sandbox_id)
            if rec.blobs_dir.exists():
                for child in rec.blobs_dir.iterdir():
                    child.chmod(0o644)
            shutil.rmtree(rec.root_dir, ignore_errors=True)

    async def reap_orphans(
        self,
        *,
        batch_limit: int = 100,
        min_age_seconds: int = 60,
        is_active_fn: Callable[[str], bool],
        company_id: str | None = None,
    ) -> int:
        """Reap orphaned sandboxes older than `min_age_seconds` without cross-company deletion."""
        now = time.monotonic()
        reaped = 0
        for sbx_id, rec in list(self._sandboxes.items()):
            if reaped >= batch_limit:
                break
            if company_id is not None and rec.handle.company_id != company_id:
                continue
            if (now - rec.created_monotonic) < min_age_seconds:
                continue
            if not is_active_fn(sbx_id):
                await self.destroy(sbx_id)
                reaped += 1
        return reaped
