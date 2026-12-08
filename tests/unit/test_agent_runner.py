"""Unit fault-injection tests for AgentShiftRunner fail-safe sandbox cleanup (REQ-REF-04)."""

from __future__ import annotations

import pathlib
import threading
from collections.abc import Mapping, Sequence

import pytest

from sourdough.agent import AgentShiftRunner, GitPushResult, JsonlSessionStore
from sourdough.foundation.contracts.execution import ShiftExecutionInput, ShiftTriggerEvent
from sourdough.foundation.contracts.sandbox import (
    ExecRequest,
    ExecResult,
    ReconcileReport,
    RepoMountSpec,
    SandboxCapabilities,
    SandboxHandle,
    SandboxPolicy,
    SandboxSpec,
)


def _shift() -> ShiftExecutionInput:
    return ShiftExecutionInput(
        instance_id="inst-a",
        shift_id="sh-runner-1",
        agent_id="ceo",
        name="CEO",
        fencing_token=2,
        adapter="acp",
        provider="openai_codex",
        model="gpt-6-luna",
        reasoning_effort="medium",
        mission="Test fail-safe cleanup.",
        sandbox_image="sourdough-agent:dev",
        sandbox_policy=SandboxPolicy(),
        repo_mount=RepoMountSpec(
            mount_path="/repo",
            agent_dir="agents/ceo",
            proxy_url="http://control-plane:8000/v1/git/repo.git",
        ),
        gateway_url="http://control-plane:8000",
        shift_token="tok-1",
        triggers=(
            ShiftTriggerEvent(
                event_id="ev-1",
                topic="message.posted",
                payload={"body": "hi"},
            ),
        ),
        authorized_actions=(),
    )


class _ScriptedExecHandle:
    exec_id = "exec-scripted-1"

    def __init__(self, result: ExecResult, recorded_timeouts: list[float | None]) -> None:
        self._result = result
        self._recorded_timeouts = recorded_timeouts

    def wait(
        self,
        *,
        cancel_event: threading.Event | None = None,
        timeout_seconds: float | None = None,
    ) -> ExecResult:
        self._recorded_timeouts.append(timeout_seconds)
        return self._result

    def kill(self) -> None:
        return None


class _RecordingSandbox:
    runtime_name = "recording"

    def __init__(
        self,
        results: Sequence[ExecResult | Exception],
        *,
        fail_release: bool = False,
    ) -> None:
        self._results = list(results)
        self._fail_release = fail_release
        self.released: list[tuple[str, bool]] = []
        self.wait_timeouts: list[float | None] = []

    def capabilities(self) -> SandboxCapabilities:
        return SandboxCapabilities(
            kernel_isolated=True,
            supports_l7_egress_policy=False,
            supports_warm_reuse=True,
            supports_write_file=True,
        )

    def is_available(self) -> tuple[bool, str | None]:
        return True, None

    def reconcile_instance(self, instance_id: str) -> ReconcileReport:
        return ReconcileReport(instance_id=instance_id)

    def reconcile_orphans(self, *, instance_id: str, active_run_token: str) -> list[str]:
        del instance_id, active_run_token
        return []

    def acquire(self, spec: SandboxSpec) -> SandboxHandle:
        return SandboxHandle(
            sandbox_id="sbx-1",
            runtime_name=self.runtime_name,
            instance_id=spec.instance_id,
            agent_id=spec.agent_id,
            policy_sha=spec.policy_sha,
            reused=False,
        )

    def write_file(self, handle: SandboxHandle, sandbox_path: str, content: bytes) -> None:
        return None

    def start_exec(self, handle: SandboxHandle, request: ExecRequest) -> _ScriptedExecHandle:
        nxt = self._results.pop(0) if self._results else ExecResult(0, b"", b"")
        if isinstance(nxt, Exception):
            raise nxt
        return _ScriptedExecHandle(nxt, self.wait_timeouts)

    def release(self, handle: SandboxHandle, *, destroy: bool = False) -> None:
        self.released.append((handle.sandbox_id, destroy))
        if self._fail_release:
            raise RuntimeError("release daemon busy")


class _TestAdapter:
    adapter_name = "acp"

    def __init__(
        self,
        *,
        prepare_reqs: Sequence[ExecRequest] = (),
        drain_req: ExecRequest | None = None,
    ) -> None:
        self._prepare_reqs = tuple(prepare_reqs)
        self._drain_req = drain_req

    def layer1_files(self, shift: ShiftExecutionInput) -> Mapping[str, bytes]:
        return {}

    def build_prepare_requests(
        self, shift: ShiftExecutionInput, *, warm_sandbox: bool
    ) -> Sequence[ExecRequest]:
        return self._prepare_reqs

    def build_exec_request(
        self, shift: ShiftExecutionInput, *, prompt_path: str, warm_sandbox: bool
    ) -> ExecRequest:
        return ExecRequest(argv=("agent-run",), cwd="/repo/agents/ceo", timeout_seconds=30.0)

    def build_drain_request(self, shift: ShiftExecutionInput) -> ExecRequest | None:
        return self._drain_req

    def build_cancel_request(self, shift: ShiftExecutionInput) -> ExecRequest | None:
        return None


async def test_runner_releases_and_destroys_sandbox_when_git_push_raises(
    tmp_path: pathlib.Path,
) -> None:
    """REQ-REF-04: Post-exec exception in _git_push() MUST still release(destroy=True)."""
    sandbox = _RecordingSandbox([ExecResult(exit_code=0, stdout=b"done", stderr=b"")])
    sessions = JsonlSessionStore(tmp_path)

    def _boom_push(*args: object) -> GitPushResult:
        raise RuntimeError("git push transport boom")

    runner = AgentShiftRunner(
        sandbox=sandbox,
        adapter=_TestAdapter(),
        sessions=sessions,
        git_pull=lambda *args: "sha-before",
        git_push=_boom_push,
    )
    with pytest.raises(RuntimeError, match="git push transport boom"):
        await runner.run_shift(_shift())
    assert sandbox.released == [("sbx-1", True)]


