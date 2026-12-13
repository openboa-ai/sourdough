"""Gate 4 longevity (7-day clock), merge CAS, Noise E2EE, and Hypothesis property tests."""

from __future__ import annotations

import asyncio
import json
import sys
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from sourdough.adapters.blob_local import LocalBlobStore
from sourdough.adapters.git_dulwich import DulwichGitProvider
from sourdough.adapters.secret_vault import LocalAesGcmSecretStore
from sourdough.company.agents import create_agent
from sourdough.company.lifecycle_sink import SqlCompanyLifecycleSink
from sourdough.company.merge_gate import MergeGateService
from sourdough.company.monitor import CompanyEventBus, CompanyNodeSupervisor
from sourdough.company.tasks import create_task, get_task, prepare_task_creation_git_context
from sourdough.company.tools import CompanyToolDependencies, build_company_tool_registry
from sourdough.company.triggers import evaluate_p3_learning_lane_and_deferral, list_triggers
from sourdough.foundation.clock import FixedClock, format_utc
from sourdough.foundation.config import RuntimeConfig
from sourdough.foundation.errors import AuthenticationError, ConflictError, StepUpRequiredError
from sourdough.foundation.ids import new_id
from sourdough.foundation.ports import FileChange
from sourdough.foundation.scrubbing import SecretScrubber
from sourdough.foundation.types import AgentPolicy, CompanyPolicy
from sourdough.platform.db.runtime import CompanyDatabase
from sourdough.platform.sovereignty import get_member, insert_company_bootstrap, list_devices
from sourdough.runtime.runner import SessionRunner
from sourdough.runtime.session_budget import reserve_operating_budget, settle_operating_spend
from sourdough.runtime.sessions import claim_next_runnable_session
from sourdough.security.auth import (
    AuthenticatedCaller,
    SignedRequestHeaders,
    verify_and_consume_step_up,
    verify_company_request,
)
from sourdough.security.budget import get_budget_window
from sourdough.security.crypto import (
    NoiseNkInitiator,
    NoiseNkResponder,
    generate_ed25519_keypair,
    generate_x25519_keypair,
)
from sourdough.security.gateway import OutboundTrafficGuard
from sourdough.security.idempotency import insert_idempotency_key_once
from sourdough.security.policy import (
    ActionIntent,
    ActorContext,
    BudgetSnapshot,
    evaluate_policy,
)
from sourdough.security.proposals import create_proposal, list_proposals
from sourdough.security.secrets import SecretService
from tests.fakes.llm import ScriptedLlmGateway
from tests.fakes.sandbox import InProcessSandboxProvider

if TYPE_CHECKING:
    import pathlib

    from sourdough.company.merge_checks import MergeGateOutcome


