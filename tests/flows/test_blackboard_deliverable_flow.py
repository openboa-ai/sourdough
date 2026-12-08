"""Boundary & Flow tests for PR 2: Blackboard & Deliverable Contract (REQ-SYS-08..14)."""

from __future__ import annotations

import asyncio
import json
import os
import pathlib
import subprocess
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import pytest
from starlette.testclient import TestClient
from tests.fakes.events import FakeEventTransport
from tests.fakes.sandbox import FakeSandboxRuntime

from sourdough.agent import (
    AgentShiftRunner,
    GitPullResult,
    GitPushResult,
    JsonlSessionStore,
    ShiftRunnerHooks,
)
from sourdough.company import (
    ActionGateway,
    AuditService,
    CompanyDispatcher,
    ControlPlaneOrchestrator,
    DispatcherHooks,
    EventRouter,
    EventRouterHooks,
    OperationalPauseService,
    OrchestratorDeps,
    PolicyService,
    TimerScheduler,
    WorkBoardHooks,
    WorkBoardService,
)
from sourdough.company.collab import (
    AddWorkEntryInput,
    CreateWorkInput,
    PublishCoordinator,
    UpdateWorkInput,
)
from sourdough.company.handlers.company import build_company_actions
from sourdough.company.handlers.work import build_work_actions
from sourdough.foundation.config import CompanyConfig, ConfigManager, ExecutionProfileConfig
from sourdough.foundation.contracts.events import EventEnvelope
from sourdough.foundation.contracts.execution import ShiftExecutionInput, ShiftExecutionResult
from sourdough.foundation.contracts.proxy import ActionCallRequest
from sourdough.foundation.contracts.repos import PublishRequest
from sourdough.foundation.contracts.sandbox import ExecRequest
from sourdough.foundation.contracts.state_models import (
    AgentRecord,
    EventSubscriptionRecord,
    PolicyBindingRecord,
    PolicyRecord,
    PolicyStatementRecord,
    ShiftRecord,
)
from sourdough.foundation.errors import PolicyDeniedError, PreconditionFailedError
from sourdough.foundation.storage import SqlStateStore
from sourdough.runtime.proxy import ShiftTokenRegistry
from sourdough.runtime.repos import LocalGitRepoStore
from sourdough.runtime.repos.pre_receive import PushEvaluationInput, evaluate_push_policy
from sourdough.server import build_control_plane


class _MutableClock:
    def __init__(self, now_ns: int = 1_000_000_000_000) -> None:
        self.now = now_ns

    def now_ns(self) -> int:
        return self.now


class _EchoAdapter:
    adapter_name = "acp"

    def layer1_files(self, shift: ShiftExecutionInput) -> Mapping[str, bytes]:
        del shift
        return {}

    def build_exec_request(
        self, shift: ShiftExecutionInput, *, prompt_path: str, warm_sandbox: bool
    ) -> ExecRequest:
        del shift, prompt_path, warm_sandbox
        script = (
            "import pathlib; "
            "pathlib.Path('captured_prompt.md').write_bytes("
            "pathlib.Path('shift_prompt.md').read_bytes())"
        )
        return ExecRequest(argv=(sys.executable, "-c", script), cwd="/tmp")

    def build_cancel_request(self, shift: ShiftExecutionInput) -> ExecRequest | None:
        del shift
        return None


class _StubRunner:
    def __init__(self) -> None:
        self.calls: list[ShiftExecutionInput] = []

    async def run_shift(self, shift: ShiftExecutionInput) -> ShiftExecutionResult:
        self.calls.append(shift)
        return ShiftExecutionResult(shift_id=shift.shift_id, status="succeeded")

    async def interrupt_shift(self, agent_id: str, shift_id: str) -> bool:
        del agent_id, shift_id
        return False


@dataclass
class _Harness:
    clock: _MutableClock
    state: SqlStateStore
    cfg_mgr: ConfigManager
    repo: LocalGitRepoStore
    transport: FakeEventTransport
    audit: AuditService
    work_board: WorkBoardService
    gateway: ActionGateway
    router: EventRouter


