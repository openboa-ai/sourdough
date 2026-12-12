"""Unit tests for L4 `TaskRecord` bounded queries and tamper-evident peer attestations."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest

from sourdough.adapters.git_dulwich import DulwichGitProvider
from sourdough.company.task_attestations import (
    find_latest_distinct_peer_attestation,
    get_task,
    list_tasks,
    record_workspace_attestation,
    verify_and_record_workspace_attestation,
    verify_attestation_candidate_diff,
)
from sourdough.foundation.clock import FixedClock, format_utc
from sourdough.foundation.errors import AuthorizationError, ConflictError
from sourdough.foundation.ids import new_id
from sourdough.foundation.ports import FileChange
from sourdough.foundation.types import CompanyPolicy, sha256_hex
from sourdough.platform.db.runtime import CompanyDatabase
from sourdough.platform.sovereignty import insert_company_bootstrap
from sourdough.runtime.session_store import append_session_event, create_session

if TYPE_CHECKING:
    import pathlib


def test_task_queries_and_distinct_peer_attestation_lifecycle(tmp_path: pathlib.Path) -> None:
    """Verify bounded task list, stale digest rejection, blind/spoof blocks, & latest peer win."""
    cid = new_id("company")
    clock = FixedClock(datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC))
    now_iso = format_utc(clock.now_utc())
    db = CompanyDatabase(tmp_path / "companies" / cid)
    git = DulwichGitProvider(tmp_path / "git")
    try:
        main0 = git.init_company_repo(cid)
        assert main0 is not None
        git.create_branch(cid, "task/t1", main0)
        git.commit_tree(
            cid,
            "task/t1",
            main0,
            (FileChange(path="src/app.py", content=b"print('hi')\n"),),
            author_name="Author",
            author_email="a@local",
            message="add app",
        )
        live_diff = git.diff(cid, "main", "task/t1")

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
            author_id, peer_id = new_id("agent"), new_id("agent")
            for aid, slug in ((author_id, "author"), (peer_id, "reviewer")):
                tx.execute(
                    "INSERT INTO agents (agent_id, slug, name, role_summary, status, "
                    "model_preference, policy_json, version, created_at, updated_at) "
                    "VALUES (?, ?, ?, '', 'active', 'm1', '{}', 1, ?, ?);",
                    (aid, slug, slug, now_iso, now_iso),
                )
            t1, t2 = new_id("task"), new_id("task")
            tx.execute(
                "INSERT INTO tasks (task_id, title, description, status, priority_lane, "
                "owner_agent_id, git_branch, base_commit_sha, version, created_at, updated_at) "
                "VALUES (?, 'Build', '', 'running', 2, ?, 'task/t1', ?, 1, ?, ?);",
                (t1, author_id, main0, now_iso, now_iso),
            )
            tx.execute(
                "INSERT INTO tasks (task_id, title, description, status, priority_lane, "
                "owner_agent_id, git_branch, base_commit_sha, version, created_at, updated_at) "
                "VALUES (?, 'Review', '', 'running', 2, ?, 'task/t2', ?, 1, ?, ?);",
                (t2, peer_id, main0, now_iso, now_iso),
            )
            assert get_task(tx, t1).title == "Build"
            page = list_tasks(tx, limit=1)
            assert len(page.items) == 1
            assert page.has_more is True

            s_author = create_session(
                tx, task_id=t1, agent_id=author_id, priority_lane=2, clock=clock
            )
            s_peer = create_session(tx, task_id=t2, agent_id=peer_id, priority_lane=2, clock=clock)
            s_blind = create_session(
                tx,
                task_id=t2,
                agent_id=peer_id,
                priority_lane=2,
                parent_session_id=s_peer.session_id,
                isolation_scope="workspace_blind",
                depth=1,
                clock=clock,
            )
            verified = verify_attestation_candidate_diff(
                git,
                company_id=cid,
                target_branch="task/t1",
                reviewed_diff_digest_sha256=live_diff.diff_digest_sha256,
            )

            # 0. Queued (non-running) reviewer session CANNOT record attestations!
            with pytest.raises(ConflictError):
                record_workspace_attestation(
                    tx,
                    attester_session_id=s_peer.session_id,
                    attester_agent_id=peer_id,
                    expected_lease_epoch=0,
                    target_task_id=t1,
                    verified_diff=verified,
                    reviewed_diff_digest_sha256=live_diff.diff_digest_sha256,
                    outcome="approved",
                    summary="unclaimed",
                    trace_id="trc_0",
                    clock=clock,
                )

            # Promote sessions to running at lease_epoch=1.
            for sid in (s_author.session_id, s_peer.session_id, s_blind.session_id):
                tx.execute(
                    "UPDATE sessions SET status = 'running', lease_epoch = 1 WHERE session_id = ?;",
                    (sid,),
                )

            # 1. Spoofed attester_agent_id or workspace_blind session fails closed.
            with pytest.raises(AuthorizationError):
                record_workspace_attestation(
                    tx,
                    attester_session_id=s_author.session_id,
                    attester_agent_id=peer_id,
                    expected_lease_epoch=1,
                    target_task_id=t1,
                    verified_diff=verified,
                    reviewed_diff_digest_sha256=live_diff.diff_digest_sha256,
                    outcome="approved",
                    summary="spoof",
                    trace_id="trc_1",
                    clock=clock,
                )
            with pytest.raises(AuthorizationError):
                record_workspace_attestation(
                    tx,
                    attester_session_id=s_blind.session_id,
                    attester_agent_id=peer_id,
                    expected_lease_epoch=1,
                    target_task_id=t1,
                    verified_diff=verified,
                    reviewed_diff_digest_sha256=live_diff.diff_digest_sha256,
                    outcome="approved",
                    summary="blind",
                    trace_id="trc_2",
                    clock=clock,
                )

            # 2. Stale digest or wrong branch verified_diff conflicts.
            with pytest.raises(ConflictError):
                verify_attestation_candidate_diff(
                    git,
                    company_id=cid,
                    target_branch="task/t1",
                    reviewed_diff_digest_sha256="0" * 64,
                )
            with pytest.raises(ConflictError):
                record_workspace_attestation(
                    tx,
                    attester_session_id=s_peer.session_id,
                    attester_agent_id=peer_id,
                    expected_lease_epoch=1,
                    target_task_id=t2,  # verified is for task/t1, NOT task/t2!
                    verified_diff=verified,
                    reviewed_diff_digest_sha256=live_diff.diff_digest_sha256,
                    outcome="approved",
                    summary="wrong task",
                    trace_id="trc_3b",
                    clock=clock,
                )

            # 3. Author's own approval does NOT satisfy distinct peer attestation.
            record_workspace_attestation(
                tx,
                attester_session_id=s_author.session_id,
                attester_agent_id=author_id,
                expected_lease_epoch=1,
                target_task_id=t1,
                verified_diff=verified,
                reviewed_diff_digest_sha256=live_diff.diff_digest_sha256,
                outcome="approved",
                summary="self review",
                trace_id="trc_4",
                clock=clock,
            )
            assert (
                find_latest_distinct_peer_attestation(
                    tx,
                    target_task_id=t1,
                    owner_agent_id=author_id,
                    diff_digest_sha256=live_diff.diff_digest_sha256,
                )
                is None
            )

            # 4. Fixed-clock cross-session supersession: higher event_seq in s_peer approves,
            #    then LOWER event_seq=1 in a second session s_peer_2 at the EXACT same clock
            #    rejects -> cross-session rowid ordering ensures the later rejection wins!
            for _ in range(5):
                append_session_event(
                    tx,
                    session_id=s_peer.session_id,
                    event_type="system_notice",
                    provenance="internal_workspace",
                    payload={"text": "pad"},
                    clock=clock,
                )
            record_workspace_attestation(
                tx,
                attester_session_id=s_peer.session_id,
                attester_agent_id=peer_id,
                expected_lease_epoch=1,
                target_task_id=t1,
                verified_diff=verified,
                reviewed_diff_digest_sha256=live_diff.diff_digest_sha256,
                outcome="approved",
                summary="looks good",
                trace_id="trc_5",
                clock=clock,
            )
            found = find_latest_distinct_peer_attestation(
                tx,
                target_task_id=t1,
                owner_agent_id=author_id,
                diff_digest_sha256=live_diff.diff_digest_sha256,
            )
            assert found is not None
            assert found["attester_agent_id"] == peer_id

            s_peer_child = create_session(
                tx,
                task_id=t2,
                agent_id=peer_id,
                priority_lane=2,
                parent_session_id=s_peer.session_id,
                isolation_scope="read_only",
                depth=1,
                clock=clock,
            )
            tx.execute(
                "UPDATE sessions SET status = 'running', lease_epoch = 1 WHERE session_id = ?;",
                (s_peer_child.session_id,),
            )
            # Notice: clock did NOT advance, and s_peer_child has event_seq=1 < s_peer event_seq=6!
            record_workspace_attestation(
                tx,
                attester_session_id=s_peer_child.session_id,
                attester_agent_id=peer_id,
                expected_lease_epoch=1,
                target_task_id=t1,
                verified_diff=verified,
                reviewed_diff_digest_sha256=live_diff.diff_digest_sha256,
                outcome="rejected",
                summary="same-timestamp supersession",
                trace_id="trc_6",
                clock=clock,
            )
            assert (
                find_latest_distinct_peer_attestation(
                    tx,
                    target_task_id=t1,
                    owner_agent_id=author_id,
                    diff_digest_sha256=live_diff.diff_digest_sha256,
                )
                is None
            )

            # 5. Another peer's valid approval is NEVER hidden behind >500 rejections from peer 1!
            peer2_id = new_id("agent")
            t3 = new_id("task")
            tx.execute(
                "INSERT INTO agents (agent_id, slug, name, role_summary, status, "
                "model_preference, policy_json, version, created_at, updated_at) "
                "VALUES (?, 'reviewer2', 'reviewer2', '', 'active', 'm1', '{}', 1, ?, ?);",
                (peer2_id, now_iso, now_iso),
            )
            tx.execute(
                "INSERT INTO tasks (task_id, title, description, status, priority_lane, "
                "owner_agent_id, git_branch, base_commit_sha, version, created_at, updated_at) "
                "VALUES (?, 'Review2', '', 'running', 2, ?, 'task/t3', ?, 1, ?, ?);",
                (t3, peer2_id, main0, now_iso, now_iso),
            )
            s_peer2 = create_session(
                tx, task_id=t3, agent_id=peer2_id, priority_lane=2, clock=clock
            )
            tx.execute(
                "UPDATE sessions SET status = 'running', lease_epoch = 1 WHERE session_id = ?;",
                (s_peer2.session_id,),
            )
            record_workspace_attestation(
                tx,
                attester_session_id=s_peer2.session_id,
                attester_agent_id=peer2_id,
                expected_lease_epoch=1,
                target_task_id=t1,
                verified_diff=verified,
                reviewed_diff_digest_sha256=live_diff.diff_digest_sha256,
                outcome="approved",
                summary="peer 2 approves",
                trace_id="trc_p2",
                clock=clock,
            )
            clock.advance(timedelta(seconds=5))
            for idx in range(505):
                append_session_event(
                    tx,
                    session_id=s_peer.session_id,
                    event_type="review_attestation",
                    provenance="internal_workspace",
                    payload={
                        "target_task_id": t1,
                        "attester_agent_id": peer_id,
                        "diff_digest_sha256": live_diff.diff_digest_sha256,
                        "outcome": "rejected",
                        "summary": f"spam {idx}",
                    },
                    clock=clock,
                )
            still_found = find_latest_distinct_peer_attestation(
                tx,
                target_task_id=t1,
                owner_agent_id=author_id,
                diff_digest_sha256=live_diff.diff_digest_sha256,
            )
            assert still_found is not None
            assert still_found["attester_agent_id"] == peer2_id

        # 6. End-to-end helper separates Git diff verification outside SQLite write_tx!
        res = verify_and_record_workspace_attestation(
            db,
            company_id=cid,
            git=git,
            attester_session_id=s_peer.session_id,
            attester_agent_id=peer_id,
            expected_lease_epoch=1,
            target_task_id=t1,
            reviewed_diff_digest_sha256=live_diff.diff_digest_sha256,
            outcome="approved",
            summary="outside-tx verified",
            trace_id="trc_e2e",
            clock=clock,
        )
        assert res["outcome"] == "approved"
    finally:
        db.close()
