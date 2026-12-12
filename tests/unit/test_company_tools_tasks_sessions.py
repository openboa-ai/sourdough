"""Unit tests for L4 task, attestation, and child-session orchestration tools."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING

import pytest

from sourdough.adapters.blob_local import LocalBlobStore
from sourdough.adapters.git_dulwich import DulwichGitProvider
from sourdough.company.agents import create_agent
from sourdough.company.merge_gate import MergeGateService
from sourdough.company.tasks import create_task, get_task, prepare_task_creation_git_context
from sourdough.company.tools.base import CompanyToolDependencies
from sourdough.company.tools.sessions import (
    SessionCancelTool,
    SessionMessageTool,
    SessionSpawnChildTool,
    SessionWaitTool,
)
from sourdough.company.tools.tasks import (
    AgentListTool,
    TaskCancelTool,
    TaskCompleteTool,
    TaskCreateTool,
    TaskQueryTool,
    WorkspaceAttestTool,
)
from sourdough.foundation.clock import FixedClock, format_utc
from sourdough.foundation.config import RuntimeConfig
from sourdough.foundation.errors import AuthorizationError, ValidationError
from sourdough.foundation.ids import new_id
from sourdough.foundation.ports import (
    BlobMount,
    ExecResult,
    ExportedFile,
    FileChange,
    SandboxHandle,
    SandboxSpec,
    ToolContext,
    WorkspaceDiff,
)
from sourdough.foundation.scrubbing import SecretScrubber
from sourdough.foundation.types import (
    AgentPolicy,
    CancellationToken,
    CompanyPolicy,
    sha256_hex,
)
from sourdough.platform.db.runtime import CompanyDatabase
from sourdough.platform.sovereignty import insert_company_bootstrap
from sourdough.runtime.sessions import (
    append_session_event,
    claim_next_runnable_session,
    get_session,
    transition_session_terminal,
)
from sourdough.security.gateway import OutboundTrafficGuard

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from pathlib import Path


class _NoopSandbox:
    def __init__(self) -> None:
        self.destroyed: list[str] = []

    def profile_billing_factor(self, spec: SandboxSpec) -> Decimal:
        _ = spec
        return Decimal(1)

    async def create(
        self, sandbox_id: str, company_id: str, session_id: str, spec: SandboxSpec
    ) -> SandboxHandle:
        return SandboxHandle(
            sandbox_id=sandbox_id, company_id=company_id, session_id=session_id, spec=spec
        )

    async def sync_in(
        self,
        handle: SandboxHandle,
        files: Mapping[str, bytes],
        deleted_paths: Sequence[str],
        *,
        target_head_sha: str,
        readonly_blobs: Sequence[BlobMount] = (),
        file_modes: Mapping[str, int] | None = None,
    ) -> None:
        _ = (handle, files, deleted_paths, target_head_sha, readonly_blobs, file_modes)

    async def exec(
        self,
        handle: SandboxHandle,
        argv: Sequence[str],
        *,
        cwd: str = "/workspace",
        env_non_secret: Mapping[str, str] = {},
        timeout_seconds: int = 120,
        max_output_bytes: int = 1024 * 1024,
        cancel_token: CancellationToken | None = None,
    ) -> ExecResult:
        _ = (handle, argv, cwd, env_non_secret, timeout_seconds, max_output_bytes, cancel_token)
        return ExecResult(0, "ok", "", False, False, Decimal("0.1"))

    async def capture_diff(
        self,
        handle: SandboxHandle,
        baseline_files: Mapping[str, str],
        *,
        baseline_modes: Mapping[str, int] | None = None,
        ignore_patterns: Sequence[str] = (),
        max_file_bytes: int = 16 * 1024 * 1024,
        max_commit_diff_bytes: int = 32 * 1024 * 1024,
        max_diff_entries: int = 2048,
        max_scan_entries: int = 10_000,
    ) -> WorkspaceDiff:
        _ = (
            handle,
            baseline_files,
            baseline_modes,
            ignore_patterns,
            max_file_bytes,
            max_commit_diff_bytes,
            max_diff_entries,
            max_scan_entries,
        )
        return WorkspaceDiff(changes=())

    async def export_blobs(
        self,
        handle: SandboxHandle,
        paths: Sequence[str],
        *,
        max_blob_bytes: int = 128 * 1024 * 1024,
    ) -> tuple[ExportedFile, ...]:
        _ = (handle, paths, max_blob_bytes)
        return ()

    async def destroy(self, sandbox_id: str) -> None:
        self.destroyed.append(sandbox_id)

    async def reap_orphans(
        self,
        *,
        batch_limit: int = 100,
        min_age_seconds: int = 60,
        is_active_fn: object = None,
        company_id: str | None = None,
    ) -> int:
        _ = (batch_limit, min_age_seconds, is_active_fn, company_id)
        return 0


def test_task_and_session_tools_lifecycle_attestation_wait_and_egress_lock(tmp_path: Path) -> None:
    """Verify task_create/query/cancel/complete, workspace_attest, & child session tools."""

    async def _run() -> None:
        cid = new_id("company")
        clock = FixedClock(datetime(2026, 6, 1, 10, 0, tzinfo=UTC))
        cfg = RuntimeConfig()
        db = CompanyDatabase(tmp_path / "companies" / cid)
        git = DulwichGitProvider(tmp_path / "git")
        main0 = git.init_company_repo(cid)
        assert main0 is not None
        blobs = LocalBlobStore(tmp_path / "blobs")
        sbx = _NoopSandbox()
        scrubber = SecretScrubber()
        mg = MergeGateService(company_id=cid, db=db, git=git, sandbox=sbx, config=cfg, clock=clock)
        deps = CompanyToolDependencies(
            company_id=cid,
            db=db,
            git=git,
            blob_store=blobs,
            sandbox=sbx,
            merge_gate=mg,
            config=cfg,
            clock=clock,
            scrubber=scrubber,
            traffic_guard=OutboundTrafficGuard(),
        )
        try:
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
                eng, _ = create_agent(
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
                rev, _ = create_agent(
                    tx,
                    slug="rev",
                    name="Rev",
                    role_summary="Reviews",
                    model_preference="gpt-5",
                    policy=AgentPolicy(),
                    actor_id=owner.member_id,
                    device_id=dev.device_id,
                    trace_id="trc_boot2",
                    clock=clock,
                )
                gctx = prepare_task_creation_git_context(git, company_id=cid)
                root_task, _ = create_task(
                    tx,
                    git_context=gctx,
                    title="Root task",
                    description="Coordinate",
                    clock=clock,
                    config=cfg,
                    actor_type="member",
                    actor_id=owner.member_id,
                    trace_id="trc_root",
                    owner_agent_id=eng.agent_id,
                )
                root_ses = claim_next_runnable_session(
                    tx,
                    worker_id="w1",
                    lease_ttl_seconds=120,
                    max_concurrent_sessions=4,
                    clock=clock,
                )
                assert root_ses is not None

            ctx = ToolContext(
                company_id=cid,
                task_id=root_task.task_id,
                session_id=root_ses.session_id,
                agent_id=eng.agent_id,
                agent_slug=eng.slug,
                lease_epoch=root_ses.lease_epoch,
                isolation_scope="standard",
                priority_lane=1,
                llm_output_event_seq=1,
                trace_id="trc_run",
                tool_call_id="tc_1",
                cancel_token=CancellationToken(),
            )
            a_list = AgentListTool(
                name="agent_list",
                description="agents",
                input_schema={},
                action_risk="read",
                provenance_output="internal_workspace",
                allowed_scopes=frozenset({"standard", "read_only"}),
                stateful=False,
                deps=deps,
            )
            t_create = TaskCreateTool(
                name="task_create",
                description="create",
                input_schema={},
                action_risk="internal_write",
                provenance_output="internal_workspace",
                allowed_scopes=frozenset({"standard"}),
                stateful=True,
                deps=deps,
            )
            t_query = TaskQueryTool(
                name="task_query",
                description="query",
                input_schema={},
                action_risk="read",
                provenance_output="internal_workspace",
                allowed_scopes=frozenset({"standard", "read_only"}),
                stateful=False,
                deps=deps,
            )
            t_cancel = TaskCancelTool(
                name="task_cancel",
                description="cancel",
                input_schema={},
                action_risk="internal_write",
                provenance_output="internal_workspace",
                allowed_scopes=frozenset({"standard"}),
                stateful=True,
                deps=deps,
            )
            t_complete = TaskCompleteTool(
                name="task_complete",
                description="complete",
                input_schema={},
                action_risk="internal_write",
                provenance_output="internal_workspace",
                allowed_scopes=frozenset({"standard"}),
                stateful=True,
                deps=deps,
            )
            w_attest = WorkspaceAttestTool(
                name="workspace_attest",
                description="attest",
                input_schema={},
                action_risk="internal_write",
                provenance_output="internal_workspace",
                allowed_scopes=frozenset({"standard", "read_only"}),
                stateful=True,
                deps=deps,
            )
            s_spawn = SessionSpawnChildTool(
                name="session_spawn_child",
                description="spawn",
                input_schema={},
                action_risk="internal_write",
                provenance_output="internal_workspace",
                allowed_scopes=frozenset({"standard", "read_only"}),
                stateful=True,
                deps=deps,
            )
            s_msg = SessionMessageTool(
                name="session_message",
                description="msg",
                input_schema={},
                action_risk="internal_write",
                provenance_output="internal_workspace",
                allowed_scopes=frozenset({"standard", "read_only"}),
                stateful=True,
                deps=deps,
            )
            s_wait = SessionWaitTool(
                name="session_wait",
                description="wait",
                input_schema={},
                action_risk="internal_write",
                provenance_output="internal_workspace",
                allowed_scopes=frozenset({"standard", "read_only"}),
                stateful=True,
                deps=deps,
            )
            s_cancel = SessionCancelTool(
                name="session_cancel",
                description="cancel child",
                input_schema={},
                action_risk="internal_write",
                provenance_output="internal_workspace",
                allowed_scopes=frozenset({"standard", "read_only"}),
                stateful=True,
                deps=deps,
            )

            # 1. Agent discovery + child task create + query + coordinated cancel!
            agents_out = await a_list.execute(ctx, {})
            assert len(agents_out.payload["agents"]) == 2  # type: ignore[arg-type]
            with pytest.raises(ValidationError):
                await t_create.execute(ctx, {"title": "Bad", "spinoff": "false"})
            with pytest.raises(ValidationError, match="acceptance_criteria"):
                await t_create.execute(ctx, {"title": "No criteria", "acceptance_criteria": "   "})
            child_t = await t_create.execute(
                ctx,
                {
                    "title": "Subtask",
                    "description": "Work",
                    "acceptance_criteria": "Unit checks pass on subtask branch.",
                    "owner_agent_id": rev.agent_id,
                },
            )
            child_tid = str(child_t.payload["task_id"])
            q_all = await t_query.execute(ctx, {"limit": 10})
            assert q_all.payload["coverage_complete"] is True
            assert len(q_all.payload["tasks"]) == 2  # type: ignore[arg-type]

            # Materialize root branch and verify distinct peer reviewer attestation!
            git.create_branch(cid, root_task.git_branch, main0)
            git.commit_tree(
                cid,
                root_task.git_branch,
                main0,
                (FileChange(path="docs/spec.md", content=b"spec\n"),),
                message="spec",
                author_name="Eng",
                author_email="eng@sourdough.local",
            )
            live_diff = git.diff(cid, "main", root_task.git_branch)
            with db.write_tx() as tx:
                rev_ses = claim_next_runnable_session(
                    tx,
                    worker_id="w2",
                    lease_ttl_seconds=120,
                    max_concurrent_sessions=4,
                    clock=clock,
                )
                assert rev_ses is not None
            rev_ctx = ToolContext(
                company_id=cid,
                task_id=child_tid,
                session_id=rev_ses.session_id,
                agent_id=rev.agent_id,
                agent_slug=rev.slug,
                lease_epoch=rev_ses.lease_epoch,
                isolation_scope="standard",
                priority_lane=1,
                llm_output_event_seq=1,
                trace_id="trc_att",
                tool_call_id="tc_att",
                cancel_token=CancellationToken(),
            )
            att = await w_attest.execute(
                rev_ctx,
                {
                    "target_task_id": root_task.task_id,
                    "reviewed_diff_digest_sha256": live_diff.diff_digest_sha256,
                    "outcome": "approved",
                    "summary": "Looks clean",
                },
            )
            assert json.loads(str(att.payload["attestation"]))["outcome"] == "approved"

            # Cancel child task cleanly via cancel_task_coordinated!
            canc = await t_cancel.execute(ctx, {"task_id": child_tid})
            assert canc.payload["status"] == "cancelled"

            # 2. Child session spawn -> message -> wait (satisfied) -> cancel!
            sp = await s_spawn.execute(
                ctx, {"isolation_scope": "read_only", "prompt": "Check docs"}
            )
            child_sid = str(sp.payload["child_session_id"])
            with db.write_tx() as tx:
                transition_session_terminal(
                    tx,
                    session_id=child_sid,
                    target_status="completed",
                    trace_id="trc_done",
                    clock=clock,
                )
            msg_out = await s_msg.execute(
                ctx, {"child_session_id": child_sid, "message": "One more check"}
            )
            assert msg_out.payload["status"] == "queued"

            # Cancel child session cleanly!
            sc = await s_cancel.execute(ctx, {"child_session_id": child_sid})
            assert sc.payload["status"] == "cancelled"

            # Session wait sees cancelled child -> already_satisfied immediately!
            w_met = await s_wait.execute(ctx, {"child_session_ids": [child_sid]})
            assert w_met.payload["status"] == "already_satisfied"

            # 3. Tainted parent spawning workspace_blind child triggers Read-Tool Egress Lock!
            with db.write_tx() as tx:
                tx.execute(
                    "UPDATE sessions SET sandbox_id = 'sbx_root_egress' WHERE session_id = ?;",
                    (root_ses.session_id,),
                )
                append_session_event(
                    tx,
                    session_id=root_ses.session_id,
                    event_type="tool_result",
                    provenance="untrusted_external",
                    payload={"tool_call_id": "tc_ext"},
                    clock=clock,
                )
            held = await s_spawn.execute(
                ctx,
                {
                    "isolation_scope": "workspace_blind",
                    "prompt": "Search query",
                    "output_schema": {"type": "object"},
                },
            )
            assert held.payload["status"] == "held"
            assert held.yield_kind == "proposal"
            assert "sbx_root_egress" in sbx.destroyed
            with db.read_conn() as ro:
                ses_after = get_session(ro, root_ses.session_id)
                assert ses_after.status == "waiting_proposal"
                assert ses_after.lease_epoch == root_ses.lease_epoch + 1

            # 4. Fresh task completes cleanly via TaskCompleteTool!
            with db.write_tx() as tx:
                t2, _ = create_task(
                    tx,
                    git_context=gctx,
                    title="Complete me",
                    description="Zero diff",
                    clock=clock,
                    config=cfg,
                    actor_type="member",
                    actor_id=owner.member_id,
                    trace_id="trc_t2",
                    owner_agent_id=eng.agent_id,
                )
                s2 = claim_next_runnable_session(
                    tx,
                    worker_id="w1",
                    lease_ttl_seconds=120,
                    max_concurrent_sessions=4,
                    clock=clock,
                )
                assert s2 is not None
            ctx2 = ToolContext(
                company_id=cid,
                task_id=t2.task_id,
                session_id=s2.session_id,
                agent_id=eng.agent_id,
                agent_slug=eng.slug,
                lease_epoch=s2.lease_epoch,
                isolation_scope="standard",
                priority_lane=1,
                llm_output_event_seq=1,
                trace_id="trc_t2_run",
                tool_call_id="tc_t2",
                cancel_token=CancellationToken(),
            )
            # Test waiting_async park with future until_at bumps lease_epoch and clears sandbox!
            with db.write_tx() as tx:
                tx.execute(
                    "UPDATE sessions SET sandbox_id = 'sbx_wait_park' WHERE session_id = ?;",
                    (s2.session_id,),
                )
            parked = await s_wait.execute(
                ctx2, {"until_at": format_utc(clock.now_utc() + timedelta(minutes=5))}
            )
            assert parked.yield_kind == "async_wait"
            assert "sbx_wait_park" in sbx.destroyed

            # Re-claim and complete via TaskCompleteTool!
            with db.write_tx() as tx:
                tx.execute(
                    "UPDATE sessions SET status = 'queued', wait_spec_json = NULL, "
                    "wait_expires_at = NULL WHERE session_id = ?;",
                    (s2.session_id,),
                )
                s2_re = claim_next_runnable_session(
                    tx,
                    worker_id="w1",
                    lease_ttl_seconds=120,
                    max_concurrent_sessions=4,
                    clock=clock,
                )
                assert s2_re is not None
            ctx2_re = ToolContext(
                company_id=cid,
                task_id=t2.task_id,
                session_id=s2_re.session_id,
                agent_id=eng.agent_id,
                agent_slug=eng.slug,
                lease_epoch=s2_re.lease_epoch,
                isolation_scope="standard",
                priority_lane=1,
                llm_output_event_seq=2,
                trace_id="trc_t2_done",
                tool_call_id="tc_t2_done",
                cancel_token=CancellationToken(),
            )
            done = await t_complete.execute(ctx2_re, {"summary": "All done"})
            assert done.yield_kind == "completed"
            with db.read_conn() as ro:
                assert get_task(ro, t2.task_id).status == "done"

            # workspace_blind cannot call task_query or task_create!
            blind_ctx = ToolContext(
                company_id=cid,
                task_id=t2.task_id,
                session_id=s2_re.session_id,
                agent_id=eng.agent_id,
                agent_slug=eng.slug,
                lease_epoch=s2_re.lease_epoch,
                isolation_scope="workspace_blind",
                priority_lane=1,
                llm_output_event_seq=2,
                trace_id="trc_bl",
                tool_call_id="tc_bl",
                cancel_token=CancellationToken(),
            )
            with pytest.raises(AuthorizationError):
                await t_query.execute(blind_ctx, {})
            with pytest.raises(AuthorizationError):
                await t_create.execute(blind_ctx, {"title": "No"})
        finally:
            db.close()

    asyncio.run(_run())
