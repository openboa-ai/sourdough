"""AgentShiftRunner implementing the 10-step Shift protocol (agent/ ⊥ runtime/ strict DIP)."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from sourdough.agent.state_dir import render_shift_prompt
from sourdough.foundation.contracts.execution import (
    AgentAdapter,
    SessionRecord,
    SessionStore,
    ShiftExecutionInput,
    ShiftExecutionResult,
)
from sourdough.foundation.contracts.sandbox import (
    ExecHandle,
    ExecResult,
    RepoMountSpec,
    SandboxHandle,
    SandboxRuntime,
    SandboxSpec,
)
from sourdough.foundation.contracts.types import Clock, SystemClock


@dataclass(frozen=True, slots=True)
class GitPushResult:
    """DIP-neutral result returned by the injected Shift-end git safety net callback."""

    status: Literal["clean", "synced", "conflict", "skipped_feature_branch"]
    commit_sha: str = ""
    conflict_branch: str | None = None
    detail: str = ""


GitPullFn = Callable[[SandboxRuntime, SandboxHandle, RepoMountSpec, str], str]
GitPushFn = Callable[[SandboxRuntime, SandboxHandle, RepoMountSpec, str, str, str], GitPushResult]


def _compute_policy_sha(shift: ShiftExecutionInput) -> str:
    payload = json.dumps(
        {
            "image": shift.sandbox_image,
            "read_only_root": shift.sandbox_policy.read_only_root,
            "allow_network": shift.sandbox_policy.allow_network,
            "endpoints": [
                (e.host, e.port, e.protocol) for e in shift.sandbox_policy.allowed_endpoints
            ],
            "memory_mb": shift.sandbox_policy.limits.memory_mb,
            "cpu_cores": shift.sandbox_policy.limits.cpu_cores,
            "pids_limit": shift.sandbox_policy.limits.pids_limit,
        },
        sort_keys=True,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


class AgentShiftRunner:
    """Executes one claimed Shift across SandboxRuntime + Git sync + AgentAdapter."""

    def __init__(
        self,
        *,
        sandbox: SandboxRuntime,
        adapter: AgentAdapter,
        sessions: SessionStore,
        git_pull: GitPullFn,
        git_push: GitPushFn,
        clock: Clock | None = None,
    ) -> None:
        self._sandbox = sandbox
        self._adapter = adapter
        self._sessions = sessions
        self._git_pull = git_pull
        self._git_push = git_push
        self._clock: Clock = clock or SystemClock()
        self._lock = threading.Lock()
        self._active: dict[
            str, tuple[SandboxHandle, ExecHandle, threading.Event, ShiftExecutionInput]
        ] = {}

    async def run_shift(self, shift: ShiftExecutionInput) -> ShiftExecutionResult:
        """Run Steps 3-9 of the deterministic Shift protocol cleanly in worker threads."""
        return await asyncio.to_thread(self._run_shift_sync, shift)

    async def interrupt_shift(self, agent_id: str, shift_id: str) -> bool:
        """Issue Interrupt & Redirect cooperative cancel without pushing partial edits."""
        with self._lock:
            active = self._active.get(shift_id)
        if active is None or active[3].agent_id != agent_id:
            return False
        handle, exec_handle, cancel_ev, shift = active
        cancel_ev.set()
        cancel_req = self._adapter.build_cancel_request(shift)
        if cancel_req is not None:
            with contextlib.suppress(Exception):
                await asyncio.to_thread(
                    lambda: self._sandbox.start_exec(handle, cancel_req).wait(timeout_seconds=5.0)
                )
        exec_handle.kill()
        return True

    def _run_shift_sync(self, shift: ShiftExecutionInput) -> ShiftExecutionResult:
        self._sessions.append(
            shift.agent_id,
            SessionRecord(
                shift_id=shift.shift_id,
                agent_id=shift.agent_id,
                occurred_at_ns=self._clock.now_ns(),
                kind="shift_start",
                data={"provider": shift.provider, "model": shift.model},
            ),
        )
        spec = SandboxSpec(
            instance_id=shift.instance_id,
            agent_id=shift.agent_id,
            image=shift.sandbox_image,
            policy=shift.sandbox_policy,
            policy_sha=_compute_policy_sha(shift),
            request_id=shift.shift_id,
            ephemeral=False,
        )
        handle = self._sandbox.acquire(spec)
        repo_before = self._git_pull(self._sandbox, handle, shift.repo_mount, shift.shift_token)

        # Stage Layer 1 files strictly outside /repo + bounded /tmp/shift_prompt.md.
        for path, content in self._adapter.layer1_files(shift).items():
            self._sandbox.write_file(handle, path, content)
        prompt_path = "/tmp/shift_prompt.md"
        self._sandbox.write_file(handle, prompt_path, render_shift_prompt(shift))

        prepare_fn = getattr(self._adapter, "build_prepare_requests", None)
        if callable(prepare_fn):
            for prep_req in prepare_fn(shift, warm_sandbox=handle.reused):
                prep_res = self._sandbox.start_exec(handle, prep_req).wait(timeout_seconds=30.0)
                if prep_res.exit_code != 0:
                    return self._finalize(shift, handle, repo_before, prep_res, interrupted=False)

        exec_req = self._adapter.build_exec_request(
            shift, prompt_path=prompt_path, warm_sandbox=handle.reused
        )
        cancel_ev = threading.Event()
        exec_handle = self._sandbox.start_exec(handle, exec_req)
        with self._lock:
            self._active[shift.shift_id] = (handle, exec_handle, cancel_ev, shift)

        try:
            exec_res = exec_handle.wait(
                cancel_event=cancel_ev, timeout_seconds=shift.shift_timeout_seconds
            )
        finally:
            with self._lock:
                self._active.pop(shift.shift_id, None)
            self._cleanup_prompt(handle, prompt_path)

        return self._finalize(
            shift,
            handle,
            repo_before,
            exec_res,
            cancel_ev.is_set(),
        )

    def _cleanup_prompt(self, handle: SandboxHandle, prompt_path: str) -> None:
        try:
            self._sandbox.write_file(handle, prompt_path, b"")
        except Exception:
            return

    def _finalize(
        self,
        shift: ShiftExecutionInput,
        handle: SandboxHandle,
        repo_before: str,
        exec_res: ExecResult,
        interrupted: bool,
    ) -> ShiftExecutionResult:
        if interrupted:
            result = ShiftExecutionResult(
                shift_id=shift.shift_id,
                status="interrupted",
                sandbox_id=handle.sandbox_id,
                repo_before_sha=repo_before,
                repo_after_sha=repo_before,
            )
        elif exec_res.timed_out:
            result = ShiftExecutionResult(
                shift_id=shift.shift_id,
                status="timed_out",
                sandbox_id=handle.sandbox_id,
                repo_before_sha=repo_before,
                repo_after_sha=repo_before,
                error_code="shift_timeout",
            )
        elif exec_res.exit_code != 0 or b'"type":"systemError"' in exec_res.stdout:
            code = f"exit_{exec_res.exit_code}" if exec_res.exit_code != 0 else "agent_system_error"
            result = ShiftExecutionResult(
                shift_id=shift.shift_id,
                status="failed",
                sandbox_id=handle.sandbox_id,
                repo_before_sha=repo_before,
                repo_after_sha=repo_before,
                error_code=code,
            )
        else:
            push = self._git_push(
                self._sandbox,
                handle,
                shift.repo_mount,
                shift.shift_token,
                shift.agent_id,
                shift.shift_id,
            )
            result = ShiftExecutionResult(
                shift_id=shift.shift_id,
                status="succeeded",
                sandbox_id=handle.sandbox_id,
                repo_before_sha=repo_before,
                repo_after_sha=push.commit_sha or repo_before,
                no_op=push.status == "clean",
                summary=push.conflict_branch or push.status,
            )

        self._sessions.append(
            shift.agent_id,
            SessionRecord(
                shift_id=shift.shift_id,
                agent_id=shift.agent_id,
                occurred_at_ns=self._clock.now_ns(),
                kind="shift_end",
                data={
                    "status": result.status,
                    "no_op": result.no_op,
                    "stdout_tail": exec_res.stdout.decode("utf-8", errors="replace")[-4096:],
                    "stderr_tail": exec_res.stderr.decode("utf-8", errors="replace")[-4096:],
                },
            ),
        )
        self._sandbox.release(handle, destroy=False)
        return result
