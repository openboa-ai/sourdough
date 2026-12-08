"""Boundary & Flow tests for PR 3: Consolidation, Onboarding & Watchdog (REQ-SYS-15..17)."""

from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
from collections.abc import Mapping, Sequence
from typing import Any

import pytest
import sqlalchemy as sa
from alembic import command as alembic_command
from tests.fakes.events import FakeEventTransport
from tests.fakes.sandbox import FakeSandboxRuntime

from sourdough.agent import (
    AgentShiftRunner,
    ConsolidationPlanner,
    GitPullResult,
    GitPushResult,
    JsonlSessionStore,
    ShiftRunnerHooks,
)
from sourdough.company import (
    ActionGateway,
    AgentService,
    AgentServiceHooks,
    AuditService,
    BootstrapDeps,
    BootstrapRequest,
    CompanyDispatcher,
    DispatcherHooks,
    EventRouter,
    HealthWatchdog,
    HireAgentInput,
    OperationalPauseService,
    PolicyService,
    ScheduleTimerInput,
    TimerScheduler,
    WatchdogConfig,
    WorkBoardService,
    load_template_bundle,
    run_bootstrap,
)
from sourdough.company.governance.identity import hue_family, shape_family
from sourdough.company.handlers.governance import build_governance_actions
from sourdough.foundation.config import ConfigManager, ExecutionProfileConfig
from sourdough.foundation.contracts.events import EventEnvelope
from sourdough.foundation.contracts.execution import (
    SessionRecord,
    ShiftExecutionInput,
)
from sourdough.foundation.contracts.proxy import ActionCallRequest
from sourdough.foundation.contracts.sandbox import ExecRequest, RepoMountSpec
from sourdough.foundation.contracts.state_models import (
    InboxItemRecord,
    ShiftRecord,
    WorkItemRecord,
)
from sourdough.foundation.errors import DomainRefused, ValidationFailedError
from sourdough.foundation.storage import SqlStateStore
from sourdough.foundation.storage.migrations import build_alembic_config
from sourdough.runtime.proxy import ShiftTokenRegistry
from sourdough.runtime.repos import LocalGitRepoStore, commit_and_push_safety_net
from sourdough.runtime.repos.pre_receive import PushEvaluationInput, evaluate_push_policy

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]


class _MutableClock:
    def __init__(self, now_ns: int = 1_767_225_600_000_000_000) -> None:
        self.now = now_ns

    def now_ns(self) -> int:
        return self.now


class _CaptureConsolidationAdapter:
    adapter_name = "acp"

    def __init__(self) -> None:
        self.runs = 0

    def layer1_files(self, shift: ShiftExecutionInput) -> Mapping[str, bytes]:
        del shift
        return {}

    def build_exec_request(
        self, shift: ShiftExecutionInput, *, prompt_path: str, warm_sandbox: bool
    ) -> ExecRequest:
        del shift, prompt_path, warm_sandbox
        self.runs += 1
        script = (
            "import pathlib; "
            "p = pathlib.Path('/tmp/consolidation_input/recent_shifts.jsonl'); "
            "src = pathlib.Path('consolidation_input/recent_shifts.jsonl'); "
            "data = src.read_bytes() if src.exists() else b''; "
            "pathlib.Path('captured_digest.jsonl').write_bytes(data)"
        )
        return ExecRequest(argv=(sys.executable, "-c", script), cwd="/tmp")

    def build_cancel_request(self, shift: ShiftExecutionInput) -> ExecRequest | None:
        del shift
        return None


async def _drain(transport: FakeEventTransport) -> list[EventEnvelope]:
    out: list[EventEnvelope] = []

    async def _collect(batch: Sequence[EventEnvelope]) -> None:
        out.extend(batch)

    await transport.drain_once(
        consumer_name="test-p3", topic_filter=">", batch_size=100, handler=_collect
    )
    return out


def _setup_base(
    tmp_path: pathlib.Path,
) -> tuple[_MutableClock, SqlStateStore, ConfigManager, LocalGitRepoStore, FakeEventTransport]:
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
    repo.ensure_repo(initial_files={"CHARTER.md": b"# Charter\n"})
    return clock, state, cfg_mgr, repo, FakeEventTransport()