def _git(
    cwd: pathlib.Path, *args: str, env: Mapping[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    full_env = {**os.environ, **(env or {})}
    return subprocess.run(
        ["git", *args], cwd=cwd, env=full_env, capture_output=True, text=True, check=False
    )


async def _drain_events(transport: FakeEventTransport) -> list[EventEnvelope]:
    collected: list[EventEnvelope] = []

    async def _collect(batch: Sequence[EventEnvelope]) -> None:
        collected.extend(batch)

    await transport.drain_once(
        consumer_name="test-flow",
        topic_filter=">",
        batch_size=100,
        handler=_collect,
    )
    return collected


def _push_work_branch(
    bare_repo: pathlib.Path,
    tmp_path: pathlib.Path,
    *,
    branch: str,
    files: Mapping[str, str],
    message: str,
    clone_name: str,
    env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    work = tmp_path / clone_name
    if work.exists():
        assert _git(work, "fetch", "origin").returncode == 0
    else:
        assert _git(tmp_path, "clone", str(bare_repo), str(work)).returncode == 0
        _git(work, "config", "user.name", "Test Agent")
        _git(work, "config", "user.email", "test@sourdough.local")
    assert _git(work, "checkout", "-B", branch, "origin/main").returncode == 0
    for rel, content in files.items():
        path = work / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    assert _git(work, "add", "-A").returncode == 0
    assert _git(work, "commit", "-m", message).returncode == 0
    push_env: dict[str, str]
    if env is not None:
        push_env = dict(env)
    elif branch.startswith("work/"):
        agent = branch.split("/", 2)[1]
        push_env = {
            "SOURDOUGH_PUSH_AGENT_ID": agent,
            "SOURDOUGH_PUSH_AGENT_DIR": f"agents/{agent}",
            "SOURDOUGH_PUSH_ACCESS": "rw",
        }
    else:
        push_env = {"SOURDOUGH_PUSH_BYPASS": "1"}
    return _git(work, "push", "origin", branch, env=push_env)


def _build_harness(
    tmp_path: pathlib.Path,
    agent_ids: tuple[str, ...] = ("ceo", "alpha", "beta", "gamma"),
) -> _Harness:
    clock = _MutableClock()
    state = SqlStateStore.from_data_dir(tmp_path / "db")
    cfg_mgr = ConfigManager(tmp_path / "config.json")
    cfg_mgr.patch(
        {
            "execution_profiles": {
                "default": ExecutionProfileConfig(
                    adapter="acp", provider="openai_codex", model="gpt-6-luna"
                ).model_dump()
            }
        },
        base_hash=cfg_mgr.get().base_hash,
    )
    repo = LocalGitRepoStore(tmp_path / "repo.git")
    repo.ensure_repo(
        initial_files={
            "CHARTER.md": b"# Charter\n",
            "company/README.md": b"# Company\n",
            **{f"agents/{aid}/AGENTS.md": f"# {aid}\n".encode() for aid in agent_ids},
        }
    )
    now = clock.now_ns()
    with state.begin_write() as uow:
        uow.policies.upsert_policy(
            PolicyRecord("pol-full", "Full", "Allow all", 1, "board:owner", now, now),
            [PolicyStatementRecord("st-full", "pol-full", "allow", "*", "*", "{}")],
        )
        for aid in agent_ids:
            uow.agents.insert(
                AgentRecord(
                    agent_id=aid,
                    name=aid.upper(),
                    agent_dir=f"agents/{aid}",
                    mission=f"Mission {aid}",
                    adapter="acp",
                    provider="openai_codex",
                    execution_profile_ref="default",
                    fencing_token=1,
                    status="active",
                    created_at_ns=now,
                )
            )
            uow.policies.bind_policy(
                PolicyBindingRecord(
                    f"bind-{aid}", f"agent:{aid}", "pol-full", "grant", "*", "board:owner", now
                )
            )
        if agent_ids:
            uow.scheduler.insert_shift(ShiftRecord("sh-1", agent_ids[0], 1, "{}", "running", now))
        uow.commit()
    transport = FakeEventTransport()
    audit = AuditService(state=state, clock=clock)
    work_board = WorkBoardService(
        state=state,
        transport=transport,
        clock=clock,
        hooks=WorkBoardHooks(repo=repo, config_provider=lambda: cfg_mgr.get().config, audit=audit),
    )
    policies = PolicyService(state=state, config_provider=lambda: cfg_mgr.get().config)
    pause = OperationalPauseService()
    publish_coordinator = PublishCoordinator(
        state=state,
        config_provider=lambda: cfg_mgr.get().config,
        repo=repo,
        work_board=work_board,
        transport=transport,
    )
    specs = [
        *build_work_actions(work_board),
        *build_company_actions(
            state=state,
            config_provider=lambda: cfg_mgr.get().config,
            repo=repo,
            pause=pause,
            publish_coordinator=publish_coordinator,
        ),
    ]
    catalog = {spec.descriptor.name: spec for spec in specs}
    gateway = ActionGateway(catalog=catalog, policies=policies, pause=pause)
    router = EventRouter(
        state=state,
        clock=clock,
        hooks=EventRouterHooks(
            config_provider=lambda: cfg_mgr.get().config, transport=transport, audit=audit
        ),
    )
    return _Harness(clock, state, cfg_mgr, repo, transport, audit, work_board, gateway, router)


def _req(
    action: str,
    args: Mapping[str, Any],
    *,
    actor_id: str,
    trigger_loop_depth: int = 0,
    correlation_id: str = "",
    causation_id: str | None = None,
) -> ActionCallRequest:
    return ActionCallRequest(
        action=action,
        args=dict(args),
        actor_id=actor_id,
        shift_id="sh-1",
        fencing_token=1,
        trigger_loop_depth=trigger_loop_depth,
        correlation_id=correlation_id,
        causation_id=causation_id,
    )


async def test_blackboard_assignment_targeted_completion_and_parent_rollup(
    tmp_path: pathlib.Path,
) -> None:
    """REQ-SYS-08: work.assigned, targeted work.completed, and parent work.children_completed."""
    h = _build_harness(tmp_path)
    try:
        parent, _ = await h.work_board.create_item(
            CreateWorkInput(title="Launch Q3 Research", created_by="agent:ceo", assignee_id="ceo")
        )
        assert [e.topic for e in await _drain_events(h.transport)] == ["work.created"]

        c1, _ = await h.work_board.create_item(
            CreateWorkInput(
                title="Deliverable 1",
                created_by="agent:ceo",
                parent_id=parent.work_id,
                assignee_id="alpha",
            )
        )
        c2, _ = await h.work_board.create_item(
            CreateWorkInput(
                title="Deliverable 2",
                created_by="agent:ceo",
                parent_id=parent.work_id,
                assignee_id="beta",
            )
        )
        c3, _ = await h.work_board.create_item(
            CreateWorkInput(
                title="Cancelled Task",
                created_by="agent:ceo",
                parent_id=parent.work_id,
                assignee_id="alpha",
            )
        )
        assigned = [e for e in await _drain_events(h.transport) if e.topic == "work.assigned"]
        assert len(assigned) == 3 and {e.target_ids for e in assigned} == {("alpha",), ("beta",)}

        await h.work_board.update_item(
            UpdateWorkInput(c3.work_id, c3.version, "agent:ceo", status="cancelled")
        )
        await _drain_events(h.transport)

        await h.work_board.update_item(
            UpdateWorkInput(c1.work_id, c1.version, "agent:alpha", status="done")
        )
        ev_c1 = await _drain_events(h.transport)
        assert [e.target_ids for e in ev_c1 if e.topic == "work.completed"] == [("ceo",)]
        assert not any(e.topic == "work.children_completed" for e in ev_c1)

        await h.work_board.update_item(
            UpdateWorkInput(c2.work_id, c2.version, "agent:beta", status="done")
        )
        ev_c2 = await _drain_events(h.transport)
        rollup = [e for e in ev_c2 if e.topic == "work.children_completed"]
        assert len(rollup) == 1 and rollup[0].resource_ref == f"work:{parent.work_id}"
        assert rollup[0].target_ids == ("ceo",)
        assert rollup[0].payload["child_count"] == 2
        assert rollup[0].payload["completed_child_id"] == c2.work_id
        # REQ-CW4-04: Never wake ceo twice on two session scopes when rollup already targets ceo.
        assert [e.target_ids for e in ev_c2 if e.topic == "work.completed"] == [()]

        # Distinct child creator (alpha) != parent owner (ceo): both receive their respective wake.
        p2, _ = await h.work_board.create_item(
            CreateWorkInput(title="Parent 2", created_by="agent:ceo", assignee_id="ceo")
        )
        await _drain_events(h.transport)
        k1, _ = await h.work_board.create_item(
            CreateWorkInput(
                title="Delegated Subtask",
                created_by="agent:alpha",
                parent_id=p2.work_id,
                assignee_id="beta",
            )
        )
        await _drain_events(h.transport)
        await h.work_board.update_item(
            UpdateWorkInput(k1.work_id, k1.version, "agent:beta", status="done")
        )
        ev_k1 = await _drain_events(h.transport)
        assert [e.target_ids for e in ev_k1 if e.topic == "work.children_completed"] == [("ceo",)]
        assert [e.target_ids for e in ev_k1 if e.topic == "work.completed"] == [("alpha",)]
    finally:
        h.state.close()


async def test_review_round_circuit_breaker_escalates_to_ceo(tmp_path: pathlib.Path) -> None:
    """REQ-SYS-09: 3rd changes_requested round escalates reviewer to ceo and halts author wake."""
    h = _build_harness(tmp_path)
    try:
        w, _ = await h.work_board.create_item(
            CreateWorkInput(
                title="Analysis Report",
                created_by="agent:ceo",
                assignee_id="alpha",
                reviewer_id="beta",
            )
        )
        w, _ = await h.work_board.update_item(
            UpdateWorkInput(w.work_id, w.version, "agent:alpha", status="in_review")
        )
        await _drain_events(h.transport)

        for idx in (1, 2):
            w, _ = await h.work_board.update_item(
                UpdateWorkInput(
                    w.work_id,
                    w.version,
                    "agent:beta",
                    status="in_progress",
                    review_feedback=f"Fix section {idx}.",
                )
            )
            evs = await _drain_events(h.transport)
            assert any(e.topic == "work.changes_requested" for e in evs)
            assert not any(e.topic == "board.escalation" for e in evs)
            w, _ = await h.work_board.update_item(
                UpdateWorkInput(w.work_id, w.version, "agent:alpha", status="in_review")
            )
            await _drain_events(h.transport)

        w, _ = await h.work_board.update_item(
            UpdateWorkInput(
                w.work_id,
                w.version,
                "agent:beta",
                status="in_progress",
                review_feedback="Missing executive summary.",
            )
        )
        assert w.status == "in_review" and w.reviewer_id == "ceo"
        evs3 = await _drain_events(h.transport)
        assert not any(e.topic == "work.changes_requested" for e in evs3)
        esc = [e for e in evs3 if e.topic == "board.escalation"]
        assert len(esc) == 1 and esc[0].target_ids == ("ceo",)
        assert esc[0].payload["reason"] == "review_round_exceeded"
        with h.state.begin_read() as ro:
            assert any(
                a.action == "work.escalate" and a.reason_code == "review_round_exceeded"
                for a in ro.audit.list_entries(limit=20)
            )
    finally:
        h.state.close()


async def test_identical_review_feedback_escalates_to_board_when_ceo_involved(
    tmp_path: pathlib.Path,
) -> None:
    """REQ-SYS-09: normalized identical feedback escalates to board:owner when ceo is involved."""
    h = _build_harness(tmp_path)
    try:
        w, _ = await h.work_board.create_item(
            CreateWorkInput(
                title="CEO Memo", created_by="board:owner", assignee_id="ceo", reviewer_id="beta"
            )
        )
        w, _ = await h.work_board.update_item(
            UpdateWorkInput(w.work_id, w.version, "agent:ceo", status="in_review")
        )
        await _drain_events(h.transport)
        w, _ = await h.work_board.update_item(
            UpdateWorkInput(
                w.work_id,
                w.version,
                "agent:beta",
                status="in_progress",
                review_feedback="Cite SEC.",
            )
        )
        await _drain_events(h.transport)
        w, _ = await h.work_board.update_item(
            UpdateWorkInput(w.work_id, w.version, "agent:ceo", status="in_review")
        )
        await _drain_events(h.transport)
        w, _ = await h.work_board.update_item(
            UpdateWorkInput(
                w.work_id,
                w.version,
                "agent:beta",
                status="in_progress",
                review_feedback="  cite   sec. ",
            )
        )
        assert w.status == "in_review" and w.reviewer_id == "board:owner"
        evs = await _drain_events(h.transport)
        assert not any(e.topic == "work.changes_requested" for e in evs)
        esc = [e for e in evs if e.topic == "board.escalation"]
        assert len(esc) == 1 and esc[0].payload["reason"] == "repeated_review_feedback"
    finally:
        h.state.close()


async def test_wake_context_injection_bounded_and_scrubbed(tmp_path: pathlib.Path) -> None:
    """REQ-SYS-10: CompanyDispatcher injects bounded (<= 12 KiB), scrubbed wake context."""
    h = _build_harness(tmp_path, ("alpha", "beta"))
    try:
        assert (
            _push_work_branch(
                tmp_path / "repo.git",
                tmp_path,
                branch="work/alpha/plan",
                files={"company/plan.md": "# Q3 Plan\nline 2\n"},
                message="add plan",
                clone_name="clone-wake",
            ).returncode
            == 0
        )
        blocker, _ = await h.work_board.create_item(
            CreateWorkInput(title="Upstream Blocker", created_by="agent:beta")
        )
        work, _ = await h.work_board.create_item(
            CreateWorkInput(
                title="Review Plan Deliverable",
                description="Verify company/plan.md before merge.",
                created_by="agent:alpha",
                assignee_id="alpha",
                reviewer_id="beta",
                links=("work/alpha/plan",),
                blocked_by=(blocker.work_id,),
            )
        )
        await h.work_board.add_entry(
            AddWorkEntryInput(
                work_id=work.work_id,
                author_id="agent:alpha",
                body=(
                    f"Ready @beta on work:{work.work_id}. "
                    "Leak sk-proj-ABCDEFGHIJKLMNOPQRSTUVWXYZ123456."
                ),
                links=(f"work:{work.work_id}",),
            )
        )
        h.router.route_batch(await _drain_events(h.transport))
        sandbox = FakeSandboxRuntime(tmp_path / "sbx")
        runner = AgentShiftRunner(
            sandbox=sandbox,
            adapter=_EchoAdapter(),
            sessions=JsonlSessionStore(tmp_path / "data"),
            git_pull=lambda *_: GitPullResult(commit_sha="aaa"),
            git_push=lambda *_: GitPushResult(status="clean", commit_sha="aaa"),
            hooks=ShiftRunnerHooks(),
        )
        dispatcher = CompanyDispatcher(
            state=h.state,
            config_provider=lambda: h.cfg_mgr.get().config,
            runner=runner,
            tokens=ShiftTokenRegistry(),
            hooks=DispatcherHooks(
                pause_guard=OperationalPauseService(), repo=h.repo, clock=h.clock
            ),
        )
        outcome = await dispatcher.dispatch_agent("beta")
        assert outcome.dispatched and outcome.result is not None
        assert outcome.result.status == "succeeded"
        sbx_dir = next((tmp_path / "sbx").glob("*"))
        prompt_text = (sbx_dir / "tmp" / "captured_prompt.md").read_text(encoding="utf-8")
        assert (sbx_dir / "tmp" / "shift_prompt.md").read_bytes() == b""
        assert "## Wake Context Snapshot" in prompt_text
        assert "Review Plan Deliverable" in prompt_text and "company/plan.md" in prompt_text
        assert blocker.work_id in prompt_text
        assert "sk-proj-ABCDEFGHIJKLMNOPQRSTUVWXYZ123456" not in prompt_text
        assert len(prompt_text.encode("utf-8")) <= 32 * 1024
        wake_part = prompt_text.split("## Wake Context Snapshot", 1)[1].split(
            "## Claimed Events", 1
        )[0]
        assert len(wake_part.encode("utf-8")) <= 12 * 1024 + 256
    finally:
        h.state.close()


async def test_causal_loop_depth_propagation_escalation_and_exogenous_reset(
    tmp_path: pathlib.Path,
) -> None:
    """REQ-SYS-11: causal propagation, depth=12 escalation+audit, exogenous board reset."""
    h = _build_harness(tmp_path)
    try:
        now = h.clock.now_ns()
        with h.state.begin_write() as uow:
            uow.scheduler.upsert_subscription(
                EventSubscriptionRecord(
                    "sub-ceo-esc", "ceo", "escalations", "board.escalation", True, "board", now, now
                )
            )
            uow.commit()

        w_loop, _ = await h.work_board.create_item(
            CreateWorkInput(title="Causal Loop Check", created_by="board:owner")
        )
        await _drain_events(h.transport)

        await h.gateway.call_action(
            _req(
                "work.comment",
                {"work_id": w_loop.work_id, "body": "Hi @beta"},
                actor_id="agent:alpha",
                trigger_loop_depth=5,
                correlation_id="corr-1",
                causation_id="ev-5",
            )
        )
        evs_ok = await _drain_events(h.transport)
        assert evs_ok[0].loop_depth == 6 and evs_ok[0].correlation_id == "corr-1"
        assert h.router.route_batch(evs_ok).enqueued == 1

        await h.gateway.call_action(
            _req(
                "work.comment",
                {"work_id": w_loop.work_id, "body": "Loop @beta"},
                actor_id="agent:alpha",
                trigger_loop_depth=11,
                correlation_id="corr-runaway",
            )
        )
        evs_drop = await _drain_events(h.transport)
        assert evs_drop[0].loop_depth == 12
        await h.router.handle_batch(evs_drop)
        await h.router.handle_batch(
            [
                EventEnvelope(
                    event_id="ev-runaway-2",
                    topic="work.commented",
                    source="core.collab",
                    actor_id="agent:alpha",
                    target_ids=("beta",),
                    correlation_id="corr-runaway",
                    loop_depth=12,
                )
            ]
        )
        # Drain the deduplicated board.escalation event published back onto transport & route it.
        esc_evs = await _drain_events(h.transport)
        assert [e.topic for e in esc_evs] == ["board.escalation"]
        await h.router.handle_batch(esc_evs)
        with h.state.begin_read() as ro:
            esc = [
                r
                for r in ro.scheduler.list_inbox_items(agent_id="ceo", limit=20)
                if r.topic == "board.escalation"
            ]
            assert len(esc) == 1
            assert any(
                a.reason_code == "loop_depth_exceeded"
                for a in ro.audit.list_entries(outcome="denied", limit=20)
            )

        await h.gateway.call_action(
            _req(
                "work.comment",
                {"work_id": w_loop.work_id, "body": "@beta override"},
                actor_id="board:owner",
                trigger_loop_depth=11,
                correlation_id="corr-runaway",
            )
        )
        evs_board = await _drain_events(h.transport)
        assert evs_board[0].loop_depth == 0 and h.router.route_batch(evs_board).enqueued == 1
        with h.state.begin_read() as ro:
            row = next(
                r
                for r in ro.scheduler.list_inbox_items(agent_id="beta", limit=20)
                if r.event_id == evs_board[0].event_id
            )
        assert row.priority == 0
    finally:
        h.state.close()


async def test_dispatch_coalescing_batches_non_urgent_but_not_board_priority0(
    tmp_path: pathlib.Path,
) -> None:
    """REQ-SYS-12: priority >= 1 waits for dispatch_coalesce_seconds; priority == 0 is immediate."""
    h = _build_harness(tmp_path, ("alpha", "beta"))
    try:
        h.cfg_mgr.patch(
            {"company": CompanyConfig(dispatch_coalesce_seconds=5.0).model_dump()},
            base_hash=h.cfg_mgr.get().base_hash,
        )
        runner = _StubRunner()
        pause = OperationalPauseService()
        orch = ControlPlaneOrchestrator(
            OrchestratorDeps(
                state=h.state,
                config_provider=lambda: h.cfg_mgr.get().config,
                events=h.transport,
                event_router=h.router,
                timers=TimerScheduler(
                    state=h.state, transport=h.transport, pause_guard=pause, clock=h.clock
                ),
                dispatcher=CompanyDispatcher(
                    state=h.state,
                    config_provider=lambda: h.cfg_mgr.get().config,
                    runner=runner,
                    tokens=ShiftTokenRegistry(),
                    hooks=DispatcherHooks(pause_guard=pause, clock=h.clock),
                ),
                gateway=h.gateway,
                clock=h.clock,
            )
        )
        for i in range(3):
            await h.transport.publish(
                EventEnvelope(
                    event_id=f"ev-burst-{i}",
                    topic="work.assigned",
                    source="core.collab",
                    actor_id="agent:beta",
                    target_ids=("alpha",),
                    occurred_at_ns=h.clock.now_ns(),
                )
            )
        assert h.router.route_batch(await _drain_events(h.transport)).enqueued == 3
        h.clock.now += 1_000_000_000
        assert await orch.tick_once() == []

        await h.transport.publish(
            EventEnvelope(
                event_id="ev-board-urgent",
                topic="board.steer",
                source="admin",
                actor_id="board:owner",
                target_ids=("beta",),
                occurred_at_ns=h.clock.now_ns(),
            )
        )
        assert h.router.route_batch(await _drain_events(h.transport)).enqueued == 1
        assert await orch.tick_once() == ["beta"]
        await asyncio.sleep(0.05)
        assert [c.agent_id for c in runner.calls] == ["beta"]

        h.clock.now += 5_000_000_000
        assert await orch.tick_once() == ["alpha"]
        await asyncio.sleep(0.05)
        assert runner.calls[1].agent_id == "alpha" and len(runner.calls[1].triggers) == 3
    finally:
        h.state.close()


async def test_atomic_publish_sod_fail_closed_and_unmerged_done_guard(
    tmp_path: pathlib.Path,
) -> None:
    """REQ-SYS-13: fail-closed SoD (even without work_id), unmerged done guard & atomic merge."""
    h = _build_harness(tmp_path, ("alpha", "beta", "gamma"))
    try:
        w_main, _ = await h.work_board.create_item(
            CreateWorkInput(
                title="Ship Q3 Report",
                created_by="agent:beta",
                assignee_id="alpha",
                reviewer_id="beta",
            )
        )
        w_dep, _ = await h.work_board.create_item(
            CreateWorkInput(
                title="Publish Exec Summary",
                created_by="agent:beta",
                assignee_id="gamma",
                blocked_by=(w_main.work_id,),
            )
        )
        assert (
            _push_work_branch(
                tmp_path / "repo.git",
                tmp_path,
                branch="work/alpha/report",
                files={"company/report.md": "# Q3 Report\nApproved.\n"},
                message="add Q3 report",
                clone_name="clone-report",
            ).returncode
            == 0
        )
        # Submitting an unpushed / wrong-owner work/* branch to in_review MUST fail closed (409).
        with pytest.raises(PreconditionFailedError) as unpushed:
            await h.gateway.call_action(
                _req(
                    "work.update",
                    {
                        "work_id": w_main.work_id,
                        "expected_version": w_main.version,
                        "status": "in_review",
                        "links": ["work/ceo/wrong-owner-branch"],
                    },
                    actor_id="agent:alpha",
                )
            )
        assert "work/alpha/wrong-owner-branch" in (unpushed.value.hint or "")

        prop = await h.gateway.call_action(
            _req(
                "company.publish",
                {"mode": "propose", "branch": "work/alpha/report", "work_id": w_main.work_id},
                actor_id="agent:alpha",
            )
        )
        # propose with work_id atomically links branch, transitions to in_review & wakes reviewer.
        assert prop.data["work_status"] == "in_review"
        w_main = h.work_board.get_details(w_main.work_id).item
        assert w_main.status == "in_review"
        rev_events = [
            e for e in await _drain_events(h.transport) if e.topic == "work.review_requested"
        ]
        assert any(e.target_ids == ("beta",) for e in rev_events)

        with pytest.raises(PreconditionFailedError):
            await h.gateway.call_action(
                _req(
                    "work.update",
                    {
                        "work_id": w_main.work_id,
                        "expected_version": w_main.version,
                        "status": "done",
                    },
                    actor_id="agent:beta",
                )
            )
        assert h.work_board.get_details(w_dep.work_id).item.status == "blocked"

        for actor, args, exc_cls in (
            (
                "agent:alpha",
                {"mode": "merge", "branch": "work/alpha/report", "work_id": w_main.work_id},
                PolicyDeniedError,
            ),
            ("agent:alpha", {"mode": "merge", "branch": "work/alpha/report"}, PolicyDeniedError),
            ("agent:gamma", {"mode": "merge", "branch": "work/alpha/report"}, PolicyDeniedError),
            (
                "agent:beta",
                {"mode": "merge", "branch": "work/alpha/report", "work_id": w_dep.work_id},
                PreconditionFailedError,
            ),
        ):
            with pytest.raises(exc_cls):
                await h.gateway.call_action(_req("company.publish", args, actor_id=actor))

        pub_res = await h.gateway.call_action(
            _req(
                "company.publish",
                {
                    "mode": "merge",
                    "branch": "work/alpha/report",
                    "work_id": w_main.work_id,
                    "complete_work": True,
                    "expected_work_version": w_main.version,
                },
                actor_id="agent:beta",
            )
        )
        pub = pub_res.data
        assert pub["status"] == "merged" and pub["work_status"] == "done"
        assert w_dep.work_id in pub["unblocked_work_ids"]
        assert b"Approved." in h.repo.read_file("company/report.md")
        after = h.work_board.get_details(w_main.work_id).item
        assert any(str(x).startswith("commit:") for x in json.loads(after.links_json))
        assert h.work_board.get_details(w_dep.work_id).item.status == "open"
    finally:
        h.state.close()


async def test_atomic_publish_merge_conflict_preserves_in_review_and_blockers(
    tmp_path: pathlib.Path,
) -> None:
    """REQ-SYS-13: merge conflict (409) keeps WorkItem in_review and dependents blocked."""
    h = _build_harness(tmp_path, ("alpha", "beta"))
    try:
        w, _ = await h.work_board.create_item(
            CreateWorkInput(
                title="Conflicting Edit",
                created_by="agent:beta",
                assignee_id="alpha",
                reviewer_id="beta",
                links=("work/alpha/conflict",),
            )
        )
        dep, _ = await h.work_board.create_item(
            CreateWorkInput(title="Downstream", created_by="agent:beta", blocked_by=(w.work_id,))
        )
        assert (
            _push_work_branch(
                tmp_path / "repo.git",
                tmp_path,
                branch="work/alpha/conflict",
                files={"company/README.md": "Branch A\n"},
                message="branch edit",
                clone_name="clone-conf-a",
            ).returncode
            == 0
        )
        assert (
            _push_work_branch(
                tmp_path / "repo.git",
                tmp_path,
                branch="work/beta/main-edit",
                files={"company/README.md": "Main B\n"},
                message="main edit",
                clone_name="clone-conf-b",
            ).returncode
            == 0
        )
        h.repo.publish_change(
            PublishRequest(
                mode="merge",
                branch="work/beta/main-edit",
                actor_id="board:owner",
                title="advance main",
            )
        )
        w, _ = await h.work_board.update_item(
            UpdateWorkInput(w.work_id, w.version, "agent:alpha", status="in_review")
        )
        with pytest.raises(PreconditionFailedError):
            await h.gateway.call_action(
                _req(
                    "company.publish",
                    {
                        "mode": "merge",
                        "branch": "work/alpha/conflict",
                        "work_id": w.work_id,
                        "complete_work": True,
                        "expected_work_version": w.version,
                    },
                    actor_id="agent:beta",
                )
            )
        assert h.work_board.get_details(w.work_id).item.status == "in_review"
        assert h.work_board.get_details(dep.work_id).item.status == "blocked"
    finally:
        h.state.close()


def test_prereceive_blocks_nested_shared_paths_in_agent_dir(tmp_path: pathlib.Path) -> None:
    """REQ-SYS-14: pre-receive rejects agents/<id>/company/** and agents/<id>/CHARTER.md."""
    # 1. Pure Functional Core policy check.
    bad1 = evaluate_push_policy(
        PushEvaluationInput(
            agent_id="alpha",
            agent_dir="agents/alpha",
            ref_name="refs/heads/work/alpha/nested-co",
            access="rw",
            is_fast_forward=True,
            changed_files=("agents/alpha/company/report.md",),
        )
    )
    assert bad1.allowed is False and "/repo/company/" in bad1.hint

    bad2 = evaluate_push_policy(
        PushEvaluationInput(
            agent_id="alpha",
            agent_dir="agents/alpha",
            ref_name="refs/heads/work/alpha/nested-ch",
            access="rw",
            is_fast_forward=True,
            changed_files=("agents/alpha/CHARTER.md",),
        )
    )
    assert bad2.allowed is False and "/repo/CHARTER.md" in bad2.hint

    # 2. Live native Git pre-receive hook execution on LocalGitRepoStore bare repo.
    rt = build_control_plane(tmp_path, sandbox_override=FakeSandboxRuntime(tmp_path / "sbx"))
    try:
        with TestClient(rt.server.admin_app, base_url="http://127.0.0.1:8080") as client:
            client.post(
                "/v1/admin/bootstrap",
                json={"team": {"agents": [{"agent_id": "alpha", "name": "Alpha"}]}},
            )
        hook_env = {
            "SOURDOUGH_PUSH_AGENT_ID": "alpha",
            "SOURDOUGH_PUSH_AGENT_DIR": "agents/alpha",
            "SOURDOUGH_PUSH_ACCESS": "rw",
        }
        rejected = _push_work_branch(
            tmp_path / "repo.git",
            tmp_path,
            branch="work/alpha/nested-co",
            files={"agents/alpha/company/r.md": "# bad\n"},
            message="nested company file",
            clone_name="clone-pre-bad",
            env=hook_env,
        )
        assert rejected.returncode != 0 and "/repo/company/" in rejected.stderr

        accepted = _push_work_branch(
            tmp_path / "repo.git",
            tmp_path,
            branch="work/alpha/clean-co",
            files={"company/r.md": "# good\n"},
            message="clean shared file",
            clone_name="clone-pre-good",
            env=hook_env,
        )
        assert accepted.returncode == 0, accepted.stderr
    finally:
        rt.state.close()
