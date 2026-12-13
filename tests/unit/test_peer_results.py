"""Verify useful work and immutable handoffs with a slow peer and a wider queue."""

from __future__ import annotations

import asyncio
import contextlib
from typing import TYPE_CHECKING

import pytest

from sourdough.company.agents import create_agent
from sourdough.company.lifecycle_sink import SqlCompanyLifecycleSink
from sourdough.company.merge_gate import MergeGateService
from sourdough.company.monitor import CompanyEventBus, CompanyNodeSupervisor
from sourdough.company.tasks import create_task, get_task, prepare_task_creation_git_context
from sourdough.company.tools.base import CompanyToolDependencies
from sourdough.company.tools.registry import build_company_tool_registry
from sourdough.company.use_cases import pause_company_use_case
from sourdough.foundation.ports import FileChange, LlmResponse, LlmToolCall, ToolContext
from sourdough.foundation.scrubbing import SecretScrubber
from sourdough.foundation.types import AgentPolicy, CancellationToken
from sourdough.runtime.runner import SessionRunner
from sourdough.runtime.sessions import get_session
from sourdough.security.gateway import OutboundTrafficGuard
from tests.fakes.llm import ScriptedLlmGateway
from tests.unit.test_company_use_cases_monitor import _bootstrap

if TYPE_CHECKING:
    from pathlib import Path

    from sourdough.platform.db.runtime import CompanyDatabase
    from sourdough.runtime.runner import SessionYield


