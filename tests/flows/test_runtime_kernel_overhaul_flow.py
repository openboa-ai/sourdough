"""Boundary & flow tests for PR A: Self-Healing Kernel & Scope-Partitioned Batching (ADR-45, 46)."""

from __future__ import annotations

import json
import pathlib
import subprocess
from collections.abc import Mapping
from typing import Any

import pytest
from tests.fakes.events import FakeEventTransport
from tests.fakes.sandbox import FakeSandboxRuntime

from sourdough.agent import (
    AgentShiftRunner,
    ConsolidationPlanner,
    GitPullResult,
    GitPushResult,
    JsonlSessionStore,
    parse_acp_ndjson,
)
from sourdough.company import (
    ActionGateway,
    CompanyDispatcher,
    ControlPlaneOrchestrator,
    DispatcherHooks,
    EventRouter,
    OperationalPauseService,
    OrchestratorDeps,
    PolicyService,
    TimerScheduler,
    build_core_action_catalog,
)
from sourdough.company.handlers import CoreCatalogDeps
from sourdough.foundation.config import ConfigManager
from sourdough.foundation.contracts.execution import ShiftExecutionInput, ShiftExecutionResult
from sourdough.foundation.contracts.sandbox import (
    ExecRequest,
    ExecResult,
    RepoMountSpec,
    SandboxHandle,
    SandboxPolicy,
    SandboxSpec,
)
from sourdough.foundation.contracts.state import InboxSettlementUpdate
from sourdough.foundation.contracts.state_models import AgentRecord, InboxItemRecord, ShiftRecord
from sourdough.foundation.errors import PreconditionFailedError
from sourdough.foundation.storage import SqlStateStore
from sourdough.runtime.proxy import ShiftTokenRegistry
from sourdough.runtime.repos import (
    GitSyncContext,
    LocalGitRepoStore,
    commit_and_push_safety_net,
    sync_repo_in_sandbox,
)
from sourdough.runtime.sandbox.docker_http import HttpDockerClient


class _FakeClock:
    def __init__(self, now_ns: int = 1_000_000_000) -> None:
        self.now = now_ns

    def now_ns(self) -> int:
        return self.now


class _RecordingRunner:
    def __init__(self) -> None:
        self.calls: list[ShiftExecutionInput] = []

    async def run_shift(self, shift: ShiftExecutionInput) -> ShiftExecutionResult:
        self.calls.append(shift)
        return ShiftExecutionResult(shift_id=shift.shift_id, status="succeeded", no_op=False)

    async def interrupt_shift(self, agent_id: str, shift_id: str) -> bool:
        return False


def _seed_agent(state: SqlStateStore, agent_id: str = "ceo") -> None:
    with state.begin_write() as uow:
        uow.agents.insert(
            AgentRecord(
                agent_id=agent_id,
                name=agent_id.upper(),
                agent_dir=f"agents/{agent_id}",
                mission="Operate reliably.",
                adapter="acp",
                provider="openai_codex",
                execution_profile_ref="default",
                fencing_token=1,
                status="active",
                created_at_ns=10,
            )
        )
        uow.commit()


def _enqueue(
    state: SqlStateStore,
    *,
    item_id: str,
    topic: str,
    payload: Mapping[str, Any],
    priority: int = 1,
    created_at_ns: int = 10,
    agent_id: str = "ceo",
) -> None:
    with state.begin_write() as uow:
        uow.scheduler.enqueue_inbox_idempotent(
            InboxItemRecord(
                item_id=item_id,
                agent_id=agent_id,
                event_id=f"ev-{item_id}",
                topic=topic,
                event_payload_json=json.dumps(dict(payload), sort_keys=True),
                priority=priority,
                state="queued",
                attempt_count=0,
                next_attempt_at_ns=0,
                created_at_ns=created_at_ns,
                updated_at_ns=created_at_ns,
            )
        )
        uow.commit()


