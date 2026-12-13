"""Exercise the real publication boundary and convergence using committed Git and SQLite."""

from __future__ import annotations

import json
from contextlib import closing
from datetime import timedelta
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest

from sourdough.company.lifecycle_sink import SqlCompanyLifecycleSink
from sourdough.company.merge_gate import MergeGateService
from sourdough.company.task_control import cancel_task_coordinated
from sourdough.company.task_handoff import update_or_handoff_task
from sourdough.company.task_steer import steer_task
from sourdough.company.tasks import (
    create_task,
    get_task,
    prepare_task_creation_git_context,
    require_settled_dependents,
)
from sourdough.foundation.errors import ConflictError
from sourdough.foundation.ports import FileChange
from sourdough.foundation.types import CancellationToken
from sourdough.runtime.runner_convergence import converge_interrupted_tool_calls
from sourdough.runtime.sessions import (
    append_session_event,
    claim_next_runnable_session,
    get_session,
    list_all_session_events,
    task_has_untrusted_external,
)
from tests.unit.test_company_use_cases_monitor import _bootstrap

if TYPE_CHECKING:
    from pathlib import Path

    from sourdough.company.tasks import TaskRecord
    from sourdough.foundation.clock import Clock, FixedClock
    from sourdough.platform.db.runtime import CompanyDatabase
    from sourdough.runtime.sessions import SessionRecord


class _InterruptedError(Exception):
    """Stop at the Git boundary without advancing the session journal."""


@pytest.mark.parametrize(
    "case", ["ordinary", "edit", "steer", "combined", "dependency", "unlanded", "cancel", "nested"]
)
async def test_publication_only_completes_the_submitted_work(tmp_path: Path, case: str) -> None:
    """Resume an interrupted task_complete and inspect the original and any continuation."""
    cid, clock, cfg, db, git, blobs, _, _, sandbox, _, owner, agent = _bootstrap(tmp_path)
    member, device = owner.member.member_id, owner.device.device_id
    original, correction = "Publish V1 to version.txt", "Replace version.txt with V2"

    def gate() -> MergeGateService:
        return MergeGateService(
            company_id=cid,
            db=db,
            git=git,
            sandbox=sandbox,
            config=cfg,
            clock=clock,
            blob_store=blobs,
        )

    def new_task(parent: str | None = None) -> TaskRecord:
        base = prepare_task_creation_git_context(git, company_id=cid)
        with db.write_tx() as tx:
            return create_task(
                tx,
                git_context=base,
                title="Release",
                description=original,
                clock=clock,
                config=cfg,
                actor_type="member",
                actor_id=member,
                trace_id="trc_new",
                parent_task_id=parent,
            )[0]

    with closing(db):
        parent = new_task() if case == "nested" else None
        if parent is not None:
            with db.write_tx() as tx:
                tx.execute(
                    "UPDATE sessions SET not_before_at='2027-01-01T00:00:00.000000Z' "
                    "WHERE task_id=?;",
                    (parent.task_id,),
                )
        task = new_task(parent.task_id if parent else None)
        tid = task.task_id
        with db.write_tx() as tx:
            session = claim_next_runnable_session(
                tx, worker_id="writer", lease_ttl_seconds=60, max_concurrent_sessions=1, clock=clock
            )
            assert session is not None
            sid = session.session_id
            append_session_event(
                tx,
                session_id=sid,
                event_type="system_notice",
                provenance="untrusted_external",
                payload={"text": "Original context"},
                clock=clock,
            )
            append_session_event(
                tx,
                session_id=sid,
                event_type="llm_output",
                provenance="internal_workspace",
                payload={
                    "tool_calls": [
                        {"tool_call_id": "publish", "name": "task_complete", "arguments": {}}
                    ]
                },
                clock=clock,
            )
        git.create_branch(cid, task.git_branch, task.base_commit_sha)
        git.commit_tree(
            cid,
            task.git_branch,
            task.base_commit_sha,
            (FileChange(path="version.txt", content=b"V1"),),
            message="V1",
            author_name="Worker",
            author_email="worker@example.test",
        )
        merge = git.merge_branch

        def interrupt(*args: str, **kwargs: str) -> str:
            if case != "unlanded":
                merge(*args, **kwargs)
            raise _InterruptedError

        with (
            patch.object(git, "merge_branch", side_effect=interrupt),
            pytest.raises(_InterruptedError),
        ):
            await gate().run_task_complete(
                task_id=tid,
                session_id=sid,
                agent_id=agent,
                lease_epoch=session.lease_epoch,
                summary="V1",
                trace_id="trc_publish",
                tool_call_id="publish",
            )
        landed = git.head_sha(cid, "main")
        if case in {"dependency", "unlanded"}:
            with pytest.raises(ConflictError) as conflict:
                new_task(tid)
            assert conflict.value.code == "merge_in_progress"
            assert new_task().status == "open"
        _submit_changes(db, clock, case, task, member, device, correction)
        if case == "cancel":
            cancelled, _ = cancel_task_coordinated(
                db,
                company_id=cid,
                git=git,
                task_id=tid,
                actor_type="member",
                actor_id=member,
                clock=clock,
                trace_id="trc_cancel",
            )
            assert cancelled.rollback_ref == landed
            assert cancelled.description == original
            _assert_follow_up(db, clock, case, tid, landed, correction)
            return
        session = _reclaim_after_expiry(db, clock, session) if case == "edit" else session
        result = await converge_interrupted_tool_calls(
            db,
            recover_task_completion=gate().recover_task_completion,
            git=git,
            company_id=cid,
            session_id=sid,
            lease_epoch=session.lease_epoch,
            trace_id="trc_restart",
            cancel_token=CancellationToken(),
            config=cfg,
            clock=clock,
            company_sink=SqlCompanyLifecycleSink(),
            sandbox=sandbox,
        )
        assert git.head_sha(cid, "main") == landed
        if case == "unlanded":
            assert result is None
            assert landed == task.base_commit_sha
            assert new_task(tid).parent_task_id == tid
            return
        assert result is not None
        assert result.kind == "completed"
        assert git.read_file(cid, "main", "version.txt") == b"V1"
        with db.read_conn() as ro:
            completed = get_session(ro, sid)
            published = get_task(ro, tid)
            assert published.rollback_ref == landed
            assert published.status == "done"
            assert published.description == original
        assert await gate().recover_task_completion(completed, "publish", "trc_replay")
        _assert_follow_up(db, clock, case, tid, landed, correction)


