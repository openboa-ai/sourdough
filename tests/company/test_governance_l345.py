"""Contract tests for identity trailers, review cost caps, and anti-bureaucracy governance."""

from __future__ import annotations

import json
import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Literal

import pytest

from sourdough.company.briefing import build_briefing
from sourdough.company.company import CompanyService
from sourdough.company.mcp_tools import McpToolServer
from sourdough.company.merge_gate import MergeGate
from sourdough.company.outbound import OutboundExecutor
from sourdough.company.proposals import ProposalService
from sourdough.company.scheduler import Scheduler
from sourdough.company.tasks import create_task, spawn_child_task
from sourdough.domain.clock import FixedClock, now_utc_str
from sourdough.domain.errors import ConflictError, ForbiddenError, NotFoundError, ValidationError
from sourdough.domain.ids import Uuid7IdGenerator
from sourdough.domain.types import WorkerSessionRequest, WorkerSessionResult
from sourdough.platform.db import CompanyDatabase
from sourdough.platform.egress import OutboundGateway
from sourdough.platform.git_cli import GitWorkspace
from sourdough.platform.secrets import LocalAesGcmSecretStore, SecretScrubber
from tests.sandbox_helpers import LocalSubprocessSandbox

if TYPE_CHECKING:
    import pathlib

_OBS: list[dict[str, str]] = [
    {"source": "src/critical/mod.py:1", "excerpt": "VAL = 42"},
]


async def _mcp_call(
    mcp: McpToolServer, token: str, *, method: str = "tools/call", params: dict[str, object] | None
) -> dict[str, object]:
    payload: dict[str, object] = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params is not None:
        payload["params"] = params
    status, body = await mcp.handle_jsonrpc(
        bearer_token=token, raw_body=json.dumps(payload).encode("utf-8")
    )
    assert status == 200
    assert body is not None
    return body


def _seed_running(
    db: CompanyDatabase, *, task_id: str, session_id: str, agent_id: str, mode: str, now: str
) -> None:
    with db.write_tx() as tx:
        tx.execute(
            "UPDATE tasks SET status = 'running', updated_at = ? WHERE task_id = ?", (now, task_id)
        )
        tx.execute(
            "INSERT INTO sessions (session_id, task_id, agent_id, harness, model, mode, "
            "status, started_at, cost_basis, log_path) VALUES (?, ?, ?, 'scripted', 'm', ?, "
            "'running', ?, 'unknown_killed', '/gov.jsonl')",
            (session_id, task_id, agent_id, mode, now),
        )


