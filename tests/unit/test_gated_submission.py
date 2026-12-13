"""Exercise submission, terminal conflicts, and worker reuse through the real runner."""

from __future__ import annotations

import contextlib
import json
from typing import TYPE_CHECKING

import pytest

from sourdough.company.lifecycle_sink import SqlCompanyLifecycleSink
from sourdough.company.merge_gate import MergeGateService
from sourdough.company.monitor import CompanyEventBus, CompanyNodeSupervisor
from sourdough.company.task_handoff import update_or_handoff_task
from sourdough.company.tasks import create_task, get_task, prepare_task_creation_git_context
from sourdough.company.tools import CompanyToolDependencies, build_company_tool_registry
from sourdough.company.use_cases import resolve_proposal_use_case
from sourdough.foundation.errors import ConflictError
from sourdough.foundation.ports import FileChange, LlmResponse, LlmToolCall
from sourdough.foundation.scrubbing import SecretScrubber
from sourdough.foundation.types import sha256_hex
from sourdough.runtime.runner import SessionRunner
from sourdough.runtime.sessions import (
    claim_next_runnable_session,
    get_session,
    list_all_session_events,
)
from sourdough.security.audit import append_audit_event
from sourdough.security.gateway import OutboundTrafficGuard
from sourdough.security.proposals import get_proposal
from tests.fakes.llm import ScriptedLlmGateway
from tests.unit.test_company_use_cases_monitor import _bootstrap

if TYPE_CHECKING:
    from pathlib import Path

    from sourdough.company.tasks import PreparedTaskGitContext
    from sourdough.foundation.clock import Clock
    from sourdough.foundation.config import RuntimeConfig
    from sourdough.foundation.types import PriorityLane
    from sourdough.platform.db.runtime import CompanyDatabase


@pytest.mark.parametrize(
    ("action", "lane"),
    [("gated_merge", 1), ("deadlock_retry", 1), ("cancel", 3)],
)
async def test_terminal_submission_ends_the_tool_batch(
    tmp_path: Path, action: str, lane: PriorityLane
) -> None:
    """A pending merge ends its session successfully. Exhausted retries still fail."""
    cid, clock, cfg, db, git, blobs, _, secrets, sandbox, owner, _, _ = _bootstrap(
        tmp_path, concurrency=1
    )
    cfg = cfg.model_copy(update={"max_merge_rebase_attempts": 1})
    yields: list[tuple[object, object]] = []

    class Events(CompanyEventBus):
        def publish(self, event: str, data: dict[str, object]) -> None:
            if event == "session.yield":
                yields.append((data["session_id"], data["kind"]))

    with contextlib.closing(db):
        gate = MergeGateService(
            company_id=cid,
            db=db,
            git=git,
            sandbox=sandbox,
            config=cfg,
            clock=clock,
            blob_store=blobs,
        )
        deps = CompanyToolDependencies(
            cid, db, git, blobs, sandbox, gate, cfg, clock, SecretScrubber(), OutboundTrafficGuard()
        )
        base = prepare_task_creation_git_context(git, company_id=cid)
        gated = action == "gated_merge"
        with db.write_tx() as tx:
            task, session = create_task(
                tx,
                git_context=base,
                title="Submit",
                description="Update charter",
                clock=clock,
                config=cfg,
                actor_type="member",
                actor_id=owner.member.member_id,
                priority_lane=lane,
                trace_id="trc_submit",
            )
            if gated:
                following, second = create_task(
                    tx,
                    git_context=base,
                    title="Follow",
                    description="Independent work",
                    clock=clock,
                    config=cfg,
                    actor_type="member",
                    actor_id=owner.member.member_id,
                    priority_lane=2,
                    trace_id="trc_follow",
                )
        git.create_branch(cid, task.git_branch, task.base_commit_sha)
        for branch in [task.git_branch] if gated else [task.git_branch, "main"]:
            git.commit_tree(
                cid,
                branch,
                task.base_commit_sha,
                (FileChange(path="COMPANY.md", content=branch.encode()),),
                message="Change charter",
                author_name="Eng",
                author_email="eng@example.test",
            )
        initial_main = git.head_sha(cid)
        draft = git.head_sha(cid, task.git_branch)
        finish = LlmToolCall("submit", "task_complete", {"summary": "Submit"})
        trailing = LlmToolCall(
            "late", "workspace_write", {"path": "workspace/late", "content": "late"}
        )
        llm = ScriptedLlmGateway(
            [LlmResponse("", (finish, trailing), 10, 5, 1), LlmResponse("", (finish,), 10, 5, 1)]
        )
        runner = SessionRunner(
            company_id=cid,
            db=db,
            git=git,
            blob_store=blobs,
            llm=llm,
            sandbox=sandbox,
            tools=build_company_tool_registry(deps),
            recover_task_completion=gate.recover_task_completion,
            config=cfg,
            clock=clock,
            company_sink=SqlCompanyLifecycleSink(),
        )
        supervisor = CompanyNodeSupervisor(
            company_id=cid,
            db=db,
            git=git,
            blob_store=blobs,
            sandbox=sandbox,
            secret_service=secrets,
            merge_gate=gate,
            runner=runner,
            event_bus=Events(),
            config=cfg,
            clock=clock,
            is_serving=lambda: True,
        )

        assert (await supervisor.tick(wait_for_sessions=False)).claimed_sessions == 1
        await supervisor.drain_active_sessions()
        assert git.head_sha(cid) == initial_main
        assert git.head_sha(cid, task.git_branch) == draft
        with db.read_conn() as ro:
            ended = get_session(ro, session.session_id)
            submitted = get_task(ro, task.task_id)
            proposal = ro.fetchone(
                "SELECT proposal_id, action_kind FROM proposals "
                "WHERE task_id=? AND status='pending';",
                (task.task_id,),
            )
            assert submitted.status == ("cancelled" if action == "cancel" else "waiting_human")
            assert (proposal["action_kind"] if proposal else "cancel") == action
            events = list_all_session_events(ro, session_id=session.session_id)
            results = [json.loads(e.payload_json) for e in events if e.event_type == "tool_result"]
            (result,) = results
            assert result["tool_call_id"] == "submit"
            if not gated:
                assert result["status"] == "error"
                assert result["result"]["status"] == "merge_conflict"
                assert result["result"]["conflicting_paths"] == ["COMPANY.md"]
                assert ended.status == "failed"
                assert yields == [(session.session_id, "failed")]
                return
            assert ended.status == "completed"
            assert proposal
            assert submitted.merge_receipt_json
            assert result["result"] == {
                "status": "gated_proposal",
                "proposal_id": proposal["proposal_id"],
            }
            assert yields == [(session.session_id, "completed"), (second.session_id, "completed")]
            assert get_task(ro, following.task_id).status == "done"


