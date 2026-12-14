"""Real-substrate contract tests for L2 `os/triggers.py` and `os/scheduler.py`."""

from __future__ import annotations

import asyncio
import json
import sys
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest

from sourdough.boundary.db import CompanyDatabase
from sourdough.boundary.egress import OutboundGateway
from sourdough.boundary.git_cli import GitWorkspace
from sourdough.boundary.llm_proxy import LlmBudgetProxy, ProxyUsage
from sourdough.boundary.secrets import LocalAesGcmSecretStore, SecretScrubber
from sourdough.boundary.workers import ScriptedWorker
from sourdough.kernel.clock import FixedClock, now_utc_str
from sourdough.kernel.ids import Uuid7IdGenerator
from sourdough.kernel.types import (
    HarnessKind,
    SandboxCommandResult,
    TaskMode,
    WorkerSessionRequest,
    WorkerSessionResult,
)
from sourdough.os.company import CompanyService
from sourdough.os.merge_gate import MergeGate
from sourdough.os.proposals import ProposalService
from sourdough.os.scheduler import Scheduler
from sourdough.os.triggers import compute_next_cron_utc

if TYPE_CHECKING:
    import pathlib
    from collections.abc import Mapping, Sequence

    from sourdough.kernel.ports import WorkerPort


class _LocalSubprocessSandbox:
    """Portable subprocess sandbox for CI environments without Linux `bwrap`."""

    async def run_airgapped_command(
        self,
        *,
        work_dir: pathlib.Path,
        command: Sequence[str],
        timeout_seconds: int,
        env: Mapping[str, str] | None = None,
    ) -> SandboxCommandResult:
        _ = env
        proc = await asyncio.create_subprocess_exec(
            *command,
            cwd=str(work_dir),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=timeout_seconds)
        return SandboxCommandResult(
            exit_code=proc.returncode if proc.returncode is not None else -1,
            stdout=out_b.decode("utf-8", errors="replace"),
            stderr=err_b.decode("utf-8", errors="replace"),
            duration_ms=1,
            timed_out=False,
        )

    async def reap_orphans(self) -> int:
        return 0


class _InMemoryMcpRegistry:
    """Test MCP session-token registry verifying 0ms issuance & revocation."""

    def __init__(self) -> None:
        self.active: dict[str, tuple[str, str, str, TaskMode, pathlib.Path]] = {}
        self.revoked: list[str] = []

    def issue_session_token(
        self,
        *,
        session_id: str,
        task_id: str,
        agent_id: str,
        mode: TaskMode,
        clone_dir: pathlib.Path,
    ) -> str:
        tok = f"tok-{session_id}"
        self.active[session_id] = (tok, task_id, agent_id, mode, clone_dir)
        return tok

    def revoke_session(self, session_id: str) -> None:
        if session_id in self.active:
            self.active.pop(session_id, None)
            self.revoked.append(session_id)

    def revoke_all(self) -> int:
        n = len(self.active)
        self.revoked.extend(self.active)
        self.active.clear()
        return n


def test_compute_next_cron_utc_calendar_aware() -> None:
    # Monday 2026-06-01 00:00 -> next 0 23 * * 1 is 2026-06-01 23:00; after 23:00 -> next Monday!
    t0 = datetime(2026, 6, 1, 0, 0, 0, tzinfo=UTC)
    assert compute_next_cron_utc("0 23 * * 1", t0) == datetime(2026, 6, 1, 23, 0, 0, tzinfo=UTC)
    t1 = datetime(2026, 6, 1, 23, 0, 0, tzinfo=UTC)
    assert compute_next_cron_utc("0 23 * * 1", t1) == datetime(2026, 6, 8, 23, 0, 0, tzinfo=UTC)