async def test_identity_trailers_cross_model_ranking_review_round_cap_and_calm_briefing(
    tmp_path: pathlib.Path,
) -> None:
    clock = FixedClock(datetime(2026, 6, 15, 18, 0, 0, tzinfo=UTC))
    now = now_utc_str(clock)
    db = CompanyDatabase(tmp_path)
    scrubber = SecretScrubber()
    egress = OutboundGateway(scrubber=scrubber, is_production=False)
    try:
        ws = GitWorkspace(tmp_path)
        svc = CompanyService(
            db=db,
            git_ws=ws,
            secret_store=LocalAesGcmSecretStore(tmp_path),
            scrubber=scrubber,
            clock=clock,
            ids=Uuid7IdGenerator(),
        )
        gate = MergeGate(company=svc, sandbox=LocalSubprocessSandbox())
        outbound = OutboundExecutor(company=svc, egress=egress)
        proposals = ProposalService(company=svc, merge_gate=gate, outbound=outbound)
        mcp = McpToolServer(company=svc, merge_gate=gate, proposals=proposals, outbound=outbound)
        await svc.init_company(
            name="Gov Co",
            charter_md="# Gov Co\n",
            policy={
                "require_non_author_review_paths": ["src/critical/**"],
                "max_review_rounds_per_task": 2,
                "max_children_per_task": 8,
            },
        )
        # Create author + 3 peers to prove deterministic ranking:
        # 1) distinct model beats same model
        # 2) dedicated least-privilege auditor (allowed_connectors=[]) beats connected peer
        author = svc.create_agent(
            slug="author",
            name="Author",
            harness="scripted",
            model="model-a",
            writable_path_globs=("**",),
        )
        same_model_peer = svc.create_agent(
            slug="peer-same",
            name="Same Model",
            harness="scripted",
            model="model-a",
            allowed_connectors=(),
        )
        diff_connected = svc.create_agent(
            slug="peer-diff-conn",
            name="Diff Connected",
            harness="scripted",
            model="model-b",
            allowed_connectors=None,
        )
        diff_auditor = svc.create_agent(
            slug="peer-auditor",
            name="Diff Auditor",
            harness="scripted",
            model="model-b",
            allowed_connectors=(),
        )
        author_id = str(author["agent_id"])
        auditor_id = str(diff_auditor["agent_id"])
        assert same_model_peer["agent_id"] != diff_connected["agent_id"]

        t1 = await create_task(
            svc,
            agent_id=author_id,
            agent_slug=None,
            mode="standard",
            target_sha=None,
            priority=2,
            title="Critical module",
            instructions="Write critical module",
        )
        t1_id = str(t1["task_id"])
        _seed_running(
            db, task_id=t1_id, session_id="ses_a1", agent_id=author_id, mode="standard", now=now
        )
        clone = ws.prepare_worker_clone("ses_a1", mode="standard", ref_sha=ws.main_sha())
        try:
            (clone / "src" / "critical").mkdir(parents=True, exist_ok=True)
            (clone / "src" / "critical" / "mod.py").write_text("VAL = 1\n", encoding="utf-8")
            r1 = await gate.submit_from_worker(
                session_id="ses_a1",
                task_id=t1_id,
                clone_dir=clone,
                summary="Draft v1",
                expected_update_seq=0,
            )
            assert r1.status == "review_requested"
            assert r1.review_task_id is not None
            assert r1.checked_sha is not None
            with db.read_tx() as tx:
                rev1 = tx.fetchone(
                    "SELECT agent_id FROM tasks WHERE task_id = ?", (r1.review_task_id,)
                )
            assert rev1 is not None
            # Cross-model + zero-connector auditor wins deterministic ranking!
            assert rev1["agent_id"] == auditor_id

            # Symmetric verbatim observations enforced on BOTH changes_requested and approved!
            for bad_outcome in ("changes_requested", "approved"):
                with pytest.raises(ValidationError) as exc_obs:
                    svc.record_finding(
                        severity="critical",
                        title="No evidence",
                        summary="Missing observations",
                        evidence={"reviewed_sha": r1.checked_sha, "outcome": bad_outcome},
                        task_id=r1.review_task_id,
                        agent_id=auditor_id,
                    )
                assert exc_obs.value.code == "missing_verification_evidence"

            # Record critical changes_requested with verbatim observation.
            f_crit = svc.record_finding(
                severity="critical",
                title="Need VAL=42",
                summary="VAL was 1 instead of 42",
                evidence={
                    "reviewed_sha": r1.checked_sha,
                    "outcome": "changes_requested",
                    "observations": [{"source": "src/critical/mod.py:1", "excerpt": "VAL = 1"}],
                },
                task_id=r1.review_task_id,
                agent_id=auditor_id,
            )
            f_crit_id = str(f_crit["finding_id"])

            # Finish review 1 and wake parent -> calm briefing MUST stay "working"!
            with db.write_tx() as tx:
                tx.execute(
                    "UPDATE tasks SET status = 'done', completed_at = ? WHERE task_id = ?",
                    (now, r1.review_task_id),
                )
                tx.execute("UPDATE tasks SET status = 'running' WHERE task_id = ?", (t1_id,))
            brief_working = build_briefing(db, clock)
            assert brief_working["presence"] == "working"
            totals_w = brief_working["totals"]
            assert isinstance(totals_w, dict)
            assert totals_w["open_critical_findings"] == 0

            # Once parent transitions to failed, open critical review finding wakes founder!
            with db.write_tx() as tx:
                tx.execute("UPDATE tasks SET status = 'failed' WHERE task_id = ?", (t1_id,))
            brief_failed = build_briefing(db, clock)
            assert brief_failed["presence"] == "waiting_on_you"
            totals_f = brief_failed["totals"]
            assert isinstance(totals_f, dict)
            assert totals_f["open_critical_findings"] == 1
            with db.write_tx() as tx:
                tx.execute("UPDATE tasks SET status = 'running' WHERE task_id = ?", (t1_id,))

            # Round 2: fix and resubmit -> 2nd review; approval auto-dismisses prior critique!
            (clone / "src" / "critical" / "mod.py").write_text("VAL = 42\n", encoding="utf-8")
            r2 = await gate.submit_from_worker(
                session_id="ses_a1",
                task_id=t1_id,
                clone_dir=clone,
                summary="Fix VAL=42",
                expected_update_seq=0,
            )
            assert r2.status == "review_requested"
            assert r2.review_task_id is not None
            assert r2.checked_sha is not None

            # supersedes_finding_id rejects missing IDs and links + dismisses prior finding.
            with pytest.raises(NotFoundError):
                svc.record_finding(
                    severity="info",
                    title="Bad supersede",
                    summary="No target",
                    supersedes_finding_id="fnd_missing",
                )
            f_ok = svc.record_finding(
                severity="info",
                title="Approved v2",
                summary="VAL=42 verified",
                evidence={
                    "reviewed_sha": r2.checked_sha,
                    "outcome": "approved",
                    "observations": _OBS,
                },
                task_id=r2.review_task_id,
                agent_id=auditor_id,
                supersedes_finding_id=f_crit_id,
            )
            f_ok_id = str(f_ok["finding_id"])
            assert f_ok["supersedes_finding_id"] == f_crit_id
            with db.read_tx() as tx:
                old_f = tx.fetchone(
                    "SELECT status FROM findings WHERE finding_id = ?", (f_crit_id,)
                )
            assert old_f is not None
            assert old_f["status"] == "dismissed"

            # Finish review 2, merge, and verify traceable Git trailers + merge_receipt_json!
            with db.write_tx() as tx:
                tx.execute(
                    "UPDATE tasks SET status = 'done', completed_at = ? WHERE task_id = ?",
                    (now, r2.review_task_id),
                )
                tx.execute("UPDATE tasks SET status = 'running' WHERE task_id = ?", (t1_id,))
            merged = await gate.submit_from_worker(
                session_id="ses_a1",
                task_id=t1_id,
                clone_dir=clone,
                summary="Land VAL=42",
                expected_update_seq=0,
            )
            assert merged.status == "merged"
            assert merged.merge_sha is not None
            msg = subprocess.check_output(
                [
                    "git",
                    "--git-dir",
                    str(ws.bare_dir),
                    "log",
                    "-1",
                    "--format=%B",
                    merged.merge_sha,
                ],
                text=True,
            )
            assert f"Sourdough-Task-Id: {t1_id}" in msg
            assert f"Sourdough-Agent-Id: {author_id}" in msg
            assert "Sourdough-Session-Id: ses_a1" in msg
            assert f"Sourdough-Reviewed-By: {auditor_id}:{f_ok_id}" in msg
            with db.read_tx() as tx:
                t_done = tx.fetchone(
                    "SELECT merge_receipt_json FROM tasks WHERE task_id = ?", (t1_id,)
                )
            assert t_done is not None
            receipt = json.loads(str(t_done["merge_receipt_json"]))
            assert receipt["agent_id"] == author_id
            assert receipt["session_id"] == "ses_a1"
            assert receipt["reviewed_by"] == [f"{auditor_id}:{f_ok_id}"]
        finally:
            shutil.rmtree(clone, ignore_errors=True)

        # max_review_rounds_per_task=1: 2nd unapproved submit escalates to 1 Proposal!
        svc.update_policy(
            {
                "require_non_author_review_paths": ["src/critical/**"],
                "max_review_rounds_per_task": 1,
                "max_children_per_task": 8,
            }
        )
        t2 = await create_task(
            svc,
            agent_id=author_id,
            agent_slug=None,
            mode="standard",
            target_sha=None,
            priority=2,
            title="Bounded rounds",
            instructions="Test cap",
        )
        t2_id = str(t2["task_id"])
        _seed_running(
            db, task_id=t2_id, session_id="ses_a2", agent_id=author_id, mode="standard", now=now
        )
        clone2 = ws.prepare_worker_clone("ses_a2", mode="standard", ref_sha=ws.main_sha())
        try:
            (clone2 / "src" / "critical" / "mod.py").write_text("VAL = 99\n", encoding="utf-8")
            s1 = await gate.submit_from_worker(
                session_id="ses_a2",
                task_id=t2_id,
                clone_dir=clone2,
                summary="Round 1",
                expected_update_seq=0,
            )
            assert s1.status == "review_requested"
            assert s1.review_task_id is not None
            with db.write_tx() as tx:
                tx.execute(
                    "UPDATE tasks SET status = 'done', completed_at = ? WHERE task_id = ?",
                    (now, s1.review_task_id),
                )
                tx.execute("UPDATE tasks SET status = 'running' WHERE task_id = ?", (t2_id,))
            (clone2 / "src" / "critical" / "mod.py").write_text("VAL = 100\n", encoding="utf-8")
            s2 = await gate.submit_from_worker(
                session_id="ses_a2",
                task_id=t2_id,
                clone_dir=clone2,
                summary="Round 2 hits cap",
                expected_update_seq=0,
            )
            assert s2.status == "proposal_opened"
            assert s2.proposal_id is not None
        finally:
            shutil.rmtree(clone2, ignore_errors=True)

        # Malformed reviewed_by trailer fails closed on GitWorkspace.merge_into_main.
        with pytest.raises(ValidationError) as exc_tr:
            ws.merge_into_main(
                checked_sha="a" * 40,
                expected_main_sha=ws.main_sha(),
                merge_id="mrg_1",
                task_id="tsk_1",
                summary="bad",
                reviewed_by=("invalid_no_colon",),
            )
        assert exc_tr.value.code == "invalid_trailer"

        # Review & blind_research forbid sourdough_request_decision in list and call.
        modes: tuple[tuple[Literal["review", "blind_research"], str, str], ...] = (
            ("review", "tsk_rm", "ses_rm"),
            ("blind_research", "tsk_bm", "ses_bm"),
        )
        for mode_name, tid, sid in modes:
            with db.write_tx() as tx:
                tx.execute(
                    "INSERT INTO tasks (task_id, agent_id, mode, priority, depth, title, "
                    "instructions, status, created_at, updated_at) VALUES (?, ?, ?, 2, 0, 'M', "
                    "'Do', 'running', ?, ?)",
                    (tid, auditor_id, mode_name, now, now),
                )
                tx.execute(
                    "INSERT INTO sessions (session_id, task_id, agent_id, harness, model, mode, "
                    "status, started_at, cost_basis, log_path) VALUES (?, ?, ?, 'scripted', 'm', "
                    "?, 'running', ?, 'unknown_killed', '/m.jsonl')",
                    (sid, tid, auditor_id, mode_name, now),
                )
            tok = mcp.issue_session_token(
                session_id=sid, task_id=tid, agent_id=auditor_id, mode=mode_name, clone_dir=tmp_path
            )
            listed = await _mcp_call(mcp, tok, method="tools/list", params=None)
            res_l = listed["result"]
            assert isinstance(res_l, dict)
            tools_l = res_l["tools"]
            assert isinstance(tools_l, list)
            tool_names = {t["name"] for t in tools_l if isinstance(t, dict)}
            assert "sourdough_request_decision" not in tool_names
            denied = await _mcp_call(
                mcp,
                tok,
                params={
                    "name": "sourdough_request_decision",
                    "arguments": {"title": "No", "summary": "Forbidden"},
                },
            )
            err_d = denied.get("error")
            assert isinstance(err_d, dict)
            assert err_d["code"] == -32003
    finally:
        await egress.aclose()
        db.close()


