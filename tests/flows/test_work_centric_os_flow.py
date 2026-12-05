"""Comprehensive Work-Centric OS boundary, contract, DAG, elicitation, outcome & migration tests."""

from __future__ import annotations

import json
import pathlib
import sys
from collections.abc import Mapping

import pytest
import sqlalchemy as sa
from alembic import command as alembic_command
from hypothesis import given, settings
from hypothesis import strategies as st
from starlette.testclient import TestClient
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
    CompanyDispatcher,
    CreateWorkInput,
    DispatcherHooks,
    HealthWatchdog,
    TimerScheduler,
    UpdateWorkInput,
    WatchdogConfig,
    WorkBoardService,
)
from sourdough.company.collab import AddWorkEntryInput, FollowUpWorkSpec, RecordOutcomeInput
from sourdough.company.wake_context import build_wake_context_md
from sourdough.foundation.config import ConfigManager, ExecutionProfileConfig
from sourdough.foundation.contracts.execution import ShiftExecutionInput
from sourdough.foundation.contracts.sandbox import ExecRequest
from sourdough.foundation.contracts.state_models import (
    AgentRecord,
    InboxItemRecord,
    ShiftRecord,
    UsageRecord,
    WorkItemRecord,
    WorkRelationRecord,
)
from sourdough.foundation.errors import PreconditionFailedError, ValidationFailedError
from sourdough.foundation.storage import CORE_METADATA, SqlStateStore
from sourdough.foundation.storage.migrations import build_alembic_config
from sourdough.runtime.proxy import ShiftTokenRegistry
from sourdough.runtime.repos import LocalGitRepoStore
from sourdough.server import build_control_plane


class _MutableClock:
    def __init__(self, now_ns: int = 10_000_000_000_000) -> None:
        self.now = now_ns

    def now_ns(self) -> int:
        return self.now


class _CaptureConsolidationAdapter:
    adapter_name = "acp"

    def __init__(self) -> None:
        self.captured_outcomes: list[str] = []

    def layer1_files(self, shift: ShiftExecutionInput) -> Mapping[str, bytes]:
        del shift
        return {}

    def build_exec_request(
        self, shift: ShiftExecutionInput, *, prompt_path: str, warm_sandbox: bool
    ) -> ExecRequest:
        del shift, prompt_path, warm_sandbox
        script = (
            "import pathlib; "
            "p = pathlib.Path('consolidation_input/recent_outcomes.jsonl'); "
            "pathlib.Path('captured_outcomes.jsonl').write_text("
            "p.read_text(encoding='utf-8') if p.exists() else '', encoding='utf-8')"
        )
        return ExecRequest(argv=(sys.executable, "-c", script), cwd="/tmp")

    def build_cancel_request(self, shift: ShiftExecutionInput) -> ExecRequest | None:
        del shift
        return None


def _seed_agents(store: SqlStateStore, *agent_ids: str, now_ns: int = 100) -> None:
    with store.begin_write() as uow:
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
                    created_at_ns=now_ns,
                )
            )
        uow.commit()


