"""Real-substrate contract tests for L2 `company/merge_gate.py`."""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest

from sourdough.company.briefing import build_briefing
from sourdough.company.company import CompanyService
from sourdough.company.merge_gate import MergeGate
from sourdough.company.triggers import create_trigger
from sourdough.domain.clock import FixedClock, now_utc_str
from sourdough.domain.errors import (
    ConflictError,
    ForbiddenError,
    PausedError,
    ValidationError,
)
from sourdough.domain.ids import Uuid7IdGenerator
from sourdough.platform.db import CompanyDatabase
from sourdough.platform.git_cli import GitWorkspace
from sourdough.platform.secrets import LocalAesGcmSecretStore, SecretScrubber
from tests.sandbox_helpers import LocalSubprocessSandbox

if TYPE_CHECKING:
    import pathlib
    from collections.abc import Mapping, Sequence

    from sourdough.domain.types import SandboxCommandResult


from tests.sandbox_helpers import LocalSubprocessSandbox as _LocalSubprocessSandbox


def _seed_running_task_and_session(
    svc: CompanyService,
    *,
    agent_id: str,
    title: str,
    base_sha: str,
) -> tuple[str, str]:
    tid = svc.ids.new_id("task")
    sid = svc.ids.new_id("session")
    now = now_utc_str(svc.clock)
    with svc.db.write_tx() as tx:
        tx.execute(
            "INSERT INTO tasks (task_id, parent_task_id, agent_id, trigger_id, title, "
            "instructions, updates_json, latest_update_seq, mode, priority, depth, status, "
            "target_sha, base_sha, head_sha, created_at, updated_at) VALUES (?, NULL, ?, NULL, "
            "?, 'Do the work', '[]', 0, 'standard', 1, 0, 'running', NULL, ?, NULL, ?, ?)",
            (tid, agent_id, title, base_sha, now, now),
        )
        tx.execute(
            "INSERT INTO sessions (session_id, task_id, agent_id, harness, model, mode, status, "
            "submit_attempts, started_at, cost_basis, log_path) VALUES (?, ?, ?, 'scripted', "
            "'test-model', 'standard', 'running', 0, ?, 'harness_reported', 'logs/s.jsonl')",
            (sid, tid, agent_id, now),
        )
    return tid, sid


