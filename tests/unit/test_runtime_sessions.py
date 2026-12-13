"""Unit tests for L3 Session leasing, terminal cascades, child spawning, warm resume, & waits."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest

from sourdough.adapters.blob_local import LocalBlobStore
from sourdough.foundation.clock import FixedClock, format_utc
from sourdough.foundation.errors import AuthorizationError, ConflictError
from sourdough.foundation.ids import new_id
from sourdough.foundation.scrubbing import SecretScrubber
from sourdough.foundation.types import CompanyPolicy, canonical_json_dumps, sha256_hex
from sourdough.platform.db.runtime import CompanyDatabase
from sourdough.platform.sovereignty import insert_company_bootstrap
from sourdough.runtime.sessions import (
    append_session_event,
    claim_next_runnable_session,
    create_session,
    evaluate_waiting_session,
    get_session,
    inspect_wait_targets,
    list_all_session_events,
    park_session_queued,
    renew_session_lease,
    spawn_child_session_in_tx,
    sweep_expired_waiting_sessions,
    transition_session_terminal,
    warm_resume_child_session,
)

if TYPE_CHECKING:
    import pathlib


@pytest.mark.parametrize("elapsed", [30, 45])
def test_session_claim_priority_depth_lease_reclaim_and_agent_cap(
    tmp_path: pathlib.Path, elapsed: int
) -> None:
    """Verify P1/depth-DESC claim ordering, per-agent cap, lease renewal, park, and reclaim."""
    cid = new_id("company")
    clock = FixedClock(datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC))
    now_iso = format_utc(clock.now_utc())
    db = CompanyDatabase(tmp_path / "companies" / cid)
    try:
        with db.write_tx() as tx:
            insert_company_bootstrap(
                tx,
                company_id=cid,
                slug="acme",
                name="Acme",
                policy=CompanyPolicy(),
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
            t1, t2 = new_id("task"), new_id("task")
            tx.execute(
                "INSERT INTO agents (agent_id, slug, name, role_summary, status, model_preference, "
                "policy_json, version, created_at, updated_at) "
                "VALUES (?, 'ops', 'Ops', '', 'active', 'm1', "
                "'{\"max_concurrent_sessions\": 1}', 1, ?, ?);",
                (agt_id, now_iso, now_iso),
            )
            for tid, br in ((t1, "task/t1"), (t2, "task/t2")):
                tx.execute(
                    "INSERT INTO tasks (task_id, title, description, status, priority_lane, "
                    "owner_agent_id, git_branch, base_commit_sha, version, created_at, updated_at) "
                    "VALUES (?, 'T', '', 'running', 2, ?, ?, ?, 1, ?, ?);",
                    (tid, agt_id, br, "a" * 40, now_iso, now_iso),
                )
            s_p2 = create_session(tx, task_id=t1, agent_id=agt_id, priority_lane=2, clock=clock)
            s_p1 = create_session(tx, task_id=t2, agent_id=agt_id, priority_lane=1, clock=clock)
            tx.execute(
                "UPDATE sessions SET sandbox_id = 'sbx_initial', sandbox_created_at = ? "
                "WHERE session_id = ?;",
                (now_iso, s_p2.session_id),
            )

            claimed = claim_next_runnable_session(
                tx,
                worker_id="w1",
                lease_ttl_seconds=60,
                max_concurrent_sessions=4,
                clock=clock,
            )
            assert claimed is not None
            assert claimed.session_id == s_p1.session_id
            assert claimed.lease_epoch == 1

            # Per-agent cap (1) blocks claiming s_p2 while s_p1 has a live lease.
            assert (
                claim_next_runnable_session(
                    tx,
                    worker_id="w2",
                    lease_ttl_seconds=60,
                    max_concurrent_sessions=4,
                    clock=clock,
                )
                is None
            )
            assert renew_session_lease(
                tx,
                session_id=s_p1.session_id,
                lease_holder="w1",
                lease_epoch=1,
                lease_ttl_seconds=60,
                clock=clock,
            )
            assert park_session_queued(
                tx,
                session_id=s_p1.session_id,
                expected_lease_epoch=1,
                clock=clock,
                not_before_at=format_utc(clock.now_utc() + timedelta(hours=1)),
            )
            # s_p1 is deferred -> s_p2 now claims cleanly!
            claimed2 = claim_next_runnable_session(
                tx,
                worker_id="w2",
                lease_ttl_seconds=30,
                max_concurrent_sessions=4,
                clock=clock,
            )
            assert claimed2 is not None
            assert claimed2.session_id == s_p2.session_id
            assert claimed2.sandbox_id == "sbx_initial"
            assert claimed2.sandbox_created_at == now_iso

            # At or after expiry only the next worker can acquire the lease.
            clock.advance(timedelta(seconds=elapsed))
            assert (
                renew_session_lease(
                    tx,
                    session_id=s_p2.session_id,
                    lease_holder="w2",
                    lease_epoch=claimed2.lease_epoch,
                    lease_ttl_seconds=60,
                    clock=clock,
                )
                is False
            )
            reclaimed = claim_next_runnable_session(
                tx,
                worker_id="w3",
                lease_ttl_seconds=60,
                max_concurrent_sessions=4,
                clock=clock,
            )
            assert reclaimed is not None
            assert reclaimed.session_id == s_p2.session_id
            assert reclaimed.lease_epoch == claimed2.lease_epoch + 1
            assert reclaimed.sandbox_id is None
            assert reclaimed.sandbox_created_at is None

            # Capped agent owning 25 queued P1 sessions MUST NOT starve an uncapped agent!
            agt_free = new_id("agent")
            tx.execute(
                "INSERT INTO agents (agent_id, slug, name, role_summary, status, model_preference, "
                "policy_json, version, created_at, updated_at) "
                "VALUES (?, 'free', 'Free', '', 'active', 'm1', '{}', 1, ?, ?);",
                (agt_free, now_iso, now_iso),
            )
            for idx in range(25):
                tk = new_id("task")
                tx.execute(
                    "INSERT INTO tasks (task_id, title, description, status, priority_lane, "
                    "owner_agent_id, git_branch, base_commit_sha, version, created_at, updated_at) "
                    "VALUES (?, ?, '', 'running', 1, ?, ?, ?, 1, ?, ?);",
                    (tk, f"Cap-{idx}", agt_id, f"task/cap-{idx}", "a" * 40, now_iso, now_iso),
                )
                create_session(tx, task_id=tk, agent_id=agt_id, priority_lane=1, clock=clock)
            t_free = new_id("task")
            tx.execute(
                "INSERT INTO tasks (task_id, title, description, status, priority_lane, "
                "owner_agent_id, git_branch, base_commit_sha, version, created_at, updated_at) "
                "VALUES (?, 'FreeTask', '', 'running', 2, ?, 'task/free', ?, 1, ?, ?);",
                (t_free, agt_free, "a" * 40, now_iso, now_iso),
            )
            s_free = create_session(
                tx, task_id=t_free, agent_id=agt_free, priority_lane=2, clock=clock
            )
            claimed_free = claim_next_runnable_session(
                tx,
                worker_id="w4",
                lease_ttl_seconds=60,
                max_concurrent_sessions=4,
                clock=clock,
            )
            assert claimed_free is not None
            assert claimed_free.session_id == s_free.session_id
    finally:
        db.close()


def test_child_spawn_wait_wakeup_warm_resume_and_terminal_cascade(
    tmp_path: pathlib.Path,
) -> None:
    """Verify monotonic child spawn, blind projection, warm resume, & failed/cancelled cascade."""
    cid = new_id("company")
    clock = FixedClock(datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC))
    now_iso = format_utc(clock.now_utc())
    db = CompanyDatabase(tmp_path / "companies" / cid)
    try:
        with db.write_tx() as tx:
            insert_company_bootstrap(
                tx,
                company_id=cid,
                slug="acme",
                name="Acme",
                policy=CompanyPolicy(),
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
            tid = new_id("task")
            tx.execute(
                "INSERT INTO agents (agent_id, slug, name, role_summary, status, model_preference, "
                "policy_json, version, created_at, updated_at) "
                "VALUES (?, 'ops', 'Ops', '', 'active', 'm1', '{}', 1, ?, ?);",
                (agt_id, now_iso, now_iso),
            )
            tx.execute(
                "INSERT INTO tasks (task_id, title, description, status, priority_lane, "
                "owner_agent_id, git_branch, base_commit_sha, version, created_at, updated_at) "
                "VALUES (?, 'Parent', '', 'running', 2, ?, 'task/p', ?, 1, ?, ?);",
                (tid, agt_id, "a" * 40, now_iso, now_iso),
            )
            parent = create_session(tx, task_id=tid, agent_id=agt_id, priority_lane=2, clock=clock)
            tx.execute(
                "UPDATE sessions SET status = 'running', lease_epoch = 1 WHERE session_id = ?;",
                (parent.session_id,),
            )

            # Spawning standard child fails monotonic isolation.
            with pytest.raises(AuthorizationError):
                spawn_child_session_in_tx(
                    tx,
                    parent_session_id=parent.session_id,
                    expected_parent_lease_epoch=1,
                    requested_scope_raw="standard",
                    prompt="nope",
                    fresh_context=False,
                    model_override=None,
                    limits=None,
                    max_child_depth=2,
                    max_children_per_session=4,
                    clock=clock,
                )

            # Stale lease epoch cannot spawn children.
            with pytest.raises(ConflictError):
                spawn_child_session_in_tx(
                    tx,
                    parent_session_id=parent.session_id,
                    expected_parent_lease_epoch=99,
                    requested_scope_raw="read_only",
                    prompt="stale",
                    fresh_context=False,
                    model_override=None,
                    limits=None,
                    max_child_depth=2,
                    max_children_per_session=4,
                    clock=clock,
                )

            blind = spawn_child_session_in_tx(
                tx,
                parent_session_id=parent.session_id,
                expected_parent_lease_epoch=1,
                requested_scope_raw="workspace_blind",
                prompt="Search market",
                fresh_context=False,
                model_override=None,
                limits={
                    "output_schema": {
                        "type": "object",
                        "properties": {"score": {"type": "integer"}},
                    }
                },
                max_child_depth=2,
                max_children_per_session=4,
                clock=clock,
            )
            assert blind.isolation_scope == "workspace_blind"
            assert blind.depth == 1

            # Park parent waiting_async on blind child.
            wait_spec = (
                '{"wait_tool_call_id":"tc_wait_1","mode":"all",'
                f'"child_session_ids":["{blind.session_id}"],"child_task_ids":[]}}'
            )
            tx.execute(
                "UPDATE sessions SET status = 'waiting_async', wait_spec_json = ?, "
                "wait_expires_at = ? WHERE session_id = ?;",
                (wait_spec, format_utc(clock.now_utc() + timedelta(hours=1)), parent.session_id),
            )
            # Worker-fenced terminal transition MUST reject non-running session even with epoch=1!
            with pytest.raises(ConflictError):
                transition_session_terminal(
                    tx,
                    session_id=parent.session_id,
                    target_status="completed",
                    trace_id="trc_stale",
                    clock=clock,
                    expected_lease_epoch=1,
                )
            assert evaluate_waiting_session(tx, session_id=parent.session_id, clock=clock) is False

            # Blind child emits JSON output -> wakes parent atomically with untrusted taint.
            append_session_event(
                tx,
                session_id=blind.session_id,
                event_type="llm_output",
                provenance="untrusted_external",
                payload={"text": '{"score": 95}'},
                clock=clock,
            )
            _, _ = transition_session_terminal(
                tx,
                session_id=blind.session_id,
                target_status="completed",
                trace_id="trc_1",
                clock=clock,
            )
            woken_parent = get_session(tx, parent.session_id)
            assert woken_parent.status == "queued"
            parent_events = list_all_session_events(tx, session_id=parent.session_id)
            assert parent_events[-1].event_type == "tool_result"
            assert parent_events[-1].provenance == "untrusted_external"

            # Queued (non-running) parent CANNOT warm-resume child!
            with pytest.raises(ConflictError):
                warm_resume_child_session(
                    tx,
                    parent_session_id=parent.session_id,
                    expected_parent_lease_epoch=woken_parent.lease_epoch,
                    child_session_id=blind.session_id,
                    message="Queued cannot steer",
                    clock=clock,
                )

            # Re-claim parent to running -> warm resume completed child succeeds!
            running_parent = claim_next_runnable_session(
                tx,
                worker_id="w_parent",
                lease_ttl_seconds=60,
                max_concurrent_sessions=4,
                clock=clock,
            )
            assert running_parent is not None
            assert running_parent.session_id == parent.session_id
            resumed = warm_resume_child_session(
                tx,
                parent_session_id=parent.session_id,
                expected_parent_lease_epoch=running_parent.lease_epoch,
                child_session_id=blind.session_id,
                message="Follow up",
                clock=clock,
            )
            assert resumed.status == "queued"

            # Terminal failure on parent cascades active child + cancels pending proposals!
            tx.execute(
                "UPDATE sessions SET sandbox_id = 'sbx_child' WHERE session_id = ?;",
                (blind.session_id,),
            )
            tx.execute(
                "INSERT INTO proposals (proposal_id, task_id, session_id, stop_kind, action_kind, "
                "required_role, summary, proposed_action_json, payload_sha256, status, "
                "expires_at, created_at) "
                "VALUES (?, ?, ?, 'authority_expansion', 'gated_merge', 'operator', "
                "'Pending', '{}', ?, 'pending', ?, ?);",
                (
                    new_id("proposal"),
                    tid,
                    parent.session_id,
                    "b" * 64,
                    format_utc(clock.now_utc() + timedelta(hours=1)),
                    now_iso,
                ),
            )
            failed_parent, sandboxes = transition_session_terminal(
                tx,
                session_id=parent.session_id,
                target_status="failed",
                trace_id="trc_fail",
                clock=clock,
            )
            assert failed_parent.status == "failed"
            assert "sbx_child" in sandboxes
            assert get_session(tx, blind.session_id).status == "cancelled"
            prop_row = tx.fetchone(
                "SELECT status FROM proposals WHERE session_id = ?;", (parent.session_id,)
            )
            assert prop_row is not None
            assert prop_row["status"] == "cancelled"

            # Terminal parent cannot warm-resume or spawn children.
            with pytest.raises(ConflictError):
                warm_resume_child_session(
                    tx,
                    parent_session_id=parent.session_id,
                    expected_parent_lease_epoch=failed_parent.lease_epoch,
                    child_session_id=blind.session_id,
                    message="too late",
                    clock=clock,
                )
            with pytest.raises(ConflictError):
                spawn_child_session_in_tx(
                    tx,
                    parent_session_id=parent.session_id,
                    expected_parent_lease_epoch=failed_parent.lease_epoch,
                    requested_scope_raw="read_only",
                    prompt="orphan",
                    fresh_context=False,
                    model_override=None,
                    limits=None,
                    max_child_depth=2,
                    max_children_per_session=4,
                    clock=clock,
                )

            # Expired waiting_async session wakes cleanly via sweeper.
            s_exp = create_session(tx, task_id=tid, agent_id=agt_id, priority_lane=2, clock=clock)
            tx.execute(
                "UPDATE sessions SET status = 'waiting_async', "
                'wait_spec_json = \'{"wait_tool_call_id":"tc_t","mode":"all",'
                '"child_session_ids":[],"child_task_ids":[]}\', '
                "wait_expires_at = ? WHERE session_id = ?;",
                (format_utc(clock.now_utc() - timedelta(seconds=1)), s_exp.session_id),
            )
            assert sweep_expired_waiting_sessions(tx, clock=clock) == 1
            assert get_session(tx, s_exp.session_id).status == "queued"
    finally:
        db.close()


def test_wait_target_ownership_scope_and_blob_spill_propagation(tmp_path: pathlib.Path) -> None:
    """Verify wait-target direct-child enforcement, scope guard, & BlobStore spill cap."""
    cid = new_id("company")
    clock = FixedClock(datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC))
    now_iso = format_utc(clock.now_utc())
    db = CompanyDatabase(tmp_path / "companies" / cid)
    blobs = LocalBlobStore(tmp_path / "blobs")
    scrubber = SecretScrubber(("synthetic-child-secret-42",))
    try:
        with db.write_tx() as tx:
            insert_company_bootstrap(
                tx,
                company_id=cid,
                slug="acme",
                name="Acme",
                policy=CompanyPolicy(),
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
            t_main, t_other = new_id("task"), new_id("task")
            tx.execute(
                "INSERT INTO agents (agent_id, slug, name, role_summary, status, model_preference, "
                "policy_json, version, created_at, updated_at) "
                "VALUES (?, 'ops', 'Ops', '', 'active', 'm1', '{}', 1, ?, ?);",
                (agt_id, now_iso, now_iso),
            )
            for tid, br in ((t_main, "task/main"), (t_other, "task/other")):
                tx.execute(
                    "INSERT INTO tasks (task_id, title, description, status, priority_lane, "
                    "owner_agent_id, git_branch, base_commit_sha, version, created_at, updated_at) "
                    "VALUES (?, 'T', '', 'running', 2, ?, ?, ?, 1, ?, ?);",
                    (tid, agt_id, br, "a" * 40, now_iso, now_iso),
                )
            p1 = create_session(tx, task_id=t_main, agent_id=agt_id, priority_lane=2, clock=clock)
            other = create_session(
                tx, task_id=t_other, agent_id=agt_id, priority_lane=2, clock=clock
            )
            tx.execute(
                "UPDATE sessions SET status = 'running', lease_epoch = 1 WHERE session_id = ?;",
                (p1.session_id,),
            )
            ro_child = spawn_child_session_in_tx(
                tx,
                parent_session_id=p1.session_id,
                expected_parent_lease_epoch=1,
                requested_scope_raw="read_only",
                prompt="Analyze",
                fresh_context=False,
                model_override=None,
                limits=None,
                max_child_depth=2,
                max_children_per_session=4,
                clock=clock,
            )
            blind_child = spawn_child_session_in_tx(
                tx,
                parent_session_id=p1.session_id,
                expected_parent_lease_epoch=1,
                requested_scope_raw="workspace_blind",
                prompt="Research",
                fresh_context=False,
                model_override=None,
                limits={
                    "output_schema": {
                        "type": "object",
                        "properties": {"body": {"type": "string"}},
                    }
                },
                max_child_depth=2,
                max_children_per_session=4,
                clock=clock,
            )

            # 1. Non-owned session or non-owned task wait targets are rejected!
            with pytest.raises(AuthorizationError):
                inspect_wait_targets(
                    tx,
                    waiting_session=get_session(tx, p1.session_id),
                    child_session_ids=[other.session_id],
                    child_task_ids=[],
                )
            with pytest.raises(AuthorizationError):
                inspect_wait_targets(
                    tx,
                    waiting_session=get_session(tx, p1.session_id),
                    child_session_ids=[],
                    child_task_ids=[t_other],
                )
            # 2. read_only child CANNOT wait on child_task_ids!
            with pytest.raises(AuthorizationError):
                inspect_wait_targets(
                    tx,
                    waiting_session=get_session(tx, ro_child.session_id),
                    child_session_ids=[],
                    child_task_ids=[t_other],
                )

            # 3. Oversized read_only & blind outputs spill scrubbed to BlobStore under 512B cap!
            wait_spec = json.dumps(
                {
                    "wait_tool_call_id": "tc_spill",
                    "mode": "all",
                    "child_session_ids": [ro_child.session_id, blind_child.session_id],
                    "child_task_ids": [],
                }
            )
            tx.execute(
                "UPDATE sessions SET status = 'waiting_async', wait_spec_json = ?, "
                "wait_expires_at = ? WHERE session_id = ?;",
                (wait_spec, format_utc(clock.now_utc() + timedelta(hours=1)), p1.session_id),
            )
            append_session_event(
                tx,
                session_id=ro_child.session_id,
                event_type="llm_output",
                provenance="internal_workspace",
                payload={"text": "synthetic-child-secret-42 " + ("R" * 1500)},
                clock=clock,
            )
            append_session_event(
                tx,
                session_id=blind_child.session_id,
                event_type="llm_output",
                provenance="untrusted_external",
                payload={"text": json.dumps({"body": "B" * 1500})},
                clock=clock,
            )
            transition_session_terminal(
                tx,
                session_id=ro_child.session_id,
                target_status="completed",
                trace_id="trc_ro",
                clock=clock,
                max_child_result_bytes=512,
                scrubber=scrubber,
                blob_store=blobs,
                company_id=cid,
            )
            transition_session_terminal(
                tx,
                session_id=blind_child.session_id,
                target_status="completed",
                trace_id="trc_bl",
                clock=clock,
                max_child_result_bytes=512,
                scrubber=scrubber,
                blob_store=blobs,
                company_id=cid,
            )
            assert get_session(tx, p1.session_id).status == "queued"
            wake_ev = list_all_session_events(tx, session_id=p1.session_id)[-1]
            payload = json.loads(wake_ev.payload_json)
            for target in payload["targets"]:
                out = target["output"]
                assert isinstance(out, dict)
                assert out["truncated"] is True
                assert out["blob_id"] is not None
                assert len(canonical_json_dumps(out).encode("utf-8")) <= 512
                raw_blob, _ = blobs.get(cid, out["blob_id"])
                assert b"synthetic-child-secret-42" not in raw_blob
                assert len(raw_blob) > 512
    finally:
        db.close()
