"""End-to-end flow tests for PR C (ADR-49, REQ-EVL-14..16): Layer 1, Wake Context & Turns."""

from __future__ import annotations

import json
import pathlib

import pytest
from tests.fakes.events import FakeEventTransport

from sourdough.agent.adapters.acp import AcpAdapter
from sourdough.agent.state_dir import render_layer1_system_md
from sourdough.company.agents import AgentService, AgentServiceHooks, HireAgentInput
from sourdough.company.collab.work_board import (
    CreateWorkInput,
    UpdateWorkInput,
    WorkBoardService,
)
from sourdough.company.collab.work_entries_ops import AddWorkEntryInput
from sourdough.company.dispatch_inputs import (
    resolve_execution_profile,
    resolve_shift_max_turns,
)
from sourdough.company.dispatcher import CompanyDispatcher, DispatcherHooks
from sourdough.company.wake_context import WakeContextOptions, build_wake_context_md
from sourdough.foundation.config import (
    ConfigManager,
    ExecutionProfileConfig,
)
from sourdough.foundation.contracts.execution import (
    ShiftExecutionInput,
    ShiftExecutionResult,
)
from sourdough.foundation.contracts.sandbox import RepoMountSpec, SandboxPolicy
from sourdough.foundation.contracts.state_models import InboxItemRecord
from sourdough.foundation.errors import DomainRefused
from sourdough.foundation.storage import SqlStateStore
from sourdough.runtime.proxy.tokens import ShiftTokenRegistry
from sourdough.runtime.repos.local_git import LocalGitRepoStore


class _Clock:
    def __init__(self, now_ns: int = 1_700_000_000_000_000_000) -> None:
        self.now = now_ns

    def now_ns(self) -> int:
        return self.now


class _CapturingRunner:
    def __init__(self) -> None:
        self.inputs: list[ShiftExecutionInput] = []

    async def run_shift(self, shift: ShiftExecutionInput) -> ShiftExecutionResult:
        self.inputs.append(shift)
        return ShiftExecutionResult(shift_id=shift.shift_id, status="succeeded")

    async def interrupt_shift(self, agent_id: str, shift_id: str) -> bool:
        del agent_id, shift_id
        return False


def _inbox_item(
    topic: str, *, payload: dict[str, object] | None = None, item_id: str = "in-1"
) -> InboxItemRecord:
    return InboxItemRecord(
        item_id=item_id,
        agent_id="ceo",
        event_id=f"ev-{item_id}",
        topic=topic,
        event_payload_json=json.dumps({"payload": payload or {}}),
        priority=1,
        state="running",
        attempt_count=1,
        next_attempt_at_ns=0,
        shift_id="sh-1",
        fencing_token=1,
        lease_expires_at_ns=999_999,
        last_error=None,
        created_at_ns=10,
        updated_at_ns=10,
    )


def test_layer1_cheatsheet_and_acp_max_turns() -> None:
    """REQ-EVL-14 & REQ-EVL-16: Layer 1 embeds 7-action cheat-sheet and AcpAdapter passes turns."""
    shift = ShiftExecutionInput(
        instance_id="inst-1",
        shift_id="sh-1",
        agent_id="ceo",
        display_name="CEO",
        fencing_token=1,
        adapter="acp",
        provider="openai_codex",
        model="gpt-6-luna",
        reasoning_effort="low",
        mission="Lead the company.",
        sandbox_image="sourdough-agent:dev",
        sandbox_policy=SandboxPolicy(),
        repo_mount=RepoMountSpec(
            agent_dir="agents/ceo", proxy_url="http://cp:8000/v1/git/repo.git"
        ),
        gateway_url="http://cp:8000",
        shift_token="tok-1",
        triggers=(),
        authorized_actions=("work.list", "work.get", "work.create", "work.update", "work.comment"),
        max_turns=8,
    )
    rendered = render_layer1_system_md(shift).decode("utf-8")
    for action in (
        "`work.list`",
        "`work.get`",
        "`work.create`",
        "`work.update`",
        "`work.comment`",
        "`work.record_outcome`",
        "`company.publish`",
    ):
        assert action in rendered
    assert "Execution-Efficiency Rules" in rendered
    assert "Company Actionable Radar" in rendered

    adapter = AcpAdapter()
    req = adapter.build_exec_request(shift, prompt_path="/tmp/shift_prompt.md", warm_sandbox=True)
    assert req.env["INITIAL_AGENT_MODE"] == "agent-full-access"
    idx = req.argv.index("--max-turns")
    assert req.argv[idx + 1] == "8"