async def test_hierarchy_bounds_triage_intake_and_relations(tmp_path: pathlib.Path) -> None:
    """REQ-WRK-01/02/11: bounded depth <= 3, initiative nesting rules, triage intake."""
    clock = _MutableClock()
    state = SqlStateStore.from_data_dir(tmp_path / "db")
    transport = FakeEventTransport()
    try:
        _seed_agents(state, "ceo", "alpha")
        board = WorkBoardService(state=state, transport=transport, clock=clock)

        # Level 1 (Initiative) -> Level 2 (Work) -> Level 3 (Sub-work) succeeds.
        init_w, _ = await board.create_item(
            CreateWorkInput(title="Q4 Growth", created_by="board:owner", kind="initiative")
        )
        task_w, _ = await board.create_item(
            CreateWorkInput(
                title="Landing Page",
                created_by="agent:ceo",
                kind="work",
                parent_id=init_w.work_id,
                assignee_id="alpha",
            )
        )
        sub_w, _ = await board.create_item(
            CreateWorkInput(
                title="Hero Copy",
                created_by="agent:alpha",
                kind="work",
                parent_id=task_w.work_id,
            )
        )

        # Level 4 fails closed (422).
        with pytest.raises(ValidationFailedError, match="depth"):
            await board.create_item(
                CreateWorkInput(
                    title="Too Deep", created_by="agent:alpha", kind="work", parent_id=sub_w.work_id
                )
            )

        # Initiative beneath non-initiative work fails closed (422).
        with pytest.raises(ValidationFailedError, match="initiative"):
            await board.create_item(
                CreateWorkInput(
                    title="Nested Init",
                    created_by="agent:ceo",
                    kind="initiative",
                    parent_id=task_w.work_id,
                )
            )

        # Triage intake emits work.triaged_in to ceo, NOT work.assigned to alpha.
        transport.events.clear()
        triaged, _ = await board.create_item(
            CreateWorkInput(
                title="Anomaly detected by routine",
                created_by="agent:alpha",
                status="triage",
                assignee_id="alpha",
            )
        )
        assert triaged.status == "triage"
        assert any(
            e.topic == "work.triaged_in" and e.target_ids == ("ceo",) for e in transport.events
        )
        assert not any(e.topic == "work.assigned" for e in transport.events)

        # Accepting triage -> open with an unresolved blocker auto-sets status='blocked'.
        accepted, _ = await board.update_item(
            UpdateWorkInput(
                work_id=triaged.work_id,
                expected_version=triaged.version,
                actor_id="agent:ceo",
                status="open",
                add_blocked_by=(task_w.work_id,),
            )
        )
        assert accepted.status == "blocked"
    finally:
        state.close()


@given(
    edges=st.lists(
        st.tuples(st.integers(0, 4), st.integers(0, 4)),
        min_size=1,
        max_size=18,
    )
)
@settings(max_examples=25, deadline=None)
def test_work_relations_blocks_dag_never_permits_cycles(
    tmp_path_factory: pytest.TempPathFactory,
    edges: list[tuple[int, int]],
) -> None:
    """REQ-WRK-02 property: arbitrary blocks insertions strictly preserve DAG acyclicity."""
    state = SqlStateStore.from_data_dir(tmp_path_factory.mktemp("dag"))
    try:
        with state.begin_write() as uow:
            for i in range(5):
                uow.collab.create_work_item(
                    WorkItemRecord(
                        work_id=f"W-{i}",
                        title=f"Item {i}",
                        description="",
                        priority=2,
                        status="open",
                        created_by="board:owner",
                        links_json="[]",
                        version=1,
                        created_at_ns=10 + i,
                        updated_at_ns=10 + i,
                    )
                )
            adj: dict[int, set[int]] = {i: set() for i in range(5)}

            def _reachable(start: int, goal: int) -> bool:
                stack = [start]
                seen: set[int] = set()
                while stack:
                    cur = stack.pop()
                    if cur == goal:
                        return True
                    if cur not in seen:
                        seen.add(cur)
                        stack.extend(adj[cur])
                return False

            for src, dst in edges:
                would_cycle = src == dst or _reachable(dst, src)
                rec = WorkRelationRecord(f"W-{src}", f"W-{dst}", "blocks", "board:owner", 100)
                if would_cycle:
                    with pytest.raises(PreconditionFailedError):
                        uow.collab.add_relation(rec)
                else:
                    uow.collab.add_relation(rec)
                    adj[src].add(dst)
            uow.commit()
    finally:
        state.close()


async def _create_and_claim(board: WorkBoardService, title: str, assignee: str) -> WorkItemRecord:
    w, _ = await board.create_item(
        CreateWorkInput(title=title, created_by="agent:ceo", assignee_id=assignee)
    )
    claimed, _ = await board.update_item(
        UpdateWorkInput(w.work_id, w.version, f"agent:{assignee}", claim=True)
    )
    return claimed