def test_claim_next_batch_partitions_by_consolidation_work_id_and_ops(
    tmp_path: pathlib.Path,
) -> None:
    """REQ-EVL-06: Inbox batches isolate consolidation, distinct work_ids, and ops cleanly."""
    state = SqlStateStore.from_data_dir(tmp_path / "data")
    _seed_agent(state)
    _enqueue(
        state,
        item_id="i-steer",
        topic="board.steer",
        payload={"msg": "hi"},
        priority=0,
        created_at_ns=5,
    )
    _enqueue(
        state,
        item_id="i-w1-a",
        topic="work.assigned",
        payload={"work_id": "wrk_1"},
        priority=1,
        created_at_ns=10,
    )
    _enqueue(
        state,
        item_id="i-w2-a",
        topic="work.assigned",
        payload={"work_id": "wrk_2"},
        priority=1,
        created_at_ns=11,
    )
    _enqueue(
        state,
        item_id="i-w1-b",
        topic="work.commented",
        payload={"work_id": "wrk_1"},
        priority=1,
        created_at_ns=12,
    )
    _enqueue(
        state,
        item_id="i-cons",
        topic="memory.consolidation_due",
        payload={},
        priority=2,
        created_at_ns=13,
    )

    with state.begin_write() as uow:
        _, b1 = uow.scheduler.claim_next_batch(
            "ceo", shift_id="sh-1", now_ns=100, lease_expires_at_ns=500, max_batch_size=16
        )
        assert [i.item_id for i in b1] == ["i-steer"]
        uow.scheduler.settle_inbox_shift_fenced(
            InboxSettlementUpdate(shift_id="sh-1", final_state="done", updated_at_ns=101)
        )

        _, b2 = uow.scheduler.claim_next_batch(
            "ceo", shift_id="sh-2", now_ns=102, lease_expires_at_ns=500, max_batch_size=16
        )
        assert [i.item_id for i in b2] == ["i-w1-a", "i-w1-b"]
        uow.scheduler.settle_inbox_shift_fenced(
            InboxSettlementUpdate(shift_id="sh-2", final_state="done", updated_at_ns=103)
        )

        _, b3 = uow.scheduler.claim_next_batch(
            "ceo", shift_id="sh-3", now_ns=104, lease_expires_at_ns=500, max_batch_size=16
        )
        assert [i.item_id for i in b3] == ["i-w2-a"]
        uow.scheduler.settle_inbox_shift_fenced(
            InboxSettlementUpdate(shift_id="sh-3", final_state="done", updated_at_ns=105)
        )

        _, b4 = uow.scheduler.claim_next_batch(
            "ceo", shift_id="sh-4", now_ns=106, lease_expires_at_ns=500, max_batch_size=16
        )
        assert [i.item_id for i in b4] == ["i-cons"]
        uow.commit()
    state.close()


@pytest.mark.asyncio
async def test_consolidation_idle_skip_never_drops_queued_board_steer(
    tmp_path: pathlib.Path,
) -> None:
    """REQ-EVL-06: Consolidation $0 skip never drops queued work or board.steer events."""
    data_dir = tmp_path / "data"
    state = SqlStateStore.from_data_dir(data_dir)
    cfg_mgr = ConfigManager(data_dir / "config.json")
    sessions = JsonlSessionStore(data_dir)
    planner = ConsolidationPlanner(data_dir)
    runner = _RecordingRunner()
    _seed_agent(state)

    # Consolidation arrived earlier at equal priority with board.steer.
    _enqueue(
        state,
        item_id="c1",
        topic="memory.consolidation_due",
        payload={},
        priority=1,
        created_at_ns=10,
    )
    _enqueue(
        state,
        item_id="s1",
        topic="board.steer",
        payload={"directive": "ship now"},
        priority=1,
        created_at_ns=11,
    )

    dispatcher = CompanyDispatcher(
        state=state,
        config_provider=lambda: cfg_mgr.get().config,
        runner=runner,
        tokens=ShiftTokenRegistry(),
        hooks=DispatcherHooks(sessions=sessions, consolidation=planner),
    )

    out1 = await dispatcher.dispatch_agent("ceo")
    assert out1.dispatched is True and out1.result is not None and out1.result.no_op is True
    assert len(runner.calls) == 0

    # board.steer MUST still be queued and execute cleanly on the very next dispatch!
    with state.begin_read() as ro:
        queued = ro.scheduler.list_inbox_items(agent_id="ceo", state="queued")
        assert [q.item_id for q in queued] == ["s1"]

    out2 = await dispatcher.dispatch_agent("ceo")
    assert out2.dispatched is True
    assert len(runner.calls) == 1
    assert runner.calls[0].triggers[0].topic == "board.steer"
    state.close()