async def test_wake_context_desc_entries_children_radar_and_memory_hydration(
    tmp_path: pathlib.Path,
) -> None:
    """REQ-EVL-15: 30+ entry DESC order (no 25-entry freeze), children, radar & MEMORY hydration."""
    clock = _Clock()
    data_dir = tmp_path / "data"
    state = SqlStateStore.from_data_dir(data_dir)
    cfg_mgr = ConfigManager(data_dir / "config.json")
    repo = LocalGitRepoStore(data_dir / "repo.git")
    repo.ensure_repo(
        initial_files={
            "CHARTER.md": b"# Charter\n",
            "agents/ceo/MEMORY.md": (
                b"# CEO Memory\n- Prefer code-mode-batching for multi-call runs.\n"
            ),
        }
    )
    transport = FakeEventTransport()
    agents = AgentService(
        state=state,
        config_provider=lambda: cfg_mgr.get().config,
        hooks=AgentServiceHooks(repo=repo, clock=clock),
    )
    work_board = WorkBoardService(state=state, transport=transport, clock=clock)
    try:
        agents.hire(
            HireAgentInput(
                agent_id="ceo",
                mission="Lead",
                execution_profile_ref="default",
                actor_id="board:owner",
            )
        )
        parent, _ = await work_board.create_item(
            CreateWorkInput(
                title="Q1 Growth Initiative",
                kind="initiative",
                description="D" * 1200,
                created_by="board:owner",
                assignee_id="ceo",
                due_at_ns=clock.now + 86_400_000_000_000,
            )
        )
        child_done, _ = await work_board.create_item(
            CreateWorkInput(
                title="Done Child",
                parent_id=parent.work_id,
                created_by="agent:ceo",
                assignee_id="ceo",
            )
        )
        await work_board.update_item(
            UpdateWorkInput(
                work_id=child_done.work_id,
                expected_version=child_done.version,
                actor_id="agent:ceo",
                status="done",
            )
        )
        await work_board.create_item(
            CreateWorkInput(
                title="Active Child",
                parent_id=parent.work_id,
                created_by="agent:ceo",
                assignee_id="ceo",
            )
        )
        triage_item, _ = await work_board.create_item(
            CreateWorkInput(title="Anomaly Triage", status="triage", created_by="agent:ceo")
        )
        for i in range(1, 31):
            await work_board.add_entry(
                AddWorkEntryInput(
                    work_id=parent.work_id,
                    author_id="board:owner",
                    body=f"Entry marker #{i:02d}",
                )
            )

        ctx = build_wake_context_md(
            state,
            [_inbox_item("work.commented", payload={"work_id": parent.work_id})],
            repo=repo,
            options=WakeContextOptions(
                agent_id="ceo",
                agent_dir="agents/ceo",
                hydrate_memory=True,
                include_org_radar=True,
            ),
        )
        assert "Entry marker #30" in ctx
        assert "Entry marker #23" in ctx
        assert "Entry marker #01" not in ctx
        assert ctx.index("Entry marker #23") < ctx.index("Entry marker #30")
        assert "D" * 1000 in ctx
        assert "children: `1/2` done" in ctx
        assert "Active Child" in ctx
        assert "schedule: due=" in ctx
        assert "Company Actionable Radar" in ctx
        assert triage_item.work_id in ctx
        assert "Personal Memory Snapshot (`agents/ceo/MEMORY.md`)" in ctx
        assert "Prefer code-mode-batching" in ctx

        # Non-work timer.due wake STILL injects Company Actionable Radar
        timer_ctx = build_wake_context_md(
            state,
            [_inbox_item("timer.due", payload={"label": "work-checkin"})],
            repo=repo,
            options=WakeContextOptions(
                agent_id="ceo",
                agent_dir="agents/ceo",
                hydrate_memory=False,
                include_org_radar=True,
            ),
        )
        assert "Company Actionable Radar" in timer_ctx
        assert parent.work_id in timer_ctx
        assert "Personal Memory Snapshot" not in timer_ctx
    finally:
        state.close()