async def test_open_work_elicitation_pauses_and_auto_resumes(tmp_path: pathlib.Path) -> None:
    """REQ-WRK-04: assigned 'open' work item also transitions open -> needs_input -> in_progress."""
    clock = _MutableClock()
    state = SqlStateStore.from_data_dir(tmp_path / "db")
    transport = FakeEventTransport()
    try:
        _seed_agents(state, "ceo", "alpha")
        board = WorkBoardService(state=state, transport=transport, clock=clock)
        w_open, _ = await board.create_item(
            CreateWorkInput(
                title="Assigned Open Elicit",
                created_by="agent:ceo",
                assignee_id="alpha",
            )
        )
        assert w_open.status == "open"
        el_open = await board.add_entry(
            AddWorkEntryInput(
                work_id=w_open.work_id,
                author_id="agent:alpha",
                kind="elicitation",
                target_id="ceo",
                body="Confirm reporting tag before starting?",
            )
        )
        assert el_open.work.status == "needs_input"
        ans_open = await board.add_entry(
            AddWorkEntryInput(
                work_id=w_open.work_id,
                author_id="agent:ceo",
                kind="comment",
                reply_to_entry_id=el_open.entry.entry_id,
                body="Confirmed: tag Q4.",
            )
        )
        assert ans_open.work.status == "in_progress"
        assert ans_open.resolved_elicitation_id == el_open.entry.entry_id
    finally:
        state.close()


async def test_elicitation_needs_input_auto_resume_deadlock_and_watchdog(
    tmp_path: pathlib.Path,
) -> None:
    """REQ-WRK-04/05/10: elicitation pause, DFS deadlock 409, auto-resume, Board & Watchdog."""
    clock = _MutableClock()
    state = SqlStateStore.from_data_dir(tmp_path / "db")
    transport = FakeEventTransport()
    try:
        _seed_agents(state, "ceo", "alpha", "beta", "gamma")
        board = WorkBoardService(state=state, transport=transport, clock=clock)
        wa = await _create_and_claim(board, "Work A", "alpha")
        wb = await _create_and_claim(board, "Work B", "beta")
        wc = await _create_and_claim(board, "Work C", "gamma")
        transport.events.clear()

        # 1. alpha asks beta -> wa pauses to needs_input, emits work.input_requested to beta.
        el_ab = await board.add_entry(
            AddWorkEntryInput(
                work_id=wa.work_id,
                author_id="agent:alpha",
                kind="elicitation",
                target_id="beta",
                body="Confirm Q4 budget ceiling?",
            )
        )
        assert el_ab.work.status == "needs_input"
        assert el_ab.targeted_agents == ("beta",)
        assert any(
            e.topic == "work.input_requested" and e.target_ids == ("beta",)
            for e in transport.events
        )

        # Wake context highlights open elicitation cleanly.
        wake_md = build_wake_context_md(
            state,
            [
                InboxItemRecord(
                    "i1",
                    "beta",
                    "ev1",
                    "work.input_requested",
                    json.dumps({"payload": {"work_id": wa.work_id}}),
                    1,
                    "queued",
                    0,
                    0,
                    1,
                    1,
                )
            ],
        )
        assert "OPEN ELICITATIONS" in wake_md and "Confirm Q4 budget ceiling?" in wake_md

        # Premature submission while awaiting input fails closed (409).
        with pytest.raises(PreconditionFailedError, match="unresolved elicitation"):
            await board.update_item(
                UpdateWorkInput(wa.work_id, el_ab.work.version, "agent:alpha", status="in_review")
            )

        # 2. Transitive 3-way mutual-wait cycle: alpha -> beta -> gamma -> alpha fails closed (409)!
        el_bc = await board.add_entry(
            AddWorkEntryInput(
                work_id=wb.work_id,
                author_id="agent:beta",
                kind="elicitation",
                target_id="gamma",
                body="Need tax rate from gamma",
            )
        )
        assert el_bc.work.status == "needs_input"
        with pytest.raises(PreconditionFailedError, match="Mutual-wait deadlock"):
            await board.add_entry(
                AddWorkEntryInput(
                    work_id=wc.work_id,
                    author_id="agent:gamma",
                    kind="elicitation",
                    target_id="alpha",
                    body="Need figure from alpha",
                )
            )

        # 3. beta replies -> elicitation resolves, wa auto-resumes to in_progress & wakes alpha!
        transport.events.clear()
        ans = await board.add_entry(
            AddWorkEntryInput(
                work_id=wa.work_id,
                author_id="agent:beta",
                reply_to_entry_id=el_ab.entry.entry_id,
                body="Ceiling is USD 50,000.",
            )
        )
        assert ans.resolved_elicitation_id == el_ab.entry.entry_id
        assert ans.work.status == "in_progress"
        assert ans.targeted_agents == ("alpha",)
        assert any(
            e.topic == "work.input_provided" and e.target_ids == ("alpha",)
            for e in transport.events
        )

        # 4. Watchdog detects stalled needs_input & retired elicitation target!
        clock.now += 10_000 * 1_000_000_000
        with state.begin_write() as uow:
            uow.agents.retire("gamma", retired_at_ns=clock.now)
            uow.commit()
        wd = HealthWatchdog(
            state=state,
            transport=transport,
            config=WatchdogConfig(interval_seconds=60.0),
            clock=clock,
        )
        alerts = await wd.check_if_due(force=True)
        assert any(a.kind == "orphaned_elicitation" for a in alerts)
    finally:
        state.close()