async def test_runner_destroys_warm_sandbox_on_drain_failure_or_timeout(
    tmp_path: pathlib.Path,
) -> None:
    """REQ-REF-04: Non-zero, timed-out, or raising drain_req forces sandbox destruction."""
    drain_req = ExecRequest(argv=("drain",), cwd="/tmp", timeout_seconds=10.0)
    for bad_drain in (
        ExecResult(exit_code=1, stdout=b"", stderr=b"drain err"),
        ExecResult(exit_code=0, stdout=b"", stderr=b"", timed_out=True),
        RuntimeError("drain socket closed"),
    ):
        sandbox = _RecordingSandbox([ExecResult(exit_code=0, stdout=b"ok", stderr=b""), bad_drain])
        runner = AgentShiftRunner(
            sandbox=sandbox,
            adapter=_TestAdapter(drain_req=drain_req),
            sessions=JsonlSessionStore(tmp_path),
            git_pull=lambda *args: "sha-before",
            git_push=lambda *args: GitPushResult(status="synced", commit_sha="sha-after"),
        )
        res = await runner.run_shift(_shift())
        assert res.status == "succeeded"
        assert sandbox.released == [("sbx-1", True)]


async def test_runner_classifies_transport_error_and_hung_exit_destroy(
    tmp_path: pathlib.Path,
) -> None:
    """REQ-REF-04: Transport error or exit_code < 0 forces sandbox destruction."""
    sandbox = _RecordingSandbox(
        [ExecResult(exit_code=0, stdout=b"", stderr=b"docker socket lost", transport_error=True)]
    )
    runner = AgentShiftRunner(
        sandbox=sandbox,
        adapter=_TestAdapter(),
        sessions=JsonlSessionStore(tmp_path),
        git_pull=lambda *args: "sha-before",
        git_push=lambda *args: GitPushResult(status="clean", commit_sha="sha-before"),
    )
    res = await runner.run_shift(_shift())
    assert res.status == "failed"
    assert res.error_code == "exec_transport_error"
    assert sandbox.released == [("sbx-1", True)]

    sandbox_hung = _RecordingSandbox([ExecResult(exit_code=-1, stdout=b"", stderr=b"hung")])
    runner_hung = AgentShiftRunner(
        sandbox=sandbox_hung,
        adapter=_TestAdapter(),
        sessions=JsonlSessionStore(tmp_path),
        git_pull=lambda *args: "sha-before",
        git_push=lambda *args: GitPushResult(status="clean", commit_sha="sha-before"),
    )
    res_hung = await runner_hung.run_shift(_shift())
    assert res_hung.status == "failed"
    assert sandbox_hung.released == [("sbx-1", True)]


async def test_runner_prepare_honors_timeout_and_emits_prepare_failed(
    tmp_path: pathlib.Path,
) -> None:
    """REQ-REF-04: Prepare step passes positive timeout (or defaults 30s) & fails prepare_failed."""
    prep_req = ExecRequest(argv=("acpx", "sessions", "new"), cwd="/repo", timeout_seconds=12.5)
    sandbox = _RecordingSandbox(
        [ExecResult(exit_code=1, stdout=b"", stderr=b"session init failed")]
    )
    runner = AgentShiftRunner(
        sandbox=sandbox,
        adapter=_TestAdapter(prepare_reqs=(prep_req,)),
        sessions=JsonlSessionStore(tmp_path),
        git_pull=lambda *args: "sha-before",
        git_push=lambda *args: GitPushResult(status="clean", commit_sha="sha-before"),
    )
    res = await runner.run_shift(_shift())
    assert res.status == "failed"
    assert res.error_code == "prepare_failed"
    assert sandbox.wait_timeouts == [12.5]
    assert sandbox.released == [("sbx-1", True)]

    prep_zero = ExecRequest(argv=("acpx", "sessions", "new"), cwd="/repo", timeout_seconds=0.0)
    sbx_zero = _RecordingSandbox([ExecResult(exit_code=1, stdout=b"", stderr=b"bad")])
    runner_zero = AgentShiftRunner(
        sandbox=sbx_zero,
        adapter=_TestAdapter(prepare_reqs=(prep_zero,)),
        sessions=JsonlSessionStore(tmp_path),
        git_pull=lambda *args: "sha-before",
        git_push=lambda *args: GitPushResult(status="clean", commit_sha="sha-before"),
    )
    await runner_zero.run_shift(_shift())
    assert sbx_zero.wait_timeouts == [30.0]


async def test_runner_release_failure_does_not_clobber_succeeded_shift_or_double_release(
    tmp_path: pathlib.Path,
) -> None:
    """REQ-REF-04: release() runs once in finally; failure does not clobber succeeded shift."""
    sandbox = _RecordingSandbox(
        [ExecResult(exit_code=0, stdout=b"ok", stderr=b"")], fail_release=True
    )
    sessions = JsonlSessionStore(tmp_path)
    runner = AgentShiftRunner(
        sandbox=sandbox,
        adapter=_TestAdapter(),
        sessions=sessions,
        git_pull=lambda *args: "sha-before",
        git_push=lambda *args: GitPushResult(status="synced", commit_sha="sha-after"),
    )
    res = await runner.run_shift(_shift())
    assert res.status == "succeeded"
    assert len(sandbox.released) == 1
    end_records = [r for r in sessions.read_recent("ceo") if r.kind == "shift_end"]
    assert len(end_records) == 1 and end_records[0].data["status"] == "succeeded"