def _bootstrap_node_env(
    tmp_path: pathlib.Path,
    *,
    clock: FixedClock,
    policy: CompanyPolicy | None = None,
) -> tuple[
    str,
    CompanyDatabase,
    DulwichGitProvider,
    SecretService,
    MergeGateService,
    CompanyNodeSupervisor,
    str,
    str,
]:
    company_id = new_id("company")
    comp_dir = tmp_path / company_id
    comp_dir.mkdir(parents=True, exist_ok=True)
    db = CompanyDatabase(comp_dir)
    git = DulwichGitProvider(tmp_path)
    git.init_company_repo(company_id)
    blobs = LocalBlobStore(tmp_path / "blobs")
    sandbox = InProcessSandboxProvider(tmp_path / "sbx")
    llm = ScriptedLlmGateway()
    scrubber = SecretScrubber()
    cfg = RuntimeConfig(data_dir=tmp_path)
    secret_store = LocalAesGcmSecretStore(tmp_path / "vault")
    secret_service = SecretService(
        company_id=company_id, db=db, secret_store=secret_store, clock=clock
    )
    kp = generate_ed25519_keypair()
    node_kp = generate_ed25519_keypair()
    rec_kp = generate_ed25519_keypair()

    with db.write_tx() as tx:
        _, member, dev = insert_company_bootstrap(
            tx,
            company_id=company_id,
            slug="longevity",
            name="Longevity Co",
            policy=policy or CompanyPolicy(),
            node_public_key_ed25519=node_kp.public_key_b64u,
            owner_recovery_key_sha256=rec_kp.fingerprint_sha256,
            owner_display_name="Founder",
            owner_device_name="CLI",
            owner_device_kind="cli",
            owner_public_key_ed25519=kp.public_key_b64u,
            relay_url=None,
            clock=clock,
        )
        agent, _ = create_agent(
            tx,
            slug="ops",
            name="Ops",
            role_summary="Longevity ops agent",
            model_preference="test-model",
            clock=clock,
            actor_id=member.member_id,
            device_id=dev.device_id,
            trace_id="trc_boot",
        )

    merge_gate = MergeGateService(
        company_id=company_id,
        db=db,
        git=git,
        sandbox=sandbox,
        config=cfg,
        clock=clock,
        blob_store=blobs,
        scrubber=scrubber,
    )
    tools = build_company_tool_registry(
        CompanyToolDependencies(
            company_id=company_id,
            db=db,
            git=git,
            blob_store=blobs,
            sandbox=sandbox,
            merge_gate=merge_gate,
            config=cfg,
            clock=clock,
            scrubber=scrubber,
            traffic_guard=OutboundTrafficGuard(),
        )
    )
    runner = SessionRunner(
        company_id=company_id,
        db=db,
        git=git,
        blob_store=blobs,
        llm=llm,
        sandbox=sandbox,
        recover_task_completion=merge_gate.recover_task_completion,
        tools=tools,
        config=cfg,
        clock=clock,
        company_sink=SqlCompanyLifecycleSink(),
        scrubber=scrubber,
    )
    supervisor = CompanyNodeSupervisor(
        company_id=company_id,
        db=db,
        git=git,
        blob_store=blobs,
        sandbox=sandbox,
        secret_service=secret_service,
        merge_gate=merge_gate,
        runner=runner,
        event_bus=CompanyEventBus(scrubber=scrubber),
        config=cfg,
        clock=clock,
    )
    return (
        company_id,
        db,
        git,
        secret_service,
        merge_gate,
        supervisor,
        member.member_id,
        agent.agent_id,
    )