async def _verify_consolidation_outcomes(
    tmp_path: pathlib.Path,
    state: SqlStateStore,
    clock: _MutableClock,
    min_entry_id: int,
) -> None:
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
        initial_files={"CHARTER.md": b"# Charter\n", "agents/alpha/AGENTS.md": b"# Alpha\n"}
    )
    sessions = JsonlSessionStore(tmp_path / "data")
    planner = ConsolidationPlanner(tmp_path / "data")
    runner = AgentShiftRunner(
        sandbox=FakeSandboxRuntime(tmp_path / "sbx"),
        adapter=_CaptureConsolidationAdapter(),
        sessions=sessions,
        git_pull=lambda *_: GitPullResult(commit_sha="aaa"),
        git_push=lambda *_: GitPushResult(status="clean", commit_sha="bbb"),
        hooks=ShiftRunnerHooks(),
    )
    dispatcher = CompanyDispatcher(
        state=state,
        config_provider=lambda: cfg_mgr.get().config,
        runner=runner,
        tokens=ShiftTokenRegistry(),
        hooks=DispatcherHooks(repo=repo, clock=clock, consolidation=planner, sessions=sessions),
    )
    with state.begin_write() as uow:
        uow.scheduler.enqueue_inbox_idempotent(
            InboxItemRecord(
                "inb-cons",
                "alpha",
                "ev-cons",
                "memory.consolidation_due",
                "{}",
                2,
                "queued",
                0,
                0,
                clock.now,
                clock.now,
            )
        )
        uow.commit()
    disp = await dispatcher.dispatch_agent("alpha")
    assert disp.dispatched and disp.result is not None and disp.result.status == "succeeded"
    sbx_dir = next((tmp_path / "sbx").glob("*"))
    captured = (sbx_dir / "tmp" / "captured_outcomes.jsonl").read_text(encoding="utf-8")
    assert "Only 12 leads generated" in captured and "All SLA targets hit." in captured
    assert (sbx_dir / "tmp" / "consolidation_input" / "recent_outcomes.jsonl").read_bytes() == b""
    assert planner.read_outcome_cursor("alpha") >= min_entry_id


