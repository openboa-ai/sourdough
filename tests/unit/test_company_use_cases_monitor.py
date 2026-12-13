"""Unit tests for L4 company use cases and deterministic CompanyNodeSupervisor."""

from __future__ import annotations

import asyncio
import json
import tarfile
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING
from unittest.mock import Mock

import pytest

import sourdough.company.monitor as monitor_mod
import sourdough.company.task_control as task_control
from sourdough.adapters.blob_local import LocalBlobStore
from sourdough.adapters.git_dulwich import DulwichGitProvider
from sourdough.adapters.secret_vault import LocalAesGcmSecretStore
from sourdough.company.agents import create_agent, pause_agent
from sourdough.company.findings import list_findings, resolve_finding
from sourdough.company.lifecycle_sink import SqlCompanyLifecycleSink
from sourdough.company.merge_gate import MergeGateService
from sourdough.company.monitor import CompanyEventBus, CompanyNodeSupervisor
from sourdough.company.tasks import (
    WaitOutput,
    create_task,
    get_task,
    prepare_task_creation_git_context,
)
from sourdough.company.tools.base import CompanyToolDependencies
from sourdough.company.tools.registry import build_company_tool_registry
from sourdough.company.triggers import create_trigger, get_trigger
from sourdough.company.use_cases import (
    delete_company_use_case,
    export_company_bundle,
    pause_company_use_case,
    purge_deleted_company_storage,
    reconcile_external_action_use_case,
    resolve_proposal_coordinated,
    resume_company_use_case,
)
from sourdough.foundation.clock import (
    FixedClock,
    format_utc,
    utc_date_str,
    utc_month_start_str,
)
from sourdough.foundation.config import RuntimeConfig
from sourdough.foundation.errors import (
    ConflictError,
    RateLimitError,
    StepUpRequiredError,
)
from sourdough.foundation.ids import new_id
from sourdough.foundation.ports import (
    BlobMount,
    ExecResult,
    ExportedFile,
    LlmResponse,
    LlmToolCall,
    PushWakeSignal,
    SandboxHandle,
    SandboxSpec,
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
from sourdough.platform.sovereignty import get_company, insert_company_bootstrap
from sourdough.runtime.runner import SessionRunner
from sourdough.runtime.sessions import (
    append_session_event,
    claim_next_runnable_session,
    create_session,
    get_session,
    list_all_session_events,
)
from sourdough.security.auth import AuthenticatedCaller
from sourdough.security.budget import get_budget_window
from sourdough.security.gateway import (
    OutboundTrafficGuard,
    get_external_action,
    register_external_action,
)
from sourdough.security.proposals import create_proposal, get_proposal
from sourdough.security.secrets import SecretService
from tests.fakes.llm import ScriptedLlmGateway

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


@dataclass(frozen=True, slots=True)
class _FakeYield:
    kind: str
    reason: str


class _StubRunner:
    def __init__(self) -> None:
        self.ran: list[tuple[str, int]] = []

    async def run_until_yield(
        self,
        *,
        session_id: str,
        lease_epoch: int,
        cancel_token: CancellationToken | None = None,
    ) -> _FakeYield:
        del cancel_token
        self.ran.append((session_id, lease_epoch))
        return _FakeYield(kind="completed", reason="ok")


class _StubTransport:
    def __init__(self, *, connected: bool = True, deliver_ok: bool = True) -> None:
        self.connected = connected
        self.deliver_ok = deliver_ok
        self.wakes: list[PushWakeSignal] = []

    @property
    def is_connected(self) -> bool:
        return self.connected

    async def start(self) -> None:
        return None

    async def stop(self, *, drain_seconds: float = 5.0) -> None:
        _ = drain_seconds

    async def emit_push_wake(self, signal: PushWakeSignal) -> bool:
        self.wakes.append(signal)
        return self.deliver_ok


def _bootstrap(
    tmp_path: Path,
    *,
    concurrency: int = 4,
) -> tuple[
    str,
    FixedClock,
    RuntimeConfig,
    CompanyDatabase,
    DulwichGitProvider,
    LocalBlobStore,
    LocalAesGcmSecretStore,
    SecretService,
    _StubSbx,
    AuthenticatedCaller,
    AuthenticatedCaller,
    str,
]:
    cid = new_id("company")
    clock = FixedClock(datetime(2026, 6, 1, 10, 0, tzinfo=UTC))
    cfg = RuntimeConfig()
    db = CompanyDatabase(tmp_path / "companies" / cid)
    git = DulwichGitProvider(tmp_path / "git")
    git.init_company_repo(cid)
    blobs = LocalBlobStore(tmp_path / "blobs")
    vault = LocalAesGcmSecretStore(tmp_path / "vault")
    secrets = SecretService(company_id=cid, db=db, secret_store=vault, clock=clock)
    sbx = _StubSbx()
    with db.write_tx() as tx:
        _, owner, dev = insert_company_bootstrap(
            tx,
            company_id=cid,
            slug="acme",
            name="Acme",
            policy=CompanyPolicy(
                daily_budget_micros=10_000_000,
                monthly_budget_micros=50_000_000,
                max_concurrent_sessions=concurrency,
            ),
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
    owner_plain = AuthenticatedCaller(
        company_id=cid, member=owner, device=dev, step_up_verified=False
    )
    owner_stepup = AuthenticatedCaller(
        company_id=cid, member=owner, device=dev, step_up_verified=True
    )
    return (
        cid,
        clock,
        cfg,
        db,
        git,
        blobs,
        vault,
        secrets,
        sbx,
        owner_plain,
        owner_stepup,
        agent.agent_id,
    )


def test_proposal_steer_reconcile_pause_resume_export_and_delete(tmp_path: Path) -> None:
    """Exercise proposal resolution, reconciliation, pause/resume, export, and delete guards."""
    (
        cid,
        clock,
        cfg,
        db,
        git,
        blobs,
        vault,
        secrets,
        _sbx,
        owner_plain,
        owner_stepup,
        agent_id,
    ) = _bootstrap(tmp_path)
    try:
        gctx = prepare_task_creation_git_context(git, company_id=cid)
        with db.write_tx() as tx:
            task, ses = create_task(
                tx,
                git_context=gctx,
                title="Update docs",
                description="Ship docs",
                owner_agent_id=agent_id,
                clock=clock,
                config=cfg,
                actor_type="member",
                actor_id=owner_stepup.member.member_id,
                trace_id="trc_1",
            )
            tx.execute(
                "UPDATE sessions SET status = 'completed', updated_at = ? WHERE session_id = ?;",
                (format_utc(clock.now_utc()), ses.session_id),
            )
            prop = create_proposal(
                tx,
                task_id=task.task_id,
                session_id=ses.session_id,
                stop_kind="authority_expansion",
                action_kind="gated_merge",
                required_role="owner",
                summary="Approve protected change",
                proposed_action={"paths": ["COMPANY.md"]},
                clock=clock,
            )

        # Approving authority_expansion requires owner step-up!
        with pytest.raises(StepUpRequiredError):
            asyncio.run(
                resolve_proposal_coordinated(
                    db,
                    company_id=cid,
                    git=git,
                    proposal_id=prop.proposal_id,
                    decision="approved",
                    expected_payload_sha256=prop.payload_sha256,
                    caller=owner_plain,
                    signature_ed25519="sig",
                    signed_envelope_json="{}",
                    resolution_note="ok",
                    cancel_task=False,
                    trace_id="trc_prop",
                    clock=clock,
                )
            )

        # Steering gated_merge spawns a fresh P1 revision session with handoff events!
        steered = asyncio.run(
            resolve_proposal_coordinated(
                db,
                company_id=cid,
                git=git,
                proposal_id=prop.proposal_id,
                decision="steered",
                expected_payload_sha256=prop.payload_sha256,
                caller=owner_plain,
                signature_ed25519="sig",
                signed_envelope_json="{}",
                resolution_note="Use shorter copy",
                cancel_task=False,
                trace_id="trc_steer",
                clock=clock,
            )
        )
        assert steered.status == "steered"
        with db.read_conn() as ro:
            t_after = get_task(ro, task.task_id)
            assert t_after.status == "running"
            assert t_after.human_interventions_count == 1
            rev_row = ro.fetchone(
                "SELECT session_id FROM sessions WHERE task_id = ? AND session_id <> ?;",
                (task.task_id, ses.session_id),
            )
            assert rev_row is not None
            rev_events = list_all_session_events(ro, session_id=str(rev_row["session_id"]))
            assert [e.event_type for e in rev_events] == ["compaction", "proposal_resolution"]

        # Pause company parks running session, returns its sandbox_id, and blocks non-reject!
        with db.write_tx() as tx:
            claimed = claim_next_runnable_session(
                tx, worker_id="w1", max_concurrent_sessions=4, lease_ttl_seconds=60, clock=clock
            )
            assert claimed is not None
            tx.execute(
                "UPDATE sessions SET sandbox_id = 'sbx_run_1' WHERE session_id = ?;",
                (claimed.session_id,),
            )
            create_trigger(
                tx,
                owner_agent_id=agent_id,
                kind="cron",
                spec={"cron": "0 * * * *"},
                next_fire_at=format_utc(clock.now_utc() - timedelta(minutes=5)),
                clock=clock,
            )
            comp, paused_sbx = pause_company_use_case(
                tx, caller=owner_plain, reason="incident", trace_id="trc_p", clock=clock
            )
        assert comp.paused is True
        assert paused_sbx == ("sbx_run_1",)

        # Unknown financial action blocks delete_company_use_case until reconciled!
        with db.write_tx() as tx:
            ea, _ = register_external_action(
                tx,
                session_id=ses.session_id,
                connector_id=None,
                lease_epoch=1,
                action_risk="financial",
                idempotency_key="idem_fin_1",
                request_payload={"tool_call_id": "tc_fin_1"},
                status="unknown",
                clock=clock,
                amount_micros=1_500_000,
            )
            rec_prop = create_proposal(
                tx,
                task_id=task.task_id,
                session_id=ses.session_id,
                stop_kind="unresolvable_deadlock",
                action_kind="deadlock_reconcile",
                required_role="owner",
                summary="Reconcile payment",
                proposed_action={"external_action_id": ea.external_action_id},
                clock=clock,
            )
            tx.execute(
                "UPDATE external_actions SET reconcile_proposal_id = ? "
                "WHERE external_action_id = ?;",
                (rec_prop.proposal_id, ea.external_action_id),
            )
            with pytest.raises(ConflictError, match="Reconcile executing or unknown"):
                delete_company_use_case(
                    tx,
                    caller=owner_stepup,
                    confirm_slug="acme",
                    trace_id="trc_del_block",
                    clock=clock,
                )
            # Reconcile permitted even while paused!
            reconciled = reconcile_external_action_use_case(
                tx,
                external_action_id=ea.external_action_id,
                manual_outcome="confirmed",
                upstream_ref="ch_ok_9",
                evidence_note="Verified in dashboard",
                caller=owner_stepup,
                signature_ed25519="sig",
                signed_envelope_json="{}",
                trace_id="trc_rec",
                clock=clock,
            )
            assert reconciled.status == "confirmed"
            win = get_budget_window(
                tx,
                period_kind="daily",
                window_date=utc_date_str(clock.now_utc()),
                scope_kind="autonomous_financial",
                scope_ref="",
            )
            assert win.spent_micros == 1_500_000

        # Resume advances past-due cron past now!
        with db.write_tx() as tx:
            resumed = resume_company_use_case(
                tx, caller=owner_stepup, reason="all clear", trace_id="trc_res", clock=clock
            )
            assert resumed.paused is False

        # Export snapshot bundle includes streamed durable blobs and zero secret values!
        blob_meta = blobs.put(
            cid,
            b"durable artifact payload",
            tier="artifacts",
            content_type="text/plain",
            provenance="internal_workspace",
            created_at=format_utc(clock.now_utc()),
            max_blob_bytes=1024 * 1024,
            max_company_blob_bytes=10 * 1024 * 1024,
        )
        secrets.create_secret(
            name="API_TOKEN",
            plaintext="super-secret-value-xyz",
            actor_id=owner_stepup.member.member_id,
            device_id=owner_stepup.device.device_id,
            trace_id="trc_sec",
        )
        with db.write_tx() as tx:
            pause_company_use_case(
                tx, caller=owner_stepup, reason="snapshot export", trace_id="trc_p2", clock=clock
            )
        bundle = export_company_bundle(
            company_id=cid,
            db=db,
            git=git,
            mode="snapshot",
            tmp_dir=tmp_path / "exp",
            clock=clock,
            blob_store=blobs,
        )
        assert b"super-secret-value-xyz" not in bundle
        with tarfile.open(fileobj=__import__("io").BytesIO(bundle), mode="r:gz") as tf:
            names = set(tf.getnames())
            assert {
                "workspace.tar.gz",
                "state.db",
                "company.json",
                "artifacts_manifest.json",
                f"blobs/{blob_meta.blob_id}",
            } <= names
            mf = tf.extractfile("company.json")
            assert mf is not None
            manifest = json.loads(mf.read().decode("utf-8"))
            assert manifest["secret_names_awaiting_rebind"] == ["API_TOKEN"]
            assert manifest["coverage_complete"] is True

        # Delete company + purge storage cleanly!
        with db.write_tx() as tx:
            deleted = delete_company_use_case(
                tx,
                caller=owner_stepup,
                confirm_slug="acme",
                trace_id="trc_del",
                clock=clock,
            )
            assert deleted.status == "deleted"
        purge_deleted_company_storage(company_id=cid, git=git, blob_store=blobs, secret_store=vault)
        with db.read_conn() as ro:
            assert get_company(ro).status == "deleted"
            assert get_external_action(ro, ea.external_action_id).status == "confirmed"
            assert get_proposal(ro, rec_prop.proposal_id).status == "reconciled"
    finally:
        db.close()


@pytest.mark.parametrize(
    ("mode", "last", "spill_error"),
    [
        ("any", "rejected", None),
        ("all", "rejected", None),
        ("all", "expired", None),
        ("all", "rejected", "blob_too_large"),
        ("all", "expired", "blob_quota_exceeded"),
    ],
)
async def test_blocked_children_wake_parent_once_on_rejection_or_expiry(
    tmp_path: Path, mode: str, last: str, spill_error: str | None
) -> None:
    """Reject one gated merge, expire the other and observe the parent's durable wait result."""
    cid, clock, cfg, db, git, blobs, _, secrets, sbx, owner, _, agent_id = _bootstrap(tmp_path)
    wait_for_expiry = last == "expired"
    cfg = RuntimeConfig(
        max_child_result_bytes=512,
        max_blob_bytes=1024 if spill_error == "blob_too_large" else 9216,
        max_company_blob_bytes=9216,
    )
    try:
        if spill_error == "blob_quota_exceeded":
            blobs.put(
                cid,
                b"used",
                tier="ephemeral",
                content_type="text/plain",
                provenance="internal_workspace",
                created_at=format_utc(clock.now_utc()),
                max_blob_bytes=cfg.max_blob_bytes,
                max_company_blob_bytes=cfg.max_company_blob_bytes,
            )
        supervisor = CompanyNodeSupervisor(
            company_id=cid,
            db=db,
            git=git,
            blob_store=blobs,
            sandbox=sbx,
            secret_service=secrets,
            merge_gate=MergeGateService(
                company_id=cid, db=db, git=git, sandbox=sbx, config=cfg, clock=clock
            ),
            runner=_StubRunner(),
            event_bus=CompanyEventBus(scrubber=SecretScrubber()),
            config=cfg,
            clock=clock,
        )
        gctx = prepare_task_creation_git_context(git, company_id=cid)
        with db.write_tx() as tx:
            parent, session = create_task(
                tx,
                git_context=gctx,
                title="Publish report",
                description="Wait for both reviews",
                owner_agent_id=agent_id,
                clock=clock,
                config=cfg,
                actor_type="member",
                actor_id=owner.member.member_id,
                trace_id="trc_report",
            )
            proposals = []
            for title in ("Review inputs", "Review results"):
                child, worker = create_task(
                    tx,
                    git_context=gctx,
                    parent_task_id=parent.task_id,
                    title=title,
                    description="Propose a charter edit",
                    owner_agent_id=agent_id,
                    clock=clock,
                    config=cfg,
                    actor_type="agent",
                    actor_id=agent_id,
                    trace_id="trc_review",
                )
                tx.execute(
                    "UPDATE sessions SET status = 'completed' WHERE session_id = ?;",
                    (worker.session_id,),
                )
                tx.execute(
                    "UPDATE tasks SET status = 'waiting_human' WHERE task_id = ?;", (child.task_id,)
                )
                proposal = create_proposal(
                    tx,
                    task_id=child.task_id,
                    session_id=worker.session_id,
                    stop_kind="authority_expansion",
                    action_kind="gated_merge",
                    required_role="owner",
                    summary=title,
                    proposed_action={"paths": ["COMPANY.md"]},
                    ttl_seconds=60,
                    clock=clock,
                )
                proposals.append(proposal)
            first, second = proposals
            wait_spec = {
                "wait_tool_call_id": "tc_reviews",
                "child_task_ids": [first.task_id],
                "mode": mode,
            }
            if mode == "any" or wait_for_expiry:
                wait_spec["child_task_ids"] = [first.task_id, second.task_id]
            report = "evidence " * 1024
            if mode == "all":
                reader = create_session(
                    tx,
                    task_id=parent.task_id,
                    agent_id=agent_id,
                    parent_session_id=session.session_id,
                    isolation_scope="read_only",
                    depth=1,
                    priority_lane=1,
                    clock=clock,
                )
                append_session_event(
                    tx,
                    session_id=reader.session_id,
                    event_type="llm_output",
                    provenance="internal_workspace",
                    payload={"text": report},
                    clock=clock,
                )
                tx.execute(
                    "UPDATE sessions SET status = 'completed' WHERE session_id = ?;",
                    (reader.session_id,),
                )
                wait_spec["child_session_ids"] = [reader.session_id]
            tx.execute("UPDATE tasks SET status = 'running' WHERE task_id = ?;", (parent.task_id,))
            tx.execute(
                "UPDATE sessions SET status = 'waiting_async', wait_spec_json = ?, "
                "wait_expires_at = ? WHERE session_id = ?;",
                (
                    json.dumps(wait_spec),
                    format_utc(clock.now_utc() + timedelta(hours=1)),
                    session.session_id,
                ),
            )

        await resolve_proposal_coordinated(
            db,
            company_id=cid,
            git=git,
            wait_output=WaitOutput(cfg, blobs, cid),
            proposal_id=first.proposal_id,
            decision="rejected",
            expected_payload_sha256=first.payload_sha256,
            caller=owner,
            signature_ed25519="sig",
            signed_envelope_json="{}",
            resolution_note="Reject charter edit",
            cancel_task=False,
            trace_id="trc_reject",
            clock=clock,
        )
        with db.read_conn() as ro:
            assert get_task(ro, first.task_id).status == "blocked"
            assert get_task(ro, second.task_id).status == "waiting_human"
            waiting = get_session(ro, session.session_id)
            assert waiting.status == ("waiting_async" if wait_for_expiry else "queued")

        clock.advance(timedelta(seconds=61))
        expired = await supervisor.tick(run_claimed=False)
        assert expired.expired_proposals == 1
        assert expired.woken_waits == int(wait_for_expiry)
        replay = await supervisor.tick(run_claimed=False)
        assert replay.expired_proposals == replay.woken_waits == 0
        with db.read_conn() as ro:
            assert get_task(ro, second.task_id).status == "blocked"
            resumed = get_session(ro, session.session_id)
            assert resumed.status == "queued"
            assert resumed.wait_spec_json is None
            assert resumed.wait_expires_at is None
            events = list_all_session_events(ro, session_id=session.session_id)
            results = [json.loads(e.payload_json) for e in events if e.event_type == "tool_result"]
            assert len(results) == 1
            assert results[0]["tool_call_id"] == "tc_reviews"
            assert results[0]["status"] == "ready"
            targets = results[0]["targets"]
            expected = ["blocked"]
            if mode == "any":
                expected.append("waiting_human")
            else:
                output = targets[0]["output"]
                assert output["truncated"] is True
                assert len(canonical_json_dumps(output).encode()) <= cfg.max_child_result_bytes
                assert output["preview"]
                assert report.startswith(output["preview"])
                if spill_error:
                    assert output["blob_id"] is None
                    assert output["spill_error"] == spill_error
                else:
                    assert blobs.get(cid, output["blob_id"])[0] == report.encode()
                expected.insert(0, "completed")
                if wait_for_expiry:
                    expected.append("blocked")
            assert [t["target_status"] for t in targets] == expected
    finally:
        db.close()


def test_event_bus_and_supervisor_tick_sweeps_triggers_and_edge_wake(tmp_path: Path) -> None:
    """Verify EventBus scrubbing/caps and Supervisor expiry, trigger firing, claim, and wake."""
    (
        cid,
        clock,
        cfg,
        db,
        git,
        blobs,
        _vault,
        secrets,
        sbx,
        _owner_plain,
        owner_stepup,
        agent_id,
    ) = _bootstrap(tmp_path)
    try:
        scrubber = SecretScrubber()
        scrubber.register("tok_live_secret_999")
        bus = CompanyEventBus(scrubber=scrubber, max_subscribers=1)

        async def _test_bus() -> None:
            gen = bus.subscribe()
            task = asyncio.create_task(gen.__anext__())
            await asyncio.sleep(0.01)
            with pytest.raises(RateLimitError):
                await bus.subscribe().__anext__()
            bus.publish("note", {"msg": "leaked tok_live_secret_999 here"})
            ev = await asyncio.wait_for(task, timeout=1.0)
            assert "tok_live_secret_999" not in str(ev.data["msg"])
            await gen.aclose()

        asyncio.run(_test_bus())

        # Seed a due timer trigger and an expired proposal waiting on human!
        gctx = prepare_task_creation_git_context(git, company_id=cid)
        with db.write_tx() as tx:
            task_exp, ses_exp = create_task(
                tx,
                git_context=gctx,
                title="Expiring proposal task",
                description="Wait for approval",
                owner_agent_id=agent_id,
                clock=clock,
                config=cfg,
                actor_type="member",
                actor_id=owner_stepup.member.member_id,
                trace_id="trc_exp",
            )
            prop = create_proposal(
                tx,
                task_id=task_exp.task_id,
                session_id=ses_exp.session_id,
                stop_kind="irreversible_external",
                action_kind="external_action",
                required_role="operator",
                summary="Expire me",
                proposed_action={"op": "post"},
                ttl_seconds=10,
                clock=clock,
            )
            tx.execute(
                "UPDATE sessions SET status = 'waiting_proposal', sandbox_id = 'sbx_exp_1' "
                "WHERE session_id = ?;",
                (ses_exp.session_id,),
            )
            tx.execute(
                "UPDATE tasks SET status = 'waiting_human' WHERE task_id = ?;",
                (task_exp.task_id,),
            )
            trig = create_trigger(
                tx,
                owner_agent_id=agent_id,
                kind="timer",
                spec={"title": "Scheduled check", "description": "Run check"},
                next_fire_at=format_utc(clock.now_utc() + timedelta(seconds=30)),
                clock=clock,
            )

        clock.advance(timedelta(seconds=60))
        runner = _StubRunner()
        transport = _StubTransport()
        mg = MergeGateService(
            company_id=cid, db=db, git=git, sandbox=sbx, config=cfg, clock=clock, scrubber=scrubber
        )
        sup = CompanyNodeSupervisor(
            company_id=cid,
            db=db,
            git=git,
            blob_store=blobs,
            sandbox=sbx,
            secret_service=secrets,
            merge_gate=mg,
            runner=runner,
            event_bus=bus,
            config=cfg,
            clock=clock,
            transport=transport,
        )
        summary = asyncio.run(sup.tick(worker_id="w-sup", run_claimed=True))
        assert summary.expired_proposals == 1
        assert summary.fired_triggers == 1
        assert summary.claimed_sessions == 1
        assert len(runner.ran) == 1
        assert sbx.destroyed == ["sbx_exp_1"]
        with db.read_conn() as ro:
            assert get_proposal(ro, prop.proposal_id).status == "expired"
            assert get_session(ro, ses_exp.session_id).status == "cancelled"
            assert get_task(ro, task_exp.task_id).status == "blocked"
            assert get_trigger(ro, trig.trigger_id).status == "fired"

        # Now add a pending proposal and verify edge-triggered push wake fires ONCE!
        with db.write_tx() as tx:
            create_proposal(
                tx,
                task_id=task_exp.task_id,
                session_id=ses_exp.session_id,
                stop_kind="irreversible_external",
                action_kind="external_action",
                required_role="operator",
                summary="Need human",
                proposed_action={"op": "send"},
                clock=clock,
            )
        asyncio.run(sup.tick(worker_id="w-sup", run_claimed=False))
        asyncio.run(sup.tick(worker_id="w-sup", run_claimed=False))
        assert len(transport.wakes) == 1
        assert transport.wakes[0].urgency == "waiting_on_you"
    finally:
        db.close()


def test_monitor_budget_gates_pagination_blank_title_and_monthly_dedupe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify monthly finding dedupe, trigger pagination, budget gates, and blank-title fallback."""
    (
        cid,
        clock,
        cfg,
        db,
        git,
        blobs,
        _vault,
        secrets,
        sbx,
        _owner_plain,
        owner_stepup,
        agent_id,
    ) = _bootstrap(tmp_path)
    monkeypatch.setattr(monitor_mod, "_TRIGGER_SCAN_BATCH", 2)
    try:
        scrubber = SecretScrubber()
        bus = CompanyEventBus(scrubber=scrubber)
        mg = MergeGateService(
            company_id=cid, db=db, git=git, sandbox=sbx, config=cfg, clock=clock, scrubber=scrubber
        )
        sup = CompanyNodeSupervisor(
            company_id=cid,
            db=db,
            git=git,
            blob_store=blobs,
            sandbox=sbx,
            secret_service=secrets,
            merge_gate=mg,
            runner=_StubRunner(),
            event_bus=bus,
            config=cfg,
            clock=clock,
        )

        # 1. Monthly budget finding stays deduplicated after founder resolves/dismisses it.
        now = clock.now_utc()
        now_iso = format_utc(now)
        day_str = utc_date_str(now)
        month_str = utc_month_start_str(now)
        with db.write_tx() as tx:
            tx.execute(
                "INSERT INTO budget_windows ("
                "period_kind, window_date, scope_kind, scope_ref, "
                "spent_micros, reserved_micros, updated_at"
                ") VALUES ('monthly', ?, 'operating', '', 999999999, 0, ?);",
                (month_str, now_iso),
            )
            peer, _peer_trig = create_agent(
                tx,
                slug="peer-a",
                name="Peer A",
                role_summary="Peer worker",
                model_preference="gpt-6-luna",
                policy=AgentPolicy(daily_operating_budget_micros=100),
                actor_id=owner_stepup.member.member_id,
                device_id=owner_stepup.device.device_id,
                trace_id="trc_peer",
                clock=clock,
            )
            # Triggers with blank title & across >1 paginated batch!
            t_blank = create_trigger(
                tx,
                owner_agent_id=agent_id,
                kind="timer",
                spec={"title": "   ", "description": "  "},
                next_fire_at=format_utc(now + timedelta(seconds=10)),
                clock=clock,
            )
            t_cron = create_trigger(
                tx,
                owner_agent_id=agent_id,
                kind="cron",
                spec={"cron": "* * * * *", "title": "Recurring"},
                next_fire_at=format_utc(now + timedelta(seconds=10)),
                clock=clock,
            )
            t_peer = create_trigger(
                tx,
                owner_agent_id=peer.agent_id,
                kind="timer",
                spec={"title": "Peer timer"},
                next_fire_at=format_utc(now + timedelta(seconds=10)),
                clock=clock,
            )
            t_cb = create_trigger(
                tx,
                owner_agent_id=agent_id,
                kind="cron",
                spec={"cron": "0 12 * * *", "title": "Failing"},
                clock=clock,
            )
            tx.execute(
                "UPDATE triggers SET consecutive_failures = 5 WHERE trigger_id = ?;",
                (t_cb.trigger_id,),
            )

        clock.advance(timedelta(seconds=30))
        summary = asyncio.run(sup.tick(worker_id="w-sup", run_claimed=False))
        # Monthly budget exhausted: timer stays armed, cron skips ahead, zero tasks created!
        assert summary.fired_triggers == 0
        with db.write_tx() as tx:
            assert get_trigger(tx, t_blank.trigger_id).status == "active"
            assert get_trigger(tx, t_peer.trigger_id).status == "active"
            assert get_trigger(tx, t_cb.trigger_id).status == "paused"
            assert get_trigger(tx, t_cron.trigger_id).next_fire_at is not None
            assert str(get_trigger(tx, t_cron.trigger_id).next_fire_at) > format_utc(
                clock.now_utc()
            )
            monthly_findings = [
                f
                for f in list_findings(tx, limit=50).items
                if (f.dedupe_key or "").startswith("critical:operating_budget.monthly_exhausted:")
            ]
            assert len(monthly_findings) == 1
            resolve_finding(
                tx,
                finding_id=monthly_findings[0].finding_id,
                status="dismissed",
                member_id=owner_stepup.member.member_id,
                device_id=owner_stepup.device.device_id,
                trace_id="trc_dismiss_m",
                resolution_note="Acknowledged cap",
                clock=clock,
            )

        # Next tick must NOT recreate the resolved monthly finding for the same UTC month!
        asyncio.run(sup.tick(worker_id="w-sup", run_claimed=False))
        with db.read_conn() as ro:
            monthly_after = [
                f
                for f in list_findings(ro, limit=50).items
                if (f.dedupe_key or "").startswith("critical:operating_budget.monthly_exhausted:")
            ]
            assert len(monthly_after) == 1
            assert monthly_after[0].status == "dismissed"

        # Clear company monthly exhaustion, but exhaust ONLY peer's daily cap!
        with db.write_tx() as tx:
            tx.execute("UPDATE budget_windows SET spent_micros = 0 WHERE period_kind = 'monthly';")
            tx.execute(
                "INSERT INTO budget_windows ("
                "period_kind, window_date, scope_kind, scope_ref, "
                "spent_micros, reserved_micros, updated_at"
                ") VALUES ('daily', ?, 'operating', ?, 100, 0, ?);",
                (day_str, peer.agent_id, format_utc(clock.now_utc())),
            )

        summary2 = asyncio.run(sup.tick(worker_id="w-sup", run_claimed=False))
        # Blank-title timer fires cleanly using fallback title; peer timer stays armed!
        assert summary2.fired_triggers == 1
        with db.read_conn() as ro:
            assert get_trigger(ro, t_blank.trigger_id).status == "fired"
            assert get_trigger(ro, t_peer.trigger_id).status == "active"
            row = ro.fetchone(
                "SELECT title FROM tasks WHERE trigger_id = ?;", (t_blank.trigger_id,)
            )
            assert row is not None
            assert str(row["title"]) == f"Trigger {t_blank.trigger_id}"
    finally:
        db.close()


def test_monitor_skips_unclaimable_merges_and_retries_pending_push_wake(tmp_path: Path) -> None:
    """Verify paused-agent merges do not starve active merges and push wakes survive outages."""
    (
        cid,
        clock,
        cfg,
        db,
        git,
        blobs,
        _vault,
        secrets,
        sbx,
        _owner_plain,
        owner_stepup,
        agent_id,
    ) = _bootstrap(tmp_path)
    try:
        scrubber = SecretScrubber()
        bus = CompanyEventBus(scrubber=scrubber)
        mg = MergeGateService(
            company_id=cid, db=db, git=git, sandbox=sbx, config=cfg, clock=clock, scrubber=scrubber
        )
        gctx = prepare_task_creation_git_context(git, company_id=cid)
        with db.write_tx() as tx:
            paused_agt, _paused_trig = create_agent(
                tx,
                slug="paused-worker",
                name="Paused Worker",
                role_summary="Paused",
                model_preference="gpt-6-luna",
                actor_id=owner_stepup.member.member_id,
                device_id=owner_stepup.device.device_id,
                trace_id="trc_pa",
                clock=clock,
            )
            for idx in range(6):
                t_p, s_p = create_task(
                    tx,
                    git_context=gctx,
                    title=f"Paused merge {idx}",
                    description="Will be paused",
                    owner_agent_id=paused_agt.agent_id,
                    clock=clock,
                    config=cfg,
                    actor_type="member",
                    actor_id=owner_stepup.member.member_id,
                    trace_id=f"trc_pm_{idx}",
                )
                tx.execute(
                    "UPDATE tasks SET status = 'waiting_human' WHERE task_id = ?;",
                    (t_p.task_id,),
                )
                p_p = create_proposal(
                    tx,
                    task_id=t_p.task_id,
                    session_id=s_p.session_id,
                    stop_kind="authority_expansion",
                    action_kind="gated_merge",
                    required_role="owner",
                    summary=f"Paused merge {idx}",
                    proposed_action={"task_id": t_p.task_id},
                    clock=clock,
                )
                now_iso = format_utc(clock.now_utc())
                tx.execute(
                    "UPDATE proposals SET status = 'approved', fulfillment_status = 'pending', "
                    "consumed_at = ?, resolved_at = ?, resolved_by_member_id = ?, "
                    "resolved_by_device_id = ?, resolution_signed_envelope_json = '{}', "
                    "resolution_signature_ed25519 = 'sig' WHERE proposal_id = ?;",
                    (
                        now_iso,
                        now_iso,
                        owner_stepup.member.member_id,
                        owner_stepup.device.device_id,
                        p_p.proposal_id,
                    ),
                )
            pause_agent(
                tx,
                agent_id=paused_agt.agent_id,
                actor_id=owner_stepup.member.member_id,
                device_id=owner_stepup.device.device_id,
                trace_id="trc_pause_a",
                clock=clock,
            )

            clock.advance(timedelta(seconds=5))
            t_act, s_act = create_task(
                tx,
                git_context=gctx,
                title="Active merge",
                description="Eligible",
                owner_agent_id=agent_id,
                clock=clock,
                config=cfg,
                actor_type="member",
                actor_id=owner_stepup.member.member_id,
                trace_id="trc_am",
            )
            tx.execute(
                "UPDATE tasks SET status = 'waiting_human' WHERE task_id = ?;",
                (t_act.task_id,),
            )
            p_act = create_proposal(
                tx,
                task_id=t_act.task_id,
                session_id=s_act.session_id,
                stop_kind="authority_expansion",
                action_kind="gated_merge",
                required_role="owner",
                summary="Active merge",
                proposed_action={"task_id": t_act.task_id},
                clock=clock,
            )
            now_iso = format_utc(clock.now_utc())
            tx.execute(
                "UPDATE proposals SET status = 'approved', fulfillment_status = 'pending', "
                "consumed_at = ?, resolved_at = ?, resolved_by_member_id = ?, "
                "resolved_by_device_id = ?, resolution_signed_envelope_json = '{}', "
                "resolution_signature_ed25519 = 'sig' WHERE proposal_id = ?;",
                (
                    now_iso,
                    now_iso,
                    owner_stepup.member.member_id,
                    owner_stepup.device.device_id,
                    p_act.proposal_id,
                ),
            )

        # Transport starts disconnected -> then connected but returning False -> then succeeds!
        transport = _StubTransport(connected=False, deliver_ok=False)
        sup = CompanyNodeSupervisor(
            company_id=cid,
            db=db,
            git=git,
            blob_store=blobs,
            sandbox=sbx,
            secret_service=secrets,
            merge_gate=mg,
            runner=_StubRunner(),
            event_bus=bus,
            config=cfg,
            clock=clock,
            transport=transport,
        )
        # Active merge proposal must be selected despite 6 older paused-agent proposals!
        assert sup._select_claimable_gated_merges(max_rows=5) == (p_act.proposal_id,)

        # Enter waiting_on_you while disconnected (via pending proposal): no wake sent yet.
        with db.write_tx() as tx:
            t_w, s_w = create_task(
                tx,
                git_context=gctx,
                title="Waiting wake",
                description="Needs human",
                owner_agent_id=agent_id,
                clock=clock,
                config=cfg,
                actor_type="member",
                actor_id=owner_stepup.member.member_id,
                trace_id="trc_w",
            )
            p_w = create_proposal(
                tx,
                task_id=t_w.task_id,
                session_id=s_w.session_id,
                stop_kind="irreversible_external",
                action_kind="external_action",
                required_role="operator",
                summary="Approve wake",
                proposed_action={"op": "notify"},
                clock=clock,
            )
        asyncio.run(sup._emit_waiting_on_you_edge_wake(trace_id="trc_wake_1"))
        assert transport.wakes == []

        # Reconnect, but first emit returns False -> retains stable event_id "trc_wake_1".
        transport.connected = True
        asyncio.run(sup._emit_waiting_on_you_edge_wake(trace_id="trc_wake_2"))
        assert [w.event_id for w in transport.wakes] == ["trc_wake_1"]

        # Next tick succeeds with same stable event_id; subsequent ticks do not resend.
        transport.deliver_ok = True
        asyncio.run(sup._emit_waiting_on_you_edge_wake(trace_id="trc_wake_3"))
        asyncio.run(sup._emit_waiting_on_you_edge_wake(trace_id="trc_wake_4"))
        assert [w.event_id for w in transport.wakes] == ["trc_wake_1", "trc_wake_1"]

        # Leaving waiting_on_you before reconnect clears pending wake (no stale alert).
        with db.write_tx() as tx:
            tx.execute(
                "UPDATE proposals SET status = 'cancelled', resolved_at = ? WHERE proposal_id = ?;",
                (format_utc(clock.now_utc()), p_w.proposal_id),
            )
        asyncio.run(sup._emit_waiting_on_you_edge_wake(trace_id="trc_quiet"))
        transport.connected = False
        with db.write_tx() as tx:
            p_w2 = create_proposal(
                tx,
                task_id=t_w.task_id,
                session_id=s_w.session_id,
                stop_kind="irreversible_external",
                action_kind="external_action",
                required_role="operator",
                summary="Cleared before reconnect",
                proposed_action={"op": "notify2"},
                clock=clock,
            )
        asyncio.run(sup._emit_waiting_on_you_edge_wake(trace_id="trc_stale"))
        with db.write_tx() as tx:
            tx.execute(
                "UPDATE proposals SET status = 'cancelled', resolved_at = ? WHERE proposal_id = ?;",
                (format_utc(clock.now_utc()), p_w2.proposal_id),
            )
        transport.connected = True
        asyncio.run(sup._emit_waiting_on_you_edge_wake(trace_id="trc_cleared"))
        assert [w.event_id for w in transport.wakes] == ["trc_wake_1", "trc_wake_1"]
    finally:
        db.close()


@pytest.mark.parametrize("cleanup", ["before_wake", "after_wake", "during_cancel_probe"])
async def test_wait_releases_capacity_before_cleanup_and_survives_fast_resume(
    tmp_path: Path,
    cleanup: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Slow cleanup must not block a child or lose the parent's next lease."""
    cid, clock, cfg, db, git, blobs, _, secrets, _, owner, _, agent_id = _bootstrap(
        tmp_path, concurrency=1
    )
    retiring = asyncio.Event()
    release_cleanup = asyncio.Event()
    resumed = asyncio.Event()
    release_parent = asyncio.Event()
    child_done = asyncio.Event()
    old_yielded = asyncio.Event()

    class Sandbox(_StubSbx):
        async def destroy(self, sandbox_id: str) -> None:
            if sandbox_id == "sbx_parent":
                retiring.set()
                await release_cleanup.wait()
            await super().destroy(sandbox_id)

    class Events(CompanyEventBus):
        def publish(self, event: str, data: dict[str, object]) -> None:
            if event == "session.yield":
                if data["kind"] == "waiting_async":
                    old_yielded.set()
                if data["kind"] == "completed" and data["session_id"] == child_session.session_id:
                    child_done.set()
            super().publish(event, data)

    async def on_delta(_: str) -> None:
        resumed.set()
        await release_parent.wait()

    sbx = Sandbox()
    context = prepare_task_creation_git_context(git, company_id=cid)
    with db.write_tx() as tx:
        parent, original = create_task(
            tx,
            git_context=context,
            title="Collect",
            description="Read the report",
            priority_lane=1,
            clock=clock,
            config=cfg,
            actor_type="member",
            actor_id=owner.member.member_id,
            trace_id="trc_collect",
            owner_agent_id=agent_id,
        )
        child, child_session = create_task(
            tx,
            git_context=context,
            title="Report",
            description="Submit findings",
            priority_lane=2,
            parent_task_id=parent.task_id,
            clock=clock,
            config=cfg,
            actor_type="agent",
            actor_id=agent_id,
            trace_id="trc_report",
            owner_agent_id=agent_id,
        )
        tx.execute(
            "UPDATE sessions SET sandbox_id = 'sbx_parent', sandbox_created_at = ? "
            "WHERE session_id = ?;",
            (format_utc(clock.now_utc()), original.session_id),
        )
    llm = ScriptedLlmGateway(
        [
            LlmResponse(
                "",
                (
                    LlmToolCall("wait", "session_wait", {"child_task_ids": [child.task_id]}),
                    LlmToolCall(
                        "later", "workspace_write", {"path": "unexpected.md", "content": "oops"}
                    ),
                ),
                10,
                5,
                1,
            ),
            LlmResponse(
                "", (LlmToolCall("delivered", "task_complete", {"summary": "Delivered"}),), 10, 5, 1
            ),
            LlmResponse(
                "Resumed", (LlmToolCall("finish", "task_complete", {"summary": "Read"}),), 10, 5, 1
            ),
        ]
    )
    gate = MergeGateService(
        company_id=cid, db=db, git=git, sandbox=sbx, config=cfg, clock=clock, blob_store=blobs
    )
    tools = build_company_tool_registry(
        CompanyToolDependencies(
            company_id=cid,
            db=db,
            git=git,
            blob_store=blobs,
            sandbox=sbx,
            merge_gate=gate,
            config=cfg,
            clock=clock,
            scrubber=SecretScrubber(),
            traffic_guard=OutboundTrafficGuard(),
        )
    )
    runner = SessionRunner(
        company_id=cid,
        db=db,
        git=git,
        blob_store=blobs,
        llm=llm,
        sandbox=sbx,
        tools=tools,
        recover_task_completion=gate.recover_task_completion,
        config=cfg,
        clock=clock,
        company_sink=SqlCompanyLifecycleSink(),
        on_stream_delta=on_delta,
    )
    supervisor = CompanyNodeSupervisor(
        company_id=cid,
        db=db,
        git=git,
        blob_store=blobs,
        sandbox=sbx,
        secret_service=secrets,
        merge_gate=gate,
        runner=runner,
        event_bus=Events(),
        is_serving=lambda: True,
        config=cfg,
        clock=clock,
    )
    try:
        async with asyncio.timeout(5):
            assert (await supervisor.tick(wait_for_sessions=False)).claimed_sessions == 1
            await retiring.wait()
            with db.read_conn() as ro:
                parked = get_session(ro, original.session_id)
                assert parked.status == "waiting_async"
            clock.advance(timedelta(seconds=10))
            if cleanup == "during_cancel_probe":
                with monkeypatch.context() as patch:
                    patch.setattr(
                        task_control,
                        "probe_landed_merges",
                        Mock(side_effect=OSError("Git unavailable")),
                    )
                    with pytest.raises(OSError, match="Git unavailable"):
                        task_control.cancel_task_coordinated(
                            db,
                            company_id=cid,
                            git=git,
                            task_id=parent.task_id,
                            actor_type="member",
                            actor_id=owner.member.member_id,
                            trace_id="trc_cancel",
                            clock=clock,
                        )
                with db.read_conn() as ro:
                    fenced = get_session(ro, original.session_id)
                    assert fenced.lease_epoch > parked.lease_epoch
                    assert fenced.wait_spec_json == parked.wait_spec_json
                clock.advance(timedelta(minutes=2))
            if cleanup != "after_wake":
                release_cleanup.set()
                await old_yielded.wait()
                with db.read_conn() as ro:
                    assert (
                        get_session(ro, original.session_id).active_duration_ms
                        == parked.active_duration_ms
                    )
            else:
                # The parent is still cleaning up. Admit a second worker for the child.
                assert (await supervisor.tick(wait_for_sessions=False)).claimed_sessions == 1
            await child_done.wait()
            # At the local teardown bound the existing worker can reuse its own slot.
            await resumed.wait()
            assert (await supervisor.tick(wait_for_sessions=False)).claimed_sessions == 0
            assert supervisor.active_session_count() == (2 if cleanup == "after_wake" else 1)
            release_cleanup.set()
            await old_yielded.wait()
            await asyncio.sleep(0)
            assert supervisor.active_session_count() == 1
            release_parent.set()
            await supervisor.drain_active_sessions()
        assert supervisor.active_session_count() == 0
        assert len(llm.requests) == 3
        with db.read_conn() as ro:
            assert (
                get_task(ro, child.task_id).status == get_task(ro, parent.task_id).status == "done"
            )
            events = list_all_session_events(ro, session_id=original.session_id)
        results = [json.loads(e.payload_json) for e in events if e.event_type == "tool_result"]
        assert [
            (r["tool_call_id"], r["status"])
            for r in results
            if r["tool_call_id"] in {"wait", "later"}
        ] == [("later", "deferred_due_to_async_yield"), ("wait", "ready")]
        assert git.head_sha(cid, "main") == context.base_commit_sha
    finally:
        release_parent.set()
        release_cleanup.set()
        await supervisor.drain_active_sessions(timeout_seconds=1)
        db.close()
