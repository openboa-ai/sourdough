"""Unit tests for `runner_revalidation` TOCTOU and lease-independent settlement."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sourdough.company.lifecycle_sink import SqlCompanyLifecycleSink
from sourdough.foundation.clock import FixedClock, format_utc
from sourdough.foundation.config import RuntimeConfig
from sourdough.foundation.ids import new_id
from sourdough.foundation.ports import LlmToolCall
from sourdough.foundation.types import AgentPolicy, CompanyPolicy, sha256_hex
from sourdough.platform.db.runtime import CompanyDatabase
from sourdough.platform.sovereignty import insert_company_bootstrap, set_company_paused
from sourdough.runtime.runner_revalidation import (
    fail_held_external_action_in_tx,
    fulfill_approved_blind_child_action,
    park_unknown_external_action,
    revalidate_approved_held_action_in_tx,
    settle_converged_external_outcome,
)
from sourdough.runtime.sessions import (
    claim_next_runnable_session,
    create_session,
    get_session,
    list_all_session_events,
)
from sourdough.security.budget import get_budget_window
from sourdough.security.gateway import (
    create_connector,
    derive_external_idempotency_key,
    get_external_action,
    register_external_action,
)
from sourdough.security.proposals import create_proposal

if TYPE_CHECKING:
    from pathlib import Path


class _RecordingSandbox:
    def __init__(self) -> None:
        self.destroyed: list[str] = []

    async def destroy(self, sandbox_id: str) -> None:
        self.destroyed.append(sandbox_id)


def _seed_db(tmp_path: Path) -> tuple[CompanyDatabase, FixedClock, str, str, str, str]:
    cid = new_id("company")
    agt_id = new_id("agent")
    tsk_id = new_id("task")
    clock = FixedClock(datetime(2026, 6, 1, 10, 0, tzinfo=UTC))
    db = CompanyDatabase(tmp_path / "companies" / cid)
    now_iso = format_utc(clock.now_utc())
    with db.write_tx() as tx:
        insert_company_bootstrap(
            tx,
            company_id=cid,
            slug="acme",
            name="Acme",
            policy=CompanyPolicy(allowed_hosts=("api.example.com",)),
            node_public_key_ed25519="node-pub",
            owner_recovery_key_sha256=sha256_hex("rec-pub"),
            owner_display_name="Founder",
            owner_device_name="Laptop",
            owner_device_kind="browser",
            owner_public_key_ed25519="owner-pub",
            relay_url=None,
            clock=clock,
        )
        tx.execute(
            "INSERT INTO agents (agent_id, slug, name, role_summary, model_preference, "
            "policy_json, status, version, created_at, updated_at) "
            "VALUES (?, 'worker', 'Worker', '', 'gpt-5', ?, 'active', 1, ?, ?);",
            (agt_id, AgentPolicy().model_dump_json(), now_iso, now_iso),
        )
        tx.execute(
            "INSERT INTO tasks (task_id, title, description, owner_agent_id, git_branch, "
            "status, priority_lane, version, created_at, updated_at) "
            "VALUES (?, 'T1', 'desc', ?, 'task/t1', 'running', 2, 1, ?, ?);",
            (tsk_id, agt_id, now_iso, now_iso),
        )
        ses = create_session(
            tx,
            task_id=tsk_id,
            agent_id=agt_id,
            isolation_scope="standard",
            priority_lane=2,
            clock=clock,
        )
        claimed = claim_next_runnable_session(
            tx,
            worker_id="worker-1",
            lease_ttl_seconds=60,
            max_concurrent_sessions=4,
            clock=clock,
        )
        assert claimed is not None
        assert claimed.session_id == ses.session_id
        return db, clock, cid, agt_id, tsk_id, claimed.session_id


def test_revalidation_enforces_pause_hash_secret_and_financial_amount(tmp_path: Path) -> None:
    """TOCTOU revalidation rejects paused company, bad hash, null amount, or revoked secret."""
    db, clock, cid, _agt, tsk, sid = _seed_db(tmp_path)
    now_iso = format_utc(clock.now_utc())
    sec_id = new_id("secret")
    call = LlmToolCall(
        tool_call_id="tc_pay_1",
        name="connector_http_request",
        arguments={"connector": "stripe", "method": "POST", "path": "/v1/charges"},
    )
    try:
        with db.write_tx() as tx:
            conn = create_connector(
                tx,
                slug="stripe",
                kind="http",
                config={
                    "base_url": "https://api.example.com",
                    "secret_id": sec_id,
                    "endpoints": [
                        {"method": "POST", "path": "/v1/charges", "action_risk": "financial"}
                    ],
                },
                clock=clock,
            )
            tx.execute(
                "INSERT INTO secrets (secret_id, name, connector_id, status, store_ref, "
                "superseded_refs_json, version, revoked_at, created_at, updated_at) "
                "VALUES (?, 'stripe_key', ?, 'active', 'ref://1', '[]', 1, NULL, ?, ?);",
                (sec_id, conn.connector_id, now_iso, now_iso),
            )
            ea_missing_amt, _ = register_external_action(
                tx,
                session_id=sid,
                connector_id=conn.connector_id,
                lease_epoch=1,
                action_risk="financial",
                idempotency_key=derive_external_idempotency_key(
                    company_id=cid,
                    session_id=sid,
                    llm_output_event_seq=1,
                    tool_call_id="tc_pay_1",
                ),
                request_payload={"tool_call_id": "tc_pay_1"},
                status="held",
                amount_micros=None,
                clock=clock,
            )
            prop_ok = create_proposal(
                tx,
                task_id=tsk,
                session_id=sid,
                stop_kind="financial_threshold",
                action_kind="external_action",
                required_role="owner",
                summary="Approve payment",
                proposed_action={"tool_call_id": "tc_pay_1"},
                payload_sha256_override=ea_missing_amt.request_sha256,
                clock=clock,
            )
            ses = get_session(tx, sid)

            # 1. Financial missing amount_micros fails closed.
            denial, _ = revalidate_approved_held_action_in_tx(
                tx,
                ses=ses,
                ea=ea_missing_amt,
                prop=replace(prop_ok, status="approved"),
                call=call,
                agent_slug="worker",
                clock=clock,
                config=RuntimeConfig(),
            )
            assert denial is not None
            assert denial[0] == "missing_financial_amount"

            # 2. Valid amount + mismatched payload_sha256 fails closed.
            ea_valid, _ = register_external_action(
                tx,
                session_id=sid,
                connector_id=conn.connector_id,
                lease_epoch=1,
                action_risk="financial",
                idempotency_key=derive_external_idempotency_key(
                    company_id=cid,
                    session_id=sid,
                    llm_output_event_seq=2,
                    tool_call_id="tc_pay_2",
                ),
                request_payload={"tool_call_id": "tc_pay_2", "amount": 500},
                status="held",
                amount_micros=500,
                clock=clock,
            )
            prop_mismatch = create_proposal(
                tx,
                task_id=tsk,
                session_id=sid,
                stop_kind="financial_threshold",
                action_kind="external_action",
                required_role="owner",
                summary="Wrong hash",
                proposed_action={"different": True},
                clock=clock,
            )
            denial2, _ = revalidate_approved_held_action_in_tx(
                tx,
                ses=ses,
                ea=ea_valid,
                prop=replace(prop_mismatch, status="approved"),
                call=call,
                agent_slug="worker",
                clock=clock,
                config=RuntimeConfig(),
            )
            assert denial2 is not None
            assert denial2[0] == "proposal_payload_hash_mismatch"

            # 3. Matching hash + revoked secret fails closed.
            prop_match = create_proposal(
                tx,
                task_id=tsk,
                session_id=sid,
                stop_kind="financial_threshold",
                action_kind="external_action",
                required_role="owner",
                summary="Matched hash",
                proposed_action={"tool_call_id": "tc_pay_2"},
                payload_sha256_override=ea_valid.request_sha256,
                clock=clock,
            )
            approved_match = replace(prop_match, status="approved")
            tx.execute(
                "UPDATE secrets SET status = 'revoked', store_ref = NULL, revoked_at = ? "
                "WHERE secret_id = ?;",
                (now_iso, sec_id),
            )
            denial3, _ = revalidate_approved_held_action_in_tx(
                tx,
                ses=ses,
                ea=ea_valid,
                prop=approved_match,
                call=call,
                agent_slug="worker",
                clock=clock,
                config=RuntimeConfig(),
            )
            assert denial3 is not None
            assert denial3[0] == "connector_secret_inactive"

            # 4. Paused company fails closed before anything else.
            set_company_paused(tx, paused=True, clock=clock)
            denial4, _ = revalidate_approved_held_action_in_tx(
                tx,
                ses=ses,
                ea=ea_valid,
                prop=approved_match,
                call=call,
                agent_slug="worker",
                clock=clock,
                config=RuntimeConfig(),
            )
            assert denial4 is not None
            assert denial4[0] == "company_paused"

            # 5. fail_held_external_action_in_tx writes audit + tool_result cleanly.
            fail_held_external_action_in_tx(
                tx,
                ses=ses,
                ea=ea_valid,
                call=call,
                lease_epoch=1,
                action_status="failed",
                result_status="failed",
                reason_code="company_paused",
                detail="Paused",
                trace_id="trc_1",
                clock=clock,
            )
            assert get_external_action(tx, ea_valid.external_action_id).status == "failed"
            aud = tx.fetchone(
                "SELECT event_name, outcome FROM audit_log WHERE target_ref = ?;",
                (ea_valid.external_action_id,),
            )
            assert aud is not None
            assert aud["event_name"] == "external_action.revalidation_blocked"
            assert aud["outcome"] == "denied"
    finally:
        db.close()


def test_lease_independent_settlement_and_unknown_parking(tmp_path: Path) -> None:
    """Fact settlement succeeds after lease loss; leased unknown parks with trailing deferrals."""
    db, clock, cid, _agt, tsk, sid = _seed_db(tmp_path)
    sandbox = _RecordingSandbox()
    call = LlmToolCall(tool_call_id="tc_fin_1", name="connector_http_request", arguments={})
    trailing = LlmToolCall(tool_call_id="tc_tail_2", name="workspace_read", arguments={})
    try:
        with db.write_tx() as tx:
            prop = create_proposal(
                tx,
                task_id=tsk,
                session_id=sid,
                stop_kind="financial_threshold",
                action_kind="external_action",
                required_role="owner",
                summary="Pay vendor",
                proposed_action={"amount": 2500},
                clock=clock,
            )
            ea_fin, _ = register_external_action(
                tx,
                session_id=sid,
                connector_id=None,
                lease_epoch=1,
                action_risk="financial",
                idempotency_key=derive_external_idempotency_key(
                    company_id=cid,
                    session_id=sid,
                    llm_output_event_seq=1,
                    tool_call_id="tc_fin_1",
                ),
                request_payload={"amount": 2500},
                status="executing",
                proposal_id=prop.proposal_id,
                amount_micros=2500,
                clock=clock,
            )
            ses = get_session(tx, sid)
            tx.execute(
                "UPDATE sessions SET status = 'queued', lease_epoch = 2 WHERE session_id = ?;",
                (sid,),
            )

        yielded = asyncio.run(
            settle_converged_external_outcome(
                db,
                ses=ses,
                ea=ea_fin,
                call=call,
                lease_epoch=1,
                res={"status": "confirmed", "upstream_ref": "ch_999"},
                trace_id="trc_settle",
                clock=clock,
                company_sink=SqlCompanyLifecycleSink(),
                sandbox=sandbox,
            )
        )
        assert yielded is not None
        assert yielded.kind == "paused"
        with db.read_conn() as ro:
            settled = get_external_action(ro, ea_fin.external_action_id)
            assert settled.status == "confirmed"
            assert settled.upstream_ref == "ch_999"
            win = get_budget_window(
                ro,
                period_kind="daily",
                window_date="2026-06-01",
                scope_kind="approved_financial",
                scope_ref="",
            )
            assert win.spent_micros == 2500
            assert list_all_session_events(ro, session_id=sid) == ()

        sbx_id = "sbx_01000000000000000000000001"
        now_iso = format_utc(clock.now_utc())
        with db.write_tx() as tx:
            tx.execute(
                "UPDATE sessions SET status = 'running', lease_epoch = 2, "
                "sandbox_id = ?, sandbox_created_at = ? WHERE session_id = ?;",
                (sbx_id, now_iso, sid),
            )
            ea_unk, _ = register_external_action(
                tx,
                session_id=sid,
                connector_id=None,
                lease_epoch=2,
                action_risk="external_write",
                idempotency_key=derive_external_idempotency_key(
                    company_id=cid,
                    session_id=sid,
                    llm_output_event_seq=2,
                    tool_call_id="tc_unk_1",
                ),
                request_payload={"x": 1},
                status="executing",
                clock=clock,
            )
            ses2 = get_session(tx, sid)

        unk_yield = asyncio.run(
            park_unknown_external_action(
                db,
                ses=ses2,
                ea=ea_unk,
                dispatched_lease_epoch=2,
                reason="upstream_timeout",
                trace_id="trc_unk",
                clock=clock,
                company_sink=SqlCompanyLifecycleSink(),
                trailing_calls=(trailing,),
                sandbox=sandbox,
            )
        )
        assert unk_yield.kind == "waiting_proposal"
        assert unk_yield.proposal_id is not None
        assert sandbox.destroyed == [sbx_id]
        with db.read_conn() as ro:
            assert get_external_action(ro, ea_unk.external_action_id).status == "unknown"
            assert get_external_action(ro, ea_unk.external_action_id).reconcile_proposal_id == (
                unk_yield.proposal_id
            )
            assert get_session(ro, sid).status == "waiting_proposal"
            assert get_session(ro, sid).sandbox_id is None
            evs = list_all_session_events(ro, session_id=sid)
            assert len(evs) == 1
            assert "deferred_due_to_proposal_yield" in evs[0].payload_json
    finally:
        db.close()


def test_fulfill_approved_blind_child_spawn(tmp_path: Path) -> None:
    """Approved `session_spawn_child` action spawns the child and settles `confirmed`."""
    db, clock, cid, _agt, _tsk, sid = _seed_db(tmp_path)
    call = LlmToolCall(
        tool_call_id="tc_spawn_1",
        name="session_spawn_child",
        arguments={"isolation_scope": "workspace_blind", "prompt": "Research pricing"},
    )
    try:
        with db.write_tx() as tx:
            ea, _ = register_external_action(
                tx,
                session_id=sid,
                connector_id=None,
                lease_epoch=1,
                action_risk="external_write",
                idempotency_key=derive_external_idempotency_key(
                    company_id=cid,
                    session_id=sid,
                    llm_output_event_seq=1,
                    tool_call_id="tc_spawn_1",
                ),
                request_payload={"tool_call_id": "tc_spawn_1"},
                status="executing",
                clock=clock,
            )
            ses = get_session(tx, sid)

        res = fulfill_approved_blind_child_action(
            db,
            ses=ses,
            ea=ea,
            call=call,
            lease_epoch=1,
            config=RuntimeConfig(),
            clock=clock,
        )
        assert res is None
        with db.read_conn() as ro:
            assert get_external_action(ro, ea.external_action_id).status == "confirmed"
            evs = list_all_session_events(ro, session_id=sid)
            assert len(evs) == 1
            assert "workspace_blind" in evs[0].payload_json

        # Replaying fulfillment after confirmation MUST NOT spawn a duplicate child!
        res_dup = fulfill_approved_blind_child_action(
            db,
            ses=ses,
            ea=ea,
            call=call,
            lease_epoch=1,
            config=RuntimeConfig(),
            clock=clock,
        )
        assert res_dup is None
        with db.read_conn() as ro:
            cnt_row = ro.fetchone(
                "SELECT COUNT(*) AS c FROM sessions WHERE parent_session_id = ?;", (sid,)
            )
            assert cnt_row is not None
            assert int(cnt_row["c"] or 0) == 1

        # Parking an ALREADY-confirmed action OR without an explicit running epoch MUST NOT park!
        no_park = asyncio.run(
            park_unknown_external_action(
                db,
                ses=ses,
                ea=ea,
                expected_running_epoch=1,
                dispatched_lease_epoch=1,
                reason="late_unknown",
                trace_id="trc_nopark",
                clock=clock,
                company_sink=SqlCompanyLifecycleSink(),
            )
        )
        assert no_park.kind == "paused"
        with db.read_conn() as ro:
            assert get_session(ro, sid).status == "running"
            assert get_external_action(ro, ea.external_action_id).reconcile_proposal_id is None
    finally:
        db.close()