async def test_outcome_loop_timer_followups_idempotency_and_consolidation(
    tmp_path: pathlib.Path,
) -> None:
    """REQ-WRK-06/07/08: outcome_due timer, record_outcome, anti-storm, consolidation outcomes."""
    clock = _MutableClock(1_000_000_000_000)
    state = SqlStateStore.from_data_dir(tmp_path / "db")
    transport = FakeEventTransport()
    try:
        _seed_agents(state, "ceo", "alpha")
        board = WorkBoardService(state=state, transport=transport, clock=clock)
        timers = TimerScheduler(state=state, transport=transport, clock=clock)

        review_at = clock.now + 3_600 * 1_000_000_000
        w_miss, _ = await board.create_item(
            CreateWorkInput(
                title="Launch Paid Campaign",
                created_by="agent:ceo",
                assignee_id="alpha",
                expected_outcome=">= 50 qualified leads at < $20 CAC",
                outcome_review_at_ns=review_at,
            )
        )
        w_done, _ = await board.update_item(
            UpdateWorkInput(w_miss.work_id, w_miss.version, "agent:alpha", status="done")
        )
        assert w_done.outcome_status == "pending" and w_done.completed_at_ns == clock.now

        transport.events.clear()
        clock.now = review_at + 10
        assert len(await timers.tick()) == 1
        due_ev = next(e for e in transport.events if e.topic == "work.outcome_due")
        assert due_ev.loop_depth == 0 and due_ev.payload["work_id"] == w_done.work_id
        assert due_ev.target_ids == ("alpha",)

        transport.events.clear()
        out_res = await board.record_outcome(
            RecordOutcomeInput(
                work_id=w_done.work_id,
                actor_id="agent:ceo",
                verdict="missed",
                attribution="process_gap",
                summary="Only 12 leads generated; targeting too broad.",
                follow_ups=(
                    FollowUpWorkSpec(
                        title="Narrow ICP targeting",
                        assignee_id="alpha",
                        expected_outcome=">= 50 leads",
                    ),
                ),
                idempotency_key="out-k1",
            )
        )
        assert out_res.deduplicated is False and out_res.work.outcome_status == "missed"
        fw = out_res.follow_up_works[0]
        assert any(
            e.topic == "work.outcome_recorded" and e.target_ids == ("alpha",)
            for e in transport.events
        )
        out_dup = await board.record_outcome(
            RecordOutcomeInput(
                work_id=w_done.work_id,
                actor_id="agent:ceo",
                verdict="missed",
                summary="Only 12 leads generated; targeting too broad.",
                follow_ups=(FollowUpWorkSpec(title="Narrow ICP targeting", assignee_id="alpha"),),
                idempotency_key="out-k1",
            )
        )
        assert (
            out_dup.deduplicated is True and len(board.get_details(w_done.work_id).followed_by) == 1
        )

        fw_wake = build_wake_context_md(
            state,
            [
                InboxItemRecord(
                    "i-fw",
                    "alpha",
                    "ev-fw",
                    "work.assigned",
                    json.dumps({"payload": {"work_id": fw.work_id}}),
                    1,
                    "queued",
                    0,
                    0,
                    1,
                    1,
                )
            ],
        )
        assert w_done.work_id in fw_wake and "Only 12 leads generated" in fw_wake

        # Anti-storm wake rule: verdict='met' skips wakes (target_ids == ()).
        w_ok, _ = await board.create_item(
            CreateWorkInput(title="Routine Check", created_by="agent:ceo", assignee_id="alpha")
        )
        w_ok, _ = await board.update_item(
            UpdateWorkInput(w_ok.work_id, w_ok.version, "agent:alpha", status="done")
        )
        transport.events.clear()
        await board.record_outcome(
            RecordOutcomeInput(
                work_id=w_ok.work_id,
                actor_id="agent:ceo",
                verdict="met",
                summary="All SLA targets hit.",
            )
        )
        assert (
            next(e for e in transport.events if e.topic == "work.outcome_recorded").target_ids == ()
        )

        await _verify_consolidation_outcomes(tmp_path, state, clock, out_res.entry.entry_id)
    finally:
        state.close()


