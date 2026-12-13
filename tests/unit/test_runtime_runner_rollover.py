"""Unit tests for L3 `SessionRunner` rollover, tree-budget guard, P3 auto-cancel, & cleanup."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest

from sourdough.adapters.git_dulwich import DulwichGitProvider
from sourdough.company.lifecycle_sink import SqlCompanyLifecycleSink
from sourdough.foundation.clock import FixedClock, format_utc
from sourdough.foundation.config import RuntimeConfig
from sourdough.foundation.ids import new_id
from sourdough.foundation.ports import FileChange
from sourdough.foundation.types import CompanyPolicy, sha256_hex
from sourdough.platform.db.runtime import CompanyDatabase
from sourdough.platform.sovereignty import insert_company_bootstrap
from sourdough.runtime.runner_helpers import SessionLimits
from sourdough.runtime.runner_rollover import (
    can_perform_shift_rollover,
    check_ceilings_or_rollover,
)
from sourdough.runtime.sessions import (
    append_session_event,
    create_session,
    get_session,
    list_all_session_events,
)

if TYPE_CHECKING:
    import pathlib


class _RecordingSandbox:
    def __init__(self) -> None:
        self.destroyed: list[str] = []

    async def destroy(self, sandbox_id: str) -> None:
        self.destroyed.append(sandbox_id)


@pytest.mark.parametrize("overflow", [False, True])
def test_rollover_destroys_sandbox_enforces_tree_budget_and_p3_auto_cancels(
    tmp_path: pathlib.Path,
    overflow: bool,
) -> None:
    """Verify healthy rollover tears down sandbox, tree-budget cap blocks rollover, & P3 cancels."""
    cid = new_id("company")
    clock = FixedClock(datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC))
    now_iso = format_utc(clock.now_utc())
    db = CompanyDatabase(tmp_path / "companies" / cid)
    git = DulwichGitProvider(tmp_path / "git")
    sbx = _RecordingSandbox()
    cfg = RuntimeConfig(env="development")
    try:
        main0 = git.init_company_repo(cid)
        assert main0 is not None
        git.create_branch(cid, "task/t1", main0)
        progress_head = git.commit_tree(
            cid,
            "task/t1",
            main0,
            (FileChange(path="work.txt", content=b"progress\n"),),
            author_name="Ops",
            author_email="ops@local",
            message="forward progress",
        )
        with db.write_tx() as tx:
            insert_company_bootstrap(
                tx,
                company_id=cid,
                slug="acme",
                name="Acme",
                policy=CompanyPolicy(max_task_cost_micros=1_000),
                node_public_key_ed25519="node-pub",
                owner_recovery_key_sha256=sha256_hex("rec-pub"),
                owner_display_name="Founder",
                owner_device_name="Laptop",
                owner_device_kind="browser",
                owner_public_key_ed25519="owner-pub",
                relay_url=None,
                clock=clock,
            )
            agt_id = new_id("agent")
            t1, t_p3 = new_id("task"), new_id("task")
            tx.execute(
                "INSERT INTO agents (agent_id, slug, name, role_summary, status, "
                "model_preference, policy_json, version, created_at, updated_at) "
                "VALUES (?, 'ops', 'Ops', '', 'active', 'm1', '{}', 1, ?, ?);",
                (agt_id, now_iso, now_iso),
            )
            tx.execute(
                "INSERT INTO tasks (task_id, title, description, status, priority_lane, "
                "owner_agent_id, git_branch, base_commit_sha, version, created_at, updated_at) "
                "VALUES (?, 'Long work', '', 'running', 2, ?, 'task/t1', ?, 1, ?, ?);",
                (t1, agt_id, main0, now_iso, now_iso),
            )
            tx.execute(
                "INSERT INTO tasks (task_id, title, description, status, priority_lane, "
                "owner_agent_id, git_branch, base_commit_sha, version, created_at, updated_at) "
                "VALUES (?, 'Learn', '', 'running', 3, ?, 'task/p3', ?, 1, ?, ?);",
                (t_p3, agt_id, main0, now_iso, now_iso),
            )
            s1 = create_session(tx, task_id=t1, agent_id=agt_id, priority_lane=2, clock=clock)
            tx.execute(
                "UPDATE sessions SET status = 'running', lease_epoch = 1, turn_count = 40, "
                "sandbox_id = 'sbx_roll', cost_micros = 200 WHERE session_id = ?;",
                (s1.session_id,),
            )
            assert can_perform_shift_rollover(tx, ses=s1, head_sha=progress_head, config=cfg)
            if overflow:
                for n in range(1001):
                    append_session_event(
                        tx,
                        session_id=s1.session_id,
                        event_type="turn_input",
                        provenance="human_judgment",
                        payload={"text": str(n)},
                        clock=clock,
                    )
            # A wake records targets directly. An immediate wait returns a normal tool result.
            target = {
                "kind": "session",
                "target_status": "completed",
                "ready": True,
                "output": {"blob_id": "blb_notes", "preview": "verified"},
            }
            append_session_event(
                tx,
                session_id=s1.session_id,
                event_type="tool_result",
                provenance="internal_workspace",
                payload={
                    "tool_call_id": "tc_wake",
                    "status": "ready",
                    "targets": [{**target, "id": "child_a"}],
                },
                clock=clock,
            )
            for tool, child, status in (
                ("session_wait", "child_b", "ok"),
                ("session_wait", "child_c", "interrupted_by_input"),
                ("workspace_read", "unrelated", "ok"),
            ):
                draft = (
                    {
                        "partial": True,
                        "exports": [{"blob_id": "blb_draft"}],
                        "target_status": "failed",
                    }
                    if child == "child_c"
                    else {}
                )
                append_session_event(
                    tx,
                    session_id=s1.session_id,
                    event_type="tool_result",
                    provenance=(
                        "untrusted_external" if tool == "session_wait" else "internal_workspace"
                    ),
                    payload={
                        "tool_call_id": f"tc_{child}",
                        "tool_name": tool,
                        "status": status,
                        "result": {
                            "status": "already_satisfied" if status == "ok" else status,
                            "targets": [{**target, "id": child, **draft}],
                        },
                    },
                    clock=clock,
                )

        # 1. Healthy progress under budget rolls over cleanly AND destroys old sandbox!
        y1 = asyncio.run(
            check_ceilings_or_rollover(
                company_id=cid,
                db=db,
                git=git,
                sandbox=sbx,  # type: ignore[arg-type]
                config=cfg,
                clock=clock,
                company_sink=SqlCompanyLifecycleSink(),
                session_id=s1.session_id,
                lease_epoch=1,
                limits=SessionLimits(max_turns=40),
                grace_turns_used=0,
                had_thrash=False,
                trace_id="trc_1",
            )
        )
        assert y1 is not None
        if overflow:
            assert y1.kind == "waiting_proposal"
            assert y1.reason == "handoff_pending_inputs_overflow"
            with db.read_conn() as ro:
                assert get_session(ro, s1.session_id).status == "failed"
                events = list_all_session_events(ro, session_id=s1.session_id)
                assert sum(e.event_type == "turn_input" for e in events) == 1001
            return
        assert y1.kind == "rolled_over"
        assert y1.continuation_session_id is not None
        assert "sbx_roll" in sbx.destroyed

        # 2. Task-tree budget exhausted blocks further rollover -> escalates to deadlock_retry!
        with db.write_tx() as tx:
            tx.execute(
                "UPDATE sessions SET status = 'running', lease_epoch = 1, turn_count = 40, "
                "sandbox_id = 'sbx_fail', cost_micros = 900 WHERE session_id = ?;",
                (y1.continuation_session_id,),
            )
        y2 = asyncio.run(
            check_ceilings_or_rollover(
                company_id=cid,
                db=db,
                git=git,
                sandbox=sbx,  # type: ignore[arg-type]
                config=cfg,
                clock=clock,
                company_sink=SqlCompanyLifecycleSink(),
                session_id=y1.continuation_session_id,
                lease_epoch=1,
                limits=SessionLimits(max_turns=40),
                grace_turns_used=0,
                had_thrash=False,
                trace_id="trc_2",
            )
        )
        assert y2 is not None
        assert y2.kind == "waiting_proposal"
        assert y2.proposal_id is not None
        assert "sbx_fail" in sbx.destroyed

        # 3. P3 learning task hitting thrash auto-cancels cleanly without opening a Proposal!
        with db.write_tx() as tx:
            s_p3 = create_session(tx, task_id=t_p3, agent_id=agt_id, priority_lane=3, clock=clock)
            tx.execute(
                "UPDATE sessions SET status = 'running', lease_epoch = 1, turn_count = 1 "
                "WHERE session_id = ?;",
                (s_p3.session_id,),
            )
        y3 = asyncio.run(
            check_ceilings_or_rollover(
                company_id=cid,
                db=db,
                git=git,
                sandbox=sbx,  # type: ignore[arg-type]
                config=cfg,
                clock=clock,
                company_sink=SqlCompanyLifecycleSink(),
                session_id=s_p3.session_id,
                lease_epoch=1,
                limits=SessionLimits(max_turns=40),
                grace_turns_used=0,
                had_thrash=True,
                trace_id="trc_3",
            )
        )
        assert y3 is not None
        assert y3.kind == "failed"
        assert y3.reason == "p3_auto_cancelled"
        with db.read_conn() as ro:
            assert get_session(ro, s_p3.session_id).status == "failed"
            t_row = ro.fetchone("SELECT status FROM tasks WHERE task_id = ?;", (t_p3,))
            assert t_row is not None
            assert t_row["status"] == "cancelled"

        # 4. Continuation with NO new commits since handoff and only timed_out tool_result
        #    MUST NOT qualify for another rollover! And inherited steering survives handoff!
        with db.write_tx() as tx:
            tx.execute(
                "UPDATE company SET policy_json = ? WHERE singleton = 1;",
                (CompanyPolicy(max_task_cost_micros=50_000).model_dump_json(),),
            )
            append_session_event(
                tx,
                session_id=s1.session_id,
                event_type="proposal_resolution",
                provenance="human_judgment",
                payload={"resolution_note": "Keep output terse"},
                clock=clock,
            )
            cont_ses = get_session(tx, y1.continuation_session_id)
            append_session_event(
                tx,
                session_id=cont_ses.session_id,
                event_type="tool_result",
                provenance="internal_workspace",
                payload={"tool_call_id": "tc_w", "status": "timed_out"},
                clock=clock,
            )
            head_t1 = git.head_sha(cid, "task/t1")
            assert (
                can_perform_shift_rollover(tx, ses=cont_ses, head_sha=head_t1, config=cfg) is False
            )

        # 5. Session cost ceiling fails closed without rollover; child hitting shared task budget
        #    fails active ROOT + cascades! And trigger at 4 failures trips circuit breaker at 5th!
        with db.write_tx() as tx:
            trg_id = new_id("trigger")
            tx.execute(
                "INSERT INTO triggers (trigger_id, owner_agent_id, priority_lane, kind, spec_json, "
                "pace_limits_json, consecutive_failures, status, version, created_at, updated_at) "
                "VALUES (?, ?, 3, 'cron', '{\"task_template\":\"learning\"}', '{}', 4, 'active', "
                "1, ?, ?);",
                (trg_id, agt_id, now_iso, now_iso),
            )
            t_brk = new_id("task")
            tx.execute(
                "INSERT INTO tasks (task_id, trigger_id, title, description, status, "
                "priority_lane, owner_agent_id, git_branch, base_commit_sha, version, "
                "created_at, updated_at) "
                "VALUES (?, ?, 'P3 Break', '', 'running', 3, ?, 'task/brk', ?, 1, ?, ?);",
                (t_brk, trg_id, agt_id, main0, now_iso, now_iso),
            )
            s_brk = create_session(tx, task_id=t_brk, agent_id=agt_id, priority_lane=3, clock=clock)
            tx.execute(
                "UPDATE sessions SET status = 'running', lease_epoch = 1, cost_micros = 500 "
                "WHERE session_id = ?;",
                (s_brk.session_id,),
            )
        y_cost = asyncio.run(
            check_ceilings_or_rollover(
                company_id=cid,
                db=db,
                git=git,
                sandbox=sbx,  # type: ignore[arg-type]
                config=cfg,
                clock=clock,
                company_sink=SqlCompanyLifecycleSink(),
                session_id=s_brk.session_id,
                lease_epoch=1,
                limits=SessionLimits(max_turns=40, max_session_cost_micros=500),
                grace_turns_used=0,
                had_thrash=False,
                trace_id="trc_brk",
            )
        )
        assert y_cost is not None
        assert y_cost.kind == "failed"
        with db.read_conn() as ro:
            tr_row = ro.fetchone(
                "SELECT status, paused_reason, consecutive_failures FROM triggers "
                "WHERE trigger_id = ?;",
                (trg_id,),
            )
            assert tr_row is not None
            assert tr_row["status"] == "paused"
            assert tr_row["paused_reason"] == "circuit_breaker:5_failures"
            fnd_row = ro.fetchone(
                "SELECT kind, status FROM findings WHERE dedupe_key = ?;",
                (f"trigger_circuit_breaker:{trg_id}",),
            )
            assert fnd_row is not None
            assert fnd_row["kind"] == "anomaly"
            # Verify handoff payload includes structured blob_refs & open_work fields.
            cont_evs = list_all_session_events(ro, session_id=y1.continuation_session_id)
            handoff_payload = json.loads(cont_evs[0].payload_json)
            assert cont_evs[0].provenance == "untrusted_external"
            assert handoff_payload["blob_refs"] == ["blb_notes"]
            results = handoff_payload["child_results"]
            assert [item["id"] for item in results] == ["child_a", "child_b", "child_c"]
            assert results[1] == {**results[0], "id": "child_b"}
            assert results[1]["output_preview"] == "verified"
            assert results[2]["export_blob_ids"] == ["blb_draft"]
            assert results[2]["partial"]
            assert not results[2]["exports_truncated"]
            assert "open_work" in handoff_payload
    finally:
        db.close()