@pytest.mark.parametrize(
    "change", ["description", "child", "changed", "legacy", "outstanding", "landed"]
)
async def test_gated_assignment_is_stable_across_approval(tmp_path: Path, change: str) -> None:
    """Reject late edits and children. Reconcile old records against the actual Git result."""
    cid, clock, cfg, db, git, blobs, _, _, sandbox, _, owner, agent = _bootstrap(tmp_path)
    cfg = cfg.model_copy(update={"max_merge_rebase_attempts": 1})
    with contextlib.closing(db):
        gate = MergeGateService(
            company_id=cid,
            db=db,
            git=git,
            sandbox=sandbox,
            config=cfg,
            clock=clock,
            blob_store=blobs,
        )
        base = prepare_task_creation_git_context(git, company_id=cid)
        member = owner.member.member_id
        with db.write_tx() as tx:
            task, _ = create_task(
                tx,
                git_context=base,
                title="Submit",
                description="Edit charter",
                clock=clock,
                config=cfg,
                actor_type="member",
                actor_id=member,
                trace_id="trc_create",
            )
            session = claim_next_runnable_session(
                tx, worker_id="writer", lease_ttl_seconds=60, max_concurrent_sessions=1, clock=clock
            )
            assert session is not None
        git.create_branch(cid, task.git_branch, task.base_commit_sha)
        git.commit_tree(
            cid,
            task.git_branch,
            task.base_commit_sha,
            (FileChange(path="COMPANY.md", content=b"New charter"),),
            message="Update",
            author_name="Eng",
            author_email="eng@example.test",
        )
        outcome = await gate.run_task_complete(
            task_id=task.task_id,
            session_id=session.session_id,
            lease_epoch=session.lease_epoch,
            agent_id=agent,
            summary="Submit",
            trace_id="trc_gate",
        )
        pid = outcome.proposal_id
        assert pid is not None

        def try_change() -> None:
            with db.write_tx() as tx:
                if change == "description":
                    update_or_handoff_task(
                        tx,
                        task_id=task.task_id,
                        expected_version=get_task(tx, task.task_id).version,
                        actor_id=member,
                        device_id=owner.device.device_id,
                        trace_id="trc_edit",
                        clock=clock,
                        description="Different scope",
                    )
                else:
                    create_task(
                        tx,
                        git_context=base,
                        title="New dependency",
                        description="Check",
                        parent_task_id=task.task_id,
                        clock=clock,
                        config=cfg,
                        actor_type="member",
                        actor_id=member,
                        trace_id="trc_child",
                    )

        if change in {"description", "child"}:
            with pytest.raises(ConflictError) as error:
                try_change()
            assert error.value.code == "pending_proposal_active"
        with db.write_tx() as tx:
            if change == "legacy":
                payload = json.loads(get_proposal(tx, pid).proposed_action_json)
                payload.pop("assignment_sha256", None)
                raw = json.dumps(payload)
                tx.execute(
                    "UPDATE proposals SET proposed_action_json=?, payload_sha256=? "
                    "WHERE proposal_id=?;",
                    (raw, sha256_hex(raw), pid),
                )
            resolve_proposal_use_case(
                tx,
                proposal_id=pid,
                decision="approved",
                expected_payload_sha256=get_proposal(tx, pid).payload_sha256,
                caller=owner,
                signature_ed25519="sig",
                signed_envelope_json="{}",
                resolution_note=None,
                cancel_task=False,
                trace_id="trc_approve",
                clock=clock,
            )
        if change in {"description", "child"}:
            with pytest.raises(ConflictError) as error:
                try_change()
            assert error.value.code == "fulfillment_pending"
        if change == "landed":
            git.merge_branch(
                cid,
                task.git_branch,
                task.base_commit_sha,
                pid,
                author_name="Eng",
                author_email="eng@example.test",
                message="Published before restart",
            )
        elif change == "legacy":
            git.commit_tree(
                cid,
                "main",
                task.base_commit_sha,
                (FileChange(path="COMPANY.md", content=b"Concurrent change"),),
                message="Competing charter",
                author_name="Peer",
                author_email="peer@example.test",
            )
        before_fulfillment = git.head_sha(cid)
        _restore_prior_state(db, clock, cfg, task.task_id, base, member, change)
        landed = await gate.fulfill_approved_gated_merge(
            proposal_id=pid, worker_id="resume", trace_id="trc_resume"
        )
        with db.read_conn() as ro:
            final = get_task(ro, task.task_id)
            prop = get_proposal(ro, pid)
            if change in {"changed", "outstanding", "legacy"}:
                assert landed is None
                assert git.head_sha(cid) == before_fulfillment
                assert final.status == "running"
                assert final.merge_rebase_attempts == 0
                assert prop.fulfillment_error == "proposal_stale_assignment"
                assert ro.fetchone(
                    "SELECT count(*) AS n FROM sessions WHERE task_id=? AND status='queued';",
                    (task.task_id,),
                ) == {"n": 1}
            else:
                assert landed is not None
                assert landed == git.head_sha(cid) == final.rollback_ref
                assert final.status == "done"
                assert prop.fulfillment_status == "completed"
                assert final.description == (
                    "Different scope" if change == "landed" else task.description
                )


def _restore_prior_state(
    db: CompanyDatabase,
    clock: Clock,
    cfg: RuntimeConfig,
    task_id: str,
    base: PreparedTaskGitContext,
    member: str,
    change: str,
) -> None:
    # Restore inconsistent state from an earlier writer. Never change the approved commit.
    with db.write_tx() as tx:
        if change in {"changed", "landed", "legacy"}:
            tx.execute(
                "UPDATE tasks SET description='Different scope' WHERE task_id=?;",
                (task_id,),
            )
            if change == "legacy":
                append_audit_event(
                    tx,
                    actor_type="member",
                    actor_id=member,
                    event_name="task.updated",
                    target_ref=task_id,
                    outcome="succeeded",
                    trace_id="trc_edit",
                    clock=clock,
                )
        elif change == "outstanding":
            extra, _ = create_task(
                tx,
                git_context=base,
                title="Existing",
                description="Check",
                clock=clock,
                config=cfg,
                actor_type="member",
                actor_id=member,
                trace_id="trc_extra",
            )
            tx.execute(
                "UPDATE tasks SET parent_task_id=?,depth=1 WHERE task_id=?;",
                (task_id, extra.task_id),
            )