async def test_merge_gate_isolated_checks_proposals_peer_review_crash_and_undo(
    tmp_path: pathlib.Path,
) -> None:
    clock = FixedClock(datetime(2026, 6, 2, 10, 0, 0, tzinfo=UTC))
    ids = Uuid7IdGenerator()
    db = CompanyDatabase(tmp_path)
    try:
        git_ws = GitWorkspace(tmp_path)
        secret_store = LocalAesGcmSecretStore(tmp_path)
        secret_token = "prod-secret-" + "value-99887766"
        scrubber = SecretScrubber((secret_token,))
        svc = CompanyService(
            db=db,
            git_ws=git_ws,
            secret_store=secret_store,
            scrubber=scrubber,
            clock=clock,
            ids=ids,
        )
        checks = {
            "checks": [
                {
                    "name": "mutate_scratch",
                    "command": [
                        sys.executable,
                        "-c",
                        "open('scratch_poison.txt','w').write('poison')",
                    ],
                    "timeout_seconds": 15,
                },
                {
                    "name": "verify_isolated_and_value",
                    "command": [
                        sys.executable,
                        "-c",
                        (
                            "import os, sys; assert not os.path.exists('scratch_poison.txt'); "
                            "assert open('src/value.txt').read().strip() == 'OK'"
                        ),
                    ],
                    "timeout_seconds": 15,
                },
            ]
        }
        await svc.init_company(
            name="Studio",
            charter_md="# Studio Charter\n",
            checks_json=json.dumps(checks),
            policy={
                "require_non_author_review_paths": ["src/strategy/**"],
                "max_submit_attempts_per_session": 5,
            },
        )
        author = svc.create_agent(
            slug="author",
            name="Author",
            harness="scripted",
            model="test-model",
            writable_path_globs=("src/**", "COMPANY.md"),
        )
        reviewer = svc.create_agent(
            slug="reviewer", name="Reviewer", harness="scripted", model="test-model"
        )
        author_id = str(author["agent_id"])
        reviewer_id = str(reviewer["agent_id"])
        gate = MergeGate(company=svc, sandbox=_LocalSubprocessSandbox())

        # 1. Secret leak REJECTED -> Failing standing check REJECTED -> Fixed & MERGED!
        base = git_ws.main_sha()
        tid, sid = _seed_running_task_and_session(
            svc, agent_id=author_id, title="Deliver value", base_sha=base
        )
        clone = git_ws.prepare_worker_clone(sid, mode="standard", ref_sha=base)
        (clone / "src").mkdir(exist_ok=True)
        (clone / "src" / "value.txt").write_text(f"leaked {secret_token}\n", encoding="utf-8")
        leak_res = await gate.submit_from_worker(
            session_id=sid, task_id=tid, clone_dir=clone, summary="leak", expected_update_seq=0
        )
        assert leak_res.status == "rejected"
        assert leak_res.failed_checks[0]["name"] == "secret_leak_scan"

        # Binary file containing secret fails closed without UnicodeDecodeError crash!
        (clone / "src" / "bin.dat").write_bytes(b"\xff\xfe" + secret_token.encode("utf-8"))
        bin_leak = await gate.submit_from_worker(
            session_id=sid, task_id=tid, clone_dir=clone, summary="bin leak", expected_update_seq=0
        )
        assert bin_leak.status == "rejected"
        assert any(c["name"] == "secret_leak_scan" for c in bin_leak.failed_checks)
        (clone / "src" / "bin.dat").write_bytes(b"\x89PNG\r\n\x1a\n")

        # Fix secret, still fails standing check -> rejected with diagnostics to live worker.
        (clone / "src" / "value.txt").write_text("NOT_OK\n", encoding="utf-8")
        fail_res = await gate.submit_from_worker(
            session_id=sid, task_id=tid, clone_dir=clone, summary="try 2", expected_update_seq=0
        )
        assert fail_res.status == "rejected"
        assert fail_res.failed_checks[0]["name"] == "verify_isolated_and_value"

        # Mid-task steering forces stale_context until worker cites latest_update_seq.
        with db.write_tx() as tx:
            seq = svc.append_task_update(tx, task_id=tid, source="founder", text="Use OK value")
        assert seq == 1
        (clone / "src" / "value.txt").write_text("OK\n", encoding="utf-8")
        stale_res = await gate.submit_from_worker(
            session_id=sid, task_id=tid, clone_dir=clone, summary="try 3", expected_update_seq=0
        )
        assert stale_res.status == "stale_context"
        assert stale_res.latest_update_seq == 1
        assert len(stale_res.missed_updates) == 1

        # Resubmit with updated seq=1 -> both isolated checks pass -> merges into main!
        merged = await gate.submit_from_worker(
            session_id=sid, task_id=tid, clone_dir=clone, summary="final ok", expected_update_seq=1
        )
        assert merged.status == "merged"
        assert merged.merge_sha == git_ws.main_sha()
        assert git_ws.read_file_at_ref("main", "src/value.txt") == "OK\n"
        with db.read_tx() as tx:
            s_row = tx.fetchone(
                "SELECT status, finished_at FROM sessions WHERE session_id = ?", (sid,)
            )
        assert s_row is not None
        assert s_row["status"] == "completed"
        assert s_row["finished_at"] is not None

        # 2. Protected path triggers gated_merge Proposal; fulfillment merges cleanly!
        base2 = git_ws.main_sha()
        tid2, sid2 = _seed_running_task_and_session(
            svc, agent_id=author_id, title="Update charter", base_sha=base2
        )
        clone2 = git_ws.prepare_worker_clone(sid2, mode="standard", ref_sha=base2)
        (clone2 / "COMPANY.md").write_text("# Studio Charter v2\n", encoding="utf-8")
        prop_res = await gate.submit_from_worker(
            session_id=sid2,
            task_id=tid2,
            clone_dir=clone2,
            summary="charter v2",
            expected_update_seq=0,
        )
        assert prop_res.status == "proposal_opened"
        assert prop_res.proposal_id is not None
        assert prop_res.checked_sha is not None
        assert build_briefing(db, clock)["presence"] == "waiting_on_you"
        with pytest.raises(ConflictError):
            await gate.fulfill_approved_gated_merge(
                proposal_id=prop_res.proposal_id,
                task_id=tid2,
                checked_sha=prop_res.checked_sha,
                expected_update_seq=0,
                summary="charter v2",
            )
        with db.write_tx() as tx:
            tx.execute(
                "UPDATE proposals SET status = 'approved', fulfillment_status = 'pending', "
                "resolved_at = ? WHERE proposal_id = ?",
                (now_utc_str(clock), prop_res.proposal_id),
            )
        assert build_briefing(db, clock)["presence"] == "working"
        with pytest.raises(ConflictError):
            svc.update_agent(author_id, status="retired")
        fulfilled = await gate.fulfill_approved_gated_merge(
            proposal_id=prop_res.proposal_id,
            task_id=tid2,
            checked_sha=prop_res.checked_sha,
            expected_update_seq=0,
            summary="charter v2",
        )
        assert fulfilled.status == "merged"
        assert git_ws.read_file_at_ref("main", "COMPANY.md") == "# Studio Charter v2\n"

        # 3. Peer-review path spawns review task; dedup hijack blocked; peer Finding unblocks!
        base3 = git_ws.main_sha()
        tid3, sid3 = _seed_running_task_and_session(
            svc, agent_id=author_id, title="Add strategy", base_sha=base3
        )
        clone3 = git_ws.prepare_worker_clone(sid3, mode="standard", ref_sha=base3)
        (clone3 / "src" / "strategy").mkdir(parents=True, exist_ok=True)
        (clone3 / "src" / "strategy" / "alpha.py").write_text("ALPHA = 1\n", encoding="utf-8")
        rev_res = await gate.submit_from_worker(
            session_id=sid3, task_id=tid3, clone_dir=clone3, summary="alpha", expected_update_seq=0
        )
        assert rev_res.status == "review_requested"
        assert rev_res.review_task_id is not None
        assert rev_res.checked_sha is not None
        svc.record_finding(
            severity="info",
            title="Peer note",
            summary="In progress",
            evidence={
                "reviewed_sha": rev_res.checked_sha,
                "outcome": "changes_requested",
                "observations": [{"source": "src/strategy/alpha.py", "excerpt": "ALPHA = 1"}],
            },
            task_id=rev_res.review_task_id,
            agent_id=reviewer_id,
            dedup_key="peer-review-note",
        )
        with pytest.raises(ForbiddenError):
            svc.record_finding(
                severity="info",
                title="Hijack",
                summary="Forged",
                evidence={
                    "reviewed_sha": rev_res.checked_sha,
                    "outcome": "approved",
                    "observations": [{"source": "src/strategy/alpha.py", "excerpt": "ALPHA = 1"}],
                },
                task_id=tid3,
                agent_id=author_id,
                dedup_key="peer-review-note",
            )
        svc.record_finding(
            severity="info",
            title="Approved alpha",
            summary="Looks clean",
            evidence={
                "reviewed_sha": rev_res.checked_sha,
                "outcome": "approved",
                "observations": [{"source": "src/strategy/alpha.py", "excerpt": "ALPHA = 1"}],
            },
            task_id=rev_res.review_task_id,
            agent_id=reviewer_id,
            dedup_key="peer-review-note",
        )
        with db.write_tx() as tx:
            tx.execute(
                "UPDATE tasks SET status = 'done', completed_at = ? WHERE task_id = ?",
                (now_utc_str(clock), rev_res.review_task_id),
            )
            tx.execute("UPDATE tasks SET status = 'running' WHERE task_id = ?", (tid3,))
        peer_merged = await gate.submit_from_worker(
            session_id=sid3, task_id=tid3, clone_dir=clone3, summary="alpha", expected_update_seq=0
        )
        assert peer_merged.status == "merged"

        # 4. Crash between Phase B & C converges idempotently via reconcile_pending_merges!
        base4 = git_ws.main_sha()
        tid4, sid4 = _seed_running_task_and_session(
            svc, agent_id=author_id, title="Crash recovery", base_sha=base4
        )
        clone4 = git_ws.prepare_worker_clone(sid4, mode="standard", ref_sha=base4)
        (clone4 / "src" / "recovered.txt").write_text("ok\n", encoding="utf-8")
        snap4 = git_ws.stage_worker_snapshot(clone4, task_id=tid4, base_sha=base4, message="rec")
        crash_mid = ids.new_id("audit")
        with db.write_tx() as tx:
            tx.execute(
                "UPDATE tasks SET pending_merge_id = ?, head_sha = ? WHERE task_id = ?",
                (crash_mid, snap4.commit_sha, tid4),
            )
        real_merge_sha = git_ws.merge_into_main(
            checked_sha=snap4.commit_sha,
            expected_main_sha=base4,
            merge_id=crash_mid,
            task_id=tid4,
            summary="rec",
        )
        assert await gate.reconcile_pending_merges() == 1
        with db.read_tx() as tx:
            rec_row = tx.fetchone(
                "SELECT status, rollback_sha, pending_merge_id FROM tasks WHERE task_id = ?",
                (tid4,),
            )
        assert rec_row is not None
        assert rec_row["status"] == "done"
        assert rec_row["rollback_sha"] == real_merge_sha
        assert rec_row["pending_merge_id"] is None
        with db.read_tx() as tx:
            rec_sess = tx.fetchone(
                "SELECT status, finished_at FROM sessions WHERE session_id = ?", (sid4,)
            )
        assert rec_sess is not None
        assert rec_sess["status"] == "completed"
        assert rec_sess["finished_at"] is not None

        # 5. Idempotent 1-click [Undo] works even while Company is PAUSED (while submit fails)!
        await svc.pause_company(reason="Reviewing merges")
        with pytest.raises(PausedError):
            await gate.submit_from_worker(
                session_id=sid4,
                task_id=tid4,
                clone_dir=clone4,
                summary="blocked",
                expected_update_seq=0,
            )
        undo1 = await gate.undo_task_merge(task_id=tid4, reason="revert recovered")
        assert undo1["already_undone"] is False
        undo2 = await gate.undo_task_merge(task_id=tid4, reason="repeat")
        assert undo2["already_undone"] is True
        assert undo2["reverted_sha"] == undo1["reverted_sha"]

        # 6. Undo crash recovery: pre-landed Git revert recovers idempotently without 2nd revert.
        with db.write_tx() as tx:
            tx.execute(
                "UPDATE tasks SET reverted_sha = NULL, undone_at = NULL WHERE task_id = ?",
                (tid4,),
            )
        head_before = git_ws.main_sha()
        undo_rec = await gate.undo_task_merge(task_id=tid4, reason="retry after crash")
        assert undo_rec["reverted_sha"] == undo1["reverted_sha"]
        assert git_ws.main_sha() == head_before

        with pytest.raises(ValidationError):
            await svc.edit_protected_file(
                rel_path=".sourdough/checks.json", content="{bad json", message="broken"
            )
    finally:
        db.close()