def test_receipt_parser_excludes_thoughts_tools_and_flags_jsonrpc_errors() -> None:
    """REQ-EVL-05: parse_acp_ndjson filters to agent_message_chunk and flags JSON-RPC errors."""
    lines = [
        json.dumps(
            {
                "params": {
                    "update": {
                        "sessionUpdate": "agent_thought_chunk",
                        "content": {"type": "text", "text": "INTERNAL REASONING SECRET"},
                    }
                }
            }
        ),
        json.dumps(
            {
                "params": {
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": "First update."},
                    }
                }
            }
        ),
        json.dumps(
            {
                "params": {
                    "update": {
                        "sessionUpdate": "tool_call",
                        "content": {"type": "text", "text": "RAW TOOL PAYLOAD"},
                    }
                }
            }
        ),
        json.dumps(
            {
                "params": {
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": [
                            {"type": "text", "text": "Second "},
                            {"type": "text", "text": "update."},
                        ],
                    }
                }
            }
        ),
    ]
    parsed = parse_acp_ndjson("\n".join(lines).encode("utf-8"))
    assert "INTERNAL REASONING" not in parsed.assistant_text
    assert "RAW TOOL PAYLOAD" not in parsed.assistant_text
    assert parsed.assistant_text == "First update.\nSecond update."
    assert parsed.saw_system_error is False

    err_line = json.dumps(
        {"jsonrpc": "2.0", "id": 7, "error": {"code": -32000, "message": "Authentication required"}}
    )
    parsed_err = parse_acp_ndjson(err_line.encode("utf-8"))
    assert parsed_err.saw_system_error is True
    assert parsed_err.error_message == "Authentication required"
    assert parsed_err.assistant_text == ""


class _TrackingSandbox:
    runtime_name = "tracking"

    def __init__(self, next_results: list[ExecResult]) -> None:
        self._results = list(next_results)
        self.released: list[bool] = []
        self.exec_argvs: list[tuple[str, ...]] = []

    def capabilities(self) -> Any:
        return None

    def is_available(self) -> tuple[bool, str | None]:
        return True, None

    def reconcile_instance(self, instance_id: str) -> Any:
        return None

    def reconcile_orphans(self, *, instance_id: str, active_run_token: str) -> list[str]:
        del instance_id, active_run_token
        return []

    def acquire(self, spec: SandboxSpec) -> SandboxHandle:
        return SandboxHandle("sbx-1", "tracking", spec.instance_id, spec.agent_id, spec.policy_sha)

    def write_file(self, handle: SandboxHandle, sandbox_path: str, content: bytes) -> None:
        return None

    def start_exec(self, handle: SandboxHandle, request: ExecRequest) -> Any:
        self.exec_argvs.append(request.argv)
        res = self._results.pop(0) if self._results else ExecResult(0, b"", b"")

        class _H:
            exec_id = "e-1"

            def wait(
                self, *, cancel_event: Any = None, timeout_seconds: float | None = None
            ) -> ExecResult:
                return res

            def kill(self) -> None:
                return None

        return _H()

    def release(self, handle: SandboxHandle, *, destroy: bool = False) -> None:
        self.released.append(destroy)


class _SimpleAdapter:
    adapter_name = "acp"

    def __init__(self, *, include_prep: bool = False) -> None:
        self._include_prep = include_prep

    def layer1_files(self, shift: ShiftExecutionInput) -> Mapping[str, bytes]:
        return {"/tmp/l1.md": b"ok"}

    def build_prepare_requests(
        self, shift: ShiftExecutionInput, *, warm_sandbox: bool
    ) -> tuple[ExecRequest, ...]:
        if not self._include_prep:
            return ()
        return (ExecRequest(argv=("acpx", "sessions", "ensure"), cwd="/repo"),)

    def build_exec_request(
        self, shift: ShiftExecutionInput, *, prompt_path: str, warm_sandbox: bool
    ) -> ExecRequest:
        return ExecRequest(argv=("acpx", "prompt"), cwd="/repo")

    def build_drain_request(self, shift: ShiftExecutionInput) -> ExecRequest:
        return ExecRequest(argv=("drain", "queues"), cwd="/repo")

    def build_cancel_request(self, shift: ShiftExecutionInput) -> ExecRequest | None:
        return None


def _make_shift_input(shift_id: str = "sh-1") -> ShiftExecutionInput:
    return ShiftExecutionInput(
        instance_id="inst-a",
        shift_id=shift_id,
        agent_id="ceo",
        name="CEO",
        fencing_token=1,
        adapter="acp",
        provider="openai_codex",
        model="gpt-6-luna",
        reasoning_effort="medium",
        mission="Lead.",
        sandbox_image="sourdough-agent:dev",
        sandbox_policy=SandboxPolicy(),
        repo_mount=RepoMountSpec(
            mount_path="/repo", agent_dir="agents/ceo", proxy_url="http://p/repo.git"
        ),
        gateway_url="http://p",
        shift_token="tok-1",
        triggers=(),
    )


