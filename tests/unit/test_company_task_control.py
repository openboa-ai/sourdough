"""Unit tests for L4 `steer_task` and coordinated `cancel_task` with merge convergence."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest

from sourdough.adapters.git_dulwich import DulwichGitProvider
from sourdough.company.agents import create_agent, pause_agent
from sourdough.company.task_control import (
    cancel_task_cascade,
    cancel_task_coordinated,
    steer_task,
)
from sourdough.company.tasks import create_task, get_task, prepare_task_creation_git_context
from sourdough.company.triggers import get_trigger, has_new_learning_outcomes
from sourdough.foundation.clock import FixedClock, format_utc, utc_date_str
from sourdough.foundation.config import RuntimeConfig
from sourdough.foundation.errors import ConflictError
from sourdough.foundation.ids import new_id
from sourdough.foundation.ports import FileChange
from sourdough.foundation.types import AgentPolicy, CompanyPolicy, MergeReceipt, sha256_hex
from sourdough.platform.db.runtime import CompanyDatabase
from sourdough.platform.sovereignty import insert_company_bootstrap
from sourdough.runtime.sessions import (
    append_session_event,
    claim_next_runnable_session,
    get_session,
    list_all_session_events,
    spawn_child_session_in_tx,
    transition_session_terminal,
)
from sourdough.security.gateway import create_connector, register_external_action
from sourdough.security.proposals import create_proposal, mark_expired_proposals

if TYPE_CHECKING:
    from pathlib import Path


def _bootstrap_company_and_agent(
    db: CompanyDatabase,
    *,
    cid: str,
    clock: FixedClock,
    policy: CompanyPolicy | None = None,
) -> tuple[str, str, str, str]:
    with db.write_tx() as tx:
        _, owner_rec, dev_rec = insert_company_bootstrap(
            tx,
            company_id=cid,
            slug="acme",
            name="Acme",
            policy=policy or CompanyPolicy(),
            node_public_key_ed25519="node-pub",
            owner_recovery_key_sha256=sha256_hex("rec"),
            owner_display_name="Founder",
            owner_device_name="Mac",
            owner_device_kind="browser",
            owner_public_key_ed25519="owner-pub",
            relay_url=None,
            clock=clock,
        )
        agent, learning_trig_id = create_agent(
            tx,
            slug="eng",
            name="Eng",
            role_summary="Builds",
            model_preference="gpt-5",
            policy=AgentPolicy(),
            actor_id=owner_rec.member_id,
            device_id=dev_rec.device_id,
            trace_id="trc_boot",
            clock=clock,
        )
        return owner_rec.member_id, dev_rec.device_id, agent.agent_id, learning_trig_id


def test_steer_waiting_async_live_targets_budget_headroom_and_stranded_waiting_proposal(
    tmp_path: Path,
) -> None:
    """Verify steer preserves live wait targets/provenance, budget deferrals, and heals stranded."""
    cid = new_id("company")
    clock = FixedClock(datetime(2026, 6, 1, 10, 0, tzinfo=UTC))
    cfg = RuntimeConfig()
    db = CompanyDatabase(tmp_path / "companies" / cid)
    git = DulwichGitProvider(tmp_path / "git")
    git.init_company_repo(cid)
    try:
        member_id, device_id, agent_id, _ = _bootstrap_company_and_agent(
            db,
            cid=cid,
            clock=clock,
            policy=CompanyPolicy(daily_budget_micros=10_000),
        )
        git_ctx = prepare_task_creation_git_context(git, company_id=cid)
        with db.write_tx() as tx:
            t1, s1 = create_task(
                tx,
                git_context=git_ctx,
                title="Parent",
                description="Do work",
                clock=clock,
                config=cfg,
                actor_type="member",
                actor_id=member_id,
                trace_id="trc_1",
            )
            claimed = claim_next_runnable_session(
                tx,
                worker_id="w1",
                lease_ttl_seconds=60,
                max_concurrent_sessions=4,
                clock=clock,
            )
            assert claimed is not None
            child_done = spawn_child_session_in_tx(
                tx,
                parent_session_id=s1.session_id,
                expected_parent_lease_epoch=claimed.lease_epoch,
                requested_scope_raw="workspace_blind",
                prompt="Fetch external",
                fresh_context=True,
                model_override=None,
                limits={
                    "output_schema": {
                        "type": "object",
                        "properties": {"summary": {"type": "string"}},
                        "required": ["summary"],
                    }
                },
                max_child_depth=2,
                max_children_per_session=4,
                clock=clock,
            )
            child_pending = spawn_child_session_in_tx(
                tx,
                parent_session_id=s1.session_id,
                expected_parent_lease_epoch=claimed.lease_epoch,
                requested_scope_raw="read_only",
                prompt="Still working",
                fresh_context=True,
                model_override=None,
                limits=None,
                max_child_depth=2,
                max_children_per_session=4,
                clock=clock,
            )
            append_session_event(
                tx,
                session_id=child_done.session_id,
                event_type="llm_output",
                provenance="untrusted_external",
                payload={"text": json.dumps({"summary": "external ok"})},
                clock=clock,
            )
            transition_session_terminal(
                tx,
                session_id=child_done.session_id,
                target_status="completed",
                trace_id="trc_cd",
                clock=clock,
            )
            tx.execute(
                "UPDATE sessions SET status = 'waiting_async', wait_spec_json = ? "
                "WHERE session_id = ?;",
                (
                    json.dumps(
                        {
                            "wait_tool_call_id": "tc_wait_1",
                            "child_session_ids": [
                                child_done.session_id,
                                child_pending.session_id,
                            ],
                            "child_task_ids": [],
                            "mode": "all",
                        }
                    ),
                    s1.session_id,
                ),
            )
            t1_steered, steered_sid = steer_task(
                tx,
                task_id=t1.task_id,
                message="Focus on pricing first",
                member_id=member_id,
                device_id=device_id,
                trace_id="trc_steer_1",
                clock=clock,
            )
            assert steered_sid == s1.session_id
            assert t1_steered.human_interventions_count == 1
            assert get_session(tx, s1.session_id).status == "queued"
            evs = list_all_session_events(tx, session_id=s1.session_id)
            tr_evs = [e for e in evs if e.event_type == "tool_result"]
            assert len(tr_evs) == 1
            assert tr_evs[0].provenance == "untrusted_external"
            tr_payload = json.loads(tr_evs[0].payload_json)
            assert tr_payload["status"] == "interrupted_by_human_steer"
            assert len(tr_payload["targets"]) == 2
            assert tr_payload["targets"][0]["ready"] is True
            assert tr_payload["targets"][0]["output"] == {"summary": "external ok"}
            assert tr_payload["targets"][1]["ready"] is False

            # P3 deferral without deferral_kind preserves not_before_at when daily budget exhausted.
            tomorrow_iso = format_utc(clock.now_utc() + timedelta(hours=14))
            day_str = utc_date_str(clock.now_utc())
            now_iso = format_utc(clock.now_utc())
            tx.execute(
                "INSERT INTO budget_windows ("
                "period_kind, window_date, scope_kind, scope_ref, "
                "spent_micros, reserved_micros, updated_at"
                ") VALUES ('daily', ?, 'operating', '', 10000, 0, ?);",
                (day_str, now_iso),
            )
            t_p3, s_p3 = create_task(
                tx,
                git_context=git_ctx,
                title="Learning deferred",
                description="P3",
                priority_lane=3,
                session_not_before_at=tomorrow_iso,
                clock=clock,
                config=cfg,
                actor_type="system",
                actor_id="sys",
                trace_id="trc_p3",
            )
            steer_task(
                tx,
                task_id=t_p3.task_id,
                message="Run when budget allows",
                member_id=member_id,
                device_id=device_id,
                trace_id="trc_steer_p3",
                clock=clock,
            )
            assert get_session(tx, s_p3.session_id).not_before_at == tomorrow_iso
            assert get_session(tx, s_p3.session_id).priority_lane == 1

            # Stranded waiting_proposal session after mark_expired_proposals heals cleanly!
            t_exp, s_exp = create_task(
                tx,
                git_context=git_ctx,
                title="Expired proposal task",
                description="Needs heal",
                clock=clock,
                config=cfg,
                actor_type="member",
                actor_id=member_id,
                trace_id="trc_exp",
            )
            create_proposal(
                tx,
                task_id=t_exp.task_id,
                session_id=s_exp.session_id,
                stop_kind="authority_expansion",
                action_kind="strategic_choice",
                required_role="operator",
                summary="Pick A or B",
                proposed_action={"choice": "A"},
                ttl_seconds=10,
                clock=clock,
            )
            tx.execute(
                "UPDATE sessions SET status = 'waiting_proposal' WHERE session_id = ?;",
                (s_exp.session_id,),
            )
            later = FixedClock(clock.now_utc() + timedelta(seconds=20))
            mark_expired_proposals(tx, clock=later)
            _, healed_sid = steer_task(
                tx,
                task_id=t_exp.task_id,
                message="Pick option B",
                member_id=member_id,
                device_id=device_id,
                trace_id="trc_heal",
                clock=later,
            )
            assert healed_sid != s_exp.session_id
            assert get_session(tx, s_exp.session_id).status == "cancelled"
            assert get_session(tx, healed_sid).status == "queued"

            # Steer rejects paused owner agent.
            pause_agent(
                tx,
                agent_id=agent_id,
                actor_id=member_id,
                device_id=device_id,
                trace_id="trc_pause",
                clock=clock,
            )
            with pytest.raises(ConflictError) as paused_err:
                steer_task(
                    tx,
                    task_id=t1.task_id,
                    message="Paused?",
                    member_id=member_id,
                    device_id=device_id,
                    trace_id="trc_steer_paused",
                    clock=clock,
                )
            assert paused_err.value.code == "agent_paused_or_retired"
    finally:
        db.close()


def test_cancel_recovers_persisted_receipt_late_merge_triggers_and_paginated_proposals(
    tmp_path: Path,
) -> None:
    """Verify off-lock probes, persisted receipt recovery, late-merge repair, & trigger updates."""
    cid = new_id("company")
    clock = FixedClock(datetime(2026, 6, 1, 10, 0, tzinfo=UTC))
    cfg = RuntimeConfig()
    db = CompanyDatabase(tmp_path / "companies" / cid)
    git = DulwichGitProvider(tmp_path / "git")
    main0 = git.init_company_repo(cid)
    assert main0 is not None
    try:
        member_id, device_id, _agent_id, learning_trig_id = _bootstrap_company_and_agent(
            db, cid=cid, clock=clock
        )
        git_ctx = prepare_task_creation_git_context(git, company_id=cid)

        # 1. Fail-closed merge_reconciliation_required when receipt/approved proposal exists!
        with db.write_tx() as tx:
            t_unc, s_unc = create_task(
                tx,
                git_context=git_ctx,
                title="Uncertain",
                description="Has pre-merge receipt",
                trigger_id=learning_trig_id,
                priority_lane=3,
                learning_context={
                    "window_end_at": "2026-06-01T09:59:00.000000Z",
                    "harvest_complete": True,
                    "launch_model_preference": "gpt-5",
                },
                clock=clock,
                config=cfg,
                actor_type="system",
                actor_id="sys",
                trace_id="trc_u1",
            )
            saved_receipt = MergeReceipt(
                checks_executed=3,
                checks_passed=3,
                diff_digest_sha256="abc123",
                coverage_complete=True,
            )
            append_session_event(
                tx,
                session_id=s_unc.session_id,
                event_type="merge_gate_receipt",
                provenance="internal_workspace",
                payload={
                    "merge_id": t_unc.task_id,
                    "receipt": json.loads(saved_receipt.model_dump_json()),
                },
                clock=clock,
            )
            tx.execute(
                "UPDATE triggers SET consecutive_failures = 2, coalesced_since = ? "
                "WHERE trigger_id = ?;",
                (format_utc(clock.now_utc()), learning_trig_id),
            )
            with pytest.raises(ConflictError) as req_err:
                cancel_task_cascade(
                    tx,
                    task_id=t_unc.task_id,
                    actor_type="member",
                    actor_id=member_id,
                    trace_id="trc_fail_closed",
                    clock=clock,
                )
            assert req_err.value.code == "merge_reconciliation_required"

        # 2. Landed direct merge recovers persisted 3-check receipt AND advances learning trigger!
        git.create_branch(cid, t_unc.git_branch, main0)
        git.commit_tree(
            cid,
            t_unc.git_branch,
            main0,
            (FileChange(path="notes.md", content=b"ok\n"),),
            message="work",
            author_name="eng",
            author_email="eng@sourdough.local",
        )
        landed_sha = git.merge_branch(
            cid,
            t_unc.git_branch,
            main0,
            t_unc.task_id,
            author_name="eng",
            author_email="eng@sourdough.local",
            message="feat: done",
        )
        branches_drop: list[str] = []
        t_conv, _ = cancel_task_coordinated(
            db,
            company_id=cid,
            git=git,
            task_id=t_unc.task_id,
            actor_type="member",
            actor_id=member_id,
            trace_id="trc_conv_1",
            clock=clock,
            branches_to_delete=branches_drop,
        )
        assert t_conv.status == "done"
        assert t_conv.rollback_ref == landed_sha
        assert branches_drop == [t_unc.git_branch]
        assert t_conv.merge_receipt_json is not None
        rec = MergeReceipt.model_validate_json(t_conv.merge_receipt_json)
        assert rec.checks_executed == 3
        assert rec.checks_passed == 3
        assert rec.coverage_complete is True
        assert rec.diff_digest_sha256 == "abc123"
        assert rec.commit_sha == landed_sha
        with db.read_conn() as ro:
            trig = get_trigger(ro, learning_trig_id)
            assert trig.consecutive_failures == 0
            assert trig.coalesced_since is None
            assert trig.spec["watermark_at"] == "2026-06-01T09:59:00.000000Z"
            assert not has_new_learning_outcomes(
                ro,
                trigger=trig,
                agent_model_preference="gpt-5",
                clock=clock,
            )

        # 3. Late-landed merge repair after cancel + learning trigger circuit break!
        git_ctx2 = prepare_task_creation_git_context(git, company_id=cid)
        with db.write_tx() as tx:
            tx.execute(
                "UPDATE triggers SET consecutive_failures = 4 WHERE trigger_id = ?;",
                (learning_trig_id,),
            )
            t_late, s_late = create_task(
                tx,
                git_context=git_ctx2,
                title="Late merge",
                description="Cancels then lands",
                trigger_id=learning_trig_id,
                priority_lane=3,
                learning_context={"window_end_at": "2026-06-01T10:30:00.000000Z"},
                clock=clock,
                config=cfg,
                actor_type="system",
                actor_id="sys",
                trace_id="trc_late",
            )
            conn = create_connector(
                tx,
                slug="stripe",
                kind="http",
                config={"endpoint": "https://api.example.com/v1"},
                clock=clock,
            )
            prop_ea = create_proposal(
                tx,
                task_id=t_late.task_id,
                session_id=s_late.session_id,
                stop_kind="irreversible_external",
                action_kind="external_action",
                required_role="operator",
                summary="Send",
                proposed_action={"op": "pay"},
                clock=clock,
            )
            ea, _ = register_external_action(
                tx,
                session_id=s_late.session_id,
                connector_id=conn.connector_id,
                lease_epoch=1,
                action_risk="external_write",
                idempotency_key="idem-late-1",
                request_payload={"amount": 1},
                status="held",
                proposal_id=prop_ea.proposal_id,
                clock=clock,
            )
        t_late_can, _ = cancel_task_coordinated(
            db,
            company_id=cid,
            git=git,
            task_id=t_late.task_id,
            actor_type="member",
            actor_id=member_id,
            trace_id="trc_late_can",
            clock=clock,
        )
        assert t_late_can.status == "cancelled"
        with db.read_conn() as ro:
            ea_row = ro.fetchone(
                "SELECT status FROM external_actions WHERE external_action_id = ?;",
                (ea.external_action_id,),
            )
            assert ea_row is not None
            assert ea_row["status"] == "cancelled"
            broken_trig = get_trigger(ro, learning_trig_id)
            assert broken_trig.consecutive_failures == 5
            assert broken_trig.status == "paused"
            assert broken_trig.paused_reason == "circuit_breaker:5_failures"

        # Simulate late-arriving Git merge landing after cancellation -> second cancel repairs it!
        main1 = git.head_sha(cid, "main")
        assert main1 is not None
        git.create_branch(cid, t_late.git_branch, main1)
        git.commit_tree(
            cid,
            t_late.git_branch,
            main1,
            (FileChange(path="late.md", content=b"late\n"),),
            message="late work",
            author_name="eng",
            author_email="eng@sourdough.local",
        )
        late_sha = git.merge_branch(
            cid,
            t_late.git_branch,
            main1,
            t_late.task_id,
            author_name="eng",
            author_email="eng@sourdough.local",
            message="feat: late merge",
        )
        t_repaired, _ = cancel_task_coordinated(
            db,
            company_id=cid,
            git=git,
            task_id=t_late.task_id,
            actor_type="member",
            actor_id=member_id,
            trace_id="trc_repair",
            clock=clock,
        )
        assert t_repaired.status == "done"
        assert t_repaired.rollback_ref == late_sha

        # 4. Paginate >50 approved gated_merge proposals & retain diff_digest_sha256 on incomplete!
        main2 = git.head_sha(cid, "main")
        assert main2 is not None
        git_ctx3 = prepare_task_creation_git_context(git, company_id=cid)
        with db.write_tx() as tx:
            t_many, s_many = create_task(
                tx,
                git_context=git_ctx3,
                title="Many gated proposals",
                description="55 historical approvals",
                clock=clock,
                config=cfg,
                actor_type="member",
                actor_id=member_id,
                trace_id="trc_many",
            )
            old_prop = create_proposal(
                tx,
                task_id=t_many.task_id,
                session_id=s_many.session_id,
                stop_kind="authority_expansion",
                action_kind="gated_merge",
                required_role="owner",
                summary="Target pending gated merge",
                proposed_action={
                    "base_main_sha": main2,
                    "diff_digest_sha256": "digest_kept_55",
                },
                clock=clock,
            )
            tx.execute(
                "UPDATE proposals SET status = 'approved', fulfillment_status = 'pending', "
                "consumed_at = ?, resolved_at = ?, resolved_by_member_id = ?, "
                "resolved_by_device_id = ?, resolution_signed_envelope_json = '{}', "
                "resolution_signature_ed25519 = 'sig' WHERE proposal_id = ?;",
                (
                    "2026-06-01T08:00:00.000000Z",
                    "2026-06-01T08:00:00.000000Z",
                    member_id,
                    device_id,
                    old_prop.proposal_id,
                ),
            )
            for idx in range(55):
                extra = create_proposal(
                    tx,
                    task_id=t_many.task_id,
                    session_id=s_many.session_id,
                    stop_kind="authority_expansion",
                    action_kind="gated_merge",
                    required_role="owner",
                    summary=f"Failed gated {idx}",
                    proposed_action={"base_main_sha": main2},
                    clock=clock,
                )
                tx.execute(
                    "UPDATE proposals SET status = 'approved', fulfillment_status = 'failed', "
                    "consumed_at = ?, resolved_at = ?, resolved_by_member_id = ?, "
                    "resolved_by_device_id = ?, resolution_signed_envelope_json = '{}', "
                    "resolution_signature_ed25519 = 'sig' WHERE proposal_id = ?;",
                    (
                        "2026-06-01T09:00:00.000000Z",
                        "2026-06-01T09:00:00.000000Z",
                        member_id,
                        device_id,
                        extra.proposal_id,
                    ),
                )
        git.create_branch(cid, t_many.git_branch, main2)
        git.commit_tree(
            cid,
            t_many.git_branch,
            main2,
            (FileChange(path="gated.md", content=b"gated\n"),),
            message="gated work",
            author_name="eng",
            author_email="eng@sourdough.local",
        )
        gated_sha = git.merge_branch(
            cid,
            t_many.git_branch,
            main2,
            old_prop.proposal_id,
            author_name="eng",
            author_email="eng@sourdough.local",
            message="feat: gated",
        )
        t_many_conv, _ = cancel_task_coordinated(
            db,
            company_id=cid,
            git=git,
            task_id=t_many.task_id,
            actor_type="member",
            actor_id=member_id,
            trace_id="trc_many_conv",
            clock=clock,
        )
        assert t_many_conv.status == "done"
        assert t_many_conv.rollback_ref == gated_sha
        assert t_many_conv.merge_receipt_json is not None
        gated_rec = MergeReceipt.model_validate_json(t_many_conv.merge_receipt_json)
        assert gated_rec.coverage_complete is False
        assert gated_rec.diff_digest_sha256 == "digest_kept_55"
        assert gated_rec.commit_sha == gated_sha
        with db.read_conn() as ro:
            assert get_task(ro, t_many.task_id).status == "done"
    finally:
        db.close()