def test_seven_day_longevity_rollover_starvation_and_sweeper_hygiene(
    tmp_path: pathlib.Path,
) -> None:
    """Simulate 7 unattended UTC days: daily/monthly budgets, P3 anti-starvation, sweeper safety."""
    start = datetime(2026, 4, 1, 9, 0, 0, tzinfo=UTC)
    clock = FixedClock(start)
    policy = CompanyPolicy(
        daily_budget_micros=10_000_000,
        monthly_budget_micros=100_000_000,
        max_task_cost_micros=100_000_000,
    )
    company_id, db, git, secret_service, _, supervisor, member_id, agent_id = _bootstrap_node_env(
        tmp_path, clock=clock, policy=policy
    )
    cfg = RuntimeConfig(data_dir=tmp_path)

    # Seed one expiring idempotency key, one short-TTL proposal, and one awaiting_rebind secret.
    git_ctx = prepare_task_creation_git_context(company_id=company_id, git=git)
    with db.write_tx() as tx:
        t, s = create_task(
            tx,
            git_context=git_ctx,
            title="Day 1 baseline task",
            description="Baseline task",
            owner_agent_id=agent_id,
            clock=clock,
            config=cfg,
            actor_type="member",
            actor_id=member_id,
            trace_id="trc_day1",
        )
        create_proposal(
            tx,
            task_id=t.task_id,
            session_id=s.session_id,
            stop_kind="financial_threshold",
            action_kind="external_action",
            required_role="operator",
            summary="Temporary proposal to verify TTL expiration",
            proposed_action={"amount_micros": 5_000_000},
            clock=clock,
            ttl_seconds=3600,
        )
        insert_idempotency_key_once(
            tx,
            scope_kind="api",
            dedupe_key="day1_ephemeral_key",
            ttl_seconds=86_400,
            clock=clock,
            request_sha256="a" * 64,
            response_json="{}",
        )
        now_iso = format_utc(clock.now_utc())
        tx.execute(
            "INSERT INTO secrets ("
            "secret_id, name, connector_id, status, version, created_at, updated_at"
            ") VALUES (?, ?, NULL, 'awaiting_rebind', 1, ?, ?);",
            (new_id("secret"), "PORTABLE_KEY", now_iso, now_iso),
        )

    # Step across 7 consecutive UTC days spending $9.00/day (90% >= 85% learning cutoff).
    for day_idx in range(7):
        day_dt = start + timedelta(days=day_idx)
        clock.set(day_dt)
        with db.write_tx() as tx:
            res = reserve_operating_budget(
                tx,
                session_id=s.session_id,
                task_id=t.task_id,
                agent_id=agent_id,
                call_id=f"call_day_{day_idx}",
                call_max_micros=9_000_000,
                min_viable_micros=1,
                company_policy=policy,
                agent_policy=AgentPolicy(),
                default_session_cost_cap=100_000_000,
                trace_id=f"trc_d{day_idx}",
                clock=clock,
            )
            assert res.kind == "reserved"
            settle_operating_spend(
                tx,
                session_id=s.session_id,
                agent_id=agent_id,
                call_id=f"call_day_{day_idx}",
                exact_cost_micros=9_000_000,
                window_date=res.window_date or format_utc(day_dt)[:10],
                trace_id=f"trc_d{day_idx}",
                clock=clock,
            )

            # Check P3 learning deferral vs >= 3-day anti-starvation lane promotion!
            learning_tr = list_triggers(tx).items[0]
            _lane, defer_until = evaluate_p3_learning_lane_and_deferral(
                tx, trigger=learning_tr, clock=clock
            )
            if day_idx < 3:
                assert defer_until is not None, f"Day {day_idx}: expected deferral above 85% spend"
            else:
                # Simulate >= 3 days since last learning fire -> promoted to P2 anti-starvation!
                old_iso = format_utc(day_dt - timedelta(days=4))
                tx.execute(
                    "UPDATE triggers SET last_fired_at = ? WHERE trigger_id = ?;",
                    (old_iso, learning_tr.trigger_id),
                )
                refreshed = list_triggers(tx).items[0]
                promoted_lane, _ = evaluate_p3_learning_lane_and_deferral(
                    tx, trigger=refreshed, clock=clock
                )
                assert promoted_lane == 2

        asyncio.run(supervisor.tick(run_claimed=False))

    # After 7 days:
    with db.read_conn() as ro:
        # 1. Monthly operating spend accurately equals 7 * $9.00 = $63.00
        monthly = get_budget_window(
            ro,
            period_kind="monthly",
            window_date="2026-04-01",
            scope_kind="operating",
            scope_ref="",
        )
        assert monthly is not None
        assert monthly.spent_micros == 63_000_000

        # 2. Expired Day-1 proposal transitioned cleanly to `expired`
        props = list_proposals(ro)
        assert props.items[0].status == "expired"

        # 3. Expired idempotency key garbage-collected
        idem = ro.fetchone(
            "SELECT 1 FROM idempotency_keys WHERE dedupe_key = 'day1_ephemeral_key';"
        )
        assert idem is None

        # 4. `awaiting_rebind` portable secret SURVIVED all 7 days of sweeps!
        sec = ro.fetchone("SELECT status FROM secrets WHERE name = 'PORTABLE_KEY';")
        assert sec is not None
        assert sec["status"] == "awaiting_rebind"
    _ = secret_service
    db.close()


