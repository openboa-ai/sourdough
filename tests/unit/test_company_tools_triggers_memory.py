"""Unit tests for L4 trigger, trace-harvest, finding, and strategic proposal tools."""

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
from sourdough.company.merge_gate import MergeGateService
from sourdough.company.tasks import create_task, get_task, prepare_task_creation_git_context
from sourdough.company.tools.base import CompanyToolDependencies
from sourdough.company.tools.triggers_and_memory import (
    FindingRecordTool,
    ProposalRequestTool,
    TraceQueryTool,
    TriggerCancelTool,
    TriggerListTool,
    TriggerScheduleTimerTool,
    TriggerUpdateTool,
)
from sourdough.foundation.clock import FixedClock, format_utc
from sourdough.foundation.config import RuntimeConfig
from sourdough.foundation.errors import ConflictError, ValidationError
from sourdough.foundation.ids import new_id
from sourdough.foundation.ports import (
    BlobMount,
    ExecResult,
    ExportedFile,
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
from sourdough.runtime.sessions import claim_next_runnable_session, get_session
from sourdough.security.gateway import OutboundTrafficGuard

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from pathlib import Path


class _StubSbx:
    def __init__(self) -> None:
        self.destroyed: list[str] = []

    def profile_billing_factor(self, spec: SandboxSpec) -> Decimal:
        _ = spec
        return Decimal(1)

    async def create(
        self, sandbox_id: str, company_id: str, session_id: str, spec: SandboxSpec
    ) -> SandboxHandle:
        return SandboxHandle(sandbox_id, company_id, session_id, spec)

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


def test_trigger_trace_finding_and_strategic_proposal_tools(tmp_path: Path) -> None:
    """Verify timer schedule/list/cancel, learning update, trace harvest, finding, & proposal."""

    async def _run() -> None:
        cid = new_id("company")
        clock = FixedClock(datetime(2026, 6, 1, 10, 0, tzinfo=UTC))
        cfg = RuntimeConfig()
        db = CompanyDatabase(tmp_path / "companies" / cid)
        git = DulwichGitProvider(tmp_path / "git")
        git.init_company_repo(cid)
        blobs = LocalBlobStore(tmp_path / "blobs")
        sbx = _StubSbx()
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
                agent, learn_trig_id = create_agent(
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
                gctx = prepare_task_creation_git_context(git, company_id=cid)
                task, _ = create_task(
                    tx,
                    git_context=gctx,
                    title="Learning harvest",
                    description="Harvest",
                    clock=clock,
                    config=cfg,
                    actor_type="member",
                    actor_id=owner.member_id,
                    trace_id="trc_t1",
                    learning_context={"window_end_at": format_utc(clock.now_utc())},
                )
                ses = claim_next_runnable_session(
                    tx,
                    worker_id="w1",
                    lease_ttl_seconds=120,
                    max_concurrent_sessions=4,
                    clock=clock,
                )
                assert ses is not None
                tx.execute(
                    "UPDATE sessions SET sandbox_id = 'sbx_prop_1' WHERE session_id = ?;",
                    (ses.session_id,),
                )

            ctx = ToolContext(
                company_id=cid,
                task_id=task.task_id,
                session_id=ses.session_id,
                agent_id=agent.agent_id,
                agent_slug=agent.slug,
                lease_epoch=ses.lease_epoch,
                isolation_scope="standard",
                priority_lane=1,
                llm_output_event_seq=1,
                trace_id="trc_run",
                tool_call_id="tc_1",
                cancel_token=CancellationToken(),
            )
            t_sched = TriggerScheduleTimerTool(
                name="trigger_schedule_timer",
                description="sched",
                input_schema={},
                action_risk="internal_write",
                provenance_output="internal_workspace",
                allowed_scopes=frozenset({"standard"}),
                stateful=True,
                deps=deps,
            )
            t_list = TriggerListTool(
                name="trigger_list",
                description="list",
                input_schema={},
                action_risk="read",
                provenance_output="internal_workspace",
                allowed_scopes=frozenset({"standard", "read_only"}),
                stateful=False,
                deps=deps,
            )
            t_upd = TriggerUpdateTool(
                name="trigger_update",
                description="upd",
                input_schema={},
                action_risk="internal_write",
                provenance_output="internal_workspace",
                allowed_scopes=frozenset({"standard"}),
                stateful=True,
                deps=deps,
            )
            t_canc = TriggerCancelTool(
                name="trigger_cancel",
                description="canc",
                input_schema={},
                action_risk="internal_write",
                provenance_output="internal_workspace",
                allowed_scopes=frozenset({"standard"}),
                stateful=True,
                deps=deps,
            )
            trace_q = TraceQueryTool(
                name="trace_query",
                description="trace",
                input_schema={},
                action_risk="read",
                provenance_output="internal_workspace",
                allowed_scopes=frozenset({"standard", "read_only"}),
                stateful=False,
                deps=deps,
            )
            f_rec = FindingRecordTool(
                name="finding_record",
                description="finding",
                input_schema={},
                action_risk="internal_write",
                provenance_output="internal_workspace",
                allowed_scopes=frozenset({"standard", "read_only"}),
                stateful=True,
                deps=deps,
            )
            p_req = ProposalRequestTool(
                name="proposal_request",
                description="prop",
                input_schema={},
                action_risk="internal_write",
                provenance_output="internal_workspace",
                allowed_scopes=frozenset({"standard"}),
                stateful=True,
                deps=deps,
            )

            # 1. Schedule timer (atomic + secret scrubbed + replay), list, update, cancel, & cap.
            scrubber.register("sk-live-timer-secret-99999")
            fire_at = format_utc(clock.now_utc() + timedelta(minutes=10))
            sched = await t_sched.execute(
                ctx,
                {
                    "fire_at": fire_at,
                    "title": "Check sk-live-timer-secret-99999",
                    "description": "Token sk-live-timer-secret-99999",
                },
            )
            assert sched.status == "already_persisted"
            timer_id = str(sched.payload["trigger_id"])
            with db.read_conn() as ro:
                spec_row = ro.fetchone(
                    "SELECT spec_json FROM triggers WHERE trigger_id = ?;", (timer_id,)
                )
                assert spec_row is not None
                assert "sk-live-timer-secret-99999" not in str(spec_row["spec_json"])
            # Crash-replay with same tool_call_id returns stored result without duplicate timer!
            sched_replay = await t_sched.execute(ctx, {"fire_at": fire_at, "title": "Check back"})
            assert sched_replay.payload["trigger_id"] == timer_id
            listed = await t_list.execute(ctx, {})
            assert listed.payload["coverage_complete"] is True
            assert len(listed.payload["triggers"]) == 2  # type: ignore[arg-type]
            upd_ctx = replace(ctx, tool_call_id="tc_upd_1")
            upd = await t_upd.execute(
                upd_ctx,
                {"trigger_id": learn_trig_id, "pace_limits": {"min_interval_seconds": 7200}},
            )
            assert upd.status == "already_persisted"
            assert int(upd.payload["version"]) >= 2  # type: ignore[arg-type]
            upd_replay = await t_upd.execute(
                upd_ctx,
                {"trigger_id": learn_trig_id, "pace_limits": {"min_interval_seconds": 7200}},
            )
            assert upd_replay.payload == upd.payload
            canc_ctx = replace(ctx, tool_call_id="tc_canc_1")
            canc = await t_canc.execute(canc_ctx, {"trigger_id": timer_id})
            assert canc.status == "already_persisted"
            assert canc.payload["status"] == "cancelled"
            canc_replay = await t_canc.execute(canc_ctx, {"trigger_id": timer_id})
            assert canc_replay.payload == canc.payload

            # Per-session timer quota holds even after cancelling earlier timers!
            for idx in range(2, cfg.max_timers_scheduled_per_session + 1):
                await t_sched.execute(
                    replace(ctx, tool_call_id=f"tc_sched_{idx}"),
                    {"fire_at": fire_at, "title": f"Extra {idx}"},
                )
            with pytest.raises(ConflictError, match="Per-session timer"):
                await t_sched.execute(
                    replace(ctx, tool_call_id="tc_sched_over"),
                    {"fire_at": fire_at, "title": "Over cap"},
                )

            # 2. Trace query validates windows, requires contiguity, and harvests all 5 sources!
            with pytest.raises(ValidationError, match="until must be greater"):
                await trace_q.execute(
                    ctx,
                    {
                        "since": format_utc(clock.now_utc()),
                        "until": format_utc(clock.now_utc() - timedelta(minutes=1)),
                    },
                )
            # Non-contiguous gap query must NOT advance learning harvest_complete!
            await trace_q.execute(
                ctx,
                {
                    "since": format_utc(clock.now_utc() - timedelta(seconds=5)),
                    "until": format_utc(clock.now_utc()),
                    "limit": 10,
                },
            )
            with db.read_conn() as ro:
                t_gap = get_task(ro, task.task_id)
                lctx_gap = json.loads(t_gap.learning_context_json or "{}")
                assert lctx_gap.get("harvest_complete") is not True

            tq = await trace_q.execute(ctx, {"limit": 10})
            assert tq.payload["has_more"] is False
            assert tq.payload["tasks"] == []
            assert "external_actions" in tq.payload
            assert "findings" in tq.payload
            assert "steering_notes" in tq.payload
            with db.read_conn() as ro:
                t_live = get_task(ro, task.task_id)
                lctx = json.loads(t_live.learning_context_json or "{}")
                assert lctx["harvest_complete"] is True

            # Task harvest strictly filters to caller's completed/reverted non-self-learning tasks!
            now_iso = format_utc(clock.now_utc())
            with db.write_tx() as tx:
                other_agent, _ = create_agent(
                    tx,
                    slug="ops",
                    name="Ops",
                    role_summary="Ops",
                    model_preference="gpt-5",
                    policy=AgentPolicy(),
                    actor_id=owner.member_id,
                    device_id=dev.device_id,
                    trace_id="trc_other",
                    clock=clock,
                )
                t_ok, _ = create_task(
                    tx,
                    git_context=gctx,
                    title="Shipped feature",
                    description="Done",
                    owner_agent_id=agent.agent_id,
                    clock=clock,
                    config=cfg,
                    actor_type="member",
                    actor_id=owner.member_id,
                    trace_id="trc_ok",
                )
                t_other, _ = create_task(
                    tx,
                    git_context=gctx,
                    title="Other agent done",
                    description="Other",
                    owner_agent_id=other_agent.agent_id,
                    clock=clock,
                    config=cfg,
                    actor_type="member",
                    actor_id=owner.member_id,
                    trace_id="trc_ot",
                )
                t_learn_done, _ = create_task(
                    tx,
                    git_context=gctx,
                    title="Self learning done",
                    description="Skip",
                    owner_agent_id=agent.agent_id,
                    trigger_id=learn_trig_id,
                    clock=clock,
                    config=cfg,
                    actor_type="system",
                    actor_id=learn_trig_id,
                    trace_id="trc_ld",
                )
                tx.execute(
                    "UPDATE tasks SET status = 'done', completed_at = ?, updated_at = ? "
                    "WHERE task_id = ?;",
                    (now_iso, now_iso, t_learn_done.task_id),
                )
                t_learn_rev, _ = create_task(
                    tx,
                    git_context=gctx,
                    title="Self learning reverted",
                    description="Keep",
                    owner_agent_id=agent.agent_id,
                    trigger_id=learn_trig_id,
                    clock=clock,
                    config=cfg,
                    actor_type="system",
                    actor_id=learn_trig_id,
                    trace_id="trc_lr",
                )
                for tid in (t_ok.task_id, t_other.task_id, t_learn_rev.task_id):
                    tx.execute(
                        "UPDATE tasks SET status = 'done', completed_at = ?, updated_at = ? "
                        "WHERE task_id = ?;",
                        (now_iso, now_iso, tid),
                    )
                tx.execute(
                    "UPDATE tasks SET reverted_at = ?, rollback_ref = 'refs/rollback/1', "
                    "revert_commit_sha = 'abc123', revert_reason = 'bad' WHERE task_id = ?;",
                    (now_iso, t_learn_rev.task_id),
                )
            tq_tasks = await trace_q.execute(ctx, {"kind": "tasks", "limit": 20})
            task_rows = tq_tasks.payload["tasks"]
            assert isinstance(task_rows, list)
            returned_ids = {
                str(r["task_id"]) for r in task_rows if isinstance(r, dict) and "task_id" in r
            }
            assert returned_ids == {t_ok.task_id, t_learn_rev.task_id}
            # Mixed-length pagination preserves exhausted source markers (zero duplicate re-reads)!
            p1 = await trace_q.execute(ctx, {"limit": 1})
            assert p1.payload["has_more"] is True
            assert str(p1.payload["next_proposals_after"]).startswith("done|")
            p2 = await trace_q.execute(
                ctx,
                {
                    "limit": 1,
                    "tasks_after": p1.payload["next_tasks_after"],
                    "proposals_after": p1.payload["next_proposals_after"],
                    "external_actions_after": p1.payload["next_external_actions_after"],
                    "findings_after": p1.payload["next_findings_after"],
                    "steering_after": p1.payload["next_steering_after"],
                },
            )
            assert p2.payload["has_more"] is False
            assert p2.payload["proposals"] == []
            assert p2.payload["next_tasks_after"] is None

            # 3. Finding rejects invalid kind and records atomically with replay idempotency!
            with pytest.raises(ValidationError):
                await f_rec.execute(
                    ctx, {"kind": "bogus", "title": "Bad", "summary": "No", "evidence_refs": []}
                )
            fnd_ctx = replace(ctx, tool_call_id="tc_fnd_1")
            fnd = await f_rec.execute(
                fnd_ctx,
                {
                    "kind": "risk",
                    "title": "Latency spike",
                    "summary": "p99 > 2s",
                    "evidence_refs": [task.task_id],
                },
            )
            assert fnd.status == "already_persisted"
            assert fnd.payload["kind"] == "risk"
            fnd_replay = await f_rec.execute(
                fnd_ctx,
                {
                    "kind": "risk",
                    "title": "Latency spike",
                    "summary": "p99 > 2s",
                    "evidence_refs": [task.task_id],
                },
            )
            assert fnd_replay.payload["finding_id"] == fnd.payload["finding_id"]

            # 4. Strategic choice proposal validates fork fields, preserves payload & lease_epoch!
            with pytest.raises(ValidationError):
                await p_req.execute(ctx, {"summary": "Missing fields", "options": ["A", "B"]})
            pr = await p_req.execute(
                replace(ctx, tool_call_id="tc_prop_1"),
                {
                    "fork_kind": "charter_conflict",
                    "summary": "Choose pricing tier",
                    "options": ["A", "B"],
                    "recommended_option": "A",
                    "evidence_refs": [task.task_id],
                },
            )
            assert pr.yield_kind == "proposal"
            assert pr.status == "already_persisted"
            assert "sbx_prop_1" in sbx.destroyed
            with db.read_conn() as ro:
                s_after = get_session(ro, ses.session_id)
                assert s_after.status == "waiting_proposal"
                assert s_after.lease_epoch == ses.lease_epoch
            # Re-calling while parked fails closed!
            with pytest.raises(ConflictError):
                await p_req.execute(
                    replace(ctx, tool_call_id="tc_prop_2"),
                    {
                        "fork_kind": "irreversible_commitment",
                        "summary": "Second choice",
                        "options": ["X", "Y"],
                        "recommended_option": "X",
                        "evidence_refs": [task.task_id],
                    },
                )
        finally:
            db.close()

    asyncio.run(_run())
