"""Unit tests for L4 company use cases and deterministic CompanyNodeSupervisor."""

from __future__ import annotations

import asyncio
import json
import tarfile
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING

import pytest

from sourdough.adapters.blob_local import LocalBlobStore
from sourdough.adapters.git_dulwich import DulwichGitProvider
from sourdough.adapters.secret_vault import LocalAesGcmSecretStore
from sourdough.company.agents import create_agent
from sourdough.company.merge_gate import MergeGateService
from sourdough.company.monitor import CompanyEventBus, CompanyNodeSupervisor
from sourdough.company.tasks import create_task, get_task, prepare_task_creation_git_context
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
from sourdough.foundation.clock import FixedClock, format_utc, utc_date_str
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
    sha256_hex,
)
from sourdough.platform.db.runtime import CompanyDatabase
from sourdough.platform.sovereignty import get_company, insert_company_bootstrap
from sourdough.runtime.sessions import (
    claim_next_runnable_session,
    get_session,
    list_all_session_events,
)
from sourdough.security.auth import AuthenticatedCaller
from sourdough.security.budget import get_budget_window
from sourdough.security.gateway import get_external_action, register_external_action
from sourdough.security.proposals import create_proposal, get_proposal
from sourdough.security.secrets import SecretService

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

    async def run_until_yield(self, *, session_id: str, lease_epoch: int) -> _FakeYield:
        self.ran.append((session_id, lease_epoch))
        return _FakeYield(kind="completed", reason="ok")


class _StubTransport:
    def __init__(self) -> None:
        self.wakes: list[PushWakeSignal] = []

    @property
    def is_connected(self) -> bool:
        return True

    async def start(self) -> None:
        return None

    async def stop(self, *, drain_seconds: float = 5.0) -> None:
        _ = drain_seconds

    async def emit_push_wake(self, signal: PushWakeSignal) -> bool:
        self.wakes.append(signal)
        return True


def _bootstrap(
    tmp_path: Path,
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
            policy=CompanyPolicy(daily_budget_micros=10_000_000, monthly_budget_micros=50_000_000),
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