def test_concurrent_merge_cas_disjoint_succeeds_and_conflict_reattempts(
    tmp_path: pathlib.Path,
) -> None:
    """Verify disjoint-path fast merge succeeds while overlapping conflict triggers rebase retry."""
    clock = FixedClock(datetime(2026, 4, 2, 10, 0, 0, tzinfo=UTC))
    company_id, db, git, _, merge_gate, _, member_id, agent_id = _bootstrap_node_env(
        tmp_path, clock=clock
    )
    cfg = RuntimeConfig(data_dir=tmp_path)

    b1_ctx = prepare_task_creation_git_context(company_id=company_id, git=git)
    b2_ctx = prepare_task_creation_git_context(company_id=company_id, git=git)
    with db.write_tx() as tx:
        t1, s1 = create_task(
            tx,
            git_context=b1_ctx,
            title="Write file A",
            description="Write workspace/a.txt",
            owner_agent_id=agent_id,
            clock=clock,
            config=cfg,
            actor_type="member",
            actor_id=member_id,
            trace_id="trc_m1",
        )
        t2, s2 = create_task(
            tx,
            git_context=b2_ctx,
            title="Write file B",
            description="Write workspace/b.txt",
            owner_agent_id=agent_id,
            clock=clock,
            config=cfg,
            actor_type="member",
            actor_id=member_id,
            trace_id="trc_m2",
        )

        c1 = claim_next_runnable_session(
            tx, worker_id="worker-1", lease_ttl_seconds=60, max_concurrent_sessions=4, clock=clock
        )
        c2 = claim_next_runnable_session(
            tx, worker_id="worker-2", lease_ttl_seconds=60, max_concurrent_sessions=4, clock=clock
        )
        assert c1 is not None
        assert c2 is not None
        s1_epoch = c1.lease_epoch if c1.session_id == s1.session_id else c2.lease_epoch
        s2_epoch = c2.lease_epoch if c2.session_id == s2.session_id else c1.lease_epoch

    # Commit disjoint files on both branches rooted at the SAME base commit
    git.commit_tree(
        company_id,
        t1.git_branch,
        t1.base_commit_sha or "",
        [FileChange(path="workspace/a.txt", content=b"alpha\n")],
        author_name="Ops",
        author_email="ops@sourdough.local",
        message="Add a.txt",
    )
    git.commit_tree(
        company_id,
        t2.git_branch,
        t2.base_commit_sha or "",
        [FileChange(path="workspace/b.txt", content=b"beta\n")],
        author_name="Ops",
        author_email="ops@sourdough.local",
        message="Add b.txt",
    )

    r1 = asyncio.run(
        merge_gate.run_task_complete(
            task_id=t1.task_id,
            session_id=s1.session_id,
            agent_id=agent_id,
            lease_epoch=s1_epoch,
            summary="Ship A",
            artifact_refs=(),
            trace_id="trc_m1",
        )
    )
    assert r1.status == "merged"

    # Inject a real CAS race right before t2's first merge_branch on `main`
    # so Dulwich raises `git_cas_conflict` and MergeGateService's disjoint retry path executes!
    orig_merge = git.merge_branch
    cas_conflicts = 0
    injected_race = False

    def _raced_merge(
        company_id: str,
        branch: str,
        expected_main_sha: str,
        merge_id: str,
        *,
        author_name: str,
        author_email: str,
        message: str,
    ) -> str:
        nonlocal cas_conflicts, injected_race
        if not injected_race:
            injected_race = True
            git.commit_tree(
                company_id,
                "main",
                expected_main_sha,
                [FileChange(path="workspace/concurrent.txt", content=b"raced\n")],
                author_name="Ops",
                author_email="ops@sourdough.local",
                message="Concurrent disjoint commit on main",
            )
        try:
            return orig_merge(
                company_id,
                branch,
                expected_main_sha,
                merge_id,
                author_name=author_name,
                author_email=author_email,
                message=message,
            )
        except ConflictError as exc:
            if exc.code == "git_cas_conflict":
                cas_conflicts += 1
            raise

    git.merge_branch = _raced_merge  # type: ignore[method-assign]
    try:
        r2 = asyncio.run(
            merge_gate.run_task_complete(
                task_id=t2.task_id,
                session_id=s2.session_id,
                agent_id=agent_id,
                lease_epoch=s2_epoch,
                summary="Ship B",
                artifact_refs=(),
                trace_id="trc_m2",
            )
        )
    finally:
        git.merge_branch = orig_merge  # type: ignore[method-assign]
    assert cas_conflicts == 1
    assert r2.status == "merged"
    assert git.read_file(company_id, "main", "workspace/a.txt") == b"alpha\n"
    assert git.read_file(company_id, "main", "workspace/concurrent.txt") == b"raced\n"
    assert git.read_file(company_id, "main", "workspace/b.txt") == b"beta\n"

    # Now create two conflicting tasks editing the exact same path `workspace/shared.txt`
    bc1_ctx = prepare_task_creation_git_context(company_id=company_id, git=git)
    bc2_ctx = prepare_task_creation_git_context(company_id=company_id, git=git)
    with db.write_tx() as tx:
        tc1, sc1 = create_task(
            tx,
            git_context=bc1_ctx,
            title="Conflict 1",
            description="Edit shared.txt (v1)",
            owner_agent_id=agent_id,
            clock=clock,
            config=cfg,
            actor_type="member",
            actor_id=member_id,
            trace_id="trc_c1",
        )
        tc2, sc2 = create_task(
            tx,
            git_context=bc2_ctx,
            title="Conflict 2",
            description="Edit shared.txt (v2)",
            owner_agent_id=agent_id,
            clock=clock,
            config=cfg,
            actor_type="member",
            actor_id=member_id,
            trace_id="trc_c2",
        )
        cc1 = claim_next_runnable_session(
            tx, worker_id="worker-1", lease_ttl_seconds=60, max_concurrent_sessions=4, clock=clock
        )
        cc2 = claim_next_runnable_session(
            tx, worker_id="worker-2", lease_ttl_seconds=60, max_concurrent_sessions=4, clock=clock
        )
        assert cc1 is not None
        assert cc2 is not None
        sc1_epoch = cc1.lease_epoch if cc1.session_id == sc1.session_id else cc2.lease_epoch
        sc2_epoch = cc2.lease_epoch if cc2.session_id == sc2.session_id else cc1.lease_epoch

    git.commit_tree(
        company_id,
        tc1.git_branch,
        tc1.base_commit_sha or "",
        [FileChange(path="workspace/shared.txt", content=b"version-one\n")],
        author_name="Ops",
        author_email="ops@sourdough.local",
        message="Edit shared v1",
    )
    git.commit_tree(
        company_id,
        tc2.git_branch,
        tc2.base_commit_sha or "",
        [FileChange(path="workspace/shared.txt", content=b"version-two\n")],
        author_name="Ops",
        author_email="ops@sourdough.local",
        message="Edit shared v2",
    )
    rc1 = asyncio.run(
        merge_gate.run_task_complete(
            task_id=tc1.task_id,
            session_id=sc1.session_id,
            agent_id=agent_id,
            lease_epoch=sc1_epoch,
            summary="Ship C1",
            artifact_refs=(),
            trace_id="trc_c1",
        )
    )
    assert rc1.status == "merged"

    rc2 = asyncio.run(
        merge_gate.run_task_complete(
            task_id=tc2.task_id,
            session_id=sc2.session_id,
            agent_id=agent_id,
            lease_epoch=sc2_epoch,
            summary="Ship C2",
            artifact_refs=(),
            trace_id="trc_c2",
        )
    )
    assert rc2.status == "merge_conflict"
    with db.read_conn() as ro:
        t_after = get_task(ro, tc2.task_id)
        assert t_after.merge_rebase_attempts >= 1
    assert git.read_file(company_id, "main", "workspace/shared.txt") == b"version-one\n"
    db.close()