async def test_consolidation_timer_topic_zero_dollar_skip_digest_and_cursor_advance(
    tmp_path: pathlib.Path,
) -> None:
    """REQ-SYS-15: timer emits consolidation_due; idle skips at $0; active advances cursor."""
    clock, state, cfg_mgr, repo, transport = _setup_base(tmp_path)
    try:
        agents = AgentService(
            state=state,
            config_provider=lambda: cfg_mgr.get().config,
            hooks=AgentServiceHooks(repo=repo, clock=clock),
        )
        agents.hire(
            HireAgentInput(
                agent_id="alpha",
                mission="Analyze",
                execution_profile_ref="default",
                actor_id="board:owner",
            )
        )
        timers = TimerScheduler(state=state, transport=transport, clock=clock)
        router = EventRouter(state=state, clock=clock)
        sessions = JsonlSessionStore(tmp_path / "data")
        planner = ConsolidationPlanner(tmp_path / "data")
        adapter = _CaptureConsolidationAdapter()
        sandbox = FakeSandboxRuntime(tmp_path / "sbx")
        runner = AgentShiftRunner(
            sandbox=sandbox,
            adapter=adapter,
            sessions=sessions,
            git_pull=lambda *_: GitPullResult(commit_sha="aaa"),
            git_push=lambda *_: GitPushResult(status="synced", commit_sha="bbb"),
            hooks=ShiftRunnerHooks(clock=clock),
        )
        dispatcher = CompanyDispatcher(
            state=state,
            config_provider=lambda: cfg_mgr.get().config,
            runner=runner,
            tokens=ShiftTokenRegistry(),
            hooks=DispatcherHooks(
                transport=transport, sessions=sessions, consolidation=planner, clock=clock
            ),
        )

        # 1. Idle consolidation: only a no_op shift exists -> $0 skip (0 adapter runs!).
        sessions.append(
            "alpha", SessionRecord("sh-noop", "alpha", clock.now, "shift_end", {"no_op": True})
        )
        timers.create_timer(
            ScheduleTimerInput(
                agent_id="alpha",
                kind="once",
                label="cons-idle",
                actor_id="board:owner",
                due_at_ns=clock.now,
                payload={"topic": "memory.consolidation_due"},
            )
        )
        fired1 = await timers.tick()
        assert [e.topic for e in fired1] == ["memory.consolidation_due"]
        assert router.route_batch(await _drain(transport)).enqueued == 1
        out1 = await dispatcher.dispatch_agent("alpha")
        assert out1.dispatched and out1.result is not None
        assert out1.result.status == "succeeded" and out1.result.no_op is True
        assert adapter.runs == 0 and planner.read_cursor("alpha") is None

        # 2. Active shift with secret -> stages scrubbed digest & advances cursor post-push!
        sessions.append(
            "alpha",
            SessionRecord(
                "sh-real-1",
                "alpha",
                clock.now + 10,
                "shift_end",
                {"no_op": False, "note": "secret sk-proj-ABCDEFGHIJKLMNOPQRSTUVWXYZ123456"},
            ),
        )
        timers.create_timer(
            ScheduleTimerInput(
                agent_id="alpha",
                kind="once",
                label="cons-active",
                actor_id="board:owner",
                due_at_ns=clock.now,
                payload={"topic": "memory.consolidation_due"},
            )
        )
        await timers.tick()
        router.route_batch(await _drain(transport))
        out2 = await dispatcher.dispatch_agent("alpha")
        assert out2.dispatched and out2.result is not None and out2.result.status == "succeeded"
        assert adapter.runs == 1
        assert planner.read_cursor("alpha") == "sh-real-1"
        sbx_dir = next((tmp_path / "sbx").glob("*"))
        digest_text = (sbx_dir / "tmp" / "captured_digest.jsonl").read_text(encoding="utf-8")
        assert "sh-real-1" in digest_text
        assert "sk-proj-ABCDEFGHIJKLMNOPQRSTUVWXYZ123456" not in digest_text
        assert (sbx_dir / "tmp" / "consolidation_input" / "recent_shifts.jsonl").read_bytes() == b""
    finally:
        state.close()