async def test_merge_gate_live_policy_revalidation_and_conflict_base_advance(
    tmp_path: pathlib.Path,
) -> None:
    clock = FixedClock(datetime(2026, 6, 2, 12, 0, 0, tzinfo=UTC))
    ids = Uuid7IdGenerator()
    db = CompanyDatabase(tmp_path)
    try:
        git_ws = GitWorkspace(tmp_path)
        svc = CompanyService(
            db=db,
            git_ws=git_ws,
            secret_store=LocalAesGcmSecretStore(tmp_path),
            scrubber=SecretScrubber(),
            clock=clock,
            ids=ids,
        )
        checks = {
            "checks": [
                {"name": "ok", "command": [sys.executable, "-c", "pass"], "timeout_seconds": 10}
            ]
        }
        await svc.init_company(name="Reval", charter_md="# Reval\n", checks_json=json.dumps(checks))
        ag = svc.create_agent(
            slug="author",
            name="Author",
            harness="scripted",
            model="test-model",
            writable_path_globs=("src/**",),
        )
        aid = str(ag["agent_id"])

        class _TighteningSandbox(_LocalSubprocessSandbox):
            async def run_airgapped_command(
                self,
                *,
                work_dir: pathlib.Path,
                command: Sequence[str],
                timeout_seconds: int,
                env: Mapping[str, str] | None = None,
            ) -> SandboxCommandResult:
                svc.update_agent(aid, writable_path_globs=("docs/**",))
                return await super().run_airgapped_command(
                    work_dir=work_dir, command=command, timeout_seconds=timeout_seconds, env=env
                )

        gate = MergeGate(company=svc, sandbox=_TighteningSandbox())
        base = git_ws.main_sha()
        tid, sid = _seed_running_task_and_session(svc, agent_id=aid, title="Tighten", base_sha=base)
        clone = git_ws.prepare_worker_clone(sid, mode="standard", ref_sha=base)
        (clone / "src").mkdir(exist_ok=True)
        (clone / "src" / "a.txt").write_text("v1\n", encoding="utf-8")
        res = await gate.submit_from_worker(
            session_id=sid, task_id=tid, clone_dir=clone, summary="v1", expected_update_seq=0
        )
        assert res.status == "rejected"
        assert res.failed_checks[0]["name"] == "writable_path_globs"

        # Restore writable globs, trigger merge conflict, and verify tasks.base_sha advances.
        svc.update_agent(aid, writable_path_globs=("src/**",))
        plain_gate = MergeGate(company=svc, sandbox=_LocalSubprocessSandbox())
        await svc.edit_protected_file(rel_path="COMPANY.md", content="# Base\n", message="base")
        base_c = git_ws.main_sha()
        tid_c, sid_c = _seed_running_task_and_session(
            svc, agent_id=aid, title="Conflict", base_sha=base_c
        )
        clone_c = git_ws.prepare_worker_clone(sid_c, mode="standard", ref_sha=base_c)
        (clone_c / "src").mkdir(exist_ok=True)
        (clone_c / "src" / "c.txt").write_text("ours\n", encoding="utf-8")
        snap_other = git_ws.stage_worker_snapshot(
            clone_c, task_id="tsk_other", base_sha=base_c, message="other"
        )
        live_after = git_ws.merge_into_main(
            checked_sha=snap_other.commit_sha,
            expected_main_sha=base_c,
            merge_id="aud_other",
            task_id="tsk_other",
            summary="other",
        )
        (clone_c / "src" / "c.txt").write_text("theirs\n", encoding="utf-8")
        # Clear checks and add an unrelated concurrent main file; verify conflict requeues cleanly!
        await svc.edit_protected_file(
            rel_path=".sourdough/checks.json", content='{"checks":[]}', message="clear"
        )
        snap_unrel_dir = git_ws.prepare_worker_clone(
            "ses_unrel", mode="standard", ref_sha=git_ws.main_sha()
        )
        (snap_unrel_dir / "src").mkdir(exist_ok=True)
        (snap_unrel_dir / "src" / "keep_me.txt").write_text("concurrent main\n", encoding="utf-8")
        snap_u = git_ws.stage_worker_snapshot(
            snap_unrel_dir, task_id="tsk_u", base_sha=git_ws.main_sha(), message="keep"
        )
        live_after = git_ws.merge_into_main(
            checked_sha=snap_u.commit_sha,
            expected_main_sha=git_ws.main_sha(),
            merge_id="aud_u",
            task_id="tsk_u",
            summary="keep",
        )
        conf_res = await plain_gate.submit_from_worker(
            session_id=sid_c,
            task_id=tid_c,
            clone_dir=clone_c,
            summary="theirs",
            expected_update_seq=0,
        )
        assert conf_res.status == "rejected"
        assert conf_res.failed_checks[0]["name"] == "merge_conflict"
        with db.read_tx() as tx:
            c_row = tx.fetchone(
                "SELECT status, base_sha, head_sha FROM tasks WHERE task_id = ?", (tid_c,)
            )
            c_ses = tx.fetchone("SELECT status FROM sessions WHERE session_id = ?", (sid_c,))
        assert c_row is not None
        assert c_row["status"] == "queued"
        assert c_row["base_sha"] == live_after
        assert c_row["head_sha"] == conf_res.checked_sha
        assert c_ses is not None
        assert c_ses["status"] == "completed"
        # Stale clone retry is refused so concurrent main file src/keep_me.txt is never reverted!
        with pytest.raises(ConflictError):
            await plain_gate.submit_from_worker(
                session_id=sid_c,
                task_id=tid_c,
                clone_dir=clone_c,
                summary="stale retry",
                expected_update_seq=1,
            )
        assert git_ws.read_file_at_ref("main", "src/keep_me.txt") == "concurrent main\n"

        # 2. Unrecovered pending_merge_id rejects further submission with merge_in_flight.
        tid_p, sid_p = _seed_running_task_and_session(
            svc, agent_id=aid, title="InFlight", base_sha=live_after
        )
        with db.write_tx() as tx:
            tx.execute(
                "UPDATE tasks SET pending_merge_id = 'aud_inflight' WHERE task_id = ?", (tid_p,)
            )
        with pytest.raises(ConflictError) as inflight_exc:
            await plain_gate.submit_from_worker(
                session_id=sid_p,
                task_id=tid_p,
                clone_dir=clone_c,
                summary="dup",
                expected_update_seq=0,
            )
        assert inflight_exc.value.code == "merge_in_flight"

        # 3. Independently valid .sourdough/checks.json edits merging into duplicate names fail!
        base_chk_json = (
            json.dumps(
                {
                    "checks": [
                        {
                            "name": "c1",
                            "command": [sys.executable, "-c", "pass"],
                            "timeout_seconds": 5,
                        },
                        {
                            "name": "mid",
                            "command": [sys.executable, "-c", "pass"],
                            "timeout_seconds": 5,
                        },
                        {
                            "name": "c2",
                            "command": [sys.executable, "-c", "pass"],
                            "timeout_seconds": 5,
                        },
                    ]
                },
                indent=2,
            )
            + "\n"
        )
        await svc.edit_protected_file(
            rel_path=".sourdough/checks.json", content=base_chk_json, message="two checks"
        )
        chk_base = git_ws.main_sha()
        svc.update_agent(aid, writable_path_globs=("src/**", ".sourdough/checks.json"))
        tid_k, sid_k = _seed_running_task_and_session(
            svc, agent_id=aid, title="Rename c2", base_sha=chk_base
        )
        clone_k = git_ws.prepare_worker_clone(sid_k, mode="standard", ref_sha=chk_base)
        (clone_k / ".sourdough" / "checks.json").write_text(
            base_chk_json.replace('"c2"', '"dup_name"'), encoding="utf-8"
        )
        prop_k = await plain_gate.submit_from_worker(
            session_id=sid_k,
            task_id=tid_k,
            clone_dir=clone_k,
            summary="rename c2",
            expected_update_seq=0,
        )
        assert prop_k.status == "proposal_opened"
        assert prop_k.proposal_id is not None
        assert prop_k.checked_sha is not None
        # Concurrently on main, rename c1 -> dup_name (clean line-level merge -> duplicate names!).
        await svc.edit_protected_file(
            rel_path=".sourdough/checks.json",
            content=base_chk_json.replace('"c1"', '"dup_name"'),
            message="rename c1",
        )
        main_before_dup = git_ws.main_sha()
        with db.write_tx() as tx:
            tx.execute(
                "UPDATE proposals SET status = 'approved', fulfillment_status = 'pending', "
                "resolved_at = ? WHERE proposal_id = ?",
                (now_utc_str(clock), prop_k.proposal_id),
            )
        dup_res = await plain_gate.fulfill_approved_gated_merge(
            proposal_id=prop_k.proposal_id,
            task_id=tid_k,
            checked_sha=prop_k.checked_sha,
            expected_update_seq=0,
            summary="rename c2",
        )
        assert dup_res.status == "rejected"
        assert dup_res.failed_checks[0]["name"] == "invalid_checks_config"
        assert git_ws.main_sha() == main_before_dup
    finally:
        db.close()


