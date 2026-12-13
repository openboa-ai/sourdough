"""Unit tests for L4 task, attestation, and child-session orchestration tools."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING

import pytest

from sourdough.adapters.blob_local import LocalBlobStore
from sourdough.adapters.git_dulwich import DulwichGitProvider
from sourdough.company.agents import create_agent
from sourdough.company.lifecycle_sink import SqlCompanyLifecycleSink
from sourdough.company.merge_gate import MergeGateService
from sourdough.company.merge_settlement import undo_task_merge
from sourdough.company.tasks import create_task, get_task, prepare_task_creation_git_context
from sourdough.company.tools.base import CompanyToolDependencies
from sourdough.company.tools.registry import build_company_tool_registry
from sourdough.foundation.clock import FixedClock, format_utc
from sourdough.foundation.config import RuntimeConfig
from sourdough.foundation.errors import AuthorizationError, ConflictError, ValidationError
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
    canonical_json_dumps,
    sha256_hex,
)
from sourdough.platform.db.runtime import CompanyDatabase
from sourdough.platform.sovereignty import insert_company_bootstrap
from sourdough.runtime.runner_convergence import converge_interrupted_tool_calls
from sourdough.runtime.sessions import (
    append_session_event,
    claim_next_runnable_session,
    get_session,
    inspect_wait_targets,
    list_all_session_events,
    sweep_expired_waiting_sessions,
    transition_session_terminal,
)
from sourdough.runtime.task_results import task_result_fields
from sourdough.security.gateway import OutboundTrafficGuard

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from pathlib import Path

    from sourdough.foundation.ports import Tool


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


async def _recover_delegations(
    deps: CompanyToolDependencies, clock: FixedClock, ctx: ToolContext, tools: Mapping[str, Tool]
) -> tuple[ToolContext, str, str]:
    """Lose the worker after both tools commit, before the runner can save either return value."""
    clock.advance(timedelta(seconds=1))
    task_args = {"title": "Produce report", "acceptance_criteria": "Publish the reviewed findings."}
    child_args = {"isolation_scope": "read_only", "prompt": "Check docs"}
    calls = [
        {"tool_call_id": "tc_report", "name": "task_create", "arguments": task_args},
        {"tool_call_id": "tc_check", "name": "session_spawn_child", "arguments": child_args},
    ]
    with deps.db.write_tx() as tx:
        turn = append_session_event(
            tx,
            session_id=ctx.session_id,
            event_type="llm_output",
            provenance="internal_workspace",
            payload={"tool_calls": calls},
            clock=clock,
        )
    ctx = replace(ctx, llm_output_event_seq=turn.event_seq)
    task = await tools["task_create"].execute(replace(ctx, tool_call_id="tc_report"), task_args)
    child = await tools["session_spawn_child"].execute(
        replace(ctx, tool_call_id="tc_check"), child_args
    )

    # The child runs first after lease expiry. The older parent then precedes the report task.
    clock.advance(timedelta(seconds=121))
    with pytest.raises(ConflictError) as expired:
        await tools["task_query"].execute(ctx, {"task_id": ctx.task_id})
    assert expired.value.code == "session_lease_lost"
    with deps.db.write_tx() as tx:
        worker = claim_next_runnable_session(
            tx, worker_id="w2", lease_ttl_seconds=120, max_concurrent_sessions=1, clock=clock
        )
        assert worker is not None
        assert worker.session_id == child.payload["child_session_id"]
        transition_session_terminal(
            tx,
            session_id=worker.session_id,
            target_status="completed",
            trace_id="trc_done",
            expected_lease_epoch=worker.lease_epoch,
            clock=clock,
        )
        resumed = claim_next_runnable_session(
            tx, worker_id="w3", lease_ttl_seconds=120, max_concurrent_sessions=1, clock=clock
        )
        assert resumed is not None
        assert resumed.session_id == ctx.session_id
        assert resumed.lease_epoch > ctx.lease_epoch
    await converge_interrupted_tool_calls(
        deps.db,
        recover_task_completion=deps.merge_gate.recover_task_completion,
        git=deps.git,
        company_id=ctx.company_id,
        session_id=ctx.session_id,
        lease_epoch=resumed.lease_epoch,
        trace_id=ctx.trace_id,
        cancel_token=CancellationToken(),
        config=deps.config,
        clock=clock,
        company_sink=SqlCompanyLifecycleSink(),
    )
    with deps.db.read_conn() as ro:
        events = list_all_session_events(ro, session_id=ctx.session_id)
        task_id = str(task.payload["task_id"])
        assert get_task(ro, task_id).parent_task_id == ctx.task_id
        assert get_session(ro, worker.session_id).parent_session_id == ctx.session_id
    assert [
        json.loads(e.payload_json)
        for e in events
        if e.event_type == "tool_result" and e.event_seq > turn.event_seq
    ] == [
        {
            "tool_call_id": "tc_report",
            "tool_name": "task_create",
            "status": "ok",
            "result": task.payload,
        },
        {
            "tool_call_id": "tc_check",
            "tool_name": "session_spawn_child",
            "status": "ok",
            "result": child.payload,
        },
    ]
    assert task.status == child.status == "already_persisted"
    return replace(ctx, lease_epoch=resumed.lease_epoch), task_id, worker.session_id


async def _check_discovery(query: Tool, ctx: ToolContext, report_id: str) -> None:
    """Paginate across equal timestamps and locate a completed child without scanning files."""
    page = (await query.execute(ctx, {"limit": 1})).payload
    cursor = page["next_cursor"]
    assert isinstance(cursor, str)
    assert page["coverage_complete"] is False
    next_page = (await query.execute(ctx, {"cursor": cursor})).payload
    assert next_page["next_cursor"] is None
    first, rest = page["tasks"], next_page["tasks"]
    assert isinstance(first, list)
    assert isinstance(rest, list)
    assert len({item["task_id"] for item in first + rest}) == 3
    assert all("merge_receipt" not in item for item in first + rest)
    result = await query.execute(
        ctx,
        {
            "status": "done",
            "parent_task_id": ctx.task_id,
            "owner_agent_id": ctx.agent_id,
        },
    )
    tasks = result.payload["tasks"]
    assert isinstance(tasks, list)
    assert [t["task_id"] for t in tasks] == [report_id]
    for invalid in ["", "invalid", cursor.partition("|")[0] + "|bad_id"]:
        with pytest.raises(ValidationError):
            await query.execute(ctx, {"cursor": invalid})
    with pytest.raises(ValidationError):
        await query.execute(ctx, {"status": "fiction"})


@pytest.mark.parametrize(
    ("commit", "rollback", "base", "error"),
    [
        ("main", "main", "c" * 40, "invalid_artifact_commit"),
        (None, None, "None", "invalid_artifact_commit"),
        ("a" * 40, "b" * 40, "c" * 40, "commit_mismatch"),
    ],
)
@pytest.mark.parametrize("declared", [True, False])
def test_historical_artifacts_need_immutable_revisions(
    commit: str | None, rollback: str | None, base: str, error: str, declared: bool
) -> None:
    """Even a matching branch name must never act as a versioned read."""
    raw = json.dumps(
        {
            "checks_executed": 0,
            "checks_passed": 0,
            "coverage_complete": True,
            "commit_sha": commit,
            "artifact_refs": [{"title": "Findings", "kind": "report", "path": "work/findings.md"}]
            if declared
            else [],
        }
    )
    for budget in (None, 8192):
        fields = task_result_fields(
            receipt_json=raw,
            base_commit_sha=base,
            rollback_ref=rollback,
            reverted_at=None,
            wait_budget=budget,
        )
        if commit is None and not declared:
            assert fields["artifact_commit_sha"] is None
            assert fields["merge_receipt"] is not None
        else:
            assert fields["receipt_error"] == error
            assert fields["artifact_commit_sha"] is fields["merge_receipt"] is None


def _check_wait_receipts(
    db: CompanyDatabase, ctx: ToolContext, report_id: str, cancelled_id: str
) -> None:
    """Small waits can carry a result. Large, incomplete or unreadable ones still wake."""
    with db.write_tx() as tx:
        session = get_session(tx, ctx.session_id)
        report = get_task(tx, report_id)
        original = report.merge_receipt_json
        assert original is not None
        group, flags, _ = inspect_wait_targets(
            tx,
            waiting_session=session,
            child_session_ids=[],
            child_task_ids=[report_id, cancelled_id],
        )
        assert all(flags)
        assert group[0]["artifact_count"] == 1
        assert group[0]["artifacts_truncated"] is True
        assert "merge_receipt" not in group[0]
        large = json.loads(original)
        large["artifact_refs"][0]["title"] = "가" * 200
        for data in (
            large,
            dict(large, coverage_complete=False),
            {},
            dict(large, checks_executed=1),
        ):
            tx.execute(
                "UPDATE tasks SET merge_receipt_json = ? WHERE task_id = ?;",
                (json.dumps(data), report_id),
            )
            targets, flags, _ = inspect_wait_targets(
                tx,
                waiting_session=session,
                child_session_ids=[],
                child_task_ids=[report_id],
                max_child_result_bytes=512,
            )
            target = targets[0]
            assert flags == [True]
            assert len(canonical_json_dumps(target).encode()) <= 512
            assert target["merge_receipt"] is None
            if data is large:
                assert target["artifacts_truncated"] is True
                assert target["artifact_commit_sha"] == report.rollback_ref
            else:
                assert target["artifact_commit_sha"] is None
                if not data:
                    assert target["receipt_error"] == "invalid_merge_receipt"
                elif not data["coverage_complete"]:
                    assert target["coverage_complete"] is False
                else:
                    assert target["receipt_error"] == "failed_checks"
        tx.execute(
            "UPDATE tasks SET merge_receipt_json = ? WHERE task_id = ?;", (original, report_id)
        )


async def _check_missing_artifacts(
    deps: CompanyToolDependencies, complete: Tool, ctx: ToolContext
) -> None:
    """A failed declaration leaves the task live for the agent to repair."""
    temporary = deps.blob_store.put(
        deps.company_id,
        b"preview",
        tier="ephemeral",
        content_type="text/plain",
        provenance="internal_workspace",
        created_at=format_utc(deps.clock.now_utc()),
        max_blob_bytes=deps.config.max_blob_bytes,
        max_company_blob_bytes=deps.config.max_company_blob_bytes,
    )
    for target in (
        {"path": "missing-file.md"},
        {"blob_id": "blb_missing"},
        {"blob_id": temporary.blob_id},
    ):
        with pytest.raises(ValidationError) as missing:
            await complete.execute(
                ctx,
                {"summary": "Check", "artifact_refs": [dict(target, title="Report", kind="data")]},
            )
        assert missing.value.code == "invalid_artifact_ref"
        with deps.db.read_conn() as ro:
            assert get_session(ro, ctx.session_id).status == "running"
            assert get_task(ro, ctx.task_id).merge_receipt_json is None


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
        mg = MergeGateService(
            company_id=cid, db=db, git=git, sandbox=sbx, config=cfg, clock=clock, blob_store=blobs
        )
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
                    policy=AgentPolicy(max_concurrent_sessions=1),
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
            tools = build_company_tool_registry(deps).tools
            a_list = tools["agent_list"]
            t_create = tools["task_create"]
            t_query = tools["task_query"]
            t_cancel = tools["task_cancel"]
            t_complete = tools["task_complete"]
            w_attest = tools["workspace_attest"]
            s_spawn = tools["session_spawn_child"]
            s_msg = tools["session_message"]
            s_wait = tools["session_wait"]
            s_cancel = tools["session_cancel"]

            # 1. Agent discovery + child task create + query + coordinated cancel!
            agents_out = await a_list.execute(ctx, {})
            assert len(agents_out.payload["agents"]) == 2  # type: ignore[arg-type]
            with pytest.raises(ValidationError):
                await t_create.execute(ctx, {"title": "Bad", "spinoff": "false"})
            with pytest.raises(ValidationError, match="acceptance_criteria"):
                await t_create.execute(ctx, {"title": "No criteria", "acceptance_criteria": "   "})
            child_t = await t_create.execute(
                replace(ctx, tool_call_id="tc_review"),
                {
                    "title": "Subtask",
                    "description": "Work",
                    "acceptance_criteria": "Unit checks pass on subtask branch.",
                    "owner_agent_id": rev.agent_id,
                },
            )
            child_tid = str(child_t.payload["task_id"])
            pending = await t_query.execute(ctx, {"task_id": child_tid})
            assert pending.payload["merge_receipt"] is None
            assert "description" not in pending.payload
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
            cancelled = await t_query.execute(ctx, {"task_id": child_tid})
            assert cancelled.payload["merge_receipt"] is None

            # One agent can finish a separate task while its original task waits.
            ctx, report_id, child_sid = await _recover_delegations(deps, clock, ctx, tools)
            waiting = await s_wait.execute(ctx, {"child_task_ids": [report_id]})
            assert waiting.yield_kind == "async_wait"
            with db.write_tx() as tx:
                worker = claim_next_runnable_session(
                    tx,
                    worker_id="w1",
                    lease_ttl_seconds=120,
                    max_concurrent_sessions=1,
                    clock=clock,
                )
                assert worker is not None
                assert worker.task_id == report_id
                assert worker.agent_id == ctx.agent_id
                report = get_task(tx, report_id)
                append_session_event(
                    tx,
                    session_id=worker.session_id,
                    event_type="tool_result",
                    provenance="untrusted_external",
                    payload={"tool_call_id": "tc_external_source"},
                    clock=clock,
                )
            delegated_ctx = replace(
                ctx,
                task_id=report_id,
                session_id=worker.session_id,
                lease_epoch=worker.lease_epoch,
            )
            await tools["workspace_write"].execute(
                delegated_ctx, {"path": "work/findings.md", "content": "observed\n"}
            )
            delivered = await t_complete.execute(
                delegated_ctx,
                {
                    "summary": "Report available",
                    "artifact_refs": [
                        {"path": "work/findings.md", "title": "Findings", "kind": "report"}
                    ],
                },
            )
            assert delivered.yield_kind == "completed"
            assert git.head_sha(cid, report.git_branch) is None
            with db.write_tx() as tx:
                resumed = claim_next_runnable_session(
                    tx,
                    worker_id="w1",
                    lease_ttl_seconds=120,
                    max_concurrent_sessions=1,
                    clock=clock,
                )
                assert resumed is not None
                assert resumed.session_id == ctx.session_id
                assert resumed.lease_epoch > ctx.lease_epoch
                stored = get_task(tx, report_id).merge_receipt_json
                events = list_all_session_events(tx, session_id=ctx.session_id)
                wake = json.loads(
                    next(e.payload_json for e in reversed(events) if e.event_type == "tool_result")
                )
            ctx = replace(ctx, lease_epoch=resumed.lease_epoch)
            # Both wake paths provide a direct, versioned read without a lookup or a listing.
            immediate = await s_wait.execute(ctx, {"child_task_ids": [report_id]})
            assert immediate.payload["targets"] == wake["targets"]
            assert immediate.provenance == "untrusted_external"
            _check_wait_receipts(db, ctx, report_id, child_tid)
            target = wake["targets"][0]
            assert target["artifact_count"] == 1
            ref = target["artifact_commit_sha"]
            assert ref == git.head_sha(cid, "main")
            path = target["merge_receipt"]["artifact_refs"][0]["path"]
            assert target["merge_receipt"]["checks_executed"] == 0
            published = await tools["workspace_read"].execute(ctx, {"path": path, "ref": ref})
            assert published.payload["content"] == "observed\n"
            detail = await t_query.execute(ctx, {"task_id": report_id})
            assert detail.provenance == "untrusted_external"
            assert (
                await t_query.execute(ctx, {"status": "done"})
            ).provenance == "untrusted_external"
            assert (
                await t_query.execute(ctx, {"status": "cancelled"})
            ).provenance == "internal_workspace"
            receipt = detail.payload["merge_receipt"]
            assert isinstance(receipt, dict)
            assert stored is not None
            assert receipt == json.loads(stored)
            assert detail.payload["reverted_at"] is None
            assert detail.payload["artifact_commit_sha"] == ref
            assert detail.payload["acceptance_criteria"] == "Publish the reviewed findings."
            assert receipt["artifact_refs"][0]["path"] == path
            assert receipt["checks_executed"] == 0
            await _check_discovery(t_query, ctx, report_id)
            undone = undo_task_merge(
                db,
                company_id=cid,
                git=git,
                task_id=report_id,
                caller_role="owner",
                caller_step_up_verified=True,
                member_id=owner.member_id,
                device_id=dev.device_id,
                reason="Superseded",
                trace_id="trc_undo",
                clock=clock,
            )
            history = await t_query.execute(ctx, {"task_id": report_id})
            assert history.payload["reverted_at"] == undone.reverted_at is not None
            assert history.payload["merge_receipt"] == receipt
            assert history.payload["artifact_commit_sha"] is None
            withdrawn = await s_wait.execute(ctx, {"child_task_ids": [report_id]})
            targets = withdrawn.payload["targets"]
            assert isinstance(targets, list)
            assert targets[0]["reverted_at"] == undone.reverted_at
            assert targets[0]["merge_receipt"] is None
            original = await tools["workspace_read"].execute(
                ctx, {"path": path, "ref": receipt["commit_sha"]}
            )
            assert original.payload["content"] == "observed\n"

            # 2. Warm-resume the subagent that finished while its parent was offline.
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
                replace(ctx, tool_call_id="tc_blind"),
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
                assert ses_after.lease_epoch == resumed.lease_epoch
                assert all(
                    json.loads(event.payload_json).get("tool_call_id") != "tc_blind"
                    for event in list_all_session_events(ro, session_id=ctx.session_id)
                    if event.event_type == "tool_result"
                )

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
            # Parking until a deadline releases the sandbox.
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

            clock.advance(timedelta(minutes=5))
            with db.write_tx() as tx:
                assert sweep_expired_waiting_sessions(tx, clock=clock) == 1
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
            await _check_missing_artifacts(deps, t_complete, ctx2_re)
            blob = blobs.put(
                cid,
                b"table",
                tier="artifacts",
                content_type="text/plain",
                provenance="internal_workspace",
                created_at=format_utc(clock.now_utc()),
                max_blob_bytes=cfg.max_blob_bytes,
                max_company_blob_bytes=cfg.max_company_blob_bytes,
            )
            done = await t_complete.execute(
                ctx2_re,
                {
                    "summary": "All done",
                    "artifact_refs": [
                        {"blob_id": blob.blob_id, "title": "Table", "kind": "data"},
                        {"path": "COMPANY.md", "title": "Charter", "kind": "document"},
                    ],
                },
            )
            assert done.yield_kind == "completed"
            result = await t_query.execute(ctx, {"task_id": t2.task_id})
            zero_diff = result.payload["merge_receipt"]
            assert isinstance(zero_diff, dict)
            assert zero_diff["commit_sha"] is None
            assert result.payload["artifact_commit_sha"] == t2.base_commit_sha
            assert zero_diff["artifact_refs"][0]["blob_id"] == blob.blob_id
            table = await tools["blob_read"].execute(
                ctx, {"blob_id": zero_diff["artifact_refs"][0]["blob_id"]}
            )
            assert table.payload["content"] == "table"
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
                await t_query.execute(blind_ctx, {"task_id": report_id})
            with pytest.raises(AuthorizationError):
                await t_create.execute(blind_ctx, {"title": "No"})
        finally:
            db.close()

    asyncio.run(_run())