async def test_consolidation_wipeout_diverts_branch_emits_flagged_and_holds_cursor(
    tmp_path: pathlib.Path,
) -> None:
    """REQ-SYS-15: >50% MEMORY.md shrink diverts to consolidation-review/* & holds cursor."""
    clock, state, cfg_mgr, repo, transport = _setup_base(tmp_path)
    try:
        agents = AgentService(
            state=state,
            config_provider=lambda: cfg_mgr.get().config,
            hooks=AgentServiceHooks(repo=repo, clock=clock),
        )
        agents.hire(
            HireAgentInput(
                agent_id="alpha",
                mission="Analyze",
                execution_profile_ref="default",
                actor_id="board:owner",
            )
        )
        # 1. Verify pre-receive pure policy + git_sync consolidation_diverted path.
        dec = evaluate_push_policy(
            PushEvaluationInput(
                agent_id="alpha",
                agent_dir="agents/alpha",
                ref_name="refs/heads/main",
                access="rw",
                is_fast_forward=True,
                changed_files=("agents/alpha/MEMORY.md",),
                new_file_contents={"agents/alpha/MEMORY.md": b"# Tiny\n"},
                old_memory_lines=20,
                is_consolidation=True,
                shift_id="sh-wipe",
            )
        )
        assert dec.allowed is False and dec.divert_branch == "consolidation-review/alpha/sh-wipe"

        # 2. Dispatcher + Runner receiving consolidation_diverted emits flagged & holds cursor!
        sessions = JsonlSessionStore(tmp_path / "data")
        planner = ConsolidationPlanner(tmp_path / "data")
        sessions.append(
            "alpha",
            SessionRecord("sh-work-9", "alpha", clock.now, "shift_end", {"no_op": False}),
        )
        sandbox = FakeSandboxRuntime(tmp_path / "sbx")
        divert_ref = "consolidation-review/alpha/sh-divert"
        runner = AgentShiftRunner(
            sandbox=sandbox,
            adapter=_CaptureConsolidationAdapter(),
            sessions=sessions,
            git_pull=lambda *_: GitPullResult(commit_sha="aaa"),
            git_push=lambda *_: GitPushResult(
                status="consolidation_diverted",
                commit_sha="ccc",
                conflict_branch=divert_ref,
                detail="403: >50% drop",
            ),
            hooks=ShiftRunnerHooks(clock=clock),
        )
        dispatcher = CompanyDispatcher(
            state=state,
            config_provider=lambda: cfg_mgr.get().config,
            runner=runner,
            tokens=ShiftTokenRegistry(),
            hooks=DispatcherHooks(
                transport=transport, sessions=sessions, consolidation=planner, clock=clock
            ),
        )
        timers = TimerScheduler(state=state, transport=transport, clock=clock)
        router = EventRouter(state=state, clock=clock)
        timers.create_timer(
            ScheduleTimerInput(
                agent_id="alpha",
                kind="once",
                label="cons-divert",
                actor_id="board:owner",
                due_at_ns=clock.now,
                payload={"topic": "memory.consolidation_due"},
            )
        )
        await timers.tick()
        router.route_batch(await _drain(transport))
        out = await dispatcher.dispatch_agent("alpha")
        assert out.dispatched and out.result is not None
        assert out.result.consolidation_diverted_branch == divert_ref
        assert planner.read_cursor("alpha") is None  # Cursor MUST NOT advance!
        evs = await _drain(transport)
        flagged = [e for e in evs if e.topic == "agent.consolidation_flagged"]
        assert len(flagged) == 1 and flagged[0].payload["branch"] == divert_ref
        assert not any(e.topic == "agent.sync_conflict" for e in evs)
    finally:
        state.close()


async def _assert_canonical_name_wire_and_rejection(
    gateway: ActionGateway, hired_rows: list[dict[str, Any]]
) -> None:
    assert all("display_name" not in r for r in hired_rows)
    for action_name, bad_payload in (
        ("agent.hire", {"agent_id": "legacy_hire", "display_name": "Legacy", "mission": "X"}),
        ("agent.update", {"agent_id": "emp00", "display_name": "Renamed"}),
    ):
        with pytest.raises(ValidationFailedError):
            await gateway.call_action(
                ActionCallRequest(actor_id="board:owner", action=action_name, args=bad_payload)
            )