async def test_approved_gated_merge_notifies_parent_resets_trigger_and_emits_proposal_created(
    tmp_path: pathlib.Path,
) -> None:
    clock = FixedClock(datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC))
    events: list[tuple[str, dict[str, object]]] = []
    db = CompanyDatabase(tmp_path)
    try:
        git_ws = GitWorkspace(tmp_path)
        store = LocalAesGcmSecretStore(tmp_path)
        scrubber = SecretScrubber()
        svc = CompanyService(
            db=db,
            git_ws=git_ws,
            secret_store=store,
            scrubber=scrubber,
            clock=clock,
            ids=Uuid7IdGenerator(),
            on_event=lambda et, payload: events.append((et, payload)),
        )
        await svc.init_company(name="GatedNotifyCo", charter_md="# Charter\n")
        ag = svc.create_agent(
            slug="lead",
            name="Lead",
            harness="scripted",
            model="test-model",
            writable_path_globs=("COMPANY.md",),
        )
        aid = str(ag["agent_id"])
        trig = create_trigger(
            svc,
            agent_id=aid,
            kind="timer",
            schedule_expr="2026-06-02T12:00:00.000000Z",
            task_template={"title": "Trg", "instructions": "Run"},
            next_fire_at="2026-06-02T12:00:00.000000Z",
        )
        trg_id = str(trig["trigger_id"])
        base = git_ws.main_sha()
        now = now_utc_str(clock)
        with db.write_tx() as tx:
            tx.execute(
                "UPDATE triggers SET consecutive_failures = 2 WHERE trigger_id = ?", (trg_id,)
            )
            tx.execute(
                "INSERT INTO tasks (task_id, agent_id, mode, priority, depth, title, "
                "instructions, status, base_sha, created_at, updated_at) "
                "VALUES ('tsk_parent', ?, 'standard', 2, 0, 'Parent', 'Wait', "
                "'waiting_children', ?, ?, ?)",
                (aid, base, now, now),
            )
            tx.execute(
                "INSERT INTO tasks (task_id, parent_task_id, agent_id, trigger_id, mode, "
                "priority, depth, title, instructions, status, base_sha, created_at, updated_at) "
                "VALUES ('tsk_child', 'tsk_parent', ?, ?, 'standard', 2, 1, 'Child', 'Edit', "
                "'running', ?, ?, ?)",
                (aid, trg_id, base, now, now),
            )
            tx.execute(
                "INSERT INTO sessions (session_id, task_id, agent_id, harness, model, mode, "
                "status, started_at, cost_basis, log_path) "
                "VALUES ('ses_child', 'tsk_child', ?, 'scripted', 'test-model', 'standard', "
                "'running', ?, 'unknown_killed', 'logs/ses_child.jsonl')",
                (aid, now),
            )
        gate = MergeGate(company=svc, sandbox=LocalSubprocessSandbox())
        clone = git_ws.prepare_worker_clone("ses_child", mode="standard", ref_sha=base)
        (clone / "COMPANY.md").write_text("# Updated Charter\n", encoding="utf-8")
        res = await gate.submit_from_worker(
            session_id="ses_child",
            task_id="tsk_child",
            clone_dir=clone,
            summary="update charter",
            expected_update_seq=0,
        )
        assert res.status == "proposal_opened"
        assert res.proposal_id is not None
        assert res.checked_sha is not None
        assert any(et == "proposal.created" for et, _ in events)
        assert not any(et == "proposal.opened" for et, _ in events)
        with db.write_tx() as tx:
            tx.execute(
                "UPDATE proposals SET status = 'approved', fulfillment_status = 'pending', "
                "resolved_at = ? WHERE proposal_id = ?",
                (now, res.proposal_id),
            )
        done = await gate.fulfill_approved_gated_merge(
            proposal_id=res.proposal_id,
            task_id="tsk_child",
            checked_sha=res.checked_sha,
            expected_update_seq=0,
            summary="update charter",
        )
        assert done.status == "merged"
        assert any(et == "task.woken" and p.get("task_id") == "tsk_parent" for et, p in events)
        with db.read_tx() as tx:
            parent = tx.fetchone(
                "SELECT status, latest_update_seq, updates_json FROM tasks WHERE task_id = ?",
                ("tsk_parent",),
            )
            trg_row = tx.fetchone(
                "SELECT consecutive_failures FROM triggers WHERE trigger_id = ?", (trg_id,)
            )
        assert parent is not None
        assert parent["status"] == "queued"
        assert int(str(parent["latest_update_seq"])) == 1
        assert "merged" in str(parent["updates_json"])
        assert trg_row is not None
        assert int(str(trg_row["consecutive_failures"])) == 0
    finally:
        db.close()
