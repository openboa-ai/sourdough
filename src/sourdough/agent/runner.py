"""AgentShiftRunner implementing the 10-step Shift protocol (agent/ ⊥ runtime/ strict DIP)."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from typing import Literal, NotRequired, TypedDict, Unpack

import httpx

from sourdough.agent.receipt import (
    ParsedAgentOutput,
    ReceiptBuildInput,
    build_shift_receipt,
    parse_acp_ndjson,
    serialize_receipt,
)
from sourdough.agent.state_dir import render_shift_prompt
from sourdough.foundation.contracts.execution import (
    AgentAdapter,
    SessionRecord,
    SessionStore,
    ShiftActionSummary,
    ShiftActionTrace,
    ShiftExecutionInput,
    ShiftExecutionResult,
)
from sourdough.foundation.contracts.proxy import UsageRecordInput
from sourdough.foundation.contracts.sandbox import (
    ExecHandle,
    ExecResult,
    RepoMountSpec,
    SandboxHandle,
    SandboxRuntime,
    SandboxSpec,
)
from sourdough.foundation.contracts.state_models import ShiftStatus
from sourdough.foundation.contracts.types import Clock, SystemClock
from sourdough.foundation.deadline import Deadline
from sourdough.foundation.errors import SourdoughError
from sourdough.foundation.json_codec import dump_json
from sourdough.foundation.telemetry import get_logger


@dataclass(frozen=True, slots=True)
class GitPullResult:
    """DIP-neutral result returned by the injected Shift-start git sync callback."""

    commit_sha: str
    conflict_branch: str | None = None


@dataclass(frozen=True, slots=True)
class GitPushResult:
    """DIP-neutral result returned by the injected Shift-end git safety net callback."""

    status: Literal[
        "clean", "synced", "conflict", "skipped_feature_branch", "consolidation_diverted"
    ]
    commit_sha: str = ""
    conflict_branch: str | None = None
    detail: str = ""
    changed_files: tuple[str, ...] = ()


GitPullFn = Callable[
    [SandboxRuntime, SandboxHandle, RepoMountSpec, str, str, str], GitPullResult | str
]
GitPushFn = Callable[..., GitPushResult]


@dataclass(frozen=True, slots=True)
class ShiftRunnerHooks:
    """Optional DIP telemetry callbacks wired by Tier 2 Composition Root."""

    get_shift_actions: Callable[[str], Sequence[ShiftActionTrace] | ShiftActionSummary] | None = (
        None
    )
    get_shift_usage: Callable[[str], Sequence[UsageRecordInput]] | None = None
    get_shift_pushed_branches: Callable[[str], Sequence[str]] | None = None
    clock: Clock | None = None


class ShiftRunnerOptions(TypedDict):
    """Git sync callbacks and optional telemetry hooks accepted by AgentShiftRunner."""

    git_pull: GitPullFn
    git_push: GitPushFn
    hooks: NotRequired[ShiftRunnerHooks | None]


_SANDBOX_BOUNDARY_ERRORS = (
    SourdoughError,
    httpx.HTTPError,
    OSError,
    TimeoutError,
    RuntimeError,
    ValueError,
)
_SESSION_APPEND_ERRORS = (SourdoughError, OSError, RuntimeError, ValueError, TypeError)

_FATAL_EXIT_CODES = frozenset({134, 137, 139})
_FATAL_ERROR_CODES = frozenset(
    {
        "shift_timeout",
        "exit_134",
        "exit_137",
        "exit_139",
        "prepare_failed",
        "git_sync_error",
        "exec_transport_error",
    }
)


def _compute_policy_sha(shift: ShiftExecutionInput) -> str:
    payload = dump_json(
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
            "disk_mb": shift.sandbox_policy.limits.disk_mb,
        },
        sort_keys=True,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


@dataclass(frozen=True, slots=True)
class _FinalizeContext:
    repo_before: str
    exec_res: ExecResult
    interrupted: bool
    deadline: Deadline
    sync_conflict: str | None = None
    destroy_sandbox: bool = False
    error_code_override: str | None = None


class AgentShiftRunner:
    """Executes one claimed Shift across SandboxRuntime + Git sync + AgentAdapter."""

    def __init__(
        self,
        *,
        sandbox: SandboxRuntime,
        adapter: AgentAdapter,
        sessions: SessionStore,
        **opts: Unpack[ShiftRunnerOptions],
    ) -> None:
        h = opts.get("hooks") or ShiftRunnerHooks()
        self._sandbox = sandbox
        self._adapter = adapter
        self._sessions = sessions
        self._git_pull = opts["git_pull"]
        self._git_push = opts["git_push"]
        self._get_actions = h.get_shift_actions
        self._get_usage = h.get_shift_usage
        self._get_pushed_branches = h.get_shift_pushed_branches
        self._clock: Clock = h.clock or SystemClock()
        self._logger = get_logger("sourdough.runner")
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
            try:
                await asyncio.to_thread(
                    lambda: self._sandbox.start_exec(handle, cancel_req).wait(timeout_seconds=5.0)
                )
            except _SANDBOX_BOUNDARY_ERRORS as exc:
                self._logger.warning("shift_cancel_exec_failed", shift_id=shift_id, error=str(exc))
        exec_handle.kill()
        return True

    def _pull_repo(
        self, handle: SandboxHandle, shift: ShiftExecutionInput
    ) -> tuple[str, str | None]:
        pulled = self._git_pull(
            self._sandbox,
            handle,
            shift.repo_mount,
            shift.shift_token,
            shift.agent_id,
            shift.shift_id,
        )
        if isinstance(pulled, GitPullResult):
            return pulled.commit_sha, pulled.conflict_branch
        return pulled, None

    def _stage_shift_inputs(self, handle: SandboxHandle, shift: ShiftExecutionInput) -> list[str]:
        for path, content in self._adapter.layer1_files(shift).items():
            self._sandbox.write_file(handle, path, content)
        staged = ["/tmp/shift_prompt.md"]
        self._sandbox.write_file(
            handle, staged[0], render_shift_prompt(shift, warm_sandbox=handle.reused)
        )
        optional_inputs = (
            ("/tmp/consolidation_input/recent_shifts.jsonl", shift.consolidation_digest),
            ("/tmp/consolidation_input/recent_outcomes.jsonl", shift.consolidation_outcomes_digest),
            ("/tmp/consolidation_input/recent_feedback.jsonl", shift.consolidation_feedback_digest),
        )
        for path, blob in optional_inputs:
            if blob:
                self._sandbox.write_file(handle, path, blob)
                staged.append(path)
        return staged

    def _run_prepare(
        self, handle: SandboxHandle, shift: ShiftExecutionInput, deadline: Deadline
    ) -> ExecResult | None:
        prepare_fn = getattr(self._adapter, "build_prepare_requests", None)
        if not callable(prepare_fn):
            return None
        for prep_req in prepare_fn(shift, warm_sandbox=handle.reused):
            base_s = prep_req.timeout_seconds if prep_req.timeout_seconds > 0 else 30.0
            timeout_s = deadline.clamp_timeout(base_s)
            prep_res = self._sandbox.start_exec(handle, prep_req).wait(timeout_seconds=timeout_s)
            if prep_res.exit_code != 0 or prep_res.timed_out or prep_res.transport_error:
                return prep_res
        return None

    def _release_sandbox_checked(
        self,
        handle: SandboxHandle,
        *,
        shift_id: str,
        destroy: bool,
    ) -> bool:
        """Release sandbox; return True when cleanup failed (cleanup_incomplete)."""
        try:
            self._sandbox.release(handle, destroy=destroy)
        except _SANDBOX_BOUNDARY_ERRORS as rel_exc:
            self._logger.warning(
                "sandbox_release_failed",
                sandbox_id=handle.sandbox_id,
                shift_id=shift_id,
                error=str(rel_exc),
            )
            return True
        return False

    def _run_shift_body(
        self,
        shift: ShiftExecutionInput,
        handle: SandboxHandle,
        deadline: Deadline,
    ) -> tuple[ShiftExecutionResult, bool]:
        repo_before, sync_conflict = self._pull_repo(handle, shift)
        staged_paths = self._stage_shift_inputs(handle, shift)
        prep_fail = self._run_prepare(handle, shift, deadline)
        if prep_fail is not None:
            deadline.begin_finalize()
            prep_err = (
                None if prep_fail.timed_out or prep_fail.transport_error else "prepare_failed"
            )
            return self._finalize(
                shift,
                handle,
                _FinalizeContext(
                    repo_before=repo_before,
                    exec_res=prep_fail,
                    interrupted=False,
                    deadline=deadline,
                    sync_conflict=sync_conflict,
                    destroy_sandbox=True,
                    error_code_override=prep_err,
                ),
            )

        exec_req = self._adapter.build_exec_request(
            shift, prompt_path=staged_paths[0], warm_sandbox=handle.reused
        )
        cancel_ev = threading.Event()
        exec_handle = self._sandbox.start_exec(handle, exec_req)
        with self._lock:
            self._active[shift.shift_id] = (handle, exec_handle, cancel_ev, shift)
        try:
            exec_res = exec_handle.wait(
                cancel_event=cancel_ev, timeout_seconds=deadline.work_remaining()
            )
        finally:
            with self._lock:
                self._active.pop(shift.shift_id, None)
            deadline.begin_finalize()
            for path in staged_paths:
                self._cleanup_prompt(handle, path)

        return self._finalize(
            shift,
            handle,
            _FinalizeContext(
                repo_before=repo_before,
                exec_res=exec_res,
                interrupted=cancel_ev.is_set(),
                deadline=deadline,
                sync_conflict=sync_conflict,
            ),
        )

    def _run_shift_sync(self, shift: ShiftExecutionInput) -> ShiftExecutionResult:
        deadline = Deadline(shift.shift_timeout_seconds, shift.finalize_timeout_seconds)
        self._sessions.append(
            shift.agent_id,
            SessionRecord(
                shift_id=shift.shift_id,
                agent_id=shift.agent_id,
                occurred_at_ns=self._clock.now_ns(),
                kind="shift_start",
                data={
                    "provider": shift.provider,
                    "model": shift.model,
                    "session_scope": shift.session_scope,
                    "shift_kind": shift.shift_kind,
                    "reset_session": shift.reset_session,
                },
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
            run_token=shift.run_token,
        )
        handle = self._sandbox.acquire(spec)
        try:
            result, should_destroy = self._run_shift_body(shift, handle, deadline)
        except Exception as exc:
            deadline.begin_finalize()
            err_rec = SessionRecord(
                shift.shift_id,
                shift.agent_id,
                self._clock.now_ns(),
                "shift_end",
                {
                    "status": "failed",
                    "no_op": False,
                    "session_scope": shift.session_scope,
                    "session_tainted": True,
                    "error": str(exc)[:400],
                },
            )
            try:
                self._sessions.append(shift.agent_id, err_rec)
            except _SESSION_APPEND_ERRORS as sess_exc:
                self._logger.warning("shift_error_session_append_failed", err=str(sess_exc))
            self._release_sandbox_checked(handle, shift_id=shift.shift_id, destroy=True)
            raise
        deadline.begin_finalize()
        cleanup_incomplete = self._release_sandbox_checked(
            handle, shift_id=shift.shift_id, destroy=should_destroy
        )
        if cleanup_incomplete:
            return replace(result, cleanup_incomplete=True)
        return result

    def _cleanup_prompt(self, handle: SandboxHandle, prompt_path: str) -> None:
        try:
            self._sandbox.write_file(handle, prompt_path, b"")
        except _SANDBOX_BOUNDARY_ERRORS as exc:
            self._logger.warning("prompt_cleanup_failed", path=prompt_path, error=str(exc))

    def _parse_adapter_output(self, exec_res: ExecResult) -> ParsedAgentOutput:
        parse_fn = getattr(self._adapter, "parse_output", None)
        if callable(parse_fn):
            parsed = parse_fn(exec_res.stdout, exec_res.stderr)
            if isinstance(parsed, ParsedAgentOutput):
                return parsed
        return parse_acp_ndjson(exec_res.stdout, exec_res.stderr)

    def _best_effort_cancel(
        self, shift: ShiftExecutionInput, handle: SandboxHandle, deadline: Deadline
    ) -> None:
        if deadline.expired():
            return
        cancel_req = self._adapter.build_cancel_request(shift)
        if cancel_req is None:
            return
        try:
            self._sandbox.start_exec(handle, cancel_req).wait(
                timeout_seconds=deadline.clamp_timeout(5.0)
            )
        except _SANDBOX_BOUNDARY_ERRORS as exc:
            self._logger.warning("best_effort_cancel_failed", shift_id=shift.shift_id, err=str(exc))

    def _classify_outcome(
        self,
        shift: ShiftExecutionInput,
        handle: SandboxHandle,
        ctx: _FinalizeContext,
        parsed: ParsedAgentOutput,
    ) -> tuple[ShiftStatus, str | None, str, str, GitPushResult | None]:
        repo_before = ctx.repo_before
        exec_res = ctx.exec_res
        if ctx.error_code_override is not None:
            return "failed", ctx.error_code_override, repo_before, "failed", None
        if ctx.interrupted:
            return "interrupted", None, repo_before, "interrupted", None
        if exec_res.transport_error:
            return "failed", "exec_transport_error", repo_before, "failed", None
        if exec_res.timed_out:
            self._best_effort_cancel(shift, handle, ctx.deadline)
            return "timed_out", "shift_timeout", repo_before, "timed_out", None
        if exec_res.exit_code != 0 or parsed.saw_system_error:
            self._best_effort_cancel(shift, handle, ctx.deadline)
            code = f"exit_{exec_res.exit_code}" if exec_res.exit_code != 0 else "agent_system_error"
            return "failed", code, repo_before, "failed", None
        if ctx.deadline.expired():
            self._logger.warning(
                "shift_finalize_deadline_expired_before_push", shift_id=shift.shift_id
            )
            return (
                "failed",
                "finalize_deadline_expired",
                repo_before,
                "finalize_deadline_expired",
                None,
            )
        try:
            push = self._invoke_git_push(handle, shift, ctx.deadline)
        except TimeoutError:
            self._logger.warning(
                "shift_finalize_deadline_expired_during_push", shift_id=shift.shift_id
            )
            return (
                "failed",
                "finalize_deadline_expired",
                repo_before,
                "finalize_deadline_expired",
                None,
            )
        return "succeeded", None, push.commit_sha or repo_before, push.status, push

    def _invoke_git_push(
        self, handle: SandboxHandle, shift: ShiftExecutionInput, deadline: Deadline
    ) -> GitPushResult:
        try:
            accepts_deadline = "deadline" in inspect.signature(self._git_push).parameters
        except TypeError, ValueError:
            accepts_deadline = False
        if accepts_deadline:
            return self._git_push(
                self._sandbox,
                handle,
                shift.repo_mount,
                shift.shift_token,
                shift.agent_id,
                shift.shift_id,
                deadline=deadline,
            )
        return self._git_push(
            self._sandbox,
            handle,
            shift.repo_mount,
            shift.shift_token,
            shift.agent_id,
            shift.shift_id,
        )

    def _finalize(
        self,
        shift: ShiftExecutionInput,
        handle: SandboxHandle,
        ctx: _FinalizeContext,
    ) -> tuple[ShiftExecutionResult, bool]:
        exec_res = ctx.exec_res
        parsed = self._parse_adapter_output(exec_res)
        status, error_code, repo_after, git_status, push = self._classify_outcome(
            shift, handle, ctx, parsed
        )
        actions = self._get_actions(shift.shift_id) if self._get_actions else ()
        usage = tuple(self._get_usage(shift.shift_id)) if self._get_usage else ()
        pushed_branches = list(
            self._get_pushed_branches(shift.shift_id) if self._get_pushed_branches else ()
        )
        if push is not None:
            if push.status == "synced" and shift.repo_mount.branch not in pushed_branches:
                pushed_branches.append(shift.repo_mount.branch)
            if push.conflict_branch and push.conflict_branch not in pushed_branches:
                pushed_branches.append(push.conflict_branch)
        if ctx.sync_conflict and ctx.sync_conflict not in pushed_branches:
            pushed_branches.append(ctx.sync_conflict)

        receipt = build_shift_receipt(
            shift,
            ReceiptBuildInput(
                status=status,
                error_code=error_code,
                git_status=git_status,
                parsed_output=parsed,
                actions=actions,
                usage=usage,
                changed_files=push.changed_files if push is not None else (),
                branches_pushed=pushed_branches,
                repo_changed=(repo_after != ctx.repo_before),
            ),
        )
        cons_divert = (
            push.conflict_branch if push and push.status == "consolidation_diverted" else None
        )
        push_conflict = push.conflict_branch if push and push.status == "conflict" else None
        conflict_branch = ctx.sync_conflict or push_conflict
        summary = cons_divert or conflict_branch or receipt.outcome_summary or git_status
        finalize_incomplete = git_status == "finalize_deadline_expired"
        result = ShiftExecutionResult(
            shift_id=shift.shift_id,
            status=status,
            sandbox_id=handle.sandbox_id,
            repo_before_sha=ctx.repo_before,
            repo_after_sha=repo_after,
            no_op=receipt.no_op,
            error_code=error_code,
            summary=summary,
            receipt=receipt,
            sync_conflict_branch=conflict_branch,
            consolidation_diverted_branch=cons_divert,
            cleanup_incomplete=finalize_incomplete,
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
                    "session_scope": shift.session_scope,
                    "session_tainted": status in {"failed", "timed_out", "interrupted"},
                    "receipt": serialize_receipt(receipt),
                    "stdout_tail": exec_res.stdout.decode("utf-8", errors="replace")[-4096:],
                    "stderr_tail": exec_res.stderr.decode("utf-8", errors="replace")[-4096:],
                },
            ),
        )
        if finalize_incomplete:
            # Preserve the warm sandbox so unpushed/uncommitted employee edits are not destroyed.
            return result, False
        should_destroy = (
            ctx.destroy_sandbox
            or exec_res.transport_error
            or exec_res.exit_code < 0
            or status == "timed_out"
            or (error_code in _FATAL_ERROR_CODES)
            or (exec_res.exit_code in _FATAL_EXIT_CODES)
        )
        if not should_destroy and not self._try_drain_warm_sandbox(shift, handle, ctx.deadline):
            should_destroy = True
        return result, should_destroy

    def _try_drain_warm_sandbox(
        self, shift: ShiftExecutionInput, handle: SandboxHandle, deadline: Deadline
    ) -> bool:
        if deadline.expired():
            return False
        drain_fn = getattr(self._adapter, "build_drain_request", None)
        if not callable(drain_fn):
            return True
        drain_req = drain_fn(shift)
        if drain_req is None:
            return True
        try:
            base_s = drain_req.timeout_seconds if drain_req.timeout_seconds > 0 else 5.0
            drain_res = self._sandbox.start_exec(handle, drain_req).wait(
                timeout_seconds=deadline.clamp_timeout(base_s)
            )
        except _SANDBOX_BOUNDARY_ERRORS as exc:
            self._logger.warning(
                "sandbox_drain_error", sandbox_id=handle.sandbox_id, error=str(exc)
            )
            return False
        if drain_res.timed_out or drain_res.transport_error or drain_res.exit_code != 0:
            self._logger.warning(
                "sandbox_drain_failed",
                sandbox_id=handle.sandbox_id,
                exit_code=drain_res.exit_code,
                timed_out=drain_res.timed_out,
            )
            return False
        return True