async def test_unified_onboarding_15_hires_maximal_distinctness_and_immutability(
    tmp_path: pathlib.Path,
) -> None:
    """REQ-SYS-16: 15 hires get 15 distinct shapes & hues, unique names, immutable identity."""
    clock, state, cfg_mgr, repo, transport = _setup_base(tmp_path)
    try:
        agents = AgentService(
            state=state,
            config_provider=lambda: cfg_mgr.get().config,
            hooks=AgentServiceHooks(repo=repo, clock=clock),
        )
        policies = PolicyService(state=state, config_provider=lambda: cfg_mgr.get().config)
        specs = build_governance_actions(
            state=state, agents=agents, policies=policies, transport=transport, clock=clock
        )
        gateway = ActionGateway(
            catalog={s.descriptor.name: s for s in specs},
            policies=policies,
            pause=OperationalPauseService(),
        )

        # Hire 15 employees omitting name & avatar -> 15 distinct base shapes AND 15 distinct hues.
        hired_rows: list[dict[str, Any]] = []
        for idx in range(15):
            res = await gateway.call_action(
                ActionCallRequest(
                    actor_id="board:owner",
                    action="agent.hire",
                    args={
                        "agent_id": f"emp{idx:02d}",
                        "role": f"Specialist {idx}",
                        "mission": f"Mission {idx}",
                    },
                )
            )
            hired_rows.append(dict(res.data))

        shapes = {shape_family(r["avatar"]["type"]) for r in hired_rows}
        hues = {hue_family(r["avatar"]["color"]) for r in hired_rows}
        names_lower = {r["name"].lower() for r in hired_rows}
        assert len(shapes) == 15
        assert len(hues) == 15
        assert len(names_lower) == 15

        # Every hired agent received universal 2-rhythm timers, scoped sync_conflict & Desk files.
        with state.begin_read() as ro:
            timers_0 = ro.scheduler.list_timers(agent_id="emp00", status="active")
            subs_0 = ro.scheduler.list_subscriptions(agent_id="emp00")
        assert {t.label for t in timers_0} >= {"work-checkin", "dreaming"}
        assert any(
            s.topic_pattern == "agent.sync_conflict" and s.resource_filter == "agent:emp00"
            for s in subs_0
        )
        assert repo.read_file("agents/emp00/MEMORY.md") and repo.read_file(
            "agents/emp00/state/progress.json"
        )

        # Duplicate active name (case-insensitive) fails closed with hints.
        first_name = hired_rows[0]["name"]
        with pytest.raises(ValidationFailedError) as exc_name:
            await gateway.call_action(
                ActionCallRequest(
                    actor_id="board:owner",
                    action="agent.hire",
                    args={"agent_id": "dup_name", "name": first_name.lower(), "mission": "Dup"},
                )
            )
        assert "Active names:" in exc_name.value.hint

        # Duplicate active avatar fails closed with 3 suggestions in hint.
        with pytest.raises(ValidationFailedError) as exc_av:
            await gateway.call_action(
                ActionCallRequest(
                    actor_id="board:owner",
                    action="agent.hire",
                    args={
                        "agent_id": "dup_av",
                        "avatar": hired_rows[0]["avatar"],
                        "mission": "Dup",
                    },
                )
            )
        assert '"type":' in exc_av.value.hint

        # agent.update allows mutable role, rejects immutable name & avatar with DomainRefused.
        upd = await gateway.call_action(
            ActionCallRequest(
                actor_id="board:owner",
                action="agent.update",
                args={"agent_id": "emp00", "role": "Lead Researcher"},
            )
        )
        assert upd.data["role"] == "Lead Researcher"
        for bad_args in (
            {"agent_id": "emp00", "name": "Renamed"},
            {"agent_id": "emp00", "avatar": {"type": "sol-left", "color": "blue.400"}},
        ):
            with pytest.raises(DomainRefused):
                await gateway.call_action(
                    ActionCallRequest(actor_id="board:owner", action="agent.update", args=bad_args)
                )

        # Canonical wire omits display_name and legacy display_name args fail closed (422).
        await _assert_canonical_name_wire_and_rejection(gateway, hired_rows)

        # Retiring emp00 frees its active name for reuse.
        await gateway.call_action(
            ActionCallRequest(
                actor_id="board:owner",
                action="agent.update",
                args={"agent_id": "emp00", "mode": "retire", "reason": "rotation"},
            )
        )
        rehired = await gateway.call_action(
            ActionCallRequest(
                actor_id="board:owner",
                action="agent.hire",
                args={"agent_id": "emp_new", "name": first_name, "mission": "Successor"},
            )
        )
        assert rehired.data["name"] == first_name
    finally:
        state.close()


