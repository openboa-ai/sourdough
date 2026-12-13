"""Unit tests for L4 lease-independent merge settlement, deadlocks, `[Undo]`, and restore."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest

from sourdough.adapters.git_dulwich import DulwichGitProvider
from sourdough.company.agents import create_agent
from sourdough.company.merge_settlement import (
    commit_task_done_lease_independent,
    complete_gated_merge_db,
    fail_gated_merge_deadlock_in_tx,
    handle_merge_conflict_in_tx,
    handle_stale_gated_merge,
    restore_workspace_tree,
    undo_task_merge,
)
from sourdough.company.task_handoff import handoff_task_coordinated
from sourdough.company.tasks import create_task, get_task, prepare_task_creation_git_context
from sourdough.company.triggers import get_trigger
from sourdough.foundation.clock import FixedClock
from sourdough.foundation.config import RuntimeConfig
from sourdough.foundation.errors import (
    AuthorizationError,
    ConflictError,
    StepUpRequiredError,
    ValidationError,
)
from sourdough.foundation.ids import new_id
from sourdough.foundation.ports import FileChange
from sourdough.foundation.types import AgentPolicy, CompanyPolicy, MergeReceipt, sha256_hex
from sourdough.platform.db.runtime import CompanyDatabase
from sourdough.platform.sovereignty import insert_company_bootstrap
from sourdough.runtime.sessions import (
    claim_next_runnable_session,
    list_all_session_events,
)
from sourdough.security.proposals import (
    create_proposal,
    get_proposal,
    transition_proposal_human_decision,
)

if TYPE_CHECKING:
    from pathlib import Path


def _boot(db: CompanyDatabase, *, cid: str, clock: FixedClock) -> tuple[str, str, str, str]:
    with db.write_tx() as tx:
        _, owner, dev = insert_company_bootstrap(
            tx,
            company_id=cid,
            slug="acme",
            name="Acme",
            policy=CompanyPolicy(),
            node_public_key_ed25519="node-pub",
            owner_recovery_key_sha256=sha256_hex("rec"),
            owner_display_name="Founder",
            owner_device_name="Mac",
            owner_device_kind="browser",
            owner_public_key_ed25519="owner-pub",
            relay_url=None,
            clock=clock,
        )
        agent, trig_id = create_agent(
            tx,
            slug="eng",
            name="Eng",
            role_summary="Builds",
            model_preference="gpt-5",
            policy=AgentPolicy(),
            actor_id=owner.member_id,
            device_id=dev.device_id,
            trace_id="trc_boot",
            clock=clock,
        )
        return owner.member_id, dev.device_id, agent.agent_id, trig_id


def test_merge_conflict_lease_fencing_p3_cancel_and_stale_gated_fencing(
    tmp_path: Path,
) -> None:
    """Verify conflict fencing, P3 auto-cancel trigger bump, & fulfillment_lease_epoch fencing."""
    cid = new_id("company")
    clock = FixedClock(datetime(2026, 6, 1, 10, 0, tzinfo=UTC))
    cfg = RuntimeConfig(max_merge_rebase_attempts=2)
    db = CompanyDatabase(tmp_path / "companies" / cid)
    git = DulwichGitProvider(tmp_path / "git")
    git.init_company_repo(cid)
    try:
        member_id, device_id, agent_id, trig_id = _boot(db, cid=cid, clock=clock)
        gctx = prepare_task_creation_git_context(git, company_id=cid)

        # 1. P3 learning merge conflict exhaustion auto-cancels & increments trigger failure!
        with db.write_tx() as tx:
            t_p3, _s_p3 = create_task(
                tx,
                git_context=gctx,
                title="Learning run",
                description="P3",
                trigger_id=trig_id,
                priority_lane=3,
                clock=clock,
                config=cfg,
                actor_type="system",
                actor_id="sys",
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
            with pytest.raises(ConflictError) as stale_err:
                handle_merge_conflict_in_tx(
                    tx,
                    task_id=t_p3.task_id,
                    session_id=claimed.session_id,
                    lease_epoch=claimed.lease_epoch + 99,
                    conflicting_paths=["a.py"],
                    config=cfg,
                    trace_id="trc_stale",
                    clock=clock,
                )
            assert stale_err.value.code == "session_lease_lost"

            out1, _ = handle_merge_conflict_in_tx(
                tx,
                task_id=t_p3.task_id,
                session_id=claimed.session_id,
                lease_epoch=claimed.lease_epoch,
                conflicting_paths=["a.py"],
                config=cfg,
                trace_id="trc_c1",
                clock=clock,
            )
            assert out1.status == "merge_conflict"
            out2, _ = handle_merge_conflict_in_tx(
                tx,
                task_id=t_p3.task_id,
                session_id=claimed.session_id,
                lease_epoch=claimed.lease_epoch,
                conflicting_paths=["a.py"],
                config=cfg,
                trace_id="trc_c2",
                clock=clock,
            )
            assert out2.status == "merge_conflict"
            assert out2.details is not None
            assert out2.details["p3_auto_cancelled"] is True
            assert get_task(tx, t_p3.task_id).status == "cancelled"
            assert get_trigger(tx, trig_id).consecutive_failures == 1

            # 2. Stale gated merge & deadlock are strictly fenced by fulfillment_lease_epoch!
            t_gate, s_gate = create_task(
                tx,
                git_context=gctx,
                title="Gated",
                description="Touches governance",
                clock=clock,
                config=cfg,
                actor_type="member",
                actor_id=member_id,
                trace_id="trc_g",
            )
            tx.execute(
                "UPDATE sessions SET status = 'completed' WHERE session_id = ?;",
                (s_gate.session_id,),
            )
            tx.execute(
                "UPDATE tasks SET status = 'waiting_human' WHERE task_id = ?;",
                (t_gate.task_id,),
            )
            prop = create_proposal(
                tx,
                task_id=t_gate.task_id,
                session_id=s_gate.session_id,
                stop_kind="authority_expansion",
                action_kind="gated_merge",
                required_role="owner",
                summary="Update COMPANY.md",
                proposed_action={"diff_digest_sha256": "dig_1"},
                clock=clock,
            )
            tx.execute(
                "UPDATE proposals SET status = 'approved', fulfillment_status = 'pending', "
                "fulfillment_lease_epoch = 3, consumed_at = ?, resolved_at = ?, "
                "resolved_by_member_id = ?, resolved_by_device_id = ?, "
                "resolution_signed_envelope_json = '{}', resolution_signature_ed25519 = 'sig' "
                "WHERE proposal_id = ?;",
                (
                    "2026-06-01T10:00:00.000000Z",
                    "2026-06-01T10:00:00.000000Z",
                    member_id,
                    device_id,
                    prop.proposal_id,
                ),
            )
            prop = get_proposal(tx, prop.proposal_id)

        # Wrong epoch -> False, zero side effects!
        assert (
            handle_stale_gated_merge(
                db,
                prop=prop,
                task_id=t_gate.task_id,
                lease_epoch=2,
                config=cfg,
                trace_id="trc_wrong",
                clock=clock,
            )
            is False
        )
        # Right epoch -> True, transitions task to running & enqueues P1 revision!
        assert (
            handle_stale_gated_merge(
                db,
                prop=prop,
                task_id=t_gate.task_id,
                lease_epoch=3,
                config=cfg,
                trace_id="trc_ok_stale",
                clock=clock,
            )
            is True
        )
        with db.write_tx() as tx:
            assert get_task(tx, t_gate.task_id).status == "running"
            # Deadlock with stale epoch also returns False cleanly!
            assert (
                fail_gated_merge_deadlock_in_tx(
                    tx,
                    prop=prop,
                    task=get_task(tx, t_gate.task_id),
                    lease_epoch=3,
                    error_msg="too late",
                    clock=clock,
                )
                is False
            )
            # Zero-diff completion requires live expected_lease_epoch & rejects cancelled tasks!
            t_zd, _s_zd = create_task(
                tx,
                git_context=gctx,
                title="Zero diff",
                description="No changes",
                clock=clock,
                config=cfg,
                actor_type="member",
                actor_id=member_id,
                trace_id="trc_zd",
            )
            ses_zd = claim_next_runnable_session(
                tx,
                worker_id="w_zd",
                lease_ttl_seconds=60,
                max_concurrent_sessions=4,
                clock=clock,
            )
            assert ses_zd is not None
            done_rec = MergeReceipt(checks_executed=1, checks_passed=1, coverage_complete=True)
        with pytest.raises(ConflictError) as no_lease_err:
            commit_task_done_lease_independent(
                db,
                task=t_zd,
                session_id=ses_zd.session_id,
                agent_id=agent_id,
                commit_sha=None,
                receipt=done_rec,
                trace_id="trc_zd_nolease",
                clock=clock,
            )
        assert no_lease_err.value.code == "session_lease_required"
        commit_task_done_lease_independent(
            db,
            task=t_zd,
            session_id=ses_zd.session_id,
            agent_id=agent_id,
            commit_sha=None,
            receipt=done_rec,
            trace_id="trc_done1",
            clock=clock,
            expected_lease_epoch=ses_zd.lease_epoch,
            tool_call_id="tc_done_1",
        )
        # Idempotent replay on already-done zero-diff task succeeds cleanly!
        commit_task_done_lease_independent(
            db,
            task=t_zd,
            session_id=ses_zd.session_id,
            agent_id=agent_id,
            commit_sha=None,
            receipt=done_rec,
            trace_id="trc_done2",
            clock=clock,
            tool_call_id="tc_done_1",
        )
        with db.read_conn() as ro:
            tr_evs = [
                e
                for e in list_all_session_events(ro, session_id=ses_zd.session_id)
                if e.event_type == "tool_result"
                and json.loads(e.payload_json).get("tool_call_id") == "tc_done_1"
            ]
            assert len(tr_evs) == 1
    finally:
        db.close()


def test_complete_gated_merge_honest_coverage_undo_rbac_and_restore(tmp_path: Path) -> None:
    """Verify honest gated receipt coverage, governance undo RBAC/idempotency, & restore auth."""
    cid = new_id("company")
    clock = FixedClock(datetime(2026, 6, 1, 10, 0, tzinfo=UTC))
    cfg = RuntimeConfig()
    db = CompanyDatabase(tmp_path / "companies" / cid)
    git = DulwichGitProvider(tmp_path / "git")
    main0 = git.init_company_repo(cid)
    assert main0 is not None
    try:
        member_id, device_id, _agent_id, _ = _boot(db, cid=cid, clock=clock)
        gctx = prepare_task_creation_git_context(git, company_id=cid)
        with db.write_tx() as tx:
            t_gov, s_gov = create_task(
                tx,
                git_context=gctx,
                title="Update COMPANY.md",
                description="Governance change",
                clock=clock,
                config=cfg,
                actor_type="member",
                actor_id=member_id,
                trace_id="trc_gov",
            )
            prop = create_proposal(
                tx,
                task_id=t_gov.task_id,
                session_id=s_gov.session_id,
                stop_kind="authority_expansion",
                action_kind="gated_merge",
                required_role="owner",
                summary="Edit COMPANY.md",
                proposed_action={"diff_digest_sha256": "dig_gov"},
                clock=clock,
            )
            prop = transition_proposal_human_decision(
                tx,
                proposal_id=prop.proposal_id,
                decision="approved",
                expected_payload_sha256=prop.payload_sha256,
                caller_role="owner",
                member_id=member_id,
                device_id=device_id,
                signed_envelope_json="{}",
                signature_ed25519="sig",
                resolution_note="approved",
                clock=clock,
            )
        git.create_branch(cid, t_gov.git_branch, main0)
        git.commit_tree(
            cid,
            t_gov.git_branch,
            main0,
            (FileChange(path="COMPANY.md", content=b"# Updated Charter\n"),),
            message="edit charter",
            author_name="eng",
            author_email="eng@sourdough.local",
        )
        merged_sha = git.merge_branch(
            cid,
            t_gov.git_branch,
            main0,
            prop.proposal_id,
            author_name="eng",
            author_email="eng@sourdough.local",
            message="feat: update charter",
        )
        # Converge without checks_executed -> MUST preserve coverage_complete=False (no fake green)!
        done_task, _sbx = complete_gated_merge_db(
            db,
            prop=prop,
            task=t_gov,
            commit_sha=merged_sha,
            trace_id="trc_fin",
            clock=clock,
        )
        assert done_task.merge_receipt_json is not None
        rec = MergeReceipt.model_validate_json(done_task.merge_receipt_json)
        assert rec.coverage_complete is False
        assert rec.diff_digest_sha256 == "dig_gov"

        # A retry cannot rewrite the task receipt to a different commit.
        with pytest.raises(ConflictError, match="different commit"):
            complete_gated_merge_db(
                db, prop=prop, task=t_gov, commit_sha=main0, trace_id="trc_other", clock=clock
            )
        with db.read_conn() as ro:
            assert get_task(ro, t_gov.task_id) == done_task

        # Undo governance commit rejects operator & unverified owner step-up!
        with pytest.raises(AuthorizationError):
            undo_task_merge(
                db,
                company_id=cid,
                git=git,
                task_id=t_gov.task_id,
                caller_role="operator",
                caller_step_up_verified=True,
                member_id=member_id,
                device_id=device_id,
                reason="oops",
                trace_id="trc_u1",
                clock=clock,
            )
        with pytest.raises(StepUpRequiredError):
            undo_task_merge(
                db,
                company_id=cid,
                git=git,
                task_id=t_gov.task_id,
                caller_role="owner",
                caller_step_up_verified=False,
                member_id=member_id,
                device_id=device_id,
                reason="oops",
                trace_id="trc_u2",
                clock=clock,
            )

        undone = undo_task_merge(
            db,
            company_id=cid,
            git=git,
            task_id=t_gov.task_id,
            caller_role="owner",
            caller_step_up_verified=True,
            member_id=member_id,
            device_id=device_id,
            reason="roll back charter",
            trace_id="trc_u3",
            clock=clock,
        )
        assert undone.reverted_at is not None
        assert undone.revert_commit_sha is not None
        # Second undo is idempotent!
        undone2 = undo_task_merge(
            db,
            company_id=cid,
            git=git,
            task_id=t_gov.task_id,
            caller_role="owner",
            caller_step_up_verified=True,
            member_id=member_id,
            device_id=device_id,
            reason="again",
            trace_id="trc_u4",
            clock=clock,
        )
        assert undone2.revert_commit_sha == undone.revert_commit_sha

        # Restore workspace enforces owner + step-up!
        head_now = git.head_sha(cid, "main")
        assert head_now is not None
        with pytest.raises(AuthorizationError):
            restore_workspace_tree(
                db,
                company_id=cid,
                git=git,
                target_commit_sha=main0,
                expected_main_sha=head_now,
                caller_role="operator",
                caller_step_up_verified=True,
                member_id=member_id,
                device_id=device_id,
                reason="restore",
                trace_id="trc_r1",
                clock=clock,
            )
        restored_sha = restore_workspace_tree(
            db,
            company_id=cid,
            git=git,
            target_commit_sha=main0,
            expected_main_sha=head_now,
            caller_role="owner",
            caller_step_up_verified=True,
            member_id=member_id,
            device_id=device_id,
            reason="emergency restore",
            trace_id="trc_r2",
            clock=clock,
        )
        assert git.head_sha(cid, "main") == restored_sha
        # Retrying restore with the same expected_main_sha recovers idempotently without CAS fail!
        restored_sha2 = restore_workspace_tree(
            db,
            company_id=cid,
            git=git,
            target_commit_sha=main0,
            expected_main_sha=head_now,
            caller_role="owner",
            caller_step_up_verified=True,
            member_id=member_id,
            device_id=device_id,
            reason="emergency restore",
            trace_id="trc_r3",
            clock=clock,
        )
        assert restored_sha2 == restored_sha

        # Invalid gated-merge check counts rejected by Pydantic invariant validation!
        with pytest.raises(ValidationError):
            complete_gated_merge_db(
                db,
                prop=prop,
                task=t_gov,
                commit_sha=merged_sha,
                trace_id="trc_bad_counts",
                clock=clock,
                checks_executed=1,
                checks_passed=2,
            )

        # Handoff after merge lands on main -> settlement retires replacement session cleanly!
        main_ho = git.head_sha(cid, "main")
        assert main_ho is not None
        gctx_ho = prepare_task_creation_git_context(git, company_id=cid)
        with db.write_tx() as tx:
            t_ho, s_ho = create_task(
                tx,
                git_context=gctx_ho,
                title="Shared note",
                description="Handoff test",
                clock=clock,
                config=cfg,
                actor_type="member",
                actor_id=member_id,
                trace_id="trc_ho_t",
            )
            agent2, _ = create_agent(
                tx,
                slug="ops",
                name="Ops",
                role_summary="Ops",
                model_preference="gpt-5",
                policy=AgentPolicy(),
                actor_id=member_id,
                device_id=device_id,
                trace_id="trc_a2",
                clock=clock,
            )
        git.create_branch(cid, t_ho.git_branch, main_ho)
        git.commit_tree(
            cid,
            t_ho.git_branch,
            main_ho,
            (FileChange(path="notes/shared.md", content=b"shared\n"),),
            message="shared",
            author_name="eng",
            author_email="eng@sourdough.local",
        )
        ho_sha = git.merge_branch(
            cid,
            t_ho.git_branch,
            main_ho,
            t_ho.task_id,
            author_name="eng",
            author_email="eng@sourdough.local",
            message="shared",
        )
        handoff_task_coordinated(
            db,
            company_id=cid,
            git=git,
            task_id=t_ho.task_id,
            expected_version=t_ho.version,
            new_owner_agent_id=agent2.agent_id,
            actor_id=member_id,
            device_id=device_id,
            trace_id="trc_ho",
            clock=clock,
        )
        settled_ho, _ = commit_task_done_lease_independent(
            db,
            task=t_ho,
            session_id=s_ho.session_id,
            agent_id=_agent_id,
            commit_sha=ho_sha,
            receipt=MergeReceipt(checks_executed=1, checks_passed=1, coverage_complete=True),
            trace_id="trc_settle_ho",
            clock=clock,
        )
        assert settled_ho.merge_receipt_json is not None
        assert MergeReceipt.model_validate_json(settled_ho.merge_receipt_json).commit_sha == ho_sha
        with db.write_tx() as tx:
            assert (
                claim_next_runnable_session(
                    tx,
                    worker_id="w_check",
                    lease_ttl_seconds=60,
                    max_concurrent_sessions=4,
                    clock=clock,
                )
                is None
            )

        # Operator CAN undo ordinary agent-memory merge AND crash before DB settlement recovers!
        main_mem = git.head_sha(cid, "main")
        assert main_mem is not None
        gctx_mem = prepare_task_creation_git_context(git, company_id=cid)
        with db.write_tx() as tx:
            t_mem, s_mem = create_task(
                tx,
                git_context=gctx_mem,
                title="Update eng memory",
                description="Learning note",
                owner_agent_id=_agent_id,
                clock=clock,
                config=cfg,
                actor_type="member",
                actor_id=member_id,
                trace_id="trc_mem",
            )
        git.create_branch(cid, t_mem.git_branch, main_mem)
        git.commit_tree(
            cid,
            t_mem.git_branch,
            main_mem,
            (FileChange(path="agents/eng/memory.md", content=b"learned\n"),),
            message="learn",
            author_name="eng",
            author_email="eng@sourdough.local",
        )
        mem_sha = git.merge_branch(
            cid,
            t_mem.git_branch,
            main_mem,
            t_mem.task_id,
            author_name="eng",
            author_email="eng@sourdough.local",
            message="learn",
        )
        commit_task_done_lease_independent(
            db,
            task=t_mem,
            session_id=s_mem.session_id,
            agent_id=_agent_id,
            commit_sha=mem_sha,
            receipt=MergeReceipt(checks_executed=1, checks_passed=1, coverage_complete=True),
            trace_id="trc_settle_mem",
            clock=clock,
        )

        # Pre-land undo commit with authoritative merge_id (simulating crash before DB commit!)
        pre_undo_sha = git.revert_commit(
            cid,
            mem_sha,
            mem_sha,
            author_name="Member op",
            author_email="member@sourdough.local",
            message="pre-landed undo",
            merge_id=f"undo:{t_mem.task_id}",
        )
        undone_mem = undo_task_merge(
            db,
            company_id=cid,
            git=git,
            task_id=t_mem.task_id,
            caller_role="operator",
            caller_step_up_verified=False,
            member_id=member_id,
            device_id=device_id,
            reason="undo memory",
            trace_id="trc_undo_mem",
            clock=clock,
        )
        assert undone_mem.revert_commit_sha == pre_undo_sha
    finally:
        db.close()
