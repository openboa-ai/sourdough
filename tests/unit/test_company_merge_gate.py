"""Unit tests for L4 deterministic `MergeGateService`."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING

import pytest

from sourdough.adapters.git_dulwich import DulwichGitProvider
from sourdough.company.agents import create_agent
from sourdough.company.merge_gate import MergeGateService
from sourdough.company.tasks import create_task, get_task, prepare_task_creation_git_context
from sourdough.foundation.clock import FixedClock, format_utc, utc_date_str
from sourdough.foundation.config import RuntimeConfig
from sourdough.foundation.errors import ConflictError
from sourdough.foundation.ids import new_id
from sourdough.foundation.ports import (
    BlobMount,
    ExecResult,
    ExportedFile,
    FileChange,
    SandboxHandle,
    SandboxSpec,
    WorkspaceDiff,
)
from sourdough.foundation.types import (
    AgentPolicy,
    ArtifactRef,
    CancellationToken,
    CompanyPolicy,
    MergeReceipt,
    sha256_hex,
)
from sourdough.platform.db.runtime import CompanyDatabase
from sourdough.platform.sovereignty import insert_company_bootstrap
from sourdough.runtime.sessions import (
    append_session_event,
    claim_next_runnable_session,
)
from sourdough.security.proposals import get_proposal, transition_proposal_human_decision

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence
    from pathlib import Path


class _StubSandbox:
    def __init__(self) -> None:
        self.timed_out = False
        self.synced_files: dict[str, bytes] = {}
        self.destroyed: list[str] = []

    def profile_billing_factor(self, spec: SandboxSpec) -> Decimal:
        _ = spec
        return Decimal(1)

    async def create(
        self,
        sandbox_id: str,
        company_id: str,
        session_id: str,
        spec: SandboxSpec,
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
        _ = (handle, deleted_paths, target_head_sha, readonly_blobs, file_modes)
        self.synced_files = dict(files)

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
        return ExecResult(
            exit_code=0,
            stdout="ok\n",
            stderr="",
            timed_out=self.timed_out,
            cancelled=False,
            billed_compute_seconds=Decimal("1.0"),
        )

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
        is_active_fn: Callable[[str], bool],
        company_id: str | None = None,
    ) -> int:
        _ = (batch_limit, min_age_seconds, is_active_fn, company_id)
        return 0


def _boot(
    db: CompanyDatabase,
    *,
    cid: str,
    clock: FixedClock,
    policy: CompanyPolicy | None = None,
) -> tuple[str, str, str]:
    with db.write_tx() as tx:
        _, owner, dev = insert_company_bootstrap(
            tx,
            company_id=cid,
            slug="acme",
            name="Acme",
            policy=policy or CompanyPolicy(),
            node_public_key_ed25519="node-pub",
            owner_recovery_key_sha256=sha256_hex("rec"),
            owner_display_name="Founder",
            owner_device_name="Mac",
            owner_device_kind="browser",
            owner_public_key_ed25519="owner-pub",
            relay_url=None,
            clock=clock,
        )
        agent, _ = create_agent(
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
        return owner.member_id, dev.device_id, agent.agent_id


def test_merge_gate_autonomous_checks_crash_recovery_and_zero_diff(tmp_path: Path) -> None:
    """Verify pinned-main checks, step-0 receipt recovery, and zero-diff fast path."""

    async def _run() -> None:
        cid = new_id("company")
        clock = FixedClock(datetime(2026, 6, 1, 10, 0, tzinfo=UTC))
        cfg = RuntimeConfig()
        db = CompanyDatabase(tmp_path / "companies" / cid)
        git = DulwichGitProvider(tmp_path / "git")
        main0 = git.init_company_repo(cid)
        assert main0 is not None
        sandbox = _StubSandbox()
        mg = MergeGateService(
            company_id=cid,
            db=db,
            git=git,
            sandbox=sandbox,
            config=cfg,
            clock=clock,
        )
        try:
            member_id, _device_id, agent_id = _boot(db, cid=cid, clock=clock)
            # Install a pinned standing check on main for src/**
            checks_json = json.dumps(
                {
                    "checks": [
                        {
                            "name": "unit",
                            "argv": ["python3", "-c", "print('ok')"],
                            "cwd": "/workspace",
                            "timeout_seconds": 30,
                            "path_globs": ["src/**"],
                        }
                    ]
                }
            ).encode("utf-8")
            git.create_branch(cid, "task/setup_chk", main0)
            git.commit_tree(
                cid,
                "task/setup_chk",
                main0,
                (FileChange(path=".sourdough/checks.json", content=checks_json),),
                message="add checks",
                author_name="owner",
                author_email="owner@sourdough.local",
            )
            main1 = git.merge_branch(
                cid,
                "task/setup_chk",
                main0,
                "setup_chk",
                author_name="owner",
                author_email="owner@sourdough.local",
                message="add checks",
            )

            # 1. Autonomous merge runs pinned-main check and lands cleanly!
            gctx = prepare_task_creation_git_context(git, company_id=cid)
            with db.write_tx() as tx:
                t1, _s1 = create_task(
                    tx,
                    git_context=gctx,
                    title="Add helper",
                    description="src/helper.py",
                    clock=clock,
                    config=cfg,
                    actor_type="member",
                    actor_id=member_id,
                    trace_id="trc_1",
                )
                ses1 = claim_next_runnable_session(
                    tx,
                    worker_id="w1",
                    lease_ttl_seconds=60,
                    max_concurrent_sessions=4,
                    clock=clock,
                )
                assert ses1 is not None
            git.create_branch(cid, t1.git_branch, main1)
            submitted = git.commit_tree(
                cid,
                t1.git_branch,
                main1,
                (FileChange(path="src/helper.py", content=b"x = 1\n"),),
                message="add helper",
                author_name="eng",
                author_email="eng@sourdough.local",
            )
            # A zero exit code cannot certify a check that ran out of time.
            sandbox.timed_out = True
            expired = await mg.run_task_complete(
                task_id=t1.task_id,
                session_id=ses1.session_id,
                agent_id=agent_id,
                lease_epoch=ses1.lease_epoch,
                summary="Submitted before the deadline",
                trace_id="trc_expired",
                tool_call_id="tc_expired",
            )
            assert expired.status == "check_failed"
            assert expired.details
            assert "timed out" in str(expired.details["check"])
            assert expired.details["checked_head_commit_sha"] == submitted
            assert git.head_sha(cid, "main") == main1
            sandbox.timed_out = False
            out1 = await mg.run_task_complete(
                task_id=t1.task_id,
                session_id=ses1.session_id,
                agent_id=agent_id,
                lease_epoch=ses1.lease_epoch,
                summary="Added helper",
                artifact_refs=(ArtifactRef(title="Helper", kind="code", path="src/helper.py"),),
                trace_id="trc_mg1",
                tool_call_id="tc_1",
            )
            assert out1.status == "merged"
            assert out1.commit_sha is not None
            assert out1.receipt is not None
            assert out1.receipt.checks_executed == 1
            assert out1.receipt.checks_passed == 1
            assert out1.receipt.coverage_complete is True
            assert out1.receipt.artifact_refs[0].path == "src/helper.py"

            # 2. Zero-diff fast path completes without merge commit!
            gctx2 = prepare_task_creation_git_context(git, company_id=cid)
            with db.write_tx() as tx:
                t2, _s2 = create_task(
                    tx,
                    git_context=gctx2,
                    title="Research only",
                    description="No workspace writes",
                    clock=clock,
                    config=cfg,
                    actor_type="member",
                    actor_id=member_id,
                    trace_id="trc_2",
                )
                ses2 = claim_next_runnable_session(
                    tx,
                    worker_id="w1",
                    lease_ttl_seconds=60,
                    max_concurrent_sessions=4,
                    clock=clock,
                )
                assert ses2 is not None
            out2 = await mg.run_task_complete(
                task_id=t2.task_id,
                session_id=ses2.session_id,
                agent_id=agent_id,
                lease_epoch=ses2.lease_epoch,
                summary="Findings only",
                trace_id="trc_mg2",
            )
            assert out2.status == "zero_diff"
            assert out2.commit_sha is None

            # 3. Step-0 crash convergence recovers persisted pre-merge merge_gate_receipt!
            main2 = git.head_sha(cid, "main")
            assert main2 is not None
            gctx3 = prepare_task_creation_git_context(git, company_id=cid)
            with db.write_tx() as tx:
                t3, _s3 = create_task(
                    tx,
                    git_context=gctx3,
                    title="Crash window",
                    description="Landed before crash",
                    clock=clock,
                    config=cfg,
                    actor_type="member",
                    actor_id=member_id,
                    trace_id="trc_3",
                )
                ses3 = claim_next_runnable_session(
                    tx,
                    worker_id="w1",
                    lease_ttl_seconds=60,
                    max_concurrent_sessions=4,
                    clock=clock,
                )
                assert ses3 is not None
                prior = MergeReceipt(
                    checks_executed=2,
                    checks_passed=2,
                    diff_digest_sha256="dig_prior",
                    artifact_refs=(ArtifactRef(title="Note", kind="file", path="docs/note.md"),),
                    coverage_complete=True,
                )
                append_session_event(
                    tx,
                    session_id=ses3.session_id,
                    event_type="merge_gate_receipt",
                    provenance="internal_workspace",
                    payload={
                        "merge_id": t3.task_id,
                        "receipt": json.loads(prior.model_dump_json()),
                    },
                    clock=clock,
                )
            git.create_branch(cid, t3.git_branch, main2)
            git.commit_tree(
                cid,
                t3.git_branch,
                main2,
                (FileChange(path="docs/note.md", content=b"hi\n"),),
                message="note",
                author_name="eng",
                author_email="eng@sourdough.local",
            )
            landed3 = git.merge_branch(
                cid,
                t3.git_branch,
                main2,
                t3.task_id,
                author_name="eng",
                author_email="eng@sourdough.local",
                message="landed before crash",
            )
            out3 = await mg.run_task_complete(
                task_id=t3.task_id,
                session_id=ses3.session_id,
                agent_id=agent_id,
                lease_epoch=ses3.lease_epoch,
                summary="Recovered",
                trace_id="trc_mg3",
            )
            assert out3.status == "merged"
            assert out3.commit_sha == landed3
            assert out3.receipt is not None
            assert out3.receipt.checks_executed == 2
            assert out3.receipt.diff_digest_sha256 == "dig_prior"
            assert out3.receipt.artifact_refs == prior.artifact_refs
        finally:
            db.close()

    asyncio.run(_run())


@pytest.mark.parametrize("movement", ["disjoint", "before_approval", "during_landing"])
def test_merge_gate_gated_proposal_fulfillment_bypasses_daily_budget_and_handles_disjoint(
    tmp_path: Path,
    movement: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Approved work tolerates disjoint edits but must preserve declared artifacts."""

    async def _run() -> None:
        cid = new_id("company")
        clock = FixedClock(datetime(2026, 6, 1, 10, 0, tzinfo=UTC))
        cfg = RuntimeConfig(sandbox_compute_second_micros=100)
        db = CompanyDatabase(tmp_path / "companies" / cid)
        git = DulwichGitProvider(tmp_path / "git")
        main0 = git.init_company_repo(cid)
        assert main0 is not None
        sandbox = _StubSandbox()
        mg = MergeGateService(
            company_id=cid,
            db=db,
            git=git,
            sandbox=sandbox,
            config=cfg,
            clock=clock,
        )
        try:
            member_id, device_id, agent_id = _boot(
                db,
                cid=cid,
                clock=clock,
                policy=CompanyPolicy(daily_budget_micros=1000),
            )
            checks_json = json.dumps(
                {
                    "checks": [
                        {
                            "name": "gov-check",
                            "argv": ["echo", "ok"],
                            "cwd": "/workspace",
                            "timeout_seconds": 10,
                            "path_globs": ["COMPANY.md"],
                        }
                    ]
                }
            ).encode("utf-8")
            git.create_branch(cid, "task/chk", main0)
            git.commit_tree(
                cid,
                "task/chk",
                main0,
                (
                    FileChange(path=".sourdough/checks.json", content=checks_json),
                    FileChange(path="workspace/report.md", content=b"original"),
                ),
                message="checks",
                author_name="owner",
                author_email="owner@sourdough.local",
            )
            main1 = git.merge_branch(
                cid,
                "task/chk",
                main0,
                "chk_setup",
                author_name="owner",
                author_email="owner@sourdough.local",
                message="checks",
            )
            gctx = prepare_task_creation_git_context(git, company_id=cid)
            with db.write_tx() as tx:
                t_gov, _s_gov = create_task(
                    tx,
                    git_context=gctx,
                    title="Update charter",
                    description="Edit COMPANY.md",
                    clock=clock,
                    config=cfg,
                    actor_type="member",
                    actor_id=member_id,
                    trace_id="trc_gov",
                )
                ses = claim_next_runnable_session(
                    tx,
                    worker_id="w1",
                    lease_ttl_seconds=60,
                    max_concurrent_sessions=4,
                    clock=clock,
                )
                assert ses is not None
            git.create_branch(cid, t_gov.git_branch, main1)
            git.commit_tree(
                cid,
                t_gov.git_branch,
                main1,
                (FileChange(path="COMPANY.md", content=b"# New Charter\n"),),
                message="edit charter",
                author_name="eng",
                author_email="eng@sourdough.local",
            )
            report = ArtifactRef(title="Report", kind="file", path="workspace/report.md")
            out = await mg.run_task_complete(
                task_id=t_gov.task_id,
                session_id=ses.session_id,
                agent_id=agent_id,
                lease_epoch=ses.lease_epoch,
                summary="Update charter",
                artifact_refs=(report,),
                trace_id="trc_gov_mg",
            )
            assert out.status == "gated_proposal"
            assert out.proposal_id is not None

            # Exhaust the daily operating budget and advance main outside the charter diff.
            with db.write_tx() as tx:
                tx.execute(
                    "UPDATE budget_windows SET spent_micros = 1000, updated_at = ? "
                    "WHERE period_kind = 'daily' AND window_date = ? "
                    "AND scope_kind = 'operating' AND scope_ref = '';",
                    (format_utc(clock.now_utc()), utc_date_str(clock.now_utc())),
                )
                prop = get_proposal(tx, out.proposal_id)
                transition_proposal_human_decision(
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
            git.create_branch(cid, "task/disjoint", main1)
            git.commit_tree(
                cid,
                "task/disjoint",
                main1,
                (
                    FileChange(
                        path="workspace/report.md"
                        if movement == "before_approval"
                        else "memory/other.md",
                        content=b"updated",
                    ),
                ),
                message="disjoint",
                author_name="eng",
                author_email="eng@sourdough.local",
            )
            git.merge_branch(
                cid,
                "task/disjoint",
                main1,
                "disjoint_1",
                author_name="eng",
                author_email="eng@sourdough.local",
                message="disjoint",
            )

            if movement == "during_landing":
                original_merge = git.merge_branch

                def advance_main(
                    company_id: str,
                    branch: str,
                    expected_main_sha: str,
                    merge_id: str,
                    **kwargs: str,
                ) -> str:
                    monkeypatch.setattr(git, "merge_branch", original_merge)
                    git.commit_tree(
                        company_id,
                        "main",
                        expected_main_sha,
                        (FileChange(path="workspace/report.md", content=b"updated"),),
                        author_name="eng",
                        author_email="eng@sourdough.local",
                        message="Correct report",
                    )
                    return original_merge(
                        company_id,
                        branch,
                        expected_main_sha,
                        merge_id,
                        author_name=kwargs["author_name"],
                        author_email=kwargs["author_email"],
                        message=kwargs["message"],
                    )

                monkeypatch.setattr(git, "merge_branch", advance_main)

            landed = await mg.fulfill_approved_gated_merge(
                proposal_id=out.proposal_id,
                worker_id="w_fulfill",
                trace_id="trc_fulfill",
            )
            if movement != "disjoint":
                assert landed is None
                assert git.read_file(cid, "main", "workspace/report.md") == b"updated"
                with db.read_conn() as ro:
                    assert get_task(ro, t_gov.task_id).status == "running"
                    assert (
                        get_proposal(ro, out.proposal_id).fulfillment_error == "proposal_stale_base"
                    )
                return
            assert landed is not None
            with db.read_conn() as ro:
                done_task = get_task(ro, t_gov.task_id)
                assert done_task.status == "done"
                assert done_task.rollback_ref == landed
                assert done_task.merge_receipt_json is not None
                assert MergeReceipt.model_validate_json(
                    done_task.merge_receipt_json
                ).artifact_refs == (report,)
                assert get_proposal(ro, out.proposal_id).fulfillment_status == "completed"
        finally:
            db.close()

    asyncio.run(_run())


def test_merge_gate_hardening_invariants(tmp_path: Path) -> None:
    """Verify session binding, expired lease, cancel, sandbox teardown, budget fit, & retries."""

    async def _run() -> None:
        cid = new_id("company")
        clock = FixedClock(datetime(2026, 6, 1, 10, 0, tzinfo=UTC))
        cfg = RuntimeConfig(sandbox_compute_second_micros=100)
        db = CompanyDatabase(tmp_path / "companies" / cid)
        git = DulwichGitProvider(tmp_path / "git")
        main0 = git.init_company_repo(cid)
        assert main0 is not None
        seen_timeouts: list[int] = []
        exec_hook: list[object] = []

        class _HookSandbox(_StubSandbox):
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
                seen_timeouts.append(timeout_seconds)
                if exec_hook:
                    fn = exec_hook.pop(0)
                    if callable(fn):
                        fn()
                return await super().exec(
                    handle,
                    argv,
                    cwd=cwd,
                    env_non_secret=env_non_secret,
                    timeout_seconds=timeout_seconds,
                    max_output_bytes=max_output_bytes,
                    cancel_token=cancel_token,
                )

        sandbox = _HookSandbox()
        mg = MergeGateService(
            company_id=cid,
            db=db,
            git=git,
            sandbox=sandbox,
            config=cfg,
            clock=clock,
        )
        try:
            member_id, device_id, agent_id = _boot(
                db,
                cid=cid,
                clock=clock,
                policy=CompanyPolicy(daily_budget_micros=500),
            )
            # Install a GLOBAL standing check (empty path_globs) with 10s timeout (1000 micros).
            checks_json = json.dumps(
                {
                    "checks": [
                        {
                            "name": "global-check",
                            "argv": ["echo", "ok"],
                            "cwd": "/workspace",
                            "timeout_seconds": 10,
                            "path_globs": [],
                        }
                    ]
                }
            ).encode("utf-8")
            git.create_branch(cid, "task/gchk", main0)
            git.commit_tree(
                cid,
                "task/gchk",
                main0,
                (FileChange(path=".sourdough/checks.json", content=checks_json),),
                message="global check",
                author_name="owner",
                author_email="owner@sourdough.local",
            )
            main1 = git.merge_branch(
                cid,
                "task/gchk",
                main0,
                "gchk",
                author_name="owner",
                author_email="owner@sourdough.local",
                message="global check",
            )

            # 1. Cross-task session mismatch rejected; expired lease rejected; cancel honored!
            gctx = prepare_task_creation_git_context(git, company_id=cid)
            with db.write_tx() as tx:
                t_a, _ = create_task(
                    tx,
                    git_context=gctx,
                    title="Task A",
                    description="A",
                    clock=clock,
                    config=cfg,
                    actor_type="member",
                    actor_id=member_id,
                    trace_id="trc_a",
                )
                t_b, _ = create_task(
                    tx,
                    git_context=gctx,
                    title="Task B",
                    description="B",
                    clock=clock,
                    config=cfg,
                    actor_type="member",
                    actor_id=member_id,
                    trace_id="trc_b",
                )
                ses_a = claim_next_runnable_session(
                    tx, worker_id="w1", lease_ttl_seconds=60, max_concurrent_sessions=4, clock=clock
                )
                assert ses_a is not None
                tx.execute(
                    "UPDATE sessions SET sandbox_id = 'sbx_session_a' WHERE session_id = ?;",
                    (ses_a.session_id,),
                )
            with pytest.raises(ConflictError) as mismatch:
                await mg.run_task_complete(
                    task_id=t_b.task_id,
                    session_id=ses_a.session_id,
                    agent_id=agent_id,
                    lease_epoch=ses_a.lease_epoch,
                    summary="wrong task",
                    trace_id="trc_mis",
                )
            assert mismatch.value.code == "session_task_mismatch"

            # Cancel token honored even before zero-diff / no-checks landing!
            cancelled = CancellationToken()
            cancelled.cancel("user_stop")
            with pytest.raises(ConflictError) as cancel_exc:
                await mg.run_task_complete(
                    task_id=t_a.task_id,
                    session_id=ses_a.session_id,
                    agent_id=agent_id,
                    lease_epoch=ses_a.lease_epoch,
                    summary="cancelled",
                    trace_id="trc_can",
                    cancel_token=cancelled,
                )
            assert cancel_exc.value.code == "merge_checks_cancelled"

            # Expired lease rejected!
            clock.advance(timedelta(seconds=61))
            with pytest.raises(ConflictError) as exp_exc:
                await mg.run_task_complete(
                    task_id=t_a.task_id,
                    session_id=ses_a.session_id,
                    agent_id=agent_id,
                    lease_epoch=ses_a.lease_epoch,
                    summary="expired",
                    trace_id="trc_exp",
                )
            assert exp_exc.value.code == "session_lease_lost"
            # Restore live lease TTL for remaining checks.
            with db.write_tx() as tx:
                tx.execute(
                    "UPDATE sessions SET lease_expires_at = ? WHERE session_id = ?;",
                    (format_utc(clock.now_utc() + timedelta(seconds=120)), ses_a.session_id),
                )

            # 2. Budget fit (500 micros -> 5s timeout) + global-check concurrent retry + teardown!
            git.create_branch(cid, t_a.git_branch, main1)
            selected_head = git.commit_tree(
                cid,
                t_a.git_branch,
                main1,
                (FileChange(path="src/a.py", content=b"a = 1\n"),),
                message="add a",
                author_name="eng",
                author_email="eng@sourdough.local",
            )

            def _land_concurrent_on_main() -> None:
                git.create_branch(cid, "task/conc", main1)
                git.commit_tree(
                    cid,
                    "task/conc",
                    main1,
                    (FileChange(path="memory/conc.md", content=b"c\n"),),
                    message="conc",
                    author_name="eng",
                    author_email="eng@sourdough.local",
                )
                git.merge_branch(
                    cid,
                    "task/conc",
                    main1,
                    "conc_1",
                    author_name="eng",
                    author_email="eng@sourdough.local",
                    message="conc",
                )

            exec_hook.append(_land_concurrent_on_main)
            out_a = await mg.run_task_complete(
                task_id=t_a.task_id,
                session_id=ses_a.session_id,
                agent_id=agent_id,
                lease_epoch=ses_a.lease_epoch,
                summary="Merged with fit & retry",
                expected_head_commit_sha=selected_head,
                trace_id="trc_fit",
            )
            assert out_a.status == "merged"
            assert seen_timeouts[0] == 5
            assert len(seen_timeouts) == 2
            assert "sbx_session_a" in sandbox.destroyed

            # 3. Gated fulfillment preserves approval on global-check invalidation & settles errors!
            main_now = git.head_sha(cid, "main")
            assert main_now is not None
            with db.write_tx() as tx:
                ses_b = claim_next_runnable_session(
                    tx, worker_id="w1", lease_ttl_seconds=60, max_concurrent_sessions=4, clock=clock
                )
                assert ses_b is not None
                tx.execute(
                    "UPDATE budget_windows SET spent_micros = 0 WHERE scope_kind = 'operating';"
                )
            git.create_branch(cid, t_b.git_branch, main_now)
            git.commit_tree(
                cid,
                t_b.git_branch,
                main_now,
                (FileChange(path="COMPANY.md", content=b"# Updated\n"),),
                message="charter",
                author_name="eng",
                author_email="eng@sourdough.local",
            )
            out_b = await mg.run_task_complete(
                task_id=t_b.task_id,
                session_id=ses_b.session_id,
                agent_id=agent_id,
                lease_epoch=ses_b.lease_epoch,
                summary="Charter update",
                trace_id="trc_b_mg",
            )
            assert out_b.status == "gated_proposal"
            assert out_b.proposal_id is not None
            with db.write_tx() as tx:
                prop_b = get_proposal(tx, out_b.proposal_id)
                transition_proposal_human_decision(
                    tx,
                    proposal_id=prop_b.proposal_id,
                    decision="approved",
                    expected_payload_sha256=prop_b.payload_sha256,
                    caller_role="owner",
                    member_id=member_id,
                    device_id=device_id,
                    signed_envelope_json="{}",
                    signature_ed25519="sig",
                    resolution_note="ok",
                    clock=clock,
                )

            def _land_disjoint_during_gated_check() -> None:
                cur_m = git.head_sha(cid, "main")
                assert cur_m is not None
                git.create_branch(cid, "task/disj_g", cur_m)
                git.commit_tree(
                    cid,
                    "task/disj_g",
                    cur_m,
                    (FileChange(path="memory/disj_g.md", content=b"d\n"),),
                    message="disj_g",
                    author_name="eng",
                    author_email="eng@sourdough.local",
                )
                git.merge_branch(
                    cid,
                    "task/disj_g",
                    cur_m,
                    "disj_g_1",
                    author_name="eng",
                    author_email="eng@sourdough.local",
                    message="disj_g",
                )

            exec_hook.append(_land_disjoint_during_gated_check)
            landed_b = await mg.fulfill_approved_gated_merge(
                proposal_id=out_b.proposal_id,
                worker_id="w_f",
                trace_id="trc_bf",
            )
            assert landed_b is not None
            with db.read_conn() as ro:
                assert get_proposal(ro, out_b.proposal_id).fulfillment_status == "completed"
                assert get_task(ro, t_b.task_id).status == "done"

            # 4. Genuine pre-landing execution exception settles deadlock instead of stranding!
            gctx_c = prepare_task_creation_git_context(git, company_id=cid)
            with db.write_tx() as tx:
                t_c, _ = create_task(
                    tx,
                    git_context=gctx_c,
                    title="Task C",
                    description="C",
                    clock=clock,
                    config=cfg,
                    actor_type="member",
                    actor_id=member_id,
                    trace_id="trc_c",
                )
                ses_c = claim_next_runnable_session(
                    tx, worker_id="w1", lease_ttl_seconds=60, max_concurrent_sessions=4, clock=clock
                )
                assert ses_c is not None
            cur_m2 = git.head_sha(cid, "main")
            assert cur_m2 is not None
            git.create_branch(cid, t_c.git_branch, cur_m2)
            git.commit_tree(
                cid,
                t_c.git_branch,
                cur_m2,
                (FileChange(path="COMPANY.md", content=b"# Broken Exec\n"),),
                message="c",
                author_name="eng",
                author_email="eng@sourdough.local",
            )
            out_c = await mg.run_task_complete(
                task_id=t_c.task_id,
                session_id=ses_c.session_id,
                agent_id=agent_id,
                lease_epoch=ses_c.lease_epoch,
                summary="Charter C",
                trace_id="trc_c_mg",
            )
            assert out_c.proposal_id is not None
            with db.write_tx() as tx:
                prop_c = get_proposal(tx, out_c.proposal_id)
                transition_proposal_human_decision(
                    tx,
                    proposal_id=prop_c.proposal_id,
                    decision="approved",
                    expected_payload_sha256=prop_c.payload_sha256,
                    caller_role="owner",
                    member_id=member_id,
                    device_id=device_id,
                    signed_envelope_json="{}",
                    signature_ed25519="sig",
                    resolution_note="ok",
                    clock=clock,
                )

            def _boom() -> None:
                raise RuntimeError("sandbox exploded")

            exec_hook.append(_boom)
            res_c = await mg.fulfill_approved_gated_merge(
                proposal_id=out_c.proposal_id,
                worker_id="w_f2",
                trace_id="trc_cf",
            )
            assert res_c is None
            with db.read_conn() as ro:
                failed_prop = get_proposal(ro, out_c.proposal_id)
                assert failed_prop.fulfillment_status == "failed"
                assert "sandbox exploded" in (failed_prop.fulfillment_error or "")
        finally:
            db.close()

    asyncio.run(_run())


def test_run_task_complete_recovers_landed_merge_even_when_paused_and_lease_expired(
    tmp_path: Path,
) -> None:
    """Crash recovery settles already-landed merges before checking live lease or company pause."""

    async def _run() -> None:
        cid = new_id("company")
        clock = FixedClock(datetime(2026, 6, 1, 10, 0, tzinfo=UTC))
        cfg = RuntimeConfig()
        db = CompanyDatabase(tmp_path / "companies" / cid)
        git = DulwichGitProvider(tmp_path / "git")
        head0 = git.init_company_repo(cid)
        assert head0 is not None
        try:
            member_id, _dev, agent_id = _boot(db, cid=cid, clock=clock)
            sbx = _StubSandbox()
            mg = MergeGateService(
                company_id=cid, db=db, git=git, sandbox=sbx, config=cfg, clock=clock
            )
            gctx = prepare_task_creation_git_context(git, company_id=cid)
            with db.write_tx() as tx:
                task, _ = create_task(
                    tx,
                    git_context=gctx,
                    title="Crash after land",
                    description="Recover landed merge",
                    clock=clock,
                    config=cfg,
                    actor_type="member",
                    actor_id=member_id,
                    trace_id="trc_land_rec",
                )
                ses = claim_next_runnable_session(
                    tx, worker_id="w1", lease_ttl_seconds=60, max_concurrent_sessions=4, clock=clock
                )
                assert ses is not None
            git.create_branch(cid, task.git_branch, head0)
            branch_sha = git.commit_tree(
                cid,
                task.git_branch,
                head0,
                (FileChange(path="docs/recovered.md", content=b"# Landed before crash\n"),),
                message="work",
                author_name="eng",
                author_email="eng@sourdough.local",
            )
            landed_sha = git.merge_branch(
                cid,
                branch_sha,
                head0,
                task.task_id,
                author_name="eng",
                author_email="eng@sourdough.local",
                message=f"Task {task.task_id}: Crash after land",
            )
            # Simulate crash: lease expired AND company paused before SQLite settlement!
            clock.advance(timedelta(seconds=300))
            with db.write_tx() as tx:
                tx.execute("UPDATE company SET paused = 1;")
                tx.execute(
                    "UPDATE sessions SET status = 'queued', lease_epoch = lease_epoch + 1 "
                    "WHERE session_id = ?;",
                    (ses.session_id,),
                )
            outcome = await mg.run_task_complete(
                task_id=task.task_id,
                session_id=ses.session_id,
                agent_id=agent_id,
                lease_epoch=ses.lease_epoch,
                summary="Recover landed commit",
                expected_head_commit_sha="0" * 40,
                artifact_refs=(ArtifactRef(title="Unrecorded", kind="file", path="missing.md"),),
                trace_id="trc_land_rec_2",
            )
            assert outcome.status == "merged"
            assert outcome.commit_sha == landed_sha
            assert outcome.receipt is not None
            assert outcome.receipt.artifact_refs == ()
            assert not outcome.receipt.coverage_complete
            with db.read_conn() as ro:
                settled = get_task(ro, task.task_id)
                assert settled.status == "done"
                assert settled.rollback_ref == landed_sha
        finally:
            db.close()

    asyncio.run(_run())


@pytest.mark.parametrize(
    ("change", "error"),
    [
        ("expire", "session_lease_lost"),
        ("cancel", "merge_checks_cancelled"),
        ("create_branch", "git_cas_conflict"),
        ("advance_branch", "git_cas_conflict"),
    ],
)
async def test_zero_diff_artifact_validation_rechecks_live_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str, error: str
) -> None:
    """A stale check must not close the task or discard work created during a file read."""
    cid = new_id("company")
    clock = FixedClock(datetime(2026, 6, 1, 10, 0, tzinfo=UTC))
    cfg = RuntimeConfig()
    db = CompanyDatabase(tmp_path / "companies" / cid)
    git = DulwichGitProvider(tmp_path / "git")
    token = CancellationToken()
    try:
        base = git.init_company_repo(cid)
        assert base is not None
        gate = MergeGateService(
            company_id=cid, db=db, git=git, sandbox=_StubSandbox(), config=cfg, clock=clock
        )
        member_id, _, agent_id = _boot(db, cid=cid, clock=clock)
        context = prepare_task_creation_git_context(git, company_id=cid)
        with db.write_tx() as tx:
            task, _ = create_task(
                tx,
                git_context=context,
                title="Confirm charter",
                description="Reference an existing file",
                clock=clock,
                config=cfg,
                actor_type="member",
                actor_id=member_id,
                trace_id="trc_charter",
            )
            session = claim_next_runnable_session(
                tx, worker_id="w1", lease_ttl_seconds=60, max_concurrent_sessions=1, clock=clock
            )
            assert session is not None
        if change == "advance_branch":
            git.create_branch(cid, task.git_branch, base)
        read_file = git.read_file

        def interrupt_read(company_id: str, ref: str, path: str) -> bytes:
            data = read_file(company_id, ref, path)
            if change == "expire":
                clock.advance(timedelta(seconds=60))
            elif change == "cancel":
                token.cancel()
            else:
                if change == "create_branch":
                    git.create_branch(cid, task.git_branch, base)
                git.commit_tree(
                    cid,
                    task.git_branch,
                    base,
                    (FileChange(path="draft.md", content=b"new work"),),
                    author_name="eng",
                    author_email="eng@sourdough.local",
                    message="Continue work",
                )
            return data

        monkeypatch.setattr(git, "read_file", interrupt_read)
        with pytest.raises(ConflictError) as exc:
            await gate.run_task_complete(
                task_id=task.task_id,
                session_id=session.session_id,
                lease_epoch=session.lease_epoch,
                agent_id=agent_id,
                artifact_refs=(ArtifactRef(path="COMPANY.md", title="Charter", kind="file"),),
                cancel_token=token,
                summary="Confirmed",
                trace_id="trc_verify_charter",
            )
        assert exc.value.code == error
        with db.read_conn() as ro:
            assert get_task(ro, task.task_id).merge_receipt_json is None
        assert git.head_sha(cid, "main") == base
        if change in {"create_branch", "advance_branch"}:
            assert read_file(cid, task.git_branch, "draft.md") == b"new work"
    finally:
        db.close()