async def test_founding_template_bootstrap_provisions_presets_roles_and_no_dup_timers(
    tmp_path: pathlib.Path,
) -> None:
    """REQ-SYS-16: founding template seeds reusable policy presets & distinct identity cleanly."""
    clock, state, cfg_mgr, repo, transport = _setup_base(tmp_path)
    try:
        audit = AuditService(state=state, clock=clock)
        policies = PolicyService(state=state, config_provider=lambda: cfg_mgr.get().config)
        agents = AgentService(
            state=state,
            config_provider=lambda: cfg_mgr.get().config,
            hooks=AgentServiceHooks(repo=repo, audit=audit, clock=clock),
        )
        work_board = WorkBoardService(state=state, transport=transport, clock=clock)
        timers = TimerScheduler(state=state, transport=transport, clock=clock)
        spec, files = load_template_bundle(REPO_ROOT / "templates" / "founding")
        await run_bootstrap(
            BootstrapDeps(state, repo, policies, agents, work_board, timers, audit, clock=clock),
            BootstrapRequest(template_spec=spec, repo_files=files),
        )
        with state.begin_read() as ro:
            pol_names = {p.name for p in ro.policies.list_policies()}
            ceo = ro.agents.get("ceo")
            fin = ro.agents.get("finance")
            ceo_timers = ro.scheduler.list_timers(agent_id="ceo", status="active")
        assert "specialist-contributor-policy" in pol_names
        assert "independent-reviewer-policy" in pol_names
        assert ceo is not None and fin is not None
        assert ceo.role == "Executive Lead" and fin.role == "Finance & Accounting"
        assert shape_family(ceo.avatar_type) != shape_family(fin.avatar_type)
        assert hue_family(ceo.avatar_color) != hue_family(fin.avatar_color)
        assert sum(1 for t in ceo_timers if t.label == "work-checkin") == 1
        assert sum(1 for t in ceo_timers if t.label == "dreaming") == 1
        assert not any(
            t.label in {"daily-operating-review", "daily-reconciliation", "weekly-consolidation"}
            for t in ceo_timers
        )
    finally:
        state.close()