@pytest.mark.parametrize("psk", [None, b"0123456789abcdef0123456789abcdef"])
def test_noise_e2ee_tunnel_roundtrip_and_tamper_rejection(psk: bytes | None) -> None:
    """Verify `Noise_NK` & `Noise_NKpsk2` E2EE confidentiality and 1-bit tamper rejection."""
    node_static = generate_x25519_keypair()
    initiator = NoiseNkInitiator(responder_static_pub=node_static.public_bytes, psk=psk)
    responder = NoiseNkResponder(static_keypair=node_static, psk=psk)

    m1 = initiator.write_message_1(b"pair-hello")
    assert responder.read_message_1(m1) == b"pair-hello"
    m2, resp_transport = responder.write_message_2(b"node-ack")
    ack_payload, init_transport = initiator.read_message_2(m2)
    assert ack_payload == b"node-ack"

    ct = init_transport.encrypt_frame(b"GET /api/v1/companies/cmp_1/briefing")
    assert b"briefing" not in ct
    assert resp_transport.decrypt_frame(ct) == b"GET /api/v1/companies/cmp_1/briefing"

    # Encrypt a fresh frame (nonce 1) and flip 1 bit BEFORE its first decryption -> tamper fails!
    ct_fresh = init_transport.encrypt_frame(b"POST /api/v1/companies/cmp_1/pause")
    tampered = bytearray(ct_fresh)
    tampered[-1] ^= 0x01
    with pytest.raises(AuthenticationError):
        resp_transport.decrypt_frame(bytes(tampered))

    # Replaying an already-consumed frame (nonce 0) also fails closed!
    with pytest.raises(AuthenticationError):
        resp_transport.decrypt_frame(ct)