async def test_review_budget_cap_pauses_reviews_only_and_decision_dedup_cap(
    tmp_path: pathlib.Path,
) -> None:
    clock = FixedClock(datetime(2026, 6, 15, 19, 0, 0, tzinfo=UTC))
    now = now_utc_str(clock)
    db = CompanyDatabase(tmp_path)
    scrubber = SecretScrubber(("MixedCase-VaultVal-99",))
    egress = OutboundGateway(scrubber=scrubber, is_production=False)
    try:
        ws = GitWorkspace(tmp_path)
        svc = CompanyService(
            db=db,
            git_ws=ws,
            secret_store=LocalAesGcmSecretStore(tmp_path),
            scrubber=scrubber,
            clock=clock,
            ids=Uuid7IdGenerator(),
        )
        gate = MergeGate(company=svc, sandbox=LocalSubprocessSandbox())
        outbound = OutboundExecutor(company=svc, egress=egress)
        proposals = ProposalService(company=svc, merge_gate=gate, outbound=outbound)
        mcp = McpToolServer(company=svc, merge_gate=gate, proposals=proposals, outbound=outbound)
        # Daily budget = 1000 micros; review cap = 2500 bps (250 micros); decision cap = 1.
        await svc.init_company(
            name="Budget Cap Co",
            charter_md="# Budget Cap Co\n",
            policy={
                "daily_budget_micros": 1000,
                "monthly_budget_micros": 10_000,
                "review_budget_cap_bps": 2500,
                "max_pending_decision_proposals": 1,
                "max_concurrent_sessions": 2,
            },
        )
        b_id = str(
            svc.create_agent(
                slug="builder", name="B", harness="scripted", model="m", daily_budget_micros=1000
            )["agent_id"]
        )
        r_id = str(
            svc.create_agent(
                slug="reviewer", name="R", harness="scripted", model="m2", daily_budget_micros=1000
            )["agent_id"]
        )

        # 1. Decision proposal dedup_key + cap (leaving Hard Stops unblocked!).
        dt1 = await create_task(
            svc,
            agent_id=b_id,
            agent_slug=None,
            mode="standard",
            target_sha=None,
            priority=2,
            title="D1",
            instructions="D1",
        )
        dt2 = await create_task(
            svc,
            agent_id=b_id,
            agent_slug=None,
            mode="standard",
            target_sha=None,
            priority=2,
            title="D2",
            instructions="D2",
        )
        dt1_id, dt2_id = str(dt1["task_id"]), str(dt2["task_id"])
        _seed_running(
            db, task_id=dt1_id, session_id="ses_d1", agent_id=b_id, mode="standard", now=now
        )
        _seed_running(
            db, task_id=dt2_id, session_id="ses_d2", agent_id=b_id, mode="standard", now=now
        )
        with pytest.raises(ValidationError) as exc_s:
            proposals.request_decision(
                session_id="ses_d1",
                task_id=dt1_id,
                agent_id=b_id,
                title="Secret",
                summary="Nope",
                dedup_key="MixedCase-VaultVal-99",
            )
        assert exc_s.value.code == "secret_leak_detected"

        p1 = proposals.request_decision(
            session_id="ses_d1",
            task_id=dt1_id,
            agent_id=b_id,
            title="Choose tier",
            summary="A or B",
            dedup_key="Pricing-Tier",
        )
        assert p1["dedup_key"] == "pricing-tier"

        # Different task with same dedup_key gets ConflictError (stays running, zero deadlock!).
        with pytest.raises(ConflictError) as exc_dup:
            proposals.request_decision(
                session_id="ses_d2",
                task_id=dt2_id,
                agent_id=b_id,
                title="Choose tier again",
                summary="A or B",
                dedup_key="pricing-tier",
            )
        assert exc_dup.value.code == "decision_proposal_exists"

        # Different task with new key hits max_pending_decision_proposals=1 (stays running!).
        with pytest.raises(ConflictError) as exc_cap:
            proposals.request_decision(
                session_id="ses_d2",
                task_id=dt2_id,
                agent_id=b_id,
                title="Another decision",
                summary="C or D",
                dedup_key="other-key",
            )
        assert exc_cap.value.code == "decision_proposal_cap_reached"
        with db.read_tx() as tx:
            d2_row = tx.fetchone("SELECT status FROM tasks WHERE task_id = ?", (dt2_id,))
        assert d2_row is not None
        assert d2_row["status"] == "running"

        # Hard Stop gated_merge is NEVER blocked by max_pending_decision_proposals!
        clone_hs = ws.prepare_worker_clone("ses_d2", mode="standard", ref_sha=ws.main_sha())
        try:
            (clone_hs / "COMPANY.md").write_text("# Edited Charter\n", encoding="utf-8")
            hs_res = await gate.submit_from_worker(
                session_id="ses_d2",
                task_id=dt2_id,
                clone_dir=clone_hs,
                summary="Protected edit",
                expected_update_seq=0,
            )
            assert hs_res.status == "proposal_opened"
        finally:
            shutil.rmtree(clone_hs, ignore_errors=True)

        # Close seeded sessions from part 1 so concurrency slots are free for Scheduler part 2.
        with db.write_tx() as tx:
            tx.execute(
                "UPDATE sessions SET status = 'completed', finished_at = ? "
                "WHERE session_id IN ('ses_d1', 'ses_d2')",
                (now,),
            )

        # 2. Review daily budget cap: first review spends 250 micros -> hits 25% cap (250/250);
        # second review stays queued with 1 deduplicated warning Finding, while standard task runs!
        ran_tasks: list[str] = []

        class _CostWorker:
            async def run_session(self, req: WorkerSessionRequest) -> WorkerSessionResult:
                ran_tasks.append(req.task_id)
                if req.mode == "review":
                    svc.record_finding(
                        severity="info",
                        title="Reviewed",
                        summary="Verified",
                        evidence={
                            "reviewed_sha": ws.main_sha(),
                            "outcome": "approved",
                            "observations": _OBS,
                        },
                        task_id=req.task_id,
                        session_id=req.session_id,
                        agent_id=req.agent_id,
                    )
                    return WorkerSessionResult(0, "ok", 10, 0, 5, 250, "harness_reported")
                return WorkerSessionResult(0, "builder ran", 10, 0, 5, 50, "harness_reported")

            async def kill_session(self, session_id: str) -> None:
                _ = session_id

        worker = _CostWorker()
        sched = Scheduler(
            company=svc,
            merge_gate=gate,
            proposals=proposals,
            sandbox=LocalSubprocessSandbox(),
            worker_factory=lambda _h: worker,
            mcp_registry=mcp,
            mcp_url="http://127.0.0.1:1/mcp",
        )
        rev1 = await create_task(
            svc,
            agent_id=r_id,
            agent_slug=None,
            mode="review",
            target_sha=ws.main_sha(),
            priority=1,
            title="Review 1",
            instructions="Check",
        )
        rev2 = await create_task(
            svc,
            agent_id=r_id,
            agent_slug=None,
            mode="review",
            target_sha=ws.main_sha(),
            priority=2,
            title="Review 2",
            instructions="Check 2",
        )
        std_ok = await create_task(
            svc,
            agent_id=b_id,
            agent_slug=None,
            mode="standard",
            target_sha=None,
            priority=3,
            title="Builder still runs",
            instructions="Work",
        )
        rev1_id, rev2_id, std_ok_id = (
            str(rev1["task_id"]),
            str(rev2["task_id"]),
            str(std_ok["task_id"]),
        )
        # Limit concurrency to 1 temporarily so rev1 runs first and exhausts review_daily (250/250).
        svc.update_policy(
            {
                "daily_budget_micros": 1000,
                "monthly_budget_micros": 10_000,
                "review_budget_cap_bps": 2500,
                "max_pending_decision_proposals": 1,
                "max_concurrent_sessions": 1,
            }
        )
        await sched.tick_dispatch()
        await sched.wait_idle(timeout_seconds=5.0)
        assert rev1_id in ran_tasks

        # Next tick: rev2 MUST NOT launch (review_daily 250 >= 250), emits 1 warning Finding,
        # while std_ok (priority 3, standard) DOES launch normally!
        await sched.tick_dispatch()
        await sched.wait_idle(timeout_seconds=5.0)
        await sched.tick_dispatch()
        await sched.wait_idle(timeout_seconds=5.0)
        assert rev2_id not in ran_tasks
        assert std_ok_id in ran_tasks
        with db.read_tx() as tx:
            r2_row = tx.fetchone("SELECT status FROM tasks WHERE task_id = ?", (rev2_id,))
            warns, _ = tx.fetch_bounded(
                "SELECT severity, dedup_key FROM findings "
                "WHERE dedup_key LIKE 'review_budget_exhausted:%'",
                limit=10,
            )
        assert r2_row is not None
        assert r2_row["status"] == "queued"
        assert len(warns) == 1
        assert warns[0]["severity"] == "warning"

        # Briefing exposes review_daily_spent_micros & review_daily_limit_micros,
        # and transitions to waiting_on_you once only review_daily-stalled review work remains.
        b_snap = build_briefing(db, clock)
        budget = b_snap["budget"]
        assert isinstance(budget, dict)
        assert budget["review_daily_spent_micros"] == 250
        assert budget["review_daily_limit_micros"] == 250
        with db.write_tx() as tx:
            tx.execute("UPDATE tasks SET status = 'done' WHERE task_id != ?", (rev2_id,))
            tx.execute("UPDATE proposals SET status = 'rejected', resolved_at = ?", (now,))
        stalled_briefing = build_briefing(db, clock)
        assert stalled_briefing["presence"] == "waiting_on_you"
    finally:
        await egress.aclose()
        db.close()