async def test_scheduler_triggers_priority_modes_budget_pause_and_recovery(
    tmp_path: pathlib.Path,
) -> None:
    clock = FixedClock(datetime(2026, 6, 1, 10, 0, 0, tzinfo=UTC))
    ids = Uuid7IdGenerator(clock)
    db = CompanyDatabase(tmp_path)
    gw = OutboundGateway(scrubber=SecretScrubber(), is_production=False, allow_dev_loopback=True)
    try:
        ws = GitWorkspace(tmp_path)
        vault = LocalAesGcmSecretStore(tmp_path)
        scrubber = SecretScrubber()
        svc = CompanyService(
            db=db, git_ws=ws, secret_store=vault, scrubber=scrubber, clock=clock, ids=ids
        )
        sandbox = _LocalSubprocessSandbox()
        gate = MergeGate(company=svc, sandbox=sandbox)
        props = ProposalService(company=svc, merge_gate=gate, egress=gw)
        mcp_reg = _InMemoryMcpRegistry()
        proxy = LlmBudgetProxy(secret_store=vault, scrubber=scrubber)
        dispatched_order: list[str] = []

        async def _worker_script(req: WorkerSessionRequest) -> WorkerSessionResult:
            dispatched_order.append(req.task_id)
            if req.mode == "review":
                svc.record_finding(
                    severity="info",
                    title="LGTM",
                    summary="Clean review",
                    evidence={"reviewed_sha": base, "outcome": "approved"},
                    task_id=req.task_id,
                    session_id=req.session_id,
                    agent_id=req.agent_id,
                )
                return WorkerSessionResult(
                    exit_code=0,
                    summary="Reviewed cleanly",
                    cost_micros=100,
                    cost_basis="harness_reported",
                )
            if req.mode == "blind_research":
                svc.record_finding(
                    severity="info",
                    title="Market data",
                    summary="Evidence gathered",
                    task_id=req.task_id,
                    session_id=req.session_id,
                    agent_id=req.agent_id,
                )
                return WorkerSessionResult(
                    exit_code=0,
                    summary="Research done",
                    cost_micros=50,
                    cost_basis="harness_reported",
                )
            if "SLOW_TASK" in req.prompt:
                (ws.clones_root / req.session_id / "src").mkdir(exist_ok=True)
                (ws.clones_root / req.session_id / "src" / "wip.txt").write_text(
                    "checkpoint-wip\n", encoding="utf-8"
                )
                await asyncio.sleep(5)
                return WorkerSessionResult(exit_code=0, summary="done")
            if "NO_SUBMIT" in req.prompt:
                return WorkerSessionResult(exit_code=0, summary="forgot submit")
            # Normal standard deliverable -> write file and submit via real MergeGate!
            out_file = ws.clones_root / req.session_id / "src" / f"{req.task_id}.txt"
            out_file.parent.mkdir(parents=True, exist_ok=True)
            out_file.write_text("shipped\n", encoding="utf-8")
            mres = await gate.submit_from_worker(
                session_id=req.session_id,
                task_id=req.task_id,
                clone_dir=ws.clones_root / req.session_id,
                summary="shipped deliverable",
                expected_update_seq=0,
            )
            assert mres.status == "merged"
            return WorkerSessionResult(
                exit_code=0, summary="Merged", cost_micros=500, cost_basis="harness_reported"
            )

        worker = ScriptedWorker(_worker_script, scrubber=scrubber)

        def _factory(_harness: HarnessKind) -> WorkerPort:
            return worker

        sched = Scheduler(
            company=svc,
            merge_gate=gate,
            proposals=props,
            sandbox=sandbox,
            worker_factory=_factory,
            mcp_registry=mcp_reg,
            mcp_url="http://127.0.0.1:4311/mcp",
            llm_proxy=proxy,
            llm_proxy_base_url="http://127.0.0.1:4311",
        )
        await svc.init_company(
            name="Auto Co",
            charter_md="# Auto Co\n",
            policy={
                "daily_budget_micros": 10_000,
                "monthly_budget_micros": 50_000,
                "max_concurrent_sessions": 1,
                "max_failure_retries": 1,
            },
        )
        ag = svc.create_agent(
            slug="lead",
            name="Lead",
            harness="scripted",
            model="test-model",
            writable_path_globs=("src/**",),
            daily_budget_micros=10_000,
        )
        aid = str(ag["agent_id"])
        base = ws.main_sha()
        now = now_utc_str(clock)

        # 1. Priority dispatch (1 > 2 > 3) + honest exit semantics across standard/review/blind.
        with db.write_tx() as tx:
            tx.execute(
                "INSERT INTO tasks (task_id, agent_id, mode, priority, depth, title, instructions, "
                "base_sha, status, created_at, updated_at) VALUES "
                "('tsk_p3', ?, 'blind_research', 3, 0, 'Low', 'Research', ?, 'queued', ?, ?), "
                "('tsk_p1', ?, 'standard', 1, 0, 'Urgent', 'Build', ?, 'queued', ?, ?), "
                "('tsk_rev', ?, 'review', 2, 0, 'Review', 'Audit', ?, 'queued', ?, ?)",
                (aid, base, now, now, aid, base, now, now, aid, base, now, now),
            )
            tx.execute("UPDATE tasks SET target_sha = ? WHERE task_id = 'tsk_rev'", (base,))
        for _ in range(3):
            await sched.tick_dispatch()
            await sched.wait_idle()
        assert dispatched_order == ["tsk_p1", "tsk_rev", "tsk_p3"]
        with db.read_tx() as rtx:
            statuses = {
                str(r["task_id"]): str(r["status"])
                for r in rtx.fetch_bounded("SELECT task_id, status FROM tasks", limit=20)[0]
            }
        assert statuses == {"tsk_p1": "done", "tsk_rev": "done", "tsk_p3": "done"}

        # 2. Honest standard exit without submit retries once, then marks failed (never fake done!).
        with db.write_tx() as tx:
            tx.execute(
                "INSERT INTO tasks (task_id, agent_id, mode, priority, depth, title, instructions, "
                "base_sha, status, created_at, updated_at) "
                "VALUES ('tsk_nosub', ?, 'standard', 2, 0, 'Bad', 'NO_SUBMIT', ?, 'queued', ?, ?)",
                (aid, base, now, now),
            )
        await sched.tick_dispatch()
        await sched.wait_idle()
        with db.read_tx() as rtx:
            r1 = rtx.fetchone(
                "SELECT status, failure_retries FROM tasks WHERE task_id = 'tsk_nosub'"
            )
        assert r1 is not None
        assert r1["status"] == "queued"
        assert r1["failure_retries"] == 1
        await sched.tick_dispatch()
        await sched.wait_idle()
        with db.read_tx() as rtx:
            r2 = rtx.fetchone("SELECT status FROM tasks WHERE task_id = 'tsk_nosub'")
        assert r2 is not None
        assert r2["status"] == "failed"

        # 3. $0-idle Triggers: precheck skip ($0), fire once, overlap skip, timer disables itself.
        svc.create_trigger(
            agent_id=aid,
            kind="timer",
            schedule_expr="2026-06-01T10:10:00.000000Z",
            task_template={"title": "SkipPrecheck", "instructions": "nope"},
            next_fire_at="2026-06-01T10:10:00.000000Z",
            precheck_cmd=[sys.executable, "-c", "raise SystemExit(1)"],
        )
        trig_cron = svc.create_trigger(
            agent_id=aid,
            kind="cron",
            schedule_expr="*/15 * * * *",
            task_template={"title": "Periodic", "instructions": "Build", "priority": 2},
            next_fire_at="2026-06-01T10:15:00.000000Z",
        )
        clock.advance(timedelta(minutes=16))
        fired_first = await sched.tick_triggers()
        assert fired_first == 1
        # Advance another 16m while first cron task is STILL queued -> overlap skip (0 fired)!
        clock.advance(timedelta(minutes=16))
        assert await sched.tick_triggers() == 0
        await sched.tick_dispatch()
        await sched.wait_idle()

        # 4. 0ms Pause kills active slow worker, checkpoints WIP to refs/tasks/<id>, requeues task!
        with db.write_tx() as tx:
            tx.execute(
                "INSERT INTO tasks (task_id, agent_id, mode, priority, depth, title, instructions, "
                "base_sha, status, created_at, updated_at) "
                "VALUES ('tsk_slow', ?, 'standard', 1, 0, 'Slow', 'SLOW_TASK', ?, 'queued', ?, ?)",
                (aid, ws.main_sha(), now_utc_str(clock), now_utc_str(clock)),
            )
        assert await sched.tick_dispatch() == 1
        await asyncio.sleep(0.15)
        await svc.pause_company(reason="Emergency pause")
        await sched.wait_idle()
        with db.read_tx() as rtx:
            slow_row = rtx.fetchone("SELECT status, head_sha FROM tasks WHERE task_id = 'tsk_slow'")
        assert slow_row is not None
        assert slow_row["status"] == "queued"
        assert slow_row["head_sha"] is not None
        assert ws.read_blob_at_ref(str(slow_row["head_sha"]), "src/wip.txt") == b"checkpoint-wip\n"
        await svc.resume_company()

        # 5. Operating budget cap blocks dispatch + live record_proxy_usage revokes session token!
        with db.write_tx() as tx:
            tx.execute("UPDATE tasks SET status = 'cancelled' WHERE task_id = 'tsk_slow'")
            tx.execute(
                "INSERT INTO tasks (task_id, agent_id, mode, priority, depth, title, instructions, "
                "base_sha, status, created_at, updated_at) "
                "VALUES ('tsk_cap', ?, 'standard', 1, 0, 'Cap', 'Build', ?, 'queued', ?, ?)",
                (aid, ws.main_sha(), now_utc_str(clock), now_utc_str(clock)),
            )
            tx.execute(
                "INSERT INTO sessions (session_id, task_id, agent_id, harness, model, mode, "
                "status, started_at, cost_basis, log_path) "
                "VALUES ('ses_live_cap', 'tsk_cap', ?, 'scripted', 'test-model', 'standard', "
                "'running', ?, 'unknown_killed', '/tmp/c.jsonl')",
                (aid, now_utc_str(clock)),
            )
        mcp_reg.issue_session_token(
            session_id="ses_live_cap",
            task_id="tsk_cap",
            agent_id=aid,
            mode="standard",
            clone_dir=tmp_path,
        )
        sched.record_proxy_usage(
            "ses_live_cap",
            ProxyUsage(
                input_tokens=100,
                cached_input_tokens=0,
                cache_creation_input_tokens=0,
                output_tokens=50,
                cost_micros=10_000,
                cost_basis="exact_proxy",
            ),
        )
        assert "ses_live_cap" in mcp_reg.revoked
        # Budget exhausted -> dispatch launches 0 tasks!
        assert await sched.tick_dispatch() == 0

        # 6. start == recover converges orphaned running session + wakes waiting parent!
        with db.write_tx() as tx:
            tx.execute(
                "INSERT INTO tasks (task_id, agent_id, mode, priority, depth, title, instructions, "
                "base_sha, status, created_at, updated_at) VALUES "
                "('tsk_wait', ?, 'standard', 2, 0, 'Parent', 'Wait', ?, 'waiting_children', ?, ?)",
                (aid, ws.main_sha(), now_utc_str(clock), now_utc_str(clock)),
            )
            tx.execute("UPDATE tasks SET status = 'running' WHERE task_id = 'tsk_cap'")
        rec = await sched.recover_on_startup()
        assert rec["interrupted_sessions"] >= 1
        assert rec["woken_parents"] == 1
        with db.read_tx() as rtx:
            w_row = rtx.fetchone("SELECT status FROM tasks WHERE task_id = 'tsk_wait'")
            c_row = rtx.fetchone("SELECT status FROM tasks WHERE task_id = 'tsk_cap'")
            tr_row = rtx.fetchone(
                "SELECT consecutive_failures FROM triggers WHERE trigger_id = ?",
                (str(trig_cron["trigger_id"]),),
            )
        assert w_row is not None
        assert w_row["status"] == "queued"
        assert c_row is not None
        assert c_row["status"] == "queued"
        assert tr_row is not None
        assert tr_row["consecutive_failures"] == 0
        assert json.loads(json.dumps(rec))["woken_parents"] == 1
    finally:
        gw.close()
        db.close()