async def test_health_watchdog_detects_all_four_gray_failures_and_deduplicates(
    tmp_path: pathlib.Path,
) -> None:
    """REQ-SYS-17: HealthWatchdog detects dead-letter, 3-fail streak, unmerged done & stall."""
    clock, state, cfg_mgr, repo, transport = _setup_base(tmp_path)
    try:
        agents = AgentService(
            state=state,
            config_provider=lambda: cfg_mgr.get().config,
            hooks=AgentServiceHooks(repo=repo, clock=clock),
        )
        for aid in ("ceo", "alpha"):
            agents.hire(
                HireAgentInput(
                    agent_id=aid,
                    mission=f"Mission {aid}",
                    execution_profile_ref="default",
                    actor_id="board:owner",
                )
            )
        # Create an unmerged work branch for orphan detection.
        work_clone = tmp_path / "clone-wd"
        subprocess.run(
            ["git", "clone", str(tmp_path / "repo.git"), str(work_clone)],
            check=True,
            capture_output=True,
        )
        subprocess.run(["git", "config", "user.name", "Alpha"], cwd=work_clone, check=True)
        subprocess.run(["git", "config", "user.email", "a@local"], cwd=work_clone, check=True)
        subprocess.run(["git", "checkout", "-b", "work/alpha/orphan"], cwd=work_clone, check=True)
        (work_clone / "company").mkdir(exist_ok=True)
        (work_clone / "company" / "orphan.md").write_text("# Orphan\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=work_clone, check=True)
        subprocess.run(["git", "commit", "-m", "orphan"], cwd=work_clone, check=True)
        push_env = {
            **os.environ,
            "SOURDOUGH_PUSH_AGENT_ID": "alpha",
            "SOURDOUGH_PUSH_AGENT_DIR": "agents/alpha",
            "SOURDOUGH_PUSH_ACCESS": "rw",
        }
        subprocess.run(
            ["git", "push", "origin", "work/alpha/orphan"],
            cwd=work_clone,
            env=push_env,
            check=True,
            capture_output=True,
        )

        old_ts = clock.now - 10_000 * 1_000_000_000
        with state.begin_write() as uow:
            uow.scheduler.enqueue_inbox_idempotent(
                InboxItemRecord(
                    "inb-dead",
                    "alpha",
                    "ev-dead",
                    "work.assigned",
                    "{}",
                    2,
                    "dead_letter",
                    5,
                    old_ts,
                    old_ts,
                    old_ts,
                    last_error="runner_error",
                )
            )
            for idx in range(3):
                uow.scheduler.insert_shift(
                    ShiftRecord(
                        f"sh-f-{idx}",
                        "alpha",
                        idx + 1,
                        "{}",
                        "failed",
                        old_ts + idx,
                        error_code="exit_1",
                        finished_at_ns=old_ts + idx + 1,
                    )
                )
            uow.collab.create_work_item(
                WorkItemRecord(
                    work_id="wrk-done-unmerged",
                    title="Unmerged Done",
                    description="",
                    priority=2,
                    status="done",
                    created_by="agent:ceo",
                    links_json=json.dumps(["work/alpha/orphan"]),
                    version=1,
                    created_at_ns=old_ts,
                    updated_at_ns=old_ts,
                    assignee_id="alpha",
                    reviewer_id="ceo",
                )
            )
            uow.collab.create_work_item(
                WorkItemRecord(
                    work_id="wrk-stalled",
                    title="Stalled Task",
                    description="",
                    priority=2,
                    status="in_progress",
                    created_by="agent:ceo",
                    links_json="[]",
                    version=1,
                    created_at_ns=old_ts,
                    updated_at_ns=old_ts,
                    assignee_id="alpha",
                )
            )
            uow.commit()

        wd = HealthWatchdog(
            state=state,
            transport=transport,
            repo=repo,
            config=WatchdogConfig(interval_seconds=60.0),
            clock=clock,
        )
        alerts = await wd.check_if_due(force=True)
        assert {a.kind for a in alerts} == {
            "dead_letter_inbox",
            "consecutive_shift_failures",
            "unmerged_done_branch",
            "stalled_in_progress_work",
        }
        evs = await _drain(transport)
        assert len(evs) == 4 and all(e.topic == "company.health_alert" for e in evs)
        assert all(e.target_ids == ("ceo",) and e.loop_depth == 0 for e in evs)
        # Second scan emits 0 duplicates.
        assert await wd.check_if_due(force=True) == []
    finally:
        state.close()


def test_alembic_0003_agent_identity_upgrade_backfill_and_downgrade(
    tmp_path: pathlib.Path,
) -> None:
    """REQ-SYS-16: Alembic 0003 backfills name/role/avatar, deduplicates, and downgrades cleanly."""
    db_path = tmp_path / "mig.sqlite"
    url = f"sqlite:///{db_path}"
    cfg = build_alembic_config(url)
    alembic_command.upgrade(cfg, "0002_usage_peak_context")

    # Simulate pre-0003 legacy table shape with display_name column.
    engine = sa.create_engine(url)
    try:
        with engine.begin() as conn:
            conn.execute(sa.text("DROP TABLE agents"))
            conn.execute(
                sa.text(
                    "CREATE TABLE agents ("
                    "agent_id TEXT PRIMARY KEY, display_name TEXT NOT NULL, "
                    "agent_dir TEXT NOT NULL UNIQUE, mission TEXT NOT NULL DEFAULT '', "
                    "adapter TEXT NOT NULL, provider TEXT NOT NULL, "
                    "execution_profile_ref TEXT NOT NULL, "
                    "fencing_token INTEGER NOT NULL DEFAULT 1, "
                    "status TEXT NOT NULL, created_at_ns INTEGER NOT NULL, retired_at_ns INTEGER"
                    ") STRICT"
                )
            )
            conn.execute(
                sa.text(
                    "INSERT INTO agents VALUES "
                    "('ceo','Alex','agents/ceo','Lead','acp','openai_codex','default',1,'active',1,NULL),"
                    "('finance','alex','agents/finance','Fin','acp','openai_codex','default',1,'active',2,NULL),"
                    "('old','Alex','agents/old','Old','acp','openai_codex','default',1,'retired',3,4)"
                )
            )
    finally:
        engine.dispose()

    alembic_command.upgrade(cfg, "head")
    engine2 = sa.create_engine(url)
    try:
        with engine2.begin() as conn:
            cols = {c["name"] for c in sa.inspect(conn).get_columns("agents")}
            assert {"name", "role", "avatar_type", "avatar_color"} <= cols
            assert "display_name" not in cols
            rows = {
                r["agent_id"]: dict(r)
                for r in conn.execute(sa.text("SELECT * FROM agents")).mappings()
            }
            assert rows["ceo"]["name"] == "Alex" and rows["ceo"]["role"] == "Executive Lead"
            assert rows["finance"]["name"] == "alex 2"
            assert rows["finance"]["role"] == "Finance & Accounting"
            assert rows["ceo"]["avatar_type"] != rows["finance"]["avatar_type"]
            assert rows["ceo"]["avatar_color"] != rows["finance"]["avatar_color"]
    finally:
        engine2.dispose()

    alembic_command.downgrade(cfg, "0002_usage_peak_context")
    engine3 = sa.create_engine(url)
    try:
        with engine3.connect() as conn:
            cols_down = {c["name"] for c in sa.inspect(conn).get_columns("agents")}
            assert "display_name" in cols_down and "avatar_type" not in cols_down
    finally:
        engine3.dispose()


def test_git_sync_safety_net_diverts_on_consolidation_wipeout(tmp_path: pathlib.Path) -> None:
    """REQ-SYS-15: git_sync.commit_and_push_safety_net detects consolidation-review/* rejection."""
    repo = LocalGitRepoStore(tmp_path / "repo.git")
    lines = "\n".join(f"- fact {i}" for i in range(25)) + "\n"
    repo.ensure_repo(initial_files={"agents/alpha/MEMORY.md": lines.encode()})

    sandbox = FakeSandboxRuntime(tmp_path / "sbx")
    from sourdough.foundation.contracts.sandbox import SandboxPolicy, SandboxSpec

    handle = sandbox.acquire(
        SandboxSpec(
            instance_id="sd-test",
            agent_id="alpha",
            image="fake",
            policy=SandboxPolicy(),
            policy_sha="sha",
            request_id="req-1",
        )
    )
    sbx_repo = tmp_path / "sbx" / handle.sandbox_id / "repo"
    subprocess.run(
        ["git", "clone", str(tmp_path / "repo.git"), str(sbx_repo)], check=True, capture_output=True
    )
    (sbx_repo / "agents" / "alpha" / "MEMORY.md").write_text("# Wiped\n", encoding="utf-8")

    # Pass env flags so local bare repo pre-receive hook evaluates consolidation mode.
    old_env = {
        k: os.environ.get(k)
        for k in (
            "SOURDOUGH_PUSH_AGENT_ID",
            "SOURDOUGH_PUSH_AGENT_DIR",
            "SOURDOUGH_PUSH_ACCESS",
            "SOURDOUGH_PUSH_CONSOLIDATION",
            "SOURDOUGH_PUSH_SHIFT_ID",
        )
    }
    os.environ.update(
        {
            "SOURDOUGH_PUSH_AGENT_ID": "alpha",
            "SOURDOUGH_PUSH_AGENT_DIR": "agents/alpha",
            "SOURDOUGH_PUSH_ACCESS": "rw",
            "SOURDOUGH_PUSH_CONSOLIDATION": "1",
            "SOURDOUGH_PUSH_SHIFT_ID": "sh-99",
        }
    )
    try:
        res = commit_and_push_safety_net(
            sandbox,
            handle,
            RepoMountSpec(
                mount_path="/repo",
                agent_dir="agents/alpha",
                proxy_url=str(tmp_path / "repo.git"),
                branch="main",
            ),
            shift_token="tok",
            agent_id="alpha",
            shift_id="sh-99",
        )
        assert res.status == "consolidation_diverted"
        assert res.conflict_branch == "consolidation-review/alpha/sh-99"
        branches = {b.name for b in repo.list_branches()}
        assert "consolidation-review/alpha/sh-99" in branches
    finally:
        for k, v in old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