@pytest.mark.asyncio
async def test_runner_destroys_sandbox_on_fatal_crash_and_records_pull_exception(
    tmp_path: pathlib.Path,
) -> None:
    """REQ-EVL-03: Fatal crashes destroy container; pull errors log shift_end; healthy drains."""
    sessions = JsonlSessionStore(tmp_path)

    def _ok_pull(*_: Any) -> GitPullResult:
        return GitPullResult("a" * 40)

    def _ok_push(*_: Any) -> GitPushResult:
        return GitPushResult("clean", "a" * 40)

    # 1. exit_134 -> destroy=True (no drain).
    sbx_crash = _TrackingSandbox([ExecResult(134, b"", b"FATAL OOM")])
    runner_crash = AgentShiftRunner(
        sandbox=sbx_crash,
        adapter=_SimpleAdapter(),
        sessions=sessions,
        git_pull=_ok_pull,
        git_push=_ok_push,
    )
    res_crash = await runner_crash.run_shift(_make_shift_input("sh-134"))
    assert res_crash.status == "failed" and res_crash.error_code == "exit_134"
    assert sbx_crash.released == [True]

    # 2. prepare failure -> destroy=True.
    sbx_prep = _TrackingSandbox([ExecResult(1, b"", b"prep fail")])
    runner_prep = AgentShiftRunner(
        sandbox=sbx_prep,
        adapter=_SimpleAdapter(include_prep=True),
        sessions=sessions,
        git_pull=_ok_pull,
        git_push=_ok_push,
    )
    await runner_prep.run_shift(_make_shift_input("sh-prep"))
    assert sbx_prep.released == [True]

    # 3. _pull_repo raises -> destroy=True AND shift_end written with session_tainted=True.
    sbx_pull = _TrackingSandbox([])
    runner_pull = AgentShiftRunner(
        sandbox=sbx_pull,
        adapter=_SimpleAdapter(),
        sessions=sessions,
        git_pull=lambda *_: (_ for _ in ()).throw(PreconditionFailedError("git clone boom")),
        git_push=_ok_push,
    )
    with pytest.raises(PreconditionFailedError, match="git clone boom"):
        await runner_pull.run_shift(_make_shift_input("sh-pull-fail"))
    assert sbx_pull.released == [True]
    recs = [r for r in sessions.read_recent("ceo") if r.shift_id == "sh-pull-fail"]
    assert [r.kind for r in recs] == ["shift_start", "shift_end"]
    assert recs[1].data["session_tainted"] is True

    # 4. Healthy shift -> runs drain request and keeps container warm (destroy=False).
    sbx_ok = _TrackingSandbox([ExecResult(0, b"done", b""), ExecResult(0, b"", b"")])
    runner_ok = AgentShiftRunner(
        sandbox=sbx_ok,
        adapter=_SimpleAdapter(),
        sessions=sessions,
        git_pull=_ok_pull,
        git_push=_ok_push,
    )
    res_ok = await runner_ok.run_shift(_make_shift_input("sh-ok"))
    assert res_ok.status == "succeeded"
    assert sbx_ok.released == [False]
    assert ("drain", "queues") in sbx_ok.exec_argvs


def test_git_safety_net_scopes_commit_to_agent_dir_and_clears_stale_lock(
    tmp_path: pathlib.Path,
) -> None:
    """REQ-EVL-04: Safety-net commit isolates agent_dir & clears stale .git/index.lock."""
    repo = LocalGitRepoStore(tmp_path / "repo.git")
    repo.ensure_repo(
        initial_files={
            "company/shared.md": b"v1\n",
            "agents/ceo/MEMORY.md": b"# Memory\n",
        }
    )
    (repo.bare_repo_path / "hooks" / "pre-receive").unlink()

    sbx = FakeSandboxRuntime(tmp_path / "sbx")
    handle = sbx.acquire(SandboxSpec("inst-a", "ceo", "img", SandboxPolicy(), "sha-1"))
    mount = RepoMountSpec(
        mount_path="/repo",
        agent_dir="agents/ceo",
        proxy_url=repo.bare_repo_path.as_uri(),
        branch="main",
    )
    sync_repo_in_sandbox(sbx, handle, mount, shift_token="t1", ctx=GitSyncContext("ceo", "sh-1"))

    # Stage an edit to company/shared.md AND modify agents/ceo/MEMORY.md.
    repo_root = tmp_path / "sbx" / handle.sandbox_id / "repo"
    (repo_root / "company" / "shared.md").write_text("SHOULD NOT LEAK\n", encoding="utf-8")
    subprocess.run(["git", "add", "company/shared.md"], cwd=repo_root, check=True)
    (repo_root / "agents" / "ceo" / "MEMORY.md").write_text("# Memory\n- clean\n", encoding="utf-8")

    res = commit_and_push_safety_net(
        sbx, handle, mount, shift_token="t1", agent_id="ceo", shift_id="sh-1"
    )
    assert res.status == "synced"
    assert repo.read_file("agents/ceo/MEMORY.md") == b"# Memory\n- clean\n"
    assert repo.read_file("company/shared.md") == b"v1\n"

    # Plant a stale .git/index.lock and confirm next sync_repo_in_sandbox recovers cleanly.
    lock_file = repo_root / ".git" / "index.lock"
    lock_file.write_text("stale", encoding="utf-8")
    sync_repo_in_sandbox(sbx, handle, mount, shift_token="t2", ctx=GitSyncContext("ceo", "sh-2"))
    assert not lock_file.exists()