async def test_shift_work_attribution_board_elicitation_and_briefings_loop(
    tmp_path: pathlib.Path,
) -> None:
    """REQ-WRK-09/12/13: shifts.work_id attribution, Board elicitation overview & briefings."""
    rt = build_control_plane(tmp_path, sandbox_override=FakeSandboxRuntime(tmp_path / "sbx"))
    try:
        with TestClient(rt.server.admin_app, base_url="http://127.0.0.1:8080") as client:
            client.post(
                "/v1/admin/bootstrap",
                json={"team": {"agents": [{"agent_id": "ceo", "display_name": "CEO"}]}},
            )
            w = client.post(
                "/v1/admin/actions/call",
                json={
                    "action": "work.create",
                    "args": {"kind": "initiative", "title": "Q4 Strategy", "assignee_id": "ceo"},
                },
            ).json()["data"]
            wid = w["work_id"]
            client.post(
                "/v1/admin/actions/call",
                json={
                    "action": "work.update",
                    "args": {"work_id": wid, "expected_version": 1, "status": "in_progress"},
                },
            )
            # Agent elicits Board decision -> overview.board_elicitation_count increments.
            el = await rt.work_board.add_entry(
                AddWorkEntryInput(
                    work_id=wid,
                    author_id="agent:ceo",
                    kind="elicitation",
                    target_id="board:owner",
                    body="Approve $20k vendor spend?",
                )
            )
            ov = client.get("/v1/admin/overview").json()
            assert ov["board_elicitation_count"] == 1
            assert ov["board_decision_count"] >= 1

            # Board answers via work.comment -> resolves elicitation & decrements count to 0.
            ans = client.post(
                "/v1/admin/actions/call",
                json={
                    "action": "work.comment",
                    "args": {
                        "work_id": wid,
                        "reply_to_entry_id": el.entry.entry_id,
                        "body": "Approved up to $20k.",
                    },
                },
            )
            assert ans.status_code == 200
            assert ans.json()["data"]["work_status"] == "in_progress"
            assert client.get("/v1/admin/overview").json()["board_elicitation_count"] == 0

            # Dispatcher attributes shifts.work_id & session_scope; work.get returns stats.
            with rt.state.begin_write() as uow:
                uow.scheduler.insert_shift(
                    ShiftRecord(
                        "sh-attr-1",
                        "ceo",
                        1,
                        "{}",
                        "succeeded",
                        1000,
                        finished_at_ns=2000,
                        work_id=wid,
                        session_scope=f"work:{wid}",
                    )
                )
                uow.ledger.record_usage(
                    UsageRecord(
                        "u-attr-1",
                        2000,
                        "ceo",
                        "sh-attr-1",
                        "openai_codex",
                        "gpt-6-luna",
                        "api_usage",
                        3,
                        2500,
                        600,
                        cached_tokens=1200,
                        cost_minor=4200,
                    )
                )
                uow.commit()
            det = client.post(
                "/v1/admin/actions/call", json={"action": "work.get", "args": {"work_id": wid}}
            ).json()["data"]
            assert det["execution_stats"]["shift_count"] == 1
            assert det["execution_stats"]["total_input_tokens"] == 2500
            assert det["execution_stats"]["total_api_cost_minor"] == 4200
            shifts_out = client.get("/v1/admin/shifts").json()["shifts"]
            assert any(
                s["shift_id"] == "sh-attr-1"
                and s["work_id"] == wid
                and s["session_scope"] == f"work:{wid}"
                for s in shifts_out
            )
    finally:
        rt.state.close()