async def _run_edge_script(
    req: WorkerSessionRequest,
    *,
    mode_actions: dict[str, str],
    ws: GitWorkspace,
    gate: MergeGate,
    svc: CompanyService,
) -> WorkerSessionResult:
    act = mode_actions.get(req.task_id, "ok")
    if act == "sleep_live_cap":
        await asyncio.sleep(5)
        return WorkerSessionResult(exit_code=0, summary="never")
    if act == "gated_submit":
        (ws.clones_root / req.session_id / "COMPANY.md").write_text(
            "# Updated Charter\n", encoding="utf-8"
        )
        mres = await gate.submit_from_worker(
            session_id=req.session_id,
            task_id=req.task_id,
            clone_dir=ws.clones_root / req.session_id,
            summary="Update charter",
            expected_update_seq=0,
        )
        assert mres.status == "proposal_opened"
        return WorkerSessionResult(exit_code=0, summary="Opened gated proposal")
    if act == "bad_symlink_exit":
        (ws.clones_root / req.session_id / "bad_link").symlink_to("/etc/hosts")
        return WorkerSessionResult(exit_code=1, summary="wrote bad symlink")
    if act == "review_dismissed":
        f = svc.record_finding(
            severity="info",
            title="Dismissed",
            summary="Nope",
            evidence={"reviewed_sha": ws.main_sha(), "outcome": "approved"},
            task_id=req.task_id,
            session_id=req.session_id,
            agent_id=req.agent_id,
        )
        svc.update_finding_status(str(f["finding_id"]), "dismissed")
        return WorkerSessionResult(exit_code=0, summary="dismissed")
    if act == "blind_check":
        assert "Charter" not in req.prompt
        assert list((ws.clones_root / req.session_id).iterdir()) == []
        return WorkerSessionResult(exit_code=0, summary="no finding")
    if act == "killed_with_cost":
        return WorkerSessionResult(
            exit_code=-9,
            summary="partial",
            cost_micros=250,
            cost_basis="harness_reported",
            killed=True,
        )
    return WorkerSessionResult(exit_code=0, summary="ok")