@settings(max_examples=50, deadline=None)
@given(
    company_cap=st.integers(min_value=0, max_value=50_000_000),
    agent_cap=st.integers(min_value=0, max_value=100_000_000),
    amount=st.integers(min_value=1, max_value=100_000_000),
)
def test_property_policy_agent_narrowing_never_widens_company_cap(
    company_cap: int,
    agent_cap: int,
    amount: int,
) -> None:
    """Property: Agent policy can NEVER allow a financial amount above Company policy limit."""
    company_pol = CompanyPolicy(
        financial_auto_limit_micros=company_cap,
        daily_financial_limit_micros=200_000_000,
        allowed_connectors=["custodian"],
    )
    agent_pol = AgentPolicy(financial_auto_limit_micros=agent_cap)
    verdict = evaluate_policy(
        company_pol,
        agent_pol,
        ActorContext(
            agent_id="agt_prop",
            agent_slug="ops",
            isolation_scope="standard",
            task_id="tsk_prop",
        ),
        ActionIntent(
            action_risk="financial",
            tool_name="custodian.transfer",
            connector_slug="custodian",
            amount_micros=amount,
        ),
        BudgetSnapshot(),
    )
    if amount > company_cap:
        assert verdict.decision != "allow"


@settings(max_examples=40, deadline=None)
@given(
    secret_val=st.text(
        alphabet=st.characters(min_codepoint=33, max_codepoint=126),
        min_size=12,
        max_size=40,
    ),
    prefix=st.text(min_size=0, max_size=20),
    suffix=st.text(min_size=0, max_size=20),
)
def test_property_secret_scrubber_never_leaks_registered_secret(
    secret_val: str,
    prefix: str,
    suffix: str,
) -> None:
    """Property: Registered secrets never appear verbatim in scrubbed output."""
    scrubber = SecretScrubber()
    scrubber.register(secret_val)
    scrubbed = scrubber.scrub_text(f"{prefix}{secret_val}{suffix}")
    assert secret_val not in scrubbed


def test_tier3_step_up_capable_false_and_merge_gate_skill_validation(
    tmp_path: pathlib.Path,
) -> None:
    """Verify non-step-up-capable device is rejected and MergeGate rejects malformed SKILL.md."""
    clock = FixedClock(datetime(2026, 4, 3, 12, 0, 0, tzinfo=UTC))
    company_id, db, git, _, merge_gate, _, member_id, agent_id = _bootstrap_node_env(
        tmp_path, clock=clock
    )
    cfg = RuntimeConfig(data_dir=tmp_path, allow_local_dev_stepup=True)

    bad_ctx = prepare_task_creation_git_context(company_id=company_id, git=git)
    with db.write_tx() as tx:
        devices = list_devices(tx, member_id=member_id).items
        assert len(devices) >= 1

        caller = AuthenticatedCaller(
            company_id=company_id,
            member=get_member(tx, member_id),
            device=devices[0],
        )
        headers = SignedRequestHeaders(
            key_fingerprint=caller.device.key_fingerprint_sha256,
            timestamp_s="1700000000",
            nonce="n1",
            signature_b64u="sig",
            step_up_challenge_id="chal_fake",
            step_up_assertion="assert_fake",
        )
        with pytest.raises(AuthenticationError):
            verify_company_request(
                tx,
                company_id=company_id,
                headers=SignedRequestHeaders(
                    key_fingerprint=caller.device.key_fingerprint_sha256,
                    timestamp_s=str(int(clock.now_utc().timestamp())),
                    nonce="nonce_forged_1",
                    signature_b64u="AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
                ),
                method="GET",
                path_and_query=f"/api/v1/companies/{company_id}/briefing",
                body=b"",
                clock=clock,
            )
        with pytest.raises(StepUpRequiredError, match="step_up_capable"):
            verify_and_consume_step_up(
                tx,
                caller=caller,
                headers=headers,
                method="POST",
                path_and_query=f"/api/v1/companies/{company_id}/resume",
                body=b"{}",
                config=cfg,
                is_loopback_client=True,
                clock=clock,
            )

        t_bad, s_bad = create_task(
            tx,
            git_context=bad_ctx,
            title="Write invalid skill",
            description="Missing YAML frontmatter",
            owner_agent_id=agent_id,
            clock=clock,
            config=cfg,
            actor_type="member",
            actor_id=member_id,
            trace_id="trc_badskill",
        )
        claimed = claim_next_runnable_session(
            tx, worker_id="w1", lease_ttl_seconds=60, max_concurrent_sessions=4, clock=clock
        )
        assert claimed is not None

    git.commit_tree(
        company_id,
        t_bad.git_branch,
        t_bad.base_commit_sha or "",
        [FileChange(path="skills/broken/SKILL.md", content=b"# No YAML frontmatter\n")],
        author_name="Ops",
        author_email="ops@sourdough.local",
        message="Invalid skill",
    )
    res_bad = asyncio.run(
        merge_gate.run_task_complete(
            task_id=t_bad.task_id,
            session_id=s_bad.session_id,
            agent_id=agent_id,
            lease_epoch=claimed.lease_epoch,
            summary="Ship invalid skill",
            artifact_refs=(),
            trace_id="trc_badskill",
        )
    )
    assert res_bad.status == "check_failed"
    db.close()


