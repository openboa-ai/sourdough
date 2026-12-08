"""Deterministic offline FakeSandboxRuntime for $0 unit, contract, and flow tests."""

from __future__ import annotations

import os
import pathlib
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, field

from sourdough.foundation.contracts.sandbox import (
    ExecRequest,
    ExecResult,
    ReconcileReport,
    SandboxCapabilities,
    SandboxHandle,
    SandboxSpec,
)
from sourdough.foundation.errors import NotFoundError


class _FakeExecHandle:
    def __init__(self, exec_id: str, proc: subprocess.Popen[bytes], timeout_seconds: float) -> None:
        self.exec_id = exec_id
        self._proc = proc
        self._timeout = timeout_seconds
        self._cancelled = threading.Event()

    def kill(self) -> None:
        self._cancelled.set()
        if self._proc.poll() is None:
            self._proc.kill()

    def wait(
        self,
        *,
        cancel_event: threading.Event | None = None,
        timeout_seconds: float | None = None,
    ) -> ExecResult:
        started = time.monotonic()
        effective = self._timeout if timeout_seconds is None else timeout_seconds
        timed_out = False
        if cancel_event is not None and cancel_event.is_set():
            self.kill()
        try:
            stdout, stderr = self._proc.communicate(timeout=effective)
        except subprocess.TimeoutExpired:
            timed_out = True
            self.kill()
            stdout, stderr = self._proc.communicate()
        elapsed_ms = int((time.monotonic() - started) * 1000)
        return ExecResult(
            exit_code=int(self._proc.returncode or 0),
            stdout=stdout,
            stderr=stderr,
            timed_out=timed_out,
            cancelled=self._cancelled.is_set() and not timed_out,
            duration_ms=elapsed_ms,
        )


@dataclass
class _SandboxEntry:
    handle: SandboxHandle
    root_dir: pathlib.Path
    ephemeral: bool
    run_token: str = ""
    written_files: dict[str, bytes] = field(default_factory=dict)


class FakeSandboxRuntime:
    """In-process temp-dir SandboxRuntime double executing commands strictly inside root_dir."""

    runtime_name = "fake"

    def __init__(self, base_dir: pathlib.Path) -> None:
        self._base_dir = base_dir
        self._base_dir.mkdir(parents=True, exist_ok=True)
        self._sandboxes: dict[str, _SandboxEntry] = {}
        self._counter = 0
        self.exec_history: list[ExecRequest] = []

    def capabilities(self) -> SandboxCapabilities:
        return SandboxCapabilities(
            kernel_isolated=True,
            supports_l7_egress_policy=True,
            supports_warm_reuse=True,
            supports_write_file=True,
        )

    def is_available(self) -> tuple[bool, str | None]:
        return True, None

    def reconcile_instance(self, instance_id: str) -> ReconcileReport:
        destroyed = 0
        preserved = 0
        for sid in list(self._sandboxes):
            entry = self._sandboxes[sid]
            if entry.handle.instance_id != instance_id:
                continue
            if entry.ephemeral:
                shutil.rmtree(entry.root_dir, ignore_errors=True)
                del self._sandboxes[sid]
                destroyed += 1
            else:
                preserved += 1
        return ReconcileReport(
            instance_id=instance_id,
            destroyed_sandboxes=destroyed,
            preserved_sandboxes=preserved,
        )

    def reconcile_orphans(self, *, instance_id: str, active_run_token: str) -> list[str]:
        removed: list[str] = []
        for sid in list(self._sandboxes):
            entry = self._sandboxes[sid]
            if entry.handle.instance_id != instance_id:
                continue
            if entry.run_token == active_run_token:
                continue
            shutil.rmtree(entry.root_dir, ignore_errors=True)
            del self._sandboxes[sid]
            removed.append(sid)
        return removed

    def acquire(self, spec: SandboxSpec) -> SandboxHandle:
        if not spec.ephemeral:
            for sid, entry in list(self._sandboxes.items()):
                if (
                    entry.handle.instance_id == spec.instance_id
                    and entry.handle.agent_id == spec.agent_id
                    and not entry.ephemeral
                ):
                    if entry.handle.policy_sha == spec.policy_sha:
                        return SandboxHandle(
                            sandbox_id=entry.handle.sandbox_id,
                            runtime_name=self.runtime_name,
                            instance_id=spec.instance_id,
                            agent_id=spec.agent_id,
                            policy_sha=spec.policy_sha,
                            reused=True,
                        )
                    shutil.rmtree(entry.root_dir, ignore_errors=True)
                    del self._sandboxes[sid]

        self._counter += 1
        sid = f"fake-sbx-{self._counter}"
        root = self._base_dir / sid
        (root / "repo").mkdir(parents=True, exist_ok=True)
        (root / "tmp").mkdir(parents=True, exist_ok=True)
        handle = SandboxHandle(
            sandbox_id=sid,
            runtime_name=self.runtime_name,
            instance_id=spec.instance_id,
            agent_id=spec.agent_id,
            policy_sha=spec.policy_sha,
            reused=False,
        )
        self._sandboxes[sid] = _SandboxEntry(
            handle=handle, root_dir=root, ephemeral=spec.ephemeral, run_token=spec.run_token
        )
        return handle

    def resolve_path(self, handle: SandboxHandle, sandbox_path: str) -> pathlib.Path:
        entry = self._sandboxes.get(handle.sandbox_id)
        if entry is None:
            raise NotFoundError(f"Sandbox '{handle.sandbox_id}' not found.")
        return entry.root_dir / sandbox_path.lstrip("/")

    def write_file(self, handle: SandboxHandle, sandbox_path: str, content: bytes) -> None:
        dest = self.resolve_path(handle, sandbox_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(content)
        self._sandboxes[handle.sandbox_id].written_files[sandbox_path] = content

    def _map_arg(self, entry: _SandboxEntry, arg: str) -> str:
        if arg.startswith(str(self._base_dir.parent)):
            return arg
        if arg == "/repo" or arg.startswith("/repo/"):
            return str(entry.root_dir / arg.lstrip("/"))
        if arg == "/tmp" or arg.startswith("/tmp/"):
            return str(entry.root_dir / arg.lstrip("/"))
        return arg

    def start_exec(self, handle: SandboxHandle, request: ExecRequest) -> _FakeExecHandle:
        entry = self._sandboxes.get(handle.sandbox_id)
        if entry is None:
            raise NotFoundError(f"Sandbox '{handle.sandbox_id}' not found.")
        self.exec_history.append(request)
        mapped_argv = [self._map_arg(entry, a) for a in request.argv]
        mapped_cwd = self._map_arg(entry, request.cwd)
        pathlib.Path(mapped_cwd).mkdir(parents=True, exist_ok=True)
        env = {**os.environ, **dict(request.env)}
        proc = subprocess.Popen(
            mapped_argv,
            cwd=mapped_cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self._counter += 1
        return _FakeExecHandle(f"exec-{self._counter}", proc, request.timeout_seconds)

    def release(self, handle: SandboxHandle, *, destroy: bool = False) -> None:
        if not destroy:
            return
        entry = self._sandboxes.pop(handle.sandbox_id, None)
        if entry is not None:
            shutil.rmtree(entry.root_dir, ignore_errors=True)