@pytest.mark.parametrize("stop", ["empty", "shutdown", "pause"])
async def test_free_slot_rechecks_admission_without_waiting_for_maintenance(
    tmp_path: Path,
    stop: str,
) -> None:
    """Hold one of two slots. All other work should land from one tick unless stopped."""
    cid, clock, cfg, db, git, blobs, _, secrets, sandbox, owner, _, reader = _bootstrap(
        tmp_path, concurrency=2
    )
    with contextlib.closing(db):
        gate = MergeGateService(
            company_id=cid,
            db=db,
            git=git,
            sandbox=sandbox,
            clock=clock,
            config=cfg,
            blob_store=blobs,
        )
        tools = build_company_tool_registry(
            CompanyToolDependencies(
                cid,
                db,
                git,
                blobs,
                sandbox,
                gate,
                cfg,
                clock,
                SecretScrubber(),
                OutboundTrafficGuard(),
            )
        )
        context = prepare_task_creation_git_context(git, company_id=cid)
        llm = ScriptedLlmGateway()
        jobs: dict[str, str] = {}
        with db.write_tx() as tx:
            review, held = create_task(
                tx,
                title="Review",
                description="Check reports",
                priority_lane=1,
                clock=clock,
                config=cfg,
                actor_type="member",
                actor_id=owner.member.member_id,
                owner_agent_id=reader,
                git_context=context,
                trace_id="trc_review",
            )
            for i in range(4):
                agent, _ = create_agent(
                    tx,
                    slug=f"desk-{i}",
                    name="Desk",
                    role_summary="Publish",
                    policy=AgentPolicy(),
                    model_preference="gpt-5",
                    actor_id=owner.member.member_id,
                    device_id=owner.device.device_id,
                    trace_id="trc_agent",
                    clock=clock,
                )
                job, session = create_task(
                    tx,
                    title="Report",
                    description="Publish",
                    priority_lane=2,
                    clock=clock,
                    config=cfg,
                    actor_type="member",
                    actor_id=owner.member.member_id,
                    owner_agent_id=agent.agent_id,
                    git_context=context,
                    trace_id="trc_work",
                )
                jobs[session.session_id] = job.task_id
                write = LlmToolCall(
                    f"write_{i}",
                    "workspace_write",
                    {
                        "path": f"workspace/report-{i}.md",
                        "content": f"original {i}",
                    },
                )
                finish = LlmToolCall(f"finish_{i}", "task_complete", {"summary": "Published"})
                for call in (write, finish):
                    llm.push(LlmResponse("", (call,), 10, 5, 1))

        runner = SessionRunner(
            company_id=cid,
            db=db,
            git=git,
            blob_store=blobs,
            llm=llm,
            sandbox=sandbox,
            tools=tools,
            recover_task_completion=gate.recover_task_completion,
            config=cfg,
            clock=clock,
            company_sink=SqlCompanyLifecycleSink(),
        )
        serving = asyncio.Event()
        serving.set()
        leases: list[ToolContext] = []
        published: list[str] = []

        class Workers:
            async def run_until_yield(
                self, *, session_id: str, lease_epoch: int, cancel_token: object = None
            ) -> SessionYield:
                del cancel_token
                if session_id == held.session_id:
                    leases.append(
                        ToolContext(
                            company_id=cid,
                            task_id=review.task_id,
                            session_id=session_id,
                            agent_id=reader,
                            agent_slug="eng",
                            isolation_scope="standard",
                            priority_lane=1,
                            lease_epoch=lease_epoch,
                            llm_output_event_seq=1,
                            tool_call_id="inspect",
                            trace_id="trc_check",
                            cancel_token=CancellationToken(),
                        )
                    )
                    await asyncio.Event().wait()
                    raise AssertionError
                result = await runner.run_until_yield(
                    session_id=session_id, lease_epoch=lease_epoch
                )
                assert result.kind == "completed"
                published.append(jobs[session_id])
                if stop == "shutdown":
                    serving.clear()
                if stop == "pause":
                    with db.write_tx() as tx:
                        pause_company_use_case(
                            tx, caller=owner, reason="Stop", clock=clock, trace_id="trc_pause"
                        )
                return result

        supervisor = CompanyNodeSupervisor(
            company_id=cid,
            db=db,
            git=git,
            blob_store=blobs,
            sandbox=sandbox,
            secret_service=secrets,
            merge_gate=gate,
            runner=Workers(),
            event_bus=CompanyEventBus(),
            config=cfg,
            clock=clock,
            is_serving=serving.is_set,
        )
        try:
            assert (await supervisor.tick(wait_for_sessions=False)).claimed_sessions == 2
            async with asyncio.timeout(5):
                while supervisor.active_session_count() > 1:
                    await asyncio.sleep(0)
            assert len(published) == (4 if stop == "empty" else 1)
            _check_admission(db, jobs, published)
            if stop != "empty":
                return
            git.commit_tree(
                cid,
                "main",
                git.head_sha(cid, "main"),
                (FileChange(path="workspace/report-3.md", content=b"revised"),),
                author_name="Operations",
                author_email="ops@example.test",
                message="New edition",
            )
            # The final task started from the same base as its peers and omitted artifact_refs.
            ctx = leases[0]
            detail = await tools.tools["task_query"].execute(ctx, {"task_id": published[-1]})
            assert detail.payload["artifact_commit_sha"] is None
            receipt = detail.payload["merge_receipt"]
            assert isinstance(receipt, dict)
            assert receipt["artifact_refs"] == []
            ref = receipt["commit_sha"]
            assert isinstance(ref, str)
            assert ref == detail.payload["rollback_ref"]
            delta = await tools.tools["workspace_diff"].execute(
                ctx, {"base_ref": f"{ref}^1", "head_ref": ref}
            )
            assert delta.payload["changed_paths"] == ["workspace/report-3.md"]
            read = await tools.tools["workspace_read"].execute(
                ctx, {"path": "workspace/report-3.md", "ref": ref}
            )
            assert read.payload["content"] == "original 3"
        finally:
            await supervisor.drain_active_sessions(timeout_seconds=0)


def _check_admission(db: CompanyDatabase, jobs: dict[str, str], published: list[str]) -> None:
    with db.read_conn() as ro:
        for sid, tid in jobs.items():
            if tid in published:
                assert get_task(ro, tid).status == "done"
            else:
                assert get_session(ro, sid).status == "queued"