def _submit_changes(
    db: CompanyDatabase,
    clock: Clock,
    case: str,
    task: TaskRecord,
    member: str,
    device: str,
    correction: str,
) -> None:
    tid = task.task_id
    with db.write_tx() as tx:
        if case in {"edit", "combined", "cancel"}:
            update_or_handoff_task(
                tx,
                task_id=tid,
                expected_version=task.version,
                actor_id=member,
                device_id=device,
                description=correction,
                trace_id="trc_edit",
                clock=clock,
            )
        if case in {"steer", "combined", "unlanded", "nested"}:
            steer_task(
                tx,
                task_id=tid,
                message="Confirm V2" if case == "combined" else correction,
                member_id=member,
                device_id=device,
                trace_id="trc_steer",
                clock=clock,
            )
        if case == "combined":
            update_or_handoff_task(
                tx,
                task_id=tid,
                expected_version=get_task(tx, tid).version,
                actor_id=member,
                device_id=device,
                priority_lane=2,
                trace_id="trc_priority",
                clock=clock,
            )
            tx.execute("UPDATE company SET paused=1;")


def _assert_follow_up(
    db: CompanyDatabase, clock: Clock, case: str, tid: str, landed: str | None, correction: str
) -> None:
    with db.write_tx() as tx:
        if case == "combined":
            assert (
                claim_next_runnable_session(
                    tx,
                    worker_id="next",
                    lease_ttl_seconds=60,
                    max_concurrent_sessions=1,
                    clock=clock,
                )
                is None
            )
            tx.execute("UPDATE company SET paused=0;")
        follow = claim_next_runnable_session(
            tx, worker_id="next", lease_ttl_seconds=60, max_concurrent_sessions=1, clock=clock
        )
        if case in {"ordinary", "cancel"}:
            assert follow is None
            return
        assert follow is not None
        assert follow.task_id != tid
        successor = get_task(tx, follow.task_id)
        if case != "dependency":
            assert task_has_untrusted_external(tx, successor.task_id)
            assert successor.origin_task_id == tid
            assert successor.base_commit_sha == landed
            assert successor.rollback_ref is None
            if case == "nested":
                parent_id = get_task(tx, tid).parent_task_id
                assert parent_id is not None
                assert successor.parent_task_id == parent_id
                assert successor.depth == 1
                with pytest.raises(ConflictError) as blocked:
                    require_settled_dependents(tx, parent_id)
                assert blocked.value.code == "dependent_child_tasks_active"
            events = list_all_session_events(tx, session_id=follow.session_id)
            texts = [
                json.loads(e.payload_json)["text"] for e in events if e.event_type == "turn_input"
            ]
            if case in {"edit", "combined"}:
                assert successor.description == correction
                assert "Published assignment: Release — Publish V1 to version.txt" in texts[0]
                assert (
                    f"Updated assignment ({successor.task_id}): Release — {correction}" in texts[0]
                )
                assert "Task updated (description)" in texts[1]
                assert f"task_query(task_id='{successor.task_id}')" in texts[1]
            else:
                assert "Published assignment: Release" in texts[0]
                assert texts[1:] == [correction]
                assert events[1].input_kind == "carried_forward"
            if case == "combined":
                assert texts[2] == "Confirm V2"
                assert events[2].provenance == "human_judgment"
                assert events[2].input_kind == "carried_forward"
                assert "Task updated (priority)" in texts[3]
                assert successor.priority_lane == 2
        assert (
            claim_next_runnable_session(
                tx,
                worker_id="other",
                lease_ttl_seconds=60,
                max_concurrent_sessions=4,
                clock=clock,
            )
            is None
        )


def _reclaim_after_expiry(
    db: CompanyDatabase, clock: FixedClock, session: SessionRecord
) -> SessionRecord:
    clock.advance(timedelta(seconds=61))
    with db.write_tx() as tx:
        reclaimed = claim_next_runnable_session(
            tx,
            worker_id="replacement",
            lease_ttl_seconds=60,
            max_concurrent_sessions=1,
            clock=clock,
        )
        assert reclaimed is not None
        assert reclaimed.session_id == session.session_id
        assert reclaimed.lease_epoch > session.lease_epoch
        return reclaimed


def test_successor_opening_text_scrubs_boundary_secret_even_without_scrubber() -> None:
    """Static credentials straddling the truncation boundary must scrub even if `scrubber=None`."""
    from sourdough.company.task_publication import _successor_opening_text

    secret = "sk" + "-ant-" + "1234567890abcdef1234567890"
    prefix = "A" * 218
    text = _successor_opening_text(
        origin_task_id="tsk_orig",
        commit_sha="a" * 40,
        next_task_id="tsk_next",
        submitted_title="Release",
        submitted_description=f"{prefix} {secret} tail",
        current_title="Release",
        current_description="Updated scope",
        edited=True,
        scrubber=None,
    )
    assert "sk-ant-" not in text
    assert "[REDACTED:secret]" in text