@pytest.mark.parametrize(
    "scratch",
    ["Path('workspace/result.txt').write_text('valid')", "Path('scratch').touch()"],
    ids=["rewritten-result", "extra-file"],
)
async def test_standing_checks_validate_the_submitted_files(
    tmp_path: pathlib.Path, scratch: str
) -> None:
    """A reference run must not repair an invalid submission for the next check."""
    clock = FixedClock(datetime(2026, 6, 1, tzinfo=UTC))
    cid, db, git, _, gate, _, member_id, agent_id = _bootstrap_node_env(tmp_path, clock=clock)
    path = "workspace/result.txt"
    reference = f"from pathlib import Path; {scratch}"
    verify = (
        "from pathlib import Path; import sys; "
        "value = Path('workspace/result.txt').read_text(); "
        "sys.exit('invalid result' if value == 'invalid' or Path('scratch').exists() else 0)"
    )
    manifest = {
        "checks": [
            {"name": "reference", "argv": [sys.executable, "-I", "-c", reference]},
            {"name": "verify", "argv": [sys.executable, "-I", "-c", verify]},
        ]
    }

    def write(branch: str, name: str, data: bytes) -> str:
        head = git.head_sha(cid, branch)
        assert head is not None
        return git.commit_tree(
            cid,
            branch,
            head,
            (FileChange(path=name, content=data),),
            message="Prepare input",
            author_name="Ops",
            author_email="ops@example.test",
        )

    try:
        base = write("main", ".sourdough/checks.json", json.dumps(manifest).encode())
        context = prepare_task_creation_git_context(company_id=cid, git=git)
        with db.write_tx() as tx:
            task, session = create_task(
                tx,
                git_context=context,
                title="Publish result",
                description="Deliver the result",
                owner_agent_id=agent_id,
                clock=clock,
                config=RuntimeConfig(data_dir=tmp_path),
                actor_type="member",
                actor_id=member_id,
                trace_id="trc_result",
            )
            lease = claim_next_runnable_session(
                tx, worker_id="worker", lease_ttl_seconds=60, max_concurrent_sessions=1, clock=clock
            )
            assert lease is not None
            assert lease.session_id == session.session_id
            epoch = lease.lease_epoch
        git.create_branch(cid, task.git_branch, base)

        async def submit(head: str) -> MergeGateOutcome:
            return await gate.run_task_complete(
                task_id=task.task_id,
                session_id=session.session_id,
                agent_id=agent_id,
                lease_epoch=epoch,
                expected_head_commit_sha=head,
                summary="Ready",
                trace_id="trc_submit",
            )

        invalid = write(task.git_branch, path, b"invalid")
        advanced = write("main", "workspace/parallel.txt", b"concurrent")
        rejected = await submit(invalid)
        assert rejected.status == "check_failed"
        assert rejected.details
        checked = git.head_sha(cid, task.git_branch)
        assert checked is not None
        assert checked != invalid
        assert rejected.details["checked_head_commit_sha"] == checked
        assert git.read_file(cid, checked, path) == b"invalid"
        assert git.read_file(cid, checked, "workspace/parallel.txt") == b"concurrent"
        assert "invalid result" in str(rejected.details["check"])
        assert git.head_sha(cid, "main") == advanced
        assert not gate.active_sandbox_ids()
        corrected = write(task.git_branch, path, b"alternative")
        accepted = await submit(corrected)
        assert accepted.status == "merged"
        assert accepted.receipt is not None
        assert accepted.receipt.checks_executed == accepted.receipt.checks_passed == 2
        assert accepted.commit_sha == git.head_sha(cid, "main")
        assert git.read_file(cid, "main", path) == git.read_file(cid, corrected, path)
        assert git.read_file(cid, "main", "workspace/parallel.txt") == b"concurrent"
        assert not gate.active_sandbox_ids()
    finally:
        db.close()
