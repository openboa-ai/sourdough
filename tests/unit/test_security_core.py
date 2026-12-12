"""Unit tests for L2 audit log, idempotency keys, and 4-Human-Stops proposal state machine."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest

from sourdough.foundation.clock import FixedClock, format_utc
from sourdough.foundation.errors import ConflictError, ValidationError
from sourdough.foundation.ids import new_id
from sourdough.foundation.scrubbing import SecretScrubber
from sourdough.foundation.types import canonical_json_sha256, sha256_hex
from sourdough.platform.db.runtime import CompanyDatabase
from sourdough.security.audit import append_audit_event, list_audit_events
from sourdough.security.idempotency import (
    check_or_record_http_idempotency,
    consume_idempotency_key,
    gc_expired_idempotency_keys,
    insert_idempotency_key_once,
)
from sourdough.security.proposals import (
    cancel_pending_proposals_for_task,
    create_proposal,
    list_proposals,
    list_recent_taste_precedents,
    mark_expired_proposals,
    transition_proposal_human_decision,
    transition_proposal_reconciled,
)

if TYPE_CHECKING:
    import pathlib


def test_audit_scrubbing_cursor_pagination_and_idempotency_lifecycle(
    tmp_path: pathlib.Path,
) -> None:
    """Audit events scrub secrets and paginate; idempotency enforces single-use & replay match."""
    clock = FixedClock(datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC))
    cid = new_id("company")
    db = CompanyDatabase(tmp_path / "companies" / cid)
    scrubber = SecretScrubber(["top-secret-token-xyz"])
    try:
        with db.write_tx() as tx:
            ev1 = append_audit_event(
                tx,
                actor_type="member",
                actor_id="mem_1",
                event_name="secret_created",
                outcome="succeeded",
                trace_id="trc_1",
                clock=clock,
                target_ref="ref top-secret-token-xyz",
                details={"note": "leaked top-secret-token-xyz"},
                scrubber=scrubber,
            )
            assert "top-secret-token-xyz" not in ev1.details_json
            assert ev1.target_ref is not None
            assert "top-secret-token-xyz" not in ev1.target_ref

            clock.advance(timedelta(seconds=1))
            append_audit_event(
                tx,
                actor_type="member",
                actor_id="mem_1",
                event_name="policy_updated",
                outcome="succeeded",
                trace_id="trc_2",
                clock=clock,
            )
            clock.advance(timedelta(seconds=1))
            append_audit_event(
                tx,
                actor_type="member",
                actor_id="mem_2",
                event_name="policy_updated",
                outcome="succeeded",
                trace_id="trc_3",
                clock=clock,
            )

            # Cursor pagination over audit log.
            p1 = list_audit_events(tx, limit=2)
            assert len(p1.items) == 2
            assert p1.has_more is True
            assert p1.next_cursor is not None
            p2 = list_audit_events(tx, limit=2, cursor=p1.next_cursor)
            assert len(p2.items) == 1
            assert p2.has_more is False

            # HTTP idempotency: first insert returns None, same payload replays, mismatch 409s.
            req_hash = sha256_hex("payload-a")
            assert (
                check_or_record_http_idempotency(
                    tx,
                    dedupe_key="idem-1",
                    request_sha256=req_hash,
                    response_status=201,
                    response_json='{"ok":true}',
                    clock=clock,
                )
                is None
            )
            replayed = check_or_record_http_idempotency(
                tx,
                dedupe_key="idem-1",
                request_sha256=req_hash,
                response_status=201,
                response_json='{"ok":true}',
                clock=clock,
            )
            assert replayed is not None
            assert replayed.response_status == 201
            with pytest.raises(ConflictError):
                check_or_record_http_idempotency(
                    tx,
                    dedupe_key="idem-1",
                    request_sha256=sha256_hex("payload-b"),
                    response_status=201,
                    response_json='{"ok":true}',
                    clock=clock,
                )

            # Single-use consume, fail-closed invalid scope, and expiry GC.
            assert insert_idempotency_key_once(
                tx,
                scope_kind="step_up_challenge",
                dedupe_key="chg-1",
                ttl_seconds=60,
                clock=clock,
            )
            assert not insert_idempotency_key_once(
                tx,
                scope_kind="step_up_challenge",
                dedupe_key="chg-1",
                ttl_seconds=60,
                clock=clock,
            )
            assert (
                consume_idempotency_key(
                    tx, scope_kind="step_up_challenge", dedupe_key="chg-1", clock=clock
                )
                is not None
            )
            assert (
                consume_idempotency_key(
                    tx, scope_kind="step_up_challenge", dedupe_key="chg-1", clock=clock
                )
                is None
            )

            insert_idempotency_key_once(
                tx, scope_kind="auth_nonce", dedupe_key="n-exp", ttl_seconds=180, clock=clock
            )
            clock.advance(timedelta(seconds=185))
            assert gc_expired_idempotency_keys(tx, clock=clock) >= 1
    finally:
        db.close()


def test_proposals_state_machine_taste_precedents_and_bounded_expiry(
    tmp_path: pathlib.Path,
) -> None:
    """Verify proposal creation, viewer rejection, human steering, bounded expiry, and cancel."""
    clock = FixedClock(datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC))
    now_iso = format_utc(clock.now_utc())
    cid = new_id("company")
    db = CompanyDatabase(tmp_path / "companies" / cid)
    try:
        agt_id = new_id("agent")
        tsk_id = new_id("task")
        ses_id = new_id("session")
        mem_id = new_id("member")
        dev_id = new_id("device")
        with db.write_tx() as tx:
            tx.execute(
                "INSERT INTO members "
                "(member_id, display_name, role, status, created_at, updated_at) "
                "VALUES (?, 'Founder', 'owner', 'active', ?, ?);",
                (mem_id, now_iso, now_iso),
            )
            tx.execute(
                "INSERT INTO member_devices (device_id, member_id, name, kind, "
                "public_key_ed25519, key_fingerprint_sha256, created_at) "
                "VALUES (?, ?, 'CLI', 'cli', 'pub-1', ?, ?);",
                (dev_id, mem_id, sha256_hex("pub-1"), now_iso),
            )
            tx.execute(
                "INSERT INTO agents (agent_id, slug, name, role_summary, status, model_preference, "
                "policy_json, version, created_at, updated_at) "
                "VALUES (?, 'ops', 'Ops', '', 'active', 'm1', '{}', 1, ?, ?);",
                (agt_id, now_iso, now_iso),
            )
            tx.execute(
                "INSERT INTO tasks (task_id, title, description, status, priority_lane, "
                "owner_agent_id, git_branch, base_commit_sha, version, created_at, updated_at) "
                "VALUES (?, 'T1', '', 'running', 2, ?, 'task/t1', ?, 1, ?, ?);",
                (tsk_id, agt_id, "a" * 40, now_iso, now_iso),
            )
            tx.execute(
                "INSERT INTO sessions (session_id, task_id, agent_id, status, isolation_scope, "
                "priority_lane, depth, created_at, updated_at) "
                "VALUES (?, ?, ?, 'waiting_proposal', 'standard', 2, 0, ?, ?);",
                (ses_id, tsk_id, agt_id, now_iso, now_iso),
            )

            with pytest.raises(ValidationError):
                create_proposal(
                    tx,
                    task_id=tsk_id,
                    session_id=ses_id,
                    stop_kind="authority_expansion",
                    action_kind="strategic_choice",
                    required_role="viewer",
                    summary="Invalid role",
                    proposed_action={"k": 1},
                    clock=clock,
                )

            p1 = create_proposal(
                tx,
                task_id=tsk_id,
                session_id=ses_id,
                stop_kind="authority_expansion",
                action_kind="strategic_choice",
                required_role="owner",
                summary="Approve direction A",
                proposed_action={"option": "A"},
                clock=clock,
                ttl_seconds=120,
            )
            p2 = create_proposal(
                tx,
                task_id=tsk_id,
                session_id=ses_id,
                stop_kind="irreversible_external",
                action_kind="external_action",
                required_role="owner",
                summary="Send external release",
                proposed_action={"target": "prod"},
                clock=clock,
                ttl_seconds=120,
            )
            p3 = create_proposal(
                tx,
                task_id=tsk_id,
                session_id=ses_id,
                stop_kind="irreversible_external",
                action_kind="external_action",
                required_role="owner",
                summary="Expire me later",
                proposed_action={"target": "staging"},
                clock=clock,
                ttl_seconds=60,
            )

            listed = list_proposals(tx, task_id=tsk_id, limit=2)
            assert len(listed.items) == 2
            assert listed.has_more is True

            steered = transition_proposal_human_decision(
                tx,
                proposal_id=p1.proposal_id,
                decision="steered",
                expected_payload_sha256=p1.payload_sha256,
                caller_role="owner",
                member_id=mem_id,
                device_id=dev_id,
                signed_envelope_json='{"decision":"steered"}',
                signature_ed25519="sig_test_b64u",
                resolution_note="Keep scope lean",
                clock=clock,
            )
            assert steered.status == "steered"
            precedents = list_recent_taste_precedents(tx, limit=5)
            assert len(precedents.items) == 1
            assert precedents.coverage_complete is True

            # Bounded expiry marks overdue proposal and reports honest coverage.
            clock.advance(timedelta(seconds=90))
            exp = mark_expired_proposals(tx, clock=clock, limit=1)
            assert len(exp.items) == 1
            assert exp.items[0].proposal_id == p3.proposal_id
            assert exp.coverage_complete is True

            # Cancel remaining pending proposal for task.
            assert cancel_pending_proposals_for_task(tx, task_id=tsk_id, clock=clock) == 1
            assert p2.status == "pending"

            # Truncated PEM blocks must scrub BEFORE JSON serialization so json_valid holds.
            pem_header = f"{'-' * 5}BEGIN PRIVATE KEY{'-' * 5}"
            pem_ev = append_audit_event(
                tx,
                actor_type="agent",
                actor_id=agt_id,
                event_name="pem.test",
                outcome="succeeded",
                trace_id="trc_pem",
                clock=clock,
                details={
                    "raw": f"{pem_header}\nabc123truncated",
                    "headers": {"Authorization": "token opaquecredential123456"},
                },
            )
            assert "BEGIN PRIVATE KEY" not in pem_ev.details_json
            assert "opaquecredential123456" not in pem_ev.details_json

            # Scope-specific minimum idempotency TTLs reject short/nonpositive values.
            for bad_scope, bad_ttl in (("auth_nonce", 60), ("api", 300), ("spend", 0)):
                with pytest.raises(ValidationError):
                    insert_idempotency_key_once(
                        tx,
                        scope_kind=bad_scope,
                        dedupe_key=f"bad-{bad_scope}",
                        ttl_seconds=bad_ttl,
                        clock=clock,
                    )
            pem_prop = create_proposal(
                tx,
                task_id=tsk_id,
                session_id=ses_id,
                stop_kind="irreversible_external",
                action_kind="external_action",
                required_role="owner",
                summary="Short quote with truncated key",
                proposed_action={"payload": f"{pem_header}\nxyz789"},
                clock=clock,
                ttl_seconds=10,
            )
            assert "BEGIN PRIVATE KEY" not in pem_prop.proposed_action_json
            assert pem_prop.expires_at == format_utc(clock.now_utc() + timedelta(seconds=10))

            with pytest.raises(ValidationError):
                create_proposal(
                    tx,
                    task_id=tsk_id,
                    session_id=ses_id,
                    stop_kind="irreversible_external",
                    action_kind="external_action",
                    required_role="owner",
                    summary="Invalid TTL",
                    proposed_action={},
                    clock=clock,
                    ttl_seconds=0,
                )

            # Financial proposal with invalid/missing amount fails closed via typed boundary codec.
            bad_fin = create_proposal(
                tx,
                task_id=tsk_id,
                session_id=ses_id,
                stop_kind="financial_threshold",
                action_kind="external_action",
                required_role="owner",
                summary="Financial without amount",
                proposed_action={"action_risk": "financial", "amount_micros": True},
                clock=clock,
                ttl_seconds=60,
            )
            with pytest.raises(ValidationError):
                transition_proposal_human_decision(
                    tx,
                    proposal_id=bad_fin.proposal_id,
                    decision="approved",
                    expected_payload_sha256=bad_fin.payload_sha256,
                    caller_role="owner",
                    member_id=mem_id,
                    device_id=dev_id,
                    signed_envelope_json='{"decision":"approved"}',
                    signature_ed25519="sig_test_b64u",
                    resolution_note=None,
                    clock=clock,
                )
            # Zero-valued financial action IS explicitly approvable (only None or <0 rejected).
            zero_fin = create_proposal(
                tx,
                task_id=tsk_id,
                session_id=ses_id,
                stop_kind="financial_threshold",
                action_kind="external_action",
                required_role="owner",
                summary="Zero-dollar quote",
                proposed_action={"action_risk": "financial", "amount_micros": 0},
                clock=clock,
                ttl_seconds=60,
            )
            approved_zero = transition_proposal_human_decision(
                tx,
                proposal_id=zero_fin.proposal_id,
                decision="approved",
                expected_payload_sha256=zero_fin.payload_sha256,
                caller_role="owner",
                member_id=mem_id,
                device_id=dev_id,
                signed_envelope_json='{"decision":"approved"}',
                signature_ed25519="sig_test_b64u",
                resolution_note=None,
                clock=clock,
            )
            assert approved_zero.status == "approved"

            # Injected ID generator, canonical UTF-8 payload hash, and expired reconcile guard.
            det_ev = append_audit_event(
                tx,
                actor_type="member",
                actor_id=mem_id,
                event_name="det.test",
                outcome="succeeded",
                trace_id="trc_det",
                clock=clock,
                id_generator=lambda _k: "aud_fixed_001",
            )
            assert det_ev.audit_id == "aud_fixed_001"
            utf8_prop = create_proposal(
                tx,
                task_id=tsk_id,
                session_id=ses_id,
                stop_kind="unresolvable_deadlock",
                action_kind="deadlock_reconcile",
                required_role="owner",
                summary="Reconcile café",
                proposed_action={"target": "café"},
                clock=clock,
                ttl_seconds=10,
                id_generator=lambda _k: "prp_fixed_001",
            )
            assert utf8_prop.proposal_id == "prp_fixed_001"
            assert utf8_prop.payload_sha256 == canonical_json_sha256({"target": "café"})
            clock.advance(timedelta(seconds=15))
            with pytest.raises(ConflictError) as exp_rec:
                transition_proposal_reconciled(
                    tx,
                    proposal_id=utf8_prop.proposal_id,
                    member_id=mem_id,
                    device_id=dev_id,
                    signed_envelope_json='{"decision":"reconciled"}',
                    signature_ed25519="sig_test_b64u",
                    resolution_note=None,
                    clock=clock,
                )
            assert exp_rec.value.code == "proposal_expired"
    finally:
        db.close()