def test_http_docker_api_propagates_dynamic_exec_timeout() -> None:
    """REQ-EVL-02: HttpDockerClient accepts per-exec timeout above hardcoded 300s."""
    client = HttpDockerClient(base_url="http://docker-proxy:2375")
    client.api.set_exec_timeout("exec-long", 930.0)
    assert client.api._exec_timeouts["exec-long"] == 930.0


@pytest.mark.asyncio
async def test_orchestrator_periodically_reclaims_expired_shifts_and_sweeps_idle_sandboxes(
    tmp_path: pathlib.Path,
) -> None:
    """REQ-EVL-07: ControlPlaneOrchestrator runs periodic lease reclaim & idle sandbox sweep."""
    data_dir = tmp_path / "data"
    state = SqlStateStore.from_data_dir(data_dir)
    cfg_mgr = ConfigManager(data_dir / "config.json")
    clock = _FakeClock(now_ns=100_000_000_000)
    _seed_agent(state)

    with state.begin_write() as uow:
        uow.scheduler.enqueue_inbox_idempotent(
            InboxItemRecord("i-exp", "ceo", "ev-exp", "timer.due", "{}", 1, "queued", 0, 0, 10, 10)
        )
        tok, _ = uow.scheduler.claim_next_batch(
            "ceo",
            shift_id="sh-stuck",
            now_ns=10_000_000_000,
            lease_expires_at_ns=20_000_000_000,
            max_batch_size=4,
        )
        uow.scheduler.insert_shift(
            ShiftRecord("sh-stuck", "ceo", tok, "{}", "running", 10_000_000_000)
        )
        uow.commit()

    sweeps: list[int] = []

    def _sweep() -> int:
        sweeps.append(1)
        return 1

    events = FakeEventTransport()
    pause = OperationalPauseService(state_path=data_dir / "pause.json")
    policies = PolicyService(state=state, config_provider=lambda: cfg_mgr.get().config)
    repo = LocalGitRepoStore(data_dir / "repo.git")
    repo.ensure_repo(initial_files={"CHARTER.md": b"# C\n"})
    timers = TimerScheduler(state=state, transport=events, pause_guard=pause, clock=clock)
    gateway = ActionGateway(
        catalog=build_core_action_catalog(
            CoreCatalogDeps(
                state=state,
                config_provider=lambda: cfg_mgr.get().config,
                repo=repo,
                pause=pause,
                policies=policies,
                agents=None,  # type: ignore[arg-type]
                work_board=None,  # type: ignore[arg-type]
                timers=timers,
                transport=events,
            )
        ),
        policies=policies,
        pause=pause,
    )
    dispatcher = CompanyDispatcher(
        state=state,
        config_provider=lambda: cfg_mgr.get().config,
        runner=_RecordingRunner(),
        tokens=ShiftTokenRegistry(),
        hooks=DispatcherHooks(pause_guard=pause, clock=clock),
    )
    orch = ControlPlaneOrchestrator(
        OrchestratorDeps(
            state=state,
            config_provider=lambda: cfg_mgr.get().config,
            events=events,
            event_router=EventRouter(state=state),
            timers=timers,
            dispatcher=dispatcher,
            gateway=gateway,
            sweep_idle_sandboxes=_sweep,
            clock=clock,
            reclaim_interval_seconds=30.0,
        )
    )
    await orch.tick_once()
    # Expired shift was reclaimed and idle sweep executed!
    with state.begin_read() as ro:
        sh = ro.scheduler.get_shift("sh-stuck")
        assert (
            sh is not None and sh.status == "timed_out" and sh.error_code == "shift_lease_expired"
        )
    assert len(sweeps) == 1
    state.close()
