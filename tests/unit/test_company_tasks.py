"""Unit tests for L4 `Task` creation, spinoff lineage/quotas, pagination, & fenced handoff."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest

from sourdough.adapters.git_dulwich import DulwichGitProvider
from sourdough.company.agents import create_agent
from sourdough.company.task_handoff import (
    handoff_task_coordinated,
    prepare_handoff_branch_snapshot,
    update_or_handoff_task,
)
from sourdough.company.tasks import (
    create_task,
    get_task,
    list_tasks,
    prepare_task_creation_git_context,
)
from sourdough.company.tools.triggers_and_memory import _fetch_steering_source
from sourdough.company.triggers import get_trigger, has_new_learning_outcomes
from sourdough.foundation.clock import FixedClock, format_utc
from sourdough.foundation.config import RuntimeConfig
from sourdough.foundation.errors import ConflictError, ValidationError
from sourdough.foundation.ids import new_id
from sourdough.foundation.ports import FileChange
from sourdough.foundation.types import AgentPolicy, CompanyPolicy, sha256_hex
from sourdough.platform.db.runtime import CompanyDatabase
from sourdough.platform.sovereignty import insert_company_bootstrap
from sourdough.runtime.runner_rollover import collect_handoff_context, perform_shift_rollover_in_tx
from sourdough.runtime.sessions import (
    append_session_event,
    claim_next_runnable_session,
    get_session,
    list_all_session_events,
)

if TYPE_CHECKING:
    from pathlib import Path


def test_task_create_spinoff_quotas_pagination_and_coordinated_handoff(tmp_path: Path) -> None:
    """Verify off-lock git prep, spinoff depth/quotas, cursor paging, & fenced handoff."""
    cid = new_id("company")
    clock = FixedClock(datetime(2026, 6, 1, 10, 0, tzinfo=UTC))
    cfg = RuntimeConfig(max_spinoff_depth=2, max_spinoff_tasks_per_session=2)
    db = CompanyDatabase(tmp_path / "companies" / cid)
    git = DulwichGitProvider(tmp_path / "git")
    main0 = git.init_company_repo(cid)
    assert main0 is not None
    git_ctx = prepare_task_creation_git_context(git, company_id=cid)
    try:
        with db.write_tx() as tx:
            insert_company_bootstrap(
                tx,
                company_id=cid,
                slug="acme",
                name="Acme",
                policy=CompanyPolicy(default_agent_id=new_id("agent")),  # stale missing default!
                node_public_key_ed25519="node-pub",
                owner_recovery_key_sha256=sha256_hex("rec"),
                owner_display_name="Founder",
                owner_device_name="Mac",
                owner_device_kind="browser",
                owner_public_key_ed25519="owner-pub",
                relay_url=None,
                clock=clock,
            )
            a1, _ = create_agent(
                tx,
                slug="builder",
                name="Builder",
                role_summary="Builds code",
                model_preference="gpt-5",
                policy=AgentPolicy(writable_path_globs=("apps/**",)),
                actor_id="mem_1",
                device_id="dev_1",
                trace_id="trc_1",
                clock=clock,
            )
            # Invalid session_not_before_at fails BEFORE inserting any orphan task row!
            with pytest.raises(ValidationError) as bad_ts:
                create_task(
                    tx,
                    title="Bad ts",
                    description="desc",
                    clock=clock,
                    config=cfg,
                    actor_type="member",
                    actor_id="mem_1",
                    trace_id="trc_badts",
                    git_context=git_ctx,
                    session_not_before_at="not-a-timestamp",
                )
            assert bad_ts.value.code == "invalid_timestamp"
            assert list_tasks(tx).items == ()

            # Missing configured default_agent_id falls back cleanly to sole active agent!
            t1, s1 = create_task(
                tx,
                title="Ship feature",
                description="Implement endpoint",
                clock=clock,
                config=cfg,
                actor_type="member",
                actor_id="mem_1",
                trace_id="trc_2",
                git_context=git_ctx,
                initial_prompt="Custom founder prompt",
            )
            assert t1.owner_agent_id == a1.agent_id
            assert s1.last_event_seq == 1

            # Spinoff derives depth=origin.spinoff_depth+1 and enforces per-session quota!
            sp1, _ = create_task(
                tx,
                title="Follow-up 1",
                description="desc",
                clock=clock,
                config=cfg,
                actor_type="agent",
                actor_id=a1.agent_id,
                trace_id="trc_sp1",
                git_context=git_ctx,
                owner_agent_id=a1.agent_id,
                origin_task_id=t1.task_id,
                origin_session_id=s1.session_id,
                priority_lane=1,
            )
            assert sp1.spinoff_depth == 1
            assert sp1.priority_lane == 2
            sp2, _ = create_task(
                tx,
                title="Follow-up 2",
                description="desc",
                clock=clock,
                config=cfg,
                actor_type="agent",
                actor_id=a1.agent_id,
                trace_id="trc_sp2",
                git_context=git_ctx,
                owner_agent_id=a1.agent_id,
                origin_task_id=sp1.task_id,
                origin_session_id=s1.session_id,
            )
            assert sp2.spinoff_depth == 2
            with pytest.raises(ValidationError) as depth_err:
                create_task(
                    tx,
                    title="Too deep",
                    description="desc",
                    clock=clock,
                    config=cfg,
                    actor_type="agent",
                    actor_id=a1.agent_id,
                    trace_id="trc_sp3",
                    git_context=git_ctx,
                    owner_agent_id=a1.agent_id,
                    origin_task_id=sp2.task_id,
                    origin_session_id=s1.session_id,
                )
            assert depth_err.value.code == "max_spinoff_depth"
            with pytest.raises(ConflictError) as ses_quota:
                create_task(
                    tx,
                    title="Over session quota",
                    description="desc",
                    clock=clock,
                    config=cfg,
                    actor_type="agent",
                    actor_id=a1.agent_id,
                    trace_id="trc_sp4",
                    git_context=git_ctx,
                    owner_agent_id=a1.agent_id,
                    origin_task_id=t1.task_id,
                    origin_session_id=s1.session_id,
                )
            assert ses_quota.value.code == "max_session_spinoffs_reached"

            # Cursor pagination traverses all 3 tasks cleanly!
            p1 = list_tasks(tx, limit=2)
            assert len(p1.items) == 2
            assert p1.has_more is True
            last = p1.items[-1]
            p2 = list_tasks(tx, limit=2, after_cursor=(last.created_at, last.task_id))
            assert len(p2.items) == 1
            assert p2.has_more is False

            # Materialize branch + commit apps/main.py; docs agent handoff rejected!
            a2, _ = create_agent(
                tx,
                slug="docs",
                name="Docs",
                role_summary="Docs only",
                model_preference="gpt-5",
                policy=AgentPolicy(writable_path_globs=("docs/**",)),
                actor_id="mem_1",
                device_id="dev_1",
                trace_id="trc_3",
                clock=clock,
            )
            a3, _ = create_agent(
                tx,
                slug="eng2",
                name="Eng2",
                role_summary="Full apps",
                model_preference="gpt-5",
                policy=AgentPolicy(writable_path_globs=("apps/**",)),
                actor_id="mem_1",
                device_id="dev_1",
                trace_id="trc_4",
                clock=clock,
            )
            # Human steer pending before handoff must survive with human_judgment provenance!
            append_session_event(
                tx,
                session_id=s1.session_id,
                event_type="turn_input",
                provenance="human_judgment",
                payload={"text": "Prioritize security audit first"},
                clock=clock,
            )
            claimed = claim_next_runnable_session(
                tx, worker_id="w1", lease_ttl_seconds=60, max_concurrent_sessions=4, clock=clock
            )
            assert claimed is not None

        git.create_branch(cid, t1.git_branch, main0)
        git.commit_tree(
            cid,
            t1.git_branch,
            main0,
            (FileChange(path="apps/main.py", content=b"print(1)\n"),),
            message="work",
            author_name="builder",
            author_email="builder@sourdough.local",
        )
        # Direct unfenced handoff while running fails closed!
        snap = prepare_handoff_branch_snapshot(git, company_id=cid, git_branch=t1.git_branch)
        with db.write_tx() as tx, pytest.raises(ConflictError) as unfenced:
            update_or_handoff_task(
                tx,
                task_id=t1.task_id,
                expected_version=t1.version,
                actor_id="mem_1",
                device_id="dev_1",
                trace_id="trc_unf",
                clock=clock,
                new_owner_agent_id=a3.agent_id,
                handoff_snapshot=snap,
            )
        assert unfenced.value.code == "handoff_requires_fenced_session"

        # Coordinated handoff to docs fails closed on branch ownership conflict!
        with pytest.raises(ConflictError) as conflict:
            handoff_task_coordinated(
                db,
                company_id=cid,
                git=git,
                task_id=t1.task_id,
                expected_version=t1.version,
                actor_id="mem_1",
                device_id="dev_1",
                trace_id="trc_5",
                clock=clock,
                new_owner_agent_id=a2.agent_id,
            )
        assert conflict.value.code == "handoff_branch_ownership_conflict"

        # Coordinated handoff to a3 succeeds and preserves pending custom prompt & human steer!
        t1_after, _sbx = handoff_task_coordinated(
            db,
            company_id=cid,
            git=git,
            task_id=t1.task_id,
            expected_version=t1.version,
            actor_id="mem_1",
            device_id="dev_1",
            trace_id="trc_6",
            clock=clock,
            new_owner_agent_id=a3.agent_id,
        )
        assert t1_after.owner_agent_id == a3.agent_id
        with db.read_conn() as ro:
            assert get_session(ro, s1.session_id).status == "cancelled"
            new_row = ro.fetchone(
                "SELECT session_id FROM sessions WHERE task_id = ? AND status = 'queued';",
                (t1.task_id,),
            )
            assert new_row is not None
            new_evs = list_all_session_events(ro, session_id=str(new_row["session_id"]))
            turn_inputs = [e for e in new_evs if e.event_type == "turn_input"]
            assert any("Custom founder prompt" in e.payload_json for e in turn_inputs)
            assert any(
                "Prioritize security audit first" in e.payload_json
                and e.provenance == "human_judgment"
                for e in turn_inputs
            )
            assert get_task(ro, t1.task_id).version == 2
    finally:
        db.close()


def test_owner_handoff_preserves_structured_shift_rollover_checkpoint(
    tmp_path: Path,
) -> None:
    """Owner handoff after shift rollover preserves steering_notes & child_results."""
    cid = new_id("company")
    clock = FixedClock(datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC))
    db = CompanyDatabase(tmp_path / "companies" / cid)
    git = DulwichGitProvider(tmp_path / "git")
    main0 = git.init_company_repo(cid)
    assert main0 is not None
    git_ctx = prepare_task_creation_git_context(git, company_id=cid)
    try:
        with db.write_tx() as tx:
            insert_company_bootstrap(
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
            a1, _ = create_agent(
                tx,
                slug="builder",
                name="Builder",
                role_summary="Builds",
                model_preference="m",
                policy=AgentPolicy(writable_path_globs=("apps/**",)),
                clock=clock,
                actor_id="mem_1",
                device_id="dev_1",
                trace_id="trc_r1",
            )
            a2, _ = create_agent(
                tx,
                slug="builder2",
                name="Builder Two",
                role_summary="Builds",
                model_preference="m",
                policy=AgentPolicy(writable_path_globs=("apps/**",)),
                clock=clock,
                actor_id="mem_1",
                device_id="dev_1",
                trace_id="trc_r2",
            )
            t1, s1 = create_task(
                tx,
                git_context=git_ctx,
                title="Rollover task",
                description="Work across shifts",
                owner_agent_id=a1.agent_id,
                clock=clock,
                config=RuntimeConfig(),
                actor_type="member",
                actor_id="mem_1",
                device_id="dev_1",
                trace_id="trc_r3",
            )
            append_session_event(
                tx,
                session_id=s1.session_id,
                event_type="compaction",
                provenance="internal_workspace",
                payload={
                    "kind": "shift_handoff",
                    "task_id": t1.task_id,
                    "steering_notes": ["Keep API backward-compatible"],
                    "recent_progress": ["Completed schema migration"],
                    "blob_refs": ["blb_01"],
                    "child_results": [{"kind": "task", "id": "tsk_child", "ready": True}],
                    "open_work": [{"kind": "proposal", "id": "prp_1", "status": "pending"}],
                },
                clock=clock,
            )

        handoff_task_coordinated(
            db,
            company_id=cid,
            git=git,
            task_id=t1.task_id,
            expected_version=t1.version,
            actor_id="mem_1",
            device_id="dev_1",
            trace_id="trc_r4",
            clock=clock,
            new_owner_agent_id=a2.agent_id,
        )
        with db.read_conn() as ro:
            new_row = ro.fetchone(
                "SELECT session_id FROM sessions WHERE task_id = ? AND status = 'queued';",
                (t1.task_id,),
            )
            assert new_row is not None
            evs = list_all_session_events(ro, session_id=str(new_row["session_id"]))
            comp = [e for e in evs if e.event_type == "compaction"]
            assert len(comp) == 1
            payload = comp[0].payload_json
            assert "Keep API backward-compatible" in payload
            assert "Completed schema migration" in payload
            assert "blb_01" in payload
            assert "tsk_child" in payload
            assert "prp_1" in payload
    finally:
        db.close()


def test_owner_handoff_preserves_consumed_human_steering_after_llm_output(
    tmp_path: Path,
) -> None:
    """Human steering predating an llm_output survives owner handoff into steering_notes."""
    cid = new_id("company")
    clock = FixedClock(datetime(2026, 6, 1, 13, 0, 0, tzinfo=UTC))
    db = CompanyDatabase(tmp_path / "companies" / cid)
    git = DulwichGitProvider(tmp_path / "git")
    main0 = git.init_company_repo(cid)
    assert main0 is not None
    git_ctx = prepare_task_creation_git_context(git, company_id=cid)
    try:
        with db.write_tx() as tx:
            insert_company_bootstrap(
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
            a1, _ = create_agent(
                tx,
                slug="builder",
                name="Builder",
                role_summary="Builds",
                model_preference="m",
                policy=AgentPolicy(writable_path_globs=("apps/**",)),
                clock=clock,
                actor_id="mem_1",
                device_id="dev_1",
                trace_id="trc_s1",
            )
            a2, learning_id = create_agent(
                tx,
                slug="builder2",
                name="Builder Two",
                role_summary="Builds",
                model_preference="m",
                policy=AgentPolicy(writable_path_globs=("apps/**",)),
                clock=clock,
                actor_id="mem_1",
                device_id="dev_1",
                trace_id="trc_s2",
            )
            t1, s1 = create_task(
                tx,
                git_context=git_ctx,
                title="Steered task",
                description="Implement endpoint",
                owner_agent_id=a1.agent_id,
                clock=clock,
                config=RuntimeConfig(),
                actor_type="member",
                actor_id="mem_1",
                device_id="dev_1",
                trace_id="trc_s3",
            )
            seen = append_session_event(
                tx,
                session_id=s1.session_id,
                event_type="turn_input",
                provenance="human_judgment",
                payload={"text": "Must keep v1 wire compatibility"},
                clock=clock,
            )
            # Physical journal order differs from what this response could see.
            correction = append_session_event(
                tx,
                session_id=s1.session_id,
                event_type="turn_input",
                provenance="human_judgment",
                payload={"text": "More details. " * 60 + "Preserve the checksum."},
                clock=clock,
            )
            append_session_event(
                tx,
                session_id=s1.session_id,
                event_type="turn_input",
                provenance="untrusted_external",
                payload={"text": "Evidence already shown", "through_input_id": 77},
                input_kind="trigger_batch",
                clock=clock,
            )
            append_session_event(
                tx,
                session_id=s1.session_id,
                event_type="llm_output",
                provenance="internal_workspace",
                payload={"text": "Working on handler"},
                turn_start_event_seq=seen.event_seq,
                clock=clock,
            )

        handoff_task_coordinated(
            db,
            company_id=cid,
            git=git,
            task_id=t1.task_id,
            expected_version=t1.version,
            actor_id="mem_1",
            device_id="dev_1",
            trace_id="trc_s4",
            clock=clock,
            new_owner_agent_id=a2.agent_id,
        )
        with db.read_conn() as ro:
            new_row = ro.fetchone(
                "SELECT session_id FROM sessions WHERE task_id = ? AND status = 'queued';",
                (t1.task_id,),
            )
            assert new_row is not None
            evs = list_all_session_events(ro, session_id=str(new_row["session_id"]))
            comp = [e for e in evs if e.event_type == "compaction"]
            assert len(comp) == 1
            assert "Must keep v1 wire compatibility" in comp[0].payload_json
            assert "Working on handler" in comp[0].payload_json
            (pending,) = [e for e in evs if e.event_type == "turn_input"]
            assert pending.provenance == "human_judgment"
            assert (
                json.loads(pending.payload_json)["text"]
                == json.loads(correction.payload_json)["text"]
            )

        # Subsequent shift rollover on the new owner's session preserves handed-off steering!
        with db.write_tx() as tx:
            claimed = claim_next_runnable_session(
                tx,
                worker_id="w_roll",
                lease_ttl_seconds=120,
                max_concurrent_sessions=4,
                clock=clock,
            )
            assert claimed is not None
            cont, _ = perform_shift_rollover_in_tx(
                tx,
                context=collect_handoff_context(tx, ses=claimed),
                ses=claimed,
                lease_epoch=claimed.lease_epoch,
                branch=t1.git_branch,
                head_sha=main0,
                trace_id="trc_s5",
                clock=clock,
            )
        with db.read_conn() as ro:
            cont_evs = list_all_session_events(ro, session_id=cont.session_id)
            cont_comp = [e for e in cont_evs if e.event_type == "compaction"]
            assert len(cont_comp) == 1
            assert "Must keep v1 wire compatibility" in cont_comp[0].payload_json
            (carried,) = [e for e in cont_evs if e.event_type == "turn_input"]
            assert carried.payload_json == pending.payload_json
            # Carryover represents one original decision, never fresh learning work.
            clock.advance(timedelta(minutes=2))
            for agent, expected in ((a1, 3), (a2, 0)):
                notes = _fetch_steering_source(
                    ro,
                    agent_id=agent.agent_id,
                    cursor=None,
                    since="1970-01-01T00:00:00.000000Z",
                    until=format_utc(clock.now_utc()),
                    limit=10,
                )
                assert len(notes) == expected
            assert not has_new_learning_outcomes(
                ro,
                trigger=get_trigger(ro, learning_id),
                agent_model_preference="m",
                clock=clock,
            )
    finally:
        db.close()