@pytest.mark.asyncio
async def test_governance_security_boundaries_and_recovery_provenance(
    tmp_path: pathlib.Path,
) -> None:
    clock = FixedClock(datetime(2026, 6, 15, 20, 0, 0, tzinfo=UTC))
    now = now_utc_str(clock)
    db = CompanyDatabase(tmp_path)
    scrubber = SecretScrubber()
    egress = OutboundGateway(scrubber=scrubber, is_production=False)
    try:
        ws = GitWorkspace(tmp_path)
        svc = CompanyService(
            db=db,
            git_ws=ws,
            secret_store=LocalAesGcmSecretStore(tmp_path),
            scrubber=scrubber,
            clock=clock,
            ids=Uuid7IdGenerator(),
        )
        gate = MergeGate(company=svc, sandbox=LocalSubprocessSandbox())
        outbound = OutboundExecutor(company=svc, egress=egress)
        proposals = ProposalService(company=svc, merge_gate=gate, outbound=outbound)
        await svc.init_company(
            name="Security Bounds Co",
            charter_md="# Security Bounds Co\n",
            policy={
                "max_review_rounds_per_task": 1,
                "require_non_author_review_paths": ["src/critical/**"],
            },
        )
        a_id = str(svc.create_agent(slug="a", name="A", harness="scripted", model="m1")["agent_id"])
        b_id = str(svc.create_agent(slug="b", name="B", harness="scripted", model="m2")["agent_id"])
        c_id = str(svc.create_agent(slug="c", name="C", harness="scripted", model="m3")["agent_id"])
        parent = await create_task(
            svc,
            agent_id=a_id,
            agent_slug=None,
            mode="standard",
            target_sha=None,
            priority=2,
            title="Parent",
            instructions="Work",
        )
        parent_id = str(parent["task_id"])
        _seed_running(
            db, task_id=parent_id, session_id="ses_p", agent_id=a_id, mode="standard", now=now
        )

        # 1. Unhashable / malformed evidence.outcome raises ValidationError (never TypeError).
        with pytest.raises(ValidationError):
            svc.record_finding(
                severity="info",
                title="Bad outcome type",
                summary="List outcome",
                evidence={"outcome": ["approved"]},
                task_id=parent_id,
                agent_id=a_id,
            )
        with pytest.raises(ValidationError):
            svc.record_finding(
                severity="info",
                title="Whitespace outcome without obs",
                summary="Must normalize and validate observations",
                evidence={"outcome": " APPROVED "},
                task_id=parent_id,
                agent_id=a_id,
            )

        # 2. superseding another agent's, system, or founder-acknowledged finding is forbidden.
        sys_f = svc.record_finding(
            severity="critical", title="System alert", summary="Stay open", agent_id=None
        )
        b_f = svc.record_finding(
            severity="critical",
            title="B alert",
            summary="B owns this",
            task_id=parent_id,
            agent_id=b_id,
        )
        a_ack = svc.record_finding(
            severity="warning",
            title="A acked",
            summary="Founder acknowledged",
            task_id=parent_id,
            agent_id=a_id,
        )
        svc.update_finding_status(str(a_ack["finding_id"]), "acknowledged")
        for forbidden_target in (sys_f["finding_id"], b_f["finding_id"], a_ack["finding_id"]):
            with pytest.raises(ForbiddenError) as exc_f:
                svc.record_finding(
                    severity="info",
                    title="Attempt dismiss",
                    summary="No",
                    task_id=parent_id,
                    agent_id=a_id,
                    supersedes_finding_id=str(forbidden_target),
                )
            assert exc_f.value.code == "finding_supersede_forbidden"

        # 3. spawn_child_task(mode='review') enforces max_review_rounds_per_task = 1.
        base_sha = ws.main_sha()
        parent_row = dict(parent)
        r1 = await spawn_child_task(
            svc,
            parent_task_id=parent_id,
            caller_agent_id=a_id,
            agent_slug="b",
            priority=None,
            title="Rev 1",
            instructions="Audit",
            mode="review",
            target_sha=base_sha,
            verify_parent_tx=lambda _tx: parent_row,
        )
        r1_id = str(r1["task_id"])
        with pytest.raises(ConflictError) as exc_cap:
            await spawn_child_task(
                svc,
                parent_task_id=parent_id,
                caller_agent_id=a_id,
                agent_slug="c",
                priority=None,
                title="Rev 2",
                instructions="Bypass cap",
                mode="review",
                target_sha=base_sha,
                verify_parent_tx=lambda _tx: parent_row,
            )
        assert exc_cap.value.code == "max_review_rounds_exceeded"

        # 4. Review task omitting outcome still requires observations, and sibling / concurrent
        # same-SHA findings are NOT wiped by each other.
        with pytest.raises(ValidationError):
            svc.record_finding(
                severity="critical",
                title="No obs review",
                summary="Missing observations",
                task_id=r1_id,
                agent_id=b_id,
            )
        f_sib1 = svc.record_finding(
            severity="critical",
            title="Defect 1",
            summary="First defect",
            evidence={
                "reviewed_sha": base_sha,
                "outcome": "changes_requested",
                "observations": _OBS,
            },
            task_id=r1_id,
            agent_id=b_id,
        )
        f_sib2 = svc.record_finding(
            severity="warning",
            title="Defect 2",
            summary="Second defect in same review task",
            evidence={
                "reviewed_sha": base_sha,
                "outcome": "changes_requested",
                "observations": _OBS,
            },
            task_id=r1_id,
            agent_id=b_id,
        )
        with db.read_tx() as tx:
            s1 = tx.fetchone(
                "SELECT status FROM findings WHERE finding_id = ?", (f_sib1["finding_id"],)
            )
            s2 = tx.fetchone(
                "SELECT status FROM findings WHERE finding_id = ?", (f_sib2["finding_id"],)
            )
        assert s1 == {"status": "open"}
        assert s2 == {"status": "open"}

        # 5. ProposalService.request_decision enforces expected_mode='standard' + invalid_dedup_key.
        _seed_running(db, task_id=r1_id, session_id="ses_r1", agent_id=b_id, mode="review", now=now)
        with pytest.raises(ConflictError):
            proposals.request_decision(
                session_id="ses_r1",
                task_id=r1_id,
                agent_id=b_id,
                title="Review escalation",
                summary="Forbidden in review mode",
            )
        with pytest.raises(ValidationError) as exc_dk:
            proposals.request_decision(
                session_id="ses_p",
                task_id=parent_id,
                agent_id=a_id,
                title="Bad key",
                summary="Invalid",
                dedup_key="bad key with spaces!",
            )
        assert exc_dk.value.code == "invalid_dedup_key"

        # 6. Founder acknowledging stale approved finding cannot resurrect it over newer rejection.
        svc.update_policy(
            {
                "max_review_rounds_per_task": 4,
                "require_non_author_review_paths": ["src/critical/**"],
            }
        )
        with db.write_tx() as tx:
            tx.execute("UPDATE tasks SET status = 'running' WHERE task_id = ?", (parent_id,))
        r2 = await spawn_child_task(
            svc,
            parent_task_id=parent_id,
            caller_agent_id=a_id,
            agent_slug="c",
            priority=None,
            title="Rev C",
            instructions="Audit",
            mode="review",
            target_sha=base_sha,
            verify_parent_tx=lambda _tx: parent_row,
        )
        r2_id = str(r2["task_id"])
        f_app = svc.record_finding(
            severity="info",
            title="Initial approve",
            summary="Looks ok",
            evidence={"reviewed_sha": base_sha, "outcome": "approved", "observations": _OBS},
            task_id=r2_id,
            agent_id=c_id,
        )
        # Founder acknowledges f_app both before and after newer changes_requested.
        svc.update_finding_status(str(f_app["finding_id"]), "acknowledged")
        clock.advance(timedelta(seconds=5))
        svc.record_finding(
            severity="critical",
            title="Found defect",
            summary="Rejecting",
            evidence={
                "reviewed_sha": base_sha,
                "outcome": "changes_requested",
                "observations": _OBS,
            },
            task_id=r2_id,
            agent_id=c_id,
        )
        clock.advance(timedelta(seconds=5))
        svc.update_finding_status(str(f_app["finding_id"]), "acknowledged")
        with db.read_tx() as tx:
            assert gate._load_peer_approvals_tx(tx, parent_id, a_id, base_sha) == ()

        # 7. Crash recovery preserves Git trailer provenance in merge_receipt_json & audit_log.
        clone = ws.prepare_worker_clone("rec_prov", mode="standard", ref_sha=base_sha)
        try:
            (clone / "recovered.txt").write_text("ok\n", encoding="utf-8")
            checked = ws.stage_worker_snapshot(
                clone, task_id=parent_id, base_sha=base_sha, message="Recover"
            ).commit_sha
        finally:
            shutil.rmtree(clone, ignore_errors=True)
        merge_sha = ws.merge_into_main(
            checked_sha=checked,
            expected_main_sha=base_sha,
            merge_id="mrg_rec_1",
            task_id=parent_id,
            summary="Recover provenance",
            agent_id=a_id,
            session_id="ses_p",
            reviewed_by=(f"{b_id}:{f_sib1['finding_id']}",),
        )
        with db.write_tx() as tx:
            tx.execute(
                "UPDATE tasks SET status = 'running', pending_merge_id = 'mrg_rec_1', "
                "head_sha = ?, rollback_sha = NULL, merge_receipt_json = NULL WHERE task_id = ?",
                (checked, parent_id),
            )
        assert await gate.reconcile_pending_merges() >= 1
        with db.read_tx() as tx:
            t_rec = tx.fetchone(
                "SELECT merge_receipt_json FROM tasks WHERE task_id = ?", (parent_id,)
            )
            a_rec = tx.fetchone(
                "SELECT detail_json FROM audit_log WHERE event_type = 'task.merge_recovered' "
                "AND resource_id = ?",
                (parent_id,),
            )
        assert t_rec is not None
        assert a_rec is not None
        receipt = json.loads(str(t_rec["merge_receipt_json"]))
        audit_d = json.loads(str(a_rec["detail_json"]))
        assert receipt["merge_sha"] == merge_sha
        assert receipt["agent_id"] == a_id
        assert receipt["session_id"] == "ses_p"
        assert receipt["reviewed_by"] == [f"{b_id}:{f_sib1['finding_id']}"]
        assert audit_d["agent_id"] == a_id
        assert audit_d["session_id"] == "ses_p"
        assert audit_d["reviewed_by"] == [f"{b_id}:{f_sib1['finding_id']}"]

        # 8. Older sibling review finishing late must NOT dismiss a newer review's critique!
        with db.write_tx() as tx:
            tx.execute("UPDATE tasks SET status = 'running' WHERE task_id = ?", (parent_id,))
        clock.advance(timedelta(seconds=10))
        r_old = await spawn_child_task(
            svc,
            parent_task_id=parent_id,
            caller_agent_id=a_id,
            agent_slug="b",
            priority=None,
            title="Old review",
            instructions="Audit base",
            mode="review",
            target_sha=base_sha,
            verify_parent_tx=lambda _tx: parent_row,
        )
        clock.advance(timedelta(seconds=10))
        r_new = await spawn_child_task(
            svc,
            parent_task_id=parent_id,
            caller_agent_id=a_id,
            agent_slug="c",
            priority=None,
            title="New review",
            instructions="Audit checked",
            mode="review",
            target_sha=checked,
            verify_parent_tx=lambda _tx: parent_row,
        )
        f_new = svc.record_finding(
            severity="critical",
            title="Newer revision defect",
            summary="Must stay open",
            evidence={
                "reviewed_sha": checked,
                "outcome": "changes_requested",
                "observations": _OBS,
            },
            task_id=str(r_new["task_id"]),
            agent_id=c_id,
        )
        # Older review finishes late on base_sha; must NOT dismiss f_new on checked!
        svc.record_finding(
            severity="info",
            title="Late old approval",
            summary="Old sha ok",
            evidence={"reviewed_sha": base_sha, "outcome": "approved", "observations": _OBS},
            task_id=str(r_old["task_id"]),
            agent_id=b_id,
        )
        with db.read_tx() as tx:
            f_new_row = tx.fetchone(
                "SELECT status FROM findings WHERE finding_id = ?", (f_new["finding_id"],)
            )
        assert f_new_row == {"status": "open"}

        # 9. Upgraded v3 state (older open/acknowledged approval + newer rejection on S1) cannot
        # have its older approval resurrected when a newer review on S2 triggers stale cleanup!
        with db.write_tx() as tx:
            tx.execute("DELETE FROM findings WHERE task_id = ?", (str(r_old["task_id"]),))
            tx.execute(
                "UPDATE tasks SET status = 'done' WHERE task_id = ?", (str(r_old["task_id"]),)
            )
            ts_old_app = "2026-06-15T20:01:00.000000Z"
            ts_old_rej = "2026-06-15T20:02:00.000000Z"
            tx.execute(
                "INSERT INTO findings (finding_id, task_id, session_id, agent_id, "
                "supersedes_finding_id, dedup_key, severity, title, summary, evidence_json, "
                "status, created_at, updated_at) VALUES "
                "('fnd_v3_app_open', ?, NULL, ?, NULL, NULL, 'info', 'Legacy open app', 'ok', ?, "
                "'open', ?, ?), "
                "('fnd_v3_app_ack', ?, NULL, ?, NULL, NULL, 'info', 'Legacy ack app', 'ok', ?, "
                "'acknowledged', ?, ?), "
                "('fnd_v3_rej', ?, NULL, ?, NULL, NULL, 'critical', 'Legacy rej', 'bad', ?, "
                "'open', ?, ?)",
                (
                    str(r_old["task_id"]),
                    b_id,
                    json.dumps({"reviewed_sha": base_sha, "outcome": "approved"}),
                    ts_old_app,
                    ts_old_app,
                    str(r_old["task_id"]),
                    b_id,
                    json.dumps({"reviewed_sha": base_sha, "outcome": "approved"}),
                    ts_old_app,
                    ts_old_app,
                    str(r_old["task_id"]),
                    b_id,
                    json.dumps({"reviewed_sha": base_sha, "outcome": "changes_requested"}),
                    ts_old_rej,
                    ts_old_rej,
                ),
            )
        # Newer review on `checked` runs stale cleanup across prior terminal review `r_old`.
        svc.record_finding(
            severity="info",
            title="Newer SHA verdict",
            summary="Triggers prior-SHA cleanup",
            evidence={"reviewed_sha": checked, "outcome": "approved", "observations": _OBS},
            task_id=str(r_new["task_id"]),
            agent_id=c_id,
        )
        with db.read_tx() as tx:
            # Open legacy approval was retired AND acknowledged legacy approval stays unpromoted!
            open_app_row = tx.fetchone(
                "SELECT status FROM findings WHERE finding_id = 'fnd_v3_app_open'"
            )
            assert open_app_row == {"status": "dismissed"}
            assert gate._load_peer_approvals_tx(tx, parent_id, a_id, base_sha) == ()

        # 10. Updating an older deduplicated finding to `approved` (even at identical FixedClock
        # timestamp!) ranks above a later-created dismissed `changes_requested` finding, and
        # client-supplied verdict_seq spoofing is stripped server-side.
        f_d1 = svc.record_finding(
            severity="critical",
            title="Issue 1",
            summary="Needs fix",
            evidence={
                "reviewed_sha": checked,
                "outcome": "changes_requested",
                "observations": _OBS,
                "verdict_seq": 999999,
            },
            task_id=str(r_new["task_id"]),
            agent_id=c_id,
            dedup_key="rev-issue-1",
        )
        svc.record_finding(
            severity="warning",
            title="Issue 2",
            summary="Another defect",
            evidence={
                "reviewed_sha": checked,
                "outcome": "changes_requested",
                "observations": _OBS,
            },
            task_id=str(r_new["task_id"]),
            agent_id=c_id,
        )
        f_d1_upd = svc.record_finding(
            severity="info",
            title="Issue 1 resolved",
            summary="All fixed now",
            evidence={
                "reviewed_sha": checked,
                "outcome": "approved",
                "observations": _OBS,
            },
            task_id=str(r_new["task_id"]),
            agent_id=c_id,
            dedup_key="rev-issue-1",
        )
        assert f_d1_upd["finding_id"] == f_d1["finding_id"]
        upd_ev = json.loads(str(f_d1_upd["evidence_json"]))
        assert upd_ev["verdict_seq"] < 999999
        with db.read_tx() as tx:
            approvals_after = gate._load_peer_approvals_tx(tx, parent_id, a_id, checked)
        assert approvals_after == (f"{c_id}:{f_d1['finding_id']}",)

        # 11. Approval with omitted or mismatched reviewed_sha must NOT dismiss valid critiques.
        f_crit = svc.record_finding(
            severity="critical",
            title="Real defect on checked",
            summary="Must remain open when mismatched approval arrives",
            evidence={
                "reviewed_sha": checked,
                "outcome": "changes_requested",
                "observations": _OBS,
            },
            task_id=str(r_new["task_id"]),
            agent_id=c_id,
        )
        for bad_ev in (
            {"outcome": "approved", "observations": _OBS},
            {"reviewed_sha": "0" * 40, "outcome": "approved", "observations": _OBS},
        ):
            svc.record_finding(
                severity="info",
                title="Mismatched approval",
                summary="Wrong or omitted SHA",
                evidence=bad_ev,
                task_id=str(r_new["task_id"]),
                agent_id=c_id,
            )
        with db.read_tx() as tx:
            crit_row = tx.fetchone(
                "SELECT status FROM findings WHERE finding_id = ?", (f_crit["finding_id"],)
            )
        assert crit_row == {"status": "open"}
    finally:
        await egress.aclose()
        db.close()