async def test_adaptive_turns_and_dreaming_profile_ref_enforcement(
    tmp_path: pathlib.Path,
) -> None:
    """REQ-EVL-16: event-class max_turns & same-provider dreaming_profile_ref in dispatcher."""
    clock = _Clock()
    data_dir = tmp_path / "data"
    state = SqlStateStore.from_data_dir(data_dir)
    cfg_mgr = ConfigManager(data_dir / "config.json")
    snap = cfg_mgr.get()
    cfg_mgr.patch(
        {
            "company": {"dreaming_profile_ref": "dream-luna"},
            "execution_profiles": {
                "dream-luna": ExecutionProfileConfig(
                    adapter="acp",
                    provider="openai_codex",
                    model="gpt-6-luna",
                    reasoning_effort="low",
                ).model_dump(mode="json"),
                "wrong-provider": ExecutionProfileConfig(
                    adapter="acp",
                    provider="anthropic_claude",
                    model="claude-sonnet-4-5",
                ).model_dump(mode="json"),
            },
        },
        base_hash=snap.base_hash,
    )
    repo = LocalGitRepoStore(data_dir / "repo.git")
    repo.ensure_repo(initial_files={"CHARTER.md": b"# Charter\n"})
    agents = AgentService(
        state=state,
        config_provider=lambda: cfg_mgr.get().config,
        hooks=AgentServiceHooks(repo=repo, clock=clock),
    )
    runner = _CapturingRunner()
    tokens = ShiftTokenRegistry()
    dispatcher = CompanyDispatcher(
        state=state,
        config_provider=lambda: cfg_mgr.get().config,
        runner=runner,
        tokens=tokens,
        hooks=DispatcherHooks(repo=repo, clock=clock),
    )
    try:
        agent = agents.hire(
            HireAgentInput(
                agent_id="ceo",
                mission="Lead",
                execution_profile_ref="default",
                actor_id="board:owner",
            )
        )
        cfg = cfg_mgr.get().config
        assert resolve_shift_max_turns([_inbox_item("work.input_requested")], cfg) == 8
        assert resolve_shift_max_turns([_inbox_item("memory.consolidation_due")], cfg) == 14
        assert resolve_shift_max_turns([_inbox_item("work.assigned")], cfg) == 20

        # Enqueue a dreaming event and verify dispatcher resolves dream-luna + max_turns=14
        with state.begin_write() as uow:
            uow.scheduler.enqueue_inbox_idempotent(
                InboxItemRecord(
                    item_id="in-dream",
                    agent_id="ceo",
                    event_id="ev-dream",
                    topic="memory.consolidation_due",
                    event_payload_json=json.dumps(
                        {"payload": {"topic": "memory.consolidation_due"}}
                    ),
                    priority=3,
                    state="queued",
                    attempt_count=0,
                    next_attempt_at_ns=clock.now - 10,
                    shift_id=None,
                    fencing_token=None,
                    lease_expires_at_ns=None,
                    last_error=None,
                    created_at_ns=clock.now - 10,
                    updated_at_ns=clock.now - 10,
                )
            )
            uow.commit()

        outcome = await dispatcher.dispatch_agent("ceo", authorized_actions=("work.list",))
        assert outcome.dispatched is True
        assert len(runner.inputs) == 1
        assert runner.inputs[0].model == "gpt-6-luna"
        assert runner.inputs[0].max_turns == 14

        # Cross-provider dreaming_profile_ref fails closed (REQ-AGT-03)
        bad_cfg = cfg.model_copy(
            update={
                "company": cfg.company.model_copy(update={"dreaming_profile_ref": "wrong-provider"})
            }
        )
        with pytest.raises(DomainRefused, match="provider mismatch"):
            resolve_execution_profile(agent, bad_cfg, is_consolidation=True)
    finally:
        state.close()