def _seed_legacy_0003_db(url: str) -> None:
    """Create a realistic pre-0004 (rev 0003) SQLite DB with legacy chat & work_dependencies."""
    alembic_command.upgrade(build_alembic_config(url), "0003")
    engine = sa.create_engine(url)
    try:
        with engine.begin() as conn:
            conn.execute(sa.text("PRAGMA foreign_keys=OFF"))
            conn.execute(sa.text("DROP TABLE IF EXISTS work_entries"))
            conn.execute(sa.text("DROP TABLE IF EXISTS work_relations"))
            conn.execute(sa.text("DROP TABLE IF EXISTS work_items"))
            conn.execute(sa.text("DROP TABLE IF EXISTS shifts"))
            conn.execute(
                sa.text(
                    "CREATE TABLE channels (channel_id TEXT PRIMARY KEY, kind TEXT NOT NULL, "
                    "name TEXT NOT NULL, topic TEXT NOT NULL, created_by TEXT NOT NULL, "
                    "created_at_ns BIGINT NOT NULL)"
                )
            )
            conn.execute(
                sa.text(
                    "CREATE TABLE channel_members (channel_id TEXT NOT NULL, "
                    "principal_id TEXT NOT NULL, last_read_message_id BIGINT NOT NULL, "
                    "joined_at_ns BIGINT NOT NULL, PRIMARY KEY (channel_id, principal_id))"
                )
            )
            conn.execute(
                sa.text(
                    "CREATE TABLE messages (message_id INTEGER PRIMARY KEY AUTOINCREMENT, "
                    "channel_id TEXT NOT NULL, sender_id TEXT NOT NULL, body TEXT NOT NULL, "
                    "created_at_ns BIGINT NOT NULL)"
                )
            )
            conn.execute(
                sa.text(
                    "CREATE TABLE work_items (work_id TEXT PRIMARY KEY, parent_id TEXT, "
                    "idempotency_key TEXT UNIQUE, title TEXT NOT NULL, description TEXT NOT NULL, "
                    "priority INTEGER NOT NULL, status TEXT NOT NULL, assignee_id TEXT, "
                    "reviewer_id TEXT, created_by TEXT NOT NULL, links_json TEXT NOT NULL, "
                    "thread_root_id BIGINT, version INTEGER NOT NULL, due_at_ns BIGINT, "
                    "created_at_ns BIGINT NOT NULL, updated_at_ns BIGINT NOT NULL, "
                    "CONSTRAINT ck_work_items_status CHECK (status IN "
                    "('open','blocked','in_progress','in_review','done','cancelled')))"
                )
            )
            conn.execute(
                sa.text(
                    "CREATE TABLE work_dependencies (work_id TEXT NOT NULL, "
                    "blocked_by_work_id TEXT NOT NULL, PRIMARY KEY (work_id, blocked_by_work_id))"
                )
            )
            conn.execute(
                sa.text(
                    "CREATE TABLE shifts (shift_id TEXT PRIMARY KEY, agent_id TEXT NOT NULL, "
                    "fencing_token BIGINT NOT NULL, execution_profile_snapshot_json TEXT NOT NULL, "
                    "status TEXT NOT NULL, started_at_ns BIGINT NOT NULL, finished_at_ns BIGINT, "
                    "sandbox_id TEXT, repo_before_sha TEXT, repo_after_sha TEXT, error_code TEXT)"
                )
            )
            conn.execute(
                sa.text(
                    "INSERT INTO channels VALUES ('ch-1','public','general','','board:owner',1)"
                )
            )
            conn.execute(
                sa.text(
                    "INSERT INTO work_items VALUES "
                    "('W-A',NULL,NULL,'Blocker','',2,'open',NULL,NULL,'board:owner','[]',NULL,1,NULL,10,10),"
                    "('W-B',NULL,NULL,'Dependent','',2,'blocked',NULL,NULL,'board:owner','[]',99,1,NULL,11,11)"
                )
            )
            conn.execute(sa.text("INSERT INTO work_dependencies VALUES ('W-B','W-A')"))
    finally:
        engine.dispose()


def test_alembic_0003_to_0004_migration_preserves_dag_and_drops_legacy_chat(
    tmp_path: pathlib.Path,
) -> None:
    """REQ-WRK-01/02: real Alembic 0003 -> 0004 upgrade migrates work_dependencies & drops chat."""
    db_path = tmp_path / "upgrade_test.sqlite"
    url = f"sqlite:///{db_path}"
    _seed_legacy_0003_db(url)
    alembic_command.upgrade(build_alembic_config(url), "head")

    engine2 = sa.create_engine(url)
    try:
        insp = sa.inspect(engine2)
        tables = set(insp.get_table_names())
        assert "channels" not in tables
        assert "channel_members" not in tables
        assert "messages" not in tables
        assert "work_dependencies" not in tables
        assert "work_entries" in tables
        assert "work_relations" in tables
        assert "board_state" in tables
        assert tables - {"alembic_version"} == set(CORE_METADATA.tables.keys())
        assert len(CORE_METADATA.tables) == 19

        work_cols = {c["name"] for c in insp.get_columns("work_items")}
        assert "thread_root_id" not in work_cols
        assert {"kind", "health", "expected_outcome", "outcome_status", "completed_at_ns"} <= (
            work_cols
        )
        shift_cols = {c["name"] for c in insp.get_columns("shifts")}
        assert {"work_id", "session_scope"} <= shift_cols

        with engine2.connect() as conn:
            rels = conn.execute(
                sa.text("SELECT source_work_id, target_work_id, relation_kind FROM work_relations")
            ).fetchall()
        assert rels == [("W-A", "W-B", "blocks")]
    finally:
        engine2.dispose()