async def test_scheduler_negative_edge_cases_and_blockers(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Guard Blockers 1-9: proxy URL, live budget kill, prestart cancel, stop, pagination, gates."""
    from sourdough.boundary.workers import _build_worker_env

    clock = FixedClock(datetime(2026, 6, 2, 10, 0, 0, tzinfo=UTC))
    ids = Uuid7IdGenerator(clock)
    db = CompanyDatabase(tmp_path)
    gw = OutboundGateway(scrubber=SecretScrubber(), is_production=False, allow_dev_loopback=True)
    try:
        ws = GitWorkspace(tmp_path)
        vault = LocalAesGcmSecretStore(tmp_path)
        scrubber = SecretScrubber()
        svc = CompanyService(
            db=db, git_ws=ws, secret_store=vault, scrubber=scrubber, clock=clock, ids=ids
        )
        sandbox = _LocalSubprocessSandbox()
        gate = MergeGate(company=svc, sandbox=sandbox)
        props = ProposalService(company=svc, merge_gate=gate, egress=gw)
        mcp_reg = _InMemoryMcpRegistry()
        seen_reqs: list[WorkerSessionRequest] = []
        mode_actions: dict[str, str] = {}

        async def _script(req: WorkerSessionRequest) -> WorkerSessionResult:
            seen_reqs.append(req)
            return await _run_edge_script(req, mode_actions=mode_actions, ws=ws, gate=gate, svc=svc)

        worker = ScriptedWorker(_script, scrubber=scrubber)
        proxy = LlmBudgetProxy(secret_store=vault, scrubber=scrubber)
        sched = Scheduler(
            company=svc,
            merge_gate=gate,
            proposals=props,
            sandbox=sandbox,
            worker_factory=lambda _h: worker,
            mcp_registry=mcp_reg,
            mcp_url="http://127.0.0.1:4311/mcp",
            llm_proxy=proxy,
            llm_proxy_base_url="http://127.0.0.1:4311",
        )
        await svc.init_company(
            name="Edge Co",
            charter_md="# Charter Secret Anchor\n",
            policy={
                "daily_budget_micros": 5_000,
                "monthly_budget_micros": 50_000,
                "max_concurrent_sessions": 2,
                "max_failure_retries": 1,
            },
        )
        svc.set_secret(
            slug="openai-api-key", scope="llm_provider", plaintext="sk-openai-edge-12345"
        )
        a1 = svc.create_agent(
            slug="codex-lead",
            name="Codex",
            harness="codex",
            model="gpt-5.6-luna",
            writable_path_globs=("src/**", "COMPANY.md"),
            daily_budget_micros=5_000,
        )
        a2 = svc.create_agent(
            slug="capped-agent",
            name="Capped",
            harness="scripted",
            model="test-model",
            writable_path_globs=("src/**",),
            daily_budget_micros=0,
        )
        a1_id, a2_id = str(a1["agent_id"]), str(a2["agent_id"])
        base = ws.main_sha()
        now = now_utc_str(clock)

        # 1. Blocker 1: llm_proxy_url does NOT double-append provider suffix!
        with db.write_tx() as tx:
            tx.execute(
                "INSERT INTO tasks (task_id, agent_id, mode, priority, depth, title, instructions, "
                "base_sha, status, created_at, updated_at) "
                "VALUES ('tsk_url', ?, 'standard', 1, 0, 'Url', 'Go', ?, 'queued', ?, ?)",
                (a1_id, base, now, now),
            )
        mode_actions["tsk_url"] = "gated_submit"
        assert await sched.tick_dispatch() == 1
        await sched.wait_idle()
        assert seen_reqs[-1].llm_proxy_url == "http://127.0.0.1:4311/llm-proxy"
        env_map = _build_worker_env(seen_reqs[-1], for_oci=False)
        assert env_map["OPENAI_BASE_URL"] == "http://127.0.0.1:4311/llm-proxy/openai/v1"

        # 2. Blocker 4: gated_submit preserves checked_sha (no clobber on session exit)!
        with db.read_tx() as rtx:
            t_gate = rtx.fetchone(
                "SELECT status, base_sha, head_sha FROM tasks WHERE task_id = 'tsk_url'"
            )
            p_gate = rtx.fetchone(
                "SELECT proposal_id, payload_json FROM proposals WHERE task_id = 'tsk_url'"
            )
        assert t_gate is not None
        assert t_gate["status"] == "blocked_proposal"
        assert p_gate is not None
        checked_sha = str(json.loads(str(p_gate["payload_json"]))["checked_sha"])
        assert t_gate["head_sha"] == checked_sha
        assert t_gate["base_sha"] == checked_sha

        # 3. Blocker 6: >20 blocked tasks on capped agent do NOT starve runnable task!
        with db.write_tx() as tx:
            for i in range(25):
                tx.execute(
                    "INSERT INTO tasks (task_id, agent_id, mode, priority, depth, title, "
                    "instructions, base_sha, status, created_at, updated_at) "
                    "VALUES (?, ?, 'standard', 1, 0, 'Blocked', 'No', ?, 'queued', ?, ?)",
                    (f"tsk_blk_{i:02d}", a2_id, base, now, now),
                )
            tx.execute(
                "INSERT INTO tasks (task_id, agent_id, mode, priority, depth, title, instructions, "
                "base_sha, status, created_at, updated_at) "
                "VALUES ('tsk_runnable', ?, 'standard', 3, 0, 'Run', 'Go', ?, 'queued', ?, ?)",
                (a1_id, base, now, now),
            )
        mode_actions["tsk_runnable"] = "killed_with_cost"
        assert await sched.tick_dispatch() == 1
        await sched.wait_idle()
        # Blocker 2.4: killed non-proxy worker writes cost_basis='unknown_killed'!
        with db.read_tx() as rtx:
            s_kill = rtx.fetchone("SELECT cost_basis FROM sessions WHERE task_id = 'tsk_runnable'")
        assert s_kill is not None
        assert s_kill["cost_basis"] == "unknown_killed"
        with db.write_tx() as tx:
            tx.execute("UPDATE tasks SET status = 'cancelled' WHERE task_id LIKE 'tsk_blk_%'")
            tx.execute("UPDATE tasks SET status = 'cancelled' WHERE task_id = 'tsk_runnable'")

        # 4. Blocker 3.1 + 3.2: Pre-start immediate cancel leaks 0 slots; stop() burns 0 retries!
        with db.write_tx() as tx:
            tx.execute(
                "INSERT INTO tasks (task_id, agent_id, mode, priority, depth, title, instructions, "
                "base_sha, status, created_at, updated_at) "
                "VALUES ('tsk_pre', ?, 'standard', 1, 0, 'Pre', 'Wait', ?, 'queued', ?, ?)",
                (a1_id, base, now, now),
            )
        mode_actions["tsk_pre"] = "sleep_live_cap"
        assert await sched.tick_dispatch() == 1
        # Cancel immediately (0 sleep) BEFORE _run_session starts!
        await sched.stop()
        await sched.wait_idle()
        assert sched.active_session_ids() == ()
        with db.read_tx() as rtx:
            t_pre = rtx.fetchone(
                "SELECT status, failure_retries FROM tasks WHERE task_id = 'tsk_pre'"
            )
        assert t_pre is not None
        assert t_pre["status"] == "queued"
        assert t_pre["failure_retries"] == 0

        # 5. Blocker 2.1: Live record_proxy_usage kills running worker + writes dedup Finding!
        assert await sched.tick_dispatch() == 1
        await asyncio.sleep(0.05)
        live_sids = sched.active_session_ids()
        assert len(live_sids) == 1
        sched.record_proxy_usage(
            live_sids[0],
            ProxyUsage(100, 0, 0, 50, 5_000, "exact_proxy"),
        )
        await sched.wait_idle()
        with db.read_tx() as rtx:
            t_post_cap = rtx.fetchone(
                "SELECT status, failure_retries FROM tasks WHERE task_id = 'tsk_pre'"
            )
            f_cap = rtx.fetchone(
                "SELECT finding_id FROM findings WHERE dedup_key LIKE 'budget_exhausted:%'"
            )
        assert t_post_cap is not None
        assert t_post_cap["status"] == "queued"
        assert t_post_cap["failure_retries"] == 0
        assert f_cap is not None

        # Reset budget for remaining checks.
        with db.write_tx() as tx:
            tx.execute("DELETE FROM budget_windows")
            tx.execute("UPDATE tasks SET status = 'cancelled' WHERE task_id = 'tsk_pre'")

        # 6. Blocker 4.3 + Blocker 8: symlink checkpoint error recorded; dismissed review rejected;
        #    blind_research excludes charter & empty clone; stranded waiting_children parent wakes!
        with db.write_tx() as tx:
            tx.execute(
                "INSERT INTO tasks (task_id, agent_id, mode, priority, depth, title, instructions, "
                "base_sha, status, created_at, updated_at) VALUES "
                "('tsk_sym', ?, 'standard', 1, 0, 'Sym', 'Bad', ?, 'queued', ?, ?), "
                "('tsk_rev_bad', ?, 'review', 2, 0, 'Rev', 'Audit', ?, 'queued', ?, ?), "
                "('tsk_blind_neg', ?, 'blind_research', 2, 0, 'Blind', 'Check', ?, 'queued', ?, ?)",
                (a1_id, base, now, now, a1_id, base, now, now, a1_id, base, now, now),
            )
            tx.execute("UPDATE tasks SET target_sha = ? WHERE task_id = 'tsk_rev_bad'", (base,))
            tx.execute(
                "INSERT INTO tasks (task_id, agent_id, mode, priority, depth, title, instructions, "
                "base_sha, status, created_at, updated_at) VALUES "
                "('tsk_parent_strand', ?, 'standard', 3, 0, 'P', 'W', ?, 'waiting_children', ?, ?)",
                (a1_id, base, now, now),
            )
        mode_actions["tsk_sym"] = "bad_symlink_exit"
        mode_actions["tsk_rev_bad"] = "review_dismissed"
        mode_actions["tsk_blind_neg"] = "blind_check"
        for _ in range(3):
            await sched.tick_dispatch()
            await sched.wait_idle()
        with db.read_tx() as rtx:
            sym_row = rtx.fetchone("SELECT updates_json FROM tasks WHERE task_id = 'tsk_sym'")
            rev_row = rtx.fetchone(
                "SELECT status, failure_retries FROM tasks WHERE task_id = 'tsk_rev_bad'"
            )
            bl_row = rtx.fetchone(
                "SELECT status, failure_retries FROM tasks WHERE task_id = 'tsk_blind_neg'"
            )
            par_row = rtx.fetchone("SELECT status FROM tasks WHERE task_id = 'tsk_parent_strand'")
        assert sym_row is not None
        assert "WIP checkpoint failed" in str(sym_row["updates_json"])
        assert rev_row is not None
        assert rev_row["status"] == "queued"
        assert rev_row["failure_retries"] == 1
        assert bl_row is not None
        assert bl_row["status"] == "failed"
        assert par_row is not None
        assert par_row["status"] != "waiting_children"

        # 7. Blocker 5: >50 due triggers paginated, bool priority rejected, review trigger rejected,
        #    3-strike precheck circuit breaker + dedup Finding!
        with db.write_tx() as tx:
            for i in range(55):
                tx.execute(
                    "INSERT INTO triggers (trigger_id, agent_id, kind, schedule_expr, "
                    "task_template_json, enabled, next_fire_at, consecutive_failures, created_at, "
                    "updated_at) VALUES (?, ?, 'timer', ?, ?, 1, ?, 0, ?, ?)",
                    (
                        f"trg_pg_{i:03d}",
                        a1_id,
                        now,
                        json.dumps({"title": f"Burst {i}", "priority": True}),
                        now,
                        now,
                        now,
                    ),
                )
        assert await sched.tick_triggers() == 55
        with db.read_tx() as rtx:
            p_check = rtx.fetchone("SELECT priority FROM tasks WHERE trigger_id = 'trg_pg_000'")
            en_check = rtx.fetchone("SELECT enabled FROM triggers WHERE trigger_id = 'trg_pg_054'")
        assert p_check is not None
        assert p_check["priority"] == 3  # bool True did NOT escalate to priority 1!
        assert en_check is not None
        assert en_check["enabled"] == 0

        # Trigger precheck failure circuit breaker (3 strikes -> disabled + Finding).
        with db.write_tx() as tx:
            tx.execute(
                "INSERT INTO triggers (trigger_id, agent_id, kind, schedule_expr, "
                "precheck_cmd_json, task_template_json, enabled, next_fire_at, "
                "consecutive_failures, created_at, updated_at) "
                "VALUES ('trg_cb', ?, 'cron', '*/15 * * * *', ?, ?, 1, ?, 0, ?, ?)",
                (
                    a1_id,
                    json.dumps([sys.executable, "-c", "import time; time.sleep(5)"]),
                    json.dumps({"title": "CB"}),
                    now,
                    now,
                    now,
                ),
            )
        from sourdough.os import triggers as tr_mod

        monkeypatch.setattr(tr_mod, "_PRECHECK_TIMEOUT_SECONDS", 1)
        for _ in range(3):
            assert await sched.tick_triggers() == 0
            clock.advance(timedelta(minutes=16))
        with db.read_tx() as rtx:
            cb_row = rtx.fetchone(
                "SELECT enabled, consecutive_failures FROM triggers WHERE trigger_id = 'trg_cb'"
            )
            cb_find = rtx.fetchone(
                "SELECT finding_id FROM findings WHERE dedup_key = 'trigger_circuit:trg_cb'"
            )
        assert cb_row is not None
        assert cb_row["enabled"] == 0
        assert cb_row["consecutive_failures"] == 3
        assert cb_find is not None

        # 8. Blocker 7: recover_on_startup downgrades exact_proxy -> partial_proxy, recovers
        #    orphaned running task without session, removes stray files, and is idempotent!
        with db.write_tx() as tx:
            tx.execute(
                "INSERT INTO tasks (task_id, agent_id, mode, priority, depth, title, instructions, "
                "base_sha, status, created_at, updated_at) VALUES "
                "('tsk_orph_noses', ?, 'standard', 2, 0, 'Orph', 'X', ?, 'running', ?, ?), "
                "('tsk_orph_ses', ?, 'standard', 2, 0, 'OrphS', 'X', ?, 'running', ?, ?)",
                (a1_id, base, now, now, a1_id, base, now, now),
            )
            tx.execute(
                "INSERT INTO sessions (session_id, task_id, agent_id, harness, model, mode, "
                "status, started_at, cost_micros, cost_basis, log_path) "
                "VALUES ('ses_orph_px', 'tsk_orph_ses', ?, 'codex', 'gpt-5.6-luna', 'standard', "
                "'running', ?, 120, 'exact_proxy', '/tmp/o.jsonl')",
                (a1_id, now),
            )
        ws.clones_root.mkdir(parents=True, exist_ok=True)
        stray_file = ws.clones_root / "stray.txt"
        stray_file.write_text("junk", encoding="utf-8")
        r1 = await sched.recover_on_startup()
        assert r1["interrupted_sessions"] == 1
        assert not stray_file.exists()
        with db.read_tx() as rtx:
            s_or = rtx.fetchone("SELECT cost_basis FROM sessions WHERE session_id = 'ses_orph_px'")
            t_no = rtx.fetchone("SELECT status FROM tasks WHERE task_id = 'tsk_orph_noses'")
        assert s_or is not None
        assert s_or["cost_basis"] == "partial_proxy"
        assert t_no is not None
        assert t_no["status"] == "queued"
        # Idempotency: second call returns all zeros.
        r2 = await sched.recover_on_startup()
        assert r2 == {
            "reaped_sandboxes": 0,
            "merges_converged": 0,
            "unknown_actions": 0,
            "interrupted_sessions": 0,
            "woken_parents": 0,
        }
    finally:
        gw.close()
        db.close()


async def test_scheduler_round2_regressions(tmp_path: pathlib.Path) -> None:
    """Guard Round-2 Blockers 1-4: pause during precheck, decision WIP checkpoint, SSE upgrade."""
    from sourdough.boundary.llm_proxy import DEFAULT_MODEL_RATES, ProxySessionBinding, _StreamMeter

    clock = FixedClock(datetime(2026, 6, 4, 10, 0, 0, tzinfo=UTC))
    ids = Uuid7IdGenerator(clock)
    db = CompanyDatabase(tmp_path)
    gw = OutboundGateway(scrubber=SecretScrubber(), is_production=False, allow_dev_loopback=True)
    try:
        ws = GitWorkspace(tmp_path)
        vault = LocalAesGcmSecretStore(tmp_path)
        scrubber = SecretScrubber()
        svc = CompanyService(
            db=db, git_ws=ws, secret_store=vault, scrubber=scrubber, clock=clock, ids=ids
        )
        sandbox = _LocalSubprocessSandbox()
        gate = MergeGate(company=svc, sandbox=sandbox)
        props = ProposalService(company=svc, merge_gate=gate, egress=gw)
        mcp_reg = _InMemoryMcpRegistry()

        async def _script(req: WorkerSessionRequest) -> WorkerSessionResult:
            if req.task_id == "tsk_dec":
                (ws.clones_root / req.session_id / "src").mkdir(exist_ok=True)
                (ws.clones_root / req.session_id / "src" / "draft.txt").write_text(
                    "decision-wip\n", encoding="utf-8"
                )
                props.request_decision(
                    session_id=req.session_id,
                    task_id=req.task_id,
                    agent_id=req.agent_id,
                    title="Choose path",
                    summary="Need founder choice",
                    options=("A", "B"),
                )
                return WorkerSessionResult(exit_code=0, summary="Requested decision")
            return WorkerSessionResult(exit_code=0, summary="ok")

        worker = ScriptedWorker(_script, scrubber=scrubber)
        proxy = LlmBudgetProxy(secret_store=vault, scrubber=scrubber)
        sched = Scheduler(
            company=svc,
            merge_gate=gate,
            proposals=props,
            sandbox=sandbox,
            worker_factory=lambda _h: worker,
            mcp_registry=mcp_reg,
            mcp_url="http://127.0.0.1:4311/mcp",
            llm_proxy=proxy,
            llm_proxy_base_url="http://127.0.0.1:4311",
            tick_interval_seconds=0.05,
        )
        await svc.init_company(name="R2 Co", charter_md="# R2\n")
        ag = svc.create_agent(
            slug="lead",
            name="Lead",
            harness="scripted",
            model="test-model",
            writable_path_globs=("src/**",),
        )
        aid = str(ag["agent_id"])
        base = ws.main_sha()
        now = now_utc_str(clock)

        # 1. Blocker 3: request_decision blocked_proposal preserves WIP in base_sha/head_sha!
        with db.write_tx() as tx:
            tx.execute(
                "INSERT INTO tasks (task_id, agent_id, mode, priority, depth, title, instructions, "
                "base_sha, status, created_at, updated_at) "
                "VALUES ('tsk_dec', ?, 'standard', 1, 0, 'Dec', 'Ask', ?, 'queued', ?, ?)",
                (aid, base, now, now),
            )
        assert await sched.tick_dispatch() == 1
        await sched.wait_idle()
        with db.read_tx() as rtx:
            dec_row = rtx.fetchone(
                "SELECT status, base_sha, head_sha FROM tasks WHERE task_id = 'tsk_dec'"
            )
        assert dec_row is not None
        assert dec_row["status"] == "blocked_proposal"
        assert dec_row["base_sha"] != base
        assert dec_row["base_sha"] == dec_row["head_sha"]
        assert ws.read_blob_at_ref(str(dec_row["base_sha"]), "src/draft.txt") == b"decision-wip\n"

        # 2. Blocker 2: Pause during active trigger precheck does NOT kill _run_loop!
        with db.write_tx() as tx:
            tx.execute(
                "INSERT INTO triggers (trigger_id, agent_id, kind, schedule_expr, "
                "precheck_cmd_json, task_template_json, enabled, next_fire_at, "
                "consecutive_failures, created_at, updated_at) "
                "VALUES ('trg_slow', ?, 'cron', '*/15 * * * *', ?, ?, 1, ?, 0, ?, ?)",
                (
                    aid,
                    json.dumps([sys.executable, "-c", "import time; time.sleep(5)"]),
                    json.dumps({"title": "SlowTrig"}),
                    now,
                    now,
                    now,
                ),
            )
        sched.start()
        await asyncio.sleep(0.15)
        await svc.pause_company(reason="Interrupt precheck")
        assert sched._loop_task is not None
        assert not sched._loop_task.done()
        await svc.resume_company()
        await asyncio.sleep(0.08)
        assert not sched._loop_task.done()
        await sched.stop()

        # 3. Real _StreamMeter SSE partial_proxy -> exact_proxy upgrade vs aborted partial_proxy!
        with db.write_tx() as tx:
            tx.execute(
                "INSERT INTO tasks (task_id, agent_id, mode, priority, depth, title, instructions, "
                "base_sha, status, created_at, updated_at) VALUES "
                "('tsk_sse', ?, 'standard', 1, 0, 'SSE', 'Go', ?, 'running', ?, ?)",
                (aid, base, now, now),
            )
            tx.execute(
                "INSERT INTO sessions (session_id, task_id, agent_id, harness, model, mode, "
                "status, started_at, cost_basis, log_path) VALUES "
                "('ses_sse_ok', 'tsk_sse', ?, 'codex', 'gpt-5.6-luna', 'standard', 'running', ?, "
                "'unknown_killed', '/tmp/s1.jsonl')",
                (aid, now),
            )
        aborted = False
        binding = ProxySessionBinding(
            "ses_sse_ok",
            "tsk_sse",
            aid,
            "openai",
            "gpt-5.6-luna",
            "sec_1",
            "https://api.openai.com",
        )
        meter = _StreamMeter(
            rate_cards=DEFAULT_MODEL_RATES,
            on_usage=sched.record_proxy_usage,
            is_active=lambda: True,
            is_aborted=lambda: aborted,
            mark_aborted=lambda: None,
            binding=binding,
            req_1h=False,
        )
        sse_blocks = (
            (
                'data: {"type":"response.completed","response":{"status":"completed",'
                '"usage":{"input_tokens":1000,"output_tokens":200}}}'
            ),
            "data: [DONE]",
        )
        for blk in sse_blocks:
            await meter.observe_sse_block(blk)
        with db.read_tx() as rtx:
            mid = rtx.fetchone("SELECT cost_basis FROM sessions WHERE session_id = 'ses_sse_ok'")
        assert mid is not None
        assert mid["cost_basis"] == "partial_proxy"
        await meter.finalize_sse()
        with db.read_tx() as rtx:
            fin = rtx.fetchone("SELECT cost_basis FROM sessions WHERE session_id = 'ses_sse_ok'")
        assert fin is not None
        assert fin["cost_basis"] == "exact_proxy"
    finally:
        gw.close()
        db.close()


async def _assert_shielded_clone_cancel(sched: Scheduler, monkeypatch: pytest.MonkeyPatch) -> None:
    import threading

    from sourdough.os import session_ops as sop_mod

    orig_prep = sop_mod.prepare_session_clone_sync
    in_prep = threading.Event()
    release_prep = threading.Event()
    created_clone: list[pathlib.Path] = []

    def _slow_prep(
        company: CompanyService,
        *,
        session_id: str,
        task_row: dict[str, object],
        mode: TaskMode,
    ) -> tuple[pathlib.Path, str]:
        in_prep.set()
        release_prep.wait(timeout=5.0)
        cdir, sha = orig_prep(company, session_id=session_id, task_row=task_row, mode=mode)
        created_clone.append(cdir)
        return cdir, sha

    monkeypatch.setattr(sop_mod, "prepare_session_clone_sync", _slow_prep)
    assert await sched.tick_dispatch() >= 1
    for _ in range(40):
        if in_prep.is_set():
            break
        await asyncio.sleep(0.02)
    assert in_prep.is_set()
    active_sids = sched.active_session_ids()
    cancel_t = asyncio.create_task(sched.cancel_all_sessions(reason="cancel"))
    await asyncio.sleep(0.05)
    release_prep.set()
    await cancel_t
    await sched.wait_idle()
    assert len(created_clone) == len(active_sids)
    assert all(not c.exists() for c in created_clone)


async def _assert_startup_recovery_preserves_resolved_decision_wip(
    svc: CompanyService,
    props: ProposalService,
    sched: Scheduler,
    *,
    agent_id: str,
    now: str,
) -> None:
    base = svc.git_ws.main_sha()
    with svc.db.write_tx() as tx:
        tx.execute(
            "INSERT INTO tasks (task_id, agent_id, mode, priority, depth, title, instructions, "
            "base_sha, status, created_at, updated_at) "
            "VALUES ('tsk_crash_dec', ?, 'standard', 1, 0, 'CrashDec', 'I', ?, 'running', ?, ?)",
            (agent_id, base, now, now),
        )
        tx.execute(
            "INSERT INTO sessions (session_id, task_id, agent_id, harness, model, mode, status, "
            "started_at, cost_basis, log_path) VALUES "
            "('ses_crash_dec', 'tsk_crash_dec', ?, 'scripted', 'm1', 'standard', 'running', ?, "
            "'unknown_killed', '/tmp/cd.jsonl')",
            (agent_id, now),
        )
    cdir = svc.git_ws.prepare_worker_clone("ses_crash_dec", mode="standard", ref_sha=base)
    (cdir / "src").mkdir(exist_ok=True)
    (cdir / "src" / "crash_wip.txt").write_text("survived crash after approval\n", encoding="utf-8")
    dec = props.request_decision(
        session_id="ses_crash_dec",
        task_id="tsk_crash_dec",
        agent_id=agent_id,
        title="Approve before crash",
        summary="Proceed?",
    )
    await props.resolve_proposal(
        proposal_id=str(dec["proposal_id"]),
        action="approve",
        expected_payload_sha256=str(dec["payload_sha256"]),
    )
    # Process crashes BEFORE session settles: recover_on_startup MUST checkpoint & adopt WIP!
    rec = await sched.recover_on_startup()
    assert rec["interrupted_sessions"] == 1
    assert not cdir.exists()
    with svc.db.read_tx() as rtx:
        trow = rtx.fetchone("SELECT status, base_sha FROM tasks WHERE task_id = 'tsk_crash_dec'")
    assert trow is not None
    assert trow["status"] == "queued"
    new_sha = str(trow["base_sha"])
    assert new_sha != base
    assert svc.git_ws.read_file_at_ref(new_sha, "src/crash_wip.txt") == (
        "survived crash after approval\n"
    )


async def test_scheduler_pause_order_multi_budget_clone_cancel_post_submit_and_decision_wip(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import pathlib as _pl

    clock = FixedClock(datetime(2026, 6, 15, 11, 0, 0, tzinfo=UTC))
    ids = Uuid7IdGenerator(clock)
    db = CompanyDatabase(tmp_path)
    gw = OutboundGateway(scrubber=SecretScrubber(), is_production=False, allow_dev_loopback=True)
    try:
        ws = GitWorkspace(tmp_path)
        vault = LocalAesGcmSecretStore(tmp_path)
        scrubber = SecretScrubber()
        svc = CompanyService(
            db=db, git_ws=ws, secret_store=vault, scrubber=scrubber, clock=clock, ids=ids
        )
        # Register an async pause hook BEFORE ProposalService/Scheduler to prove urgent sync revoke.
        tokens_revoked_before_async: list[bool] = []
        mcp_reg = _InMemoryMcpRegistry()
        llm_proxy = LlmBudgetProxy(secret_store=vault, scrubber=scrubber)

        async def _earlier_async_pause_hook() -> None:
            tokens_revoked_before_async.append(len(mcp_reg.active) == 0)
            await asyncio.sleep(0.02)

        svc.register_pause_hook(_earlier_async_pause_hook)
        sandbox = _LocalSubprocessSandbox()
        gate = MergeGate(company=svc, sandbox=sandbox)
        props = ProposalService(company=svc, merge_gate=gate, egress=gw)
        await svc.init_company(
            name="Regress Co",
            charter_md="# Regress Co\n",
            policy={
                "daily_budget_micros": 100_000,
                "monthly_budget_micros": 500_000,
                "max_concurrent_sessions": 4,
            },
        )
        ag1 = svc.create_agent(
            slug="a1", name="A1", harness="scripted", model="m1", writable_path_globs=("src/**",)
        )
        ag2 = svc.create_agent(
            slug="a2", name="A2", harness="scripted", model="m1", writable_path_globs=("src/**",)
        )
        a1_id, a2_id = str(ag1["agent_id"]), str(ag2["agent_id"])

        mode_box = ["decision_wip"]
        started_sids: list[str] = []
        both_started = asyncio.Event()
        second_saw_wip: list[bool] = []
        hold_ev = asyncio.Event()

        async def _handler(req: WorkerSessionRequest) -> WorkerSessionResult:
            started_sids.append(req.session_id)
            cdir = _pl.Path(req.clone_dir)
            if mode_box[0] == "decision_wip":
                if len(started_sids) == 1:
                    (cdir / "src").mkdir(exist_ok=True)
                    (cdir / "src" / "wip.txt").write_text(
                        "saved before decision\n", encoding="utf-8"
                    )
                    dec = props.request_decision(
                        session_id=req.session_id,
                        task_id=req.task_id,
                        agent_id=req.agent_id,
                        title="Approve WIP direction",
                        summary="Proceed?",
                    )
                    # Founder approves BEFORE worker exits -> task is already 'queued'!
                    await props.resolve_proposal(
                        proposal_id=str(dec["proposal_id"]),
                        action="approve",
                        expected_payload_sha256=str(dec["payload_sha256"]),
                    )
                    return WorkerSessionResult(exit_code=0, summary="waiting after decision")
                second_saw_wip.append((cdir / "src" / "wip.txt").is_file())
                (cdir / "src" / "done.txt").write_text("ok\n", encoding="utf-8")
                res = await gate.submit_from_worker(
                    session_id=req.session_id,
                    task_id=req.task_id,
                    clone_dir=cdir,
                    summary="finish wip",
                    expected_update_seq=1,
                )
                assert res.status == "merged"
                # 4. Post-submit proxy metering while session is still active!
                sched.record_proxy_usage(
                    req.session_id,
                    ProxyUsage(
                        input_tokens=500,
                        cached_input_tokens=0,
                        cache_creation_input_tokens=0,
                        output_tokens=100,
                        cost_micros=25_000,
                        cost_basis="exact_proxy",
                    ),
                )
                return WorkerSessionResult(exit_code=0, summary="done after post-submit call")
            if mode_box[0] == "multi_budget":
                if len(started_sids) >= 2:
                    both_started.set()
                await hold_ev.wait()
                return WorkerSessionResult(exit_code=0, summary="unblocked")
            await hold_ev.wait()
            return WorkerSessionResult(exit_code=0, summary="paused")

        worker = ScriptedWorker(_handler, scrubber=scrubber)
        sched = Scheduler(
            company=svc,
            merge_gate=gate,
            proposals=props,
            sandbox=sandbox,
            worker_factory=lambda _h: worker,
            mcp_registry=mcp_reg,
            mcp_url="http://127.0.0.1:9999/mcp",
            llm_proxy=llm_proxy,
            llm_proxy_base_url="http://127.0.0.1:9999",
        )
        # 5 + 4: Decision WIP preserved across early approval + post-submit proxy usage metered.
        now = now_utc_str(clock)
        with db.write_tx() as tx:
            tx.execute(
                "INSERT INTO tasks (task_id, agent_id, mode, priority, depth, title, instructions, "
                "status, created_at, updated_at) "
                "VALUES ('tsk_wip', ?, 'standard', 1, 0, 'WIP', 'Do', 'queued', ?, ?)",
                (a1_id, now, now),
            )
        assert await sched.tick_dispatch() == 1
        await sched.wait_idle()
        assert await sched.tick_dispatch() == 1
        await sched.wait_idle()
        assert second_saw_wip == [True]
        with db.read_tx() as rtx:
            s2 = rtx.fetchone(
                "SELECT cost_micros, cost_basis FROM sessions WHERE session_id = ?",
                (started_sids[1],),
            )
        assert s2 is not None
        assert s2["cost_micros"] == 25_000
        assert s2["cost_basis"] == "exact_proxy"

        # 2: Company budget exhaustion cancels BOTH concurrent active sessions across agents!
        mode_box[0] = "multi_budget"
        started_sids.clear()
        with db.write_tx() as tx:
            for tid, aid in (("tsk_b1", a1_id), ("tsk_b2", a2_id)):
                tx.execute(
                    "INSERT INTO tasks (task_id, agent_id, mode, priority, depth, title, "
                    "instructions, status, created_at, updated_at) "
                    "VALUES (?, ?, 'standard', 1, 0, 'B', 'Run', 'queued', ?, ?)",
                    (tid, aid, now, now),
                )
        assert await sched.tick_dispatch() == 2
        await asyncio.wait_for(both_started.wait(), timeout=5.0)
        assert len(sched.active_session_ids()) == 2
        sched.record_proxy_usage(
            started_sids[0],
            ProxyUsage(
                input_tokens=1000,
                cached_input_tokens=0,
                cache_creation_input_tokens=0,
                output_tokens=500,
                cost_micros=90_000,
                cost_basis="exact_proxy",
            ),
        )
        await sched.wait_idle()
        assert sched.active_session_ids() == ()
        assert mcp_reg.active == {}

        # 1: Synchronous token revocation runs BEFORE earlier-registered async pause hooks!
        svc.update_policy({"daily_budget_micros": 1_000_000, "monthly_budget_micros": 5_000_000})
        mode_box[0] = "pause_order"
        started_sids.clear()
        assert await sched.tick_dispatch() >= 1
        for _ in range(40):
            if mcp_reg.active:
                break
            await asyncio.sleep(0.02)
        assert len(mcp_reg.active) >= 1
        await svc.pause_company(reason="Urgent order check")
        assert tokens_revoked_before_async == [True]
        await svc.resume_company()

        # 3: Shielded clone preparation awaits thread and cleans up clone dir on mid-prep cancel.
        await _assert_shielded_clone_cancel(sched, monkeypatch)
        # 6: Startup crash recovery preserves WIP after an early-resolved decision proposal.
        await _assert_startup_recovery_preserves_resolved_decision_wip(
            svc, props, sched, agent_id=a1_id, now=now
        )
        await _assert_p0_scheduler_regressions(
            svc=svc,
            sched=sched,
            ws=ws,
            scrubber=scrubber,
            mcp_reg=mcp_reg,
            mode_box=mode_box,
            agent_id=a1_id,
            now=now,
            monkeypatch=monkeypatch,
        )
    finally:
        gw.close()
        db.close()


async def _assert_p0_scheduler_regressions(
    *,
    svc: CompanyService,
    sched: Scheduler,
    ws: GitWorkspace,
    scrubber: SecretScrubber,
    mcp_reg: _InMemoryMcpRegistry,
    mode_box: list[str],
    agent_id: str,
    now: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Guard idle zero-git dispatch, fail-closed coercers, scrubbed trigger errors, agent pause."""
    from sourdough.kernel.errors import InvariantError
    from sourdough.os.tasks import coerce_harness_kind, coerce_task_mode
    from sourdough.os.triggers import record_trigger_failure_tx

    with pytest.raises(InvariantError):
        coerce_task_mode("corrupted_mode")
    with pytest.raises(InvariantError):
        coerce_harness_kind("unknown_cli")

    with svc.db.write_tx() as tx:
        tx.execute("UPDATE tasks SET status = 'done' WHERE status = 'queued'")
    main_sha_calls = 0
    orig_main_sha = ws.main_sha

    def _counting_main_sha() -> str:
        nonlocal main_sha_calls
        main_sha_calls += 1
        return orig_main_sha()

    monkeypatch.setattr(ws, "main_sha", _counting_main_sha)
    assert await sched.tick_dispatch() == 0
    assert main_sha_calls == 0
    monkeypatch.setattr(ws, "main_sha", orig_main_sha)

    scrubber.register("super-secret-trigger-err-12345")
    tr_row = svc.create_trigger(
        agent_id=agent_id,
        kind="timer",
        schedule_expr="2026-06-16T10:00:00.000000Z",
        next_fire_at="2026-06-16T10:00:00.000000Z",
        task_template={"title": "T", "instructions": "I"},
    )
    with svc.db.write_tx() as tx:
        for _ in range(3):
            record_trigger_failure_tx(
                svc,
                tx,
                trigger_id=str(tr_row["trigger_id"]),
                reason="boom super-secret-trigger-err-12345",
                now=now,
            )
        f_row = tx.fetchone(
            "SELECT summary FROM findings WHERE dedup_key = ?",
            (f"trigger_circuit:{tr_row['trigger_id']}",),
        )
    assert f_row is not None
    assert "super-secret-trigger-err-12345" not in str(f_row["summary"])

    mode_box[0] = "pause_order"
    with svc.db.write_tx() as tx:
        tx.execute(
            "INSERT INTO tasks (task_id, agent_id, mode, priority, depth, title, "
            "instructions, status, created_at, updated_at) "
            "VALUES ('tsk_ag_pause', ?, 'standard', 1, 0, 'P', 'Run', 'queued', ?, ?)",
            (agent_id, now, now),
        )
    assert await sched.tick_dispatch() == 1
    for _ in range(40):
        if mcp_reg.active:
            break
        await asyncio.sleep(0.02)
    assert len(mcp_reg.active) == 1
    svc.update_agent(agent_id, status="paused")
    assert mcp_reg.active == {}
    await sched.wait_idle()
