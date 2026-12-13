"""Unit tests for `sourdough.runtime.runner_convergence` crash-safe `start == recover`."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest

from sourdough.adapters.git_dulwich import DulwichGitProvider
from sourdough.company.lifecycle_sink import SqlCompanyLifecycleSink
from sourdough.company.merge_gate import MergeGateService
from sourdough.company.task_publication import require_settled_publication
from sourdough.company.task_steer import steer_task
from sourdough.company.triggers import create_trigger, get_trigger
from sourdough.company.use_cases import resolve_proposal_use_case
from sourdough.foundation.clock import FixedClock, format_utc
from sourdough.foundation.config import RuntimeConfig
from sourdough.foundation.errors import ConflictError
from sourdough.foundation.ids import new_id
from sourdough.foundation.ports import FileChange, SandboxSpec, ToolContext
from sourdough.foundation.types import AgentPolicy, CancellationToken, CompanyPolicy, sha256_hex
from sourdough.platform.db.runtime import CompanyDatabase
from sourdough.platform.sovereignty import get_member, insert_company_bootstrap, list_devices
from sourdough.runtime.context import assemble_session_messages
from sourdough.runtime.continuity_store import record_task_publication_settling
from sourdough.runtime.runner_convergence import converge_interrupted_tool_calls
from sourdough.runtime.sessions import (
    append_session_event,
    claim_next_runnable_session,
    create_session,
    get_session,
    list_all_session_events,
)
from sourdough.security.auth import AuthenticatedCaller
from sourdough.security.gateway import (
    create_connector,
    derive_external_idempotency_key,
    get_external_action,
    register_external_action,
)
from sourdough.security.proposals import (
    create_proposal,
    get_proposal,
    transition_proposal_human_decision,
)
from tests.fakes.sandbox import InProcessSandboxProvider

if TYPE_CHECKING:
    from pathlib import Path

    from sourdough.foundation.types import JsonObject
    from sourdough.runtime.runner_helpers import SessionYield


def _setup_env(
    tmp_path: Path,
) -> tuple[CompanyDatabase, DulwichGitProvider, FixedClock, str, str, str, str, str, str]:
    cid = new_id("company")
    agt_id = new_id("agent")
    tsk_id = new_id("task")
    clock = FixedClock(datetime(2026, 6, 1, 10, 0, tzinfo=UTC))
    now_iso = format_utc(clock.now_utc())
    db = CompanyDatabase(tmp_path / "companies" / cid)
    git = DulwichGitProvider(tmp_path / "git")
    main0 = git.init_company_repo(cid)
    assert main0 is not None
    git.create_branch(cid, "task/t1", main0)
    with db.write_tx() as tx:
        _comp, owner_member, owner_device = insert_company_bootstrap(
            tx,
            company_id=cid,
            slug="acme",
            name="Acme",
            policy=CompanyPolicy(
                allowed_connectors=("crm",),
                allowed_hosts=("api.example.com",),
            ),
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
            "base_commit_sha, status, priority_lane, version, created_at, updated_at) "
            "VALUES (?, 'T1', 'desc', ?, 'task/t1', ?, 'running', 2, 1, ?, ?);",
            (tsk_id, agt_id, main0, now_iso, now_iso),
        )
        create_session(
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
        return (
            db,
            git,
            clock,
            cid,
            agt_id,
            tsk_id,
            claimed.session_id,
            owner_member.member_id,
            owner_device.device_id,
        )


@pytest.mark.parametrize("land", [False, True])
def test_interrupted_task_complete_only_settles_an_existing_merge(
    tmp_path: Path, land: bool
) -> None:
    """A merge is a company fact. An interrupted intention remains the agent's decision."""
    db, git, clock, cid, agt, tsk, sid, _mid, _did = _setup_env(tmp_path)
    sbx = InProcessSandboxProvider(tmp_path / "sandboxes")
    gate = MergeGateService(
        company_id=cid, db=db, git=git, sandbox=sbx, config=RuntimeConfig(), clock=clock
    )
    now_iso = format_utc(clock.now_utc())
    try:
        main0 = git.head_sha(cid, "main")
        assert main0 is not None
        git.commit_tree(
            cid,
            "task/t1",
            main0,
            (FileChange(path="shipped.txt", content=b"done\n"),),
            author_name="Worker",
            author_email="worker@local",
            message="feat: work on branch",
        )
        landed = None
        if land:
            landed = git.merge_branch(
                cid,
                "task/t1",
                main0,
                tsk,
                author_name="Worker",
                author_email="worker@local",
                message="feat: land task",
            )
        asyncio.run(sbx.create("sbx_landed", cid, sid, SandboxSpec(image="test")))
        with db.write_tx() as tx:
            trigger = create_trigger(
                tx,
                owner_agent_id=agt,
                kind="cron",
                priority_lane=3,
                clock=clock,
                spec={
                    "task_template": "learning",
                    "cron": "0 0 * * *",
                    "timezone": "UTC",
                    "watermark_at": None,
                    "consecutive_deferred_days": 2,
                    "last_seen_model_preference": "old",
                },
            )
            tx.execute(
                "UPDATE triggers SET consecutive_failures=2, coalesced_since=? WHERE trigger_id=?;",
                (now_iso, trigger.trigger_id),
            )
            ctx = {
                "launch_model_preference": "gpt-5",
                "window_end_at": now_iso,
                "harvest_complete": True,
                "harvested_watermark_at": now_iso,
            }
            tx.execute(
                "UPDATE tasks SET trigger_id=?, learning_context_json=?, priority_lane=3 "
                "WHERE task_id=?;",
                (trigger.trigger_id, json.dumps(ctx), tsk),
            )
            tx.execute(
                "UPDATE sessions SET sandbox_id = 'sbx_landed', sandbox_created_at = ? "
                "WHERE session_id = ?;",
                (now_iso, sid),
            )
            # Providers can reuse an ID in a later turn after an unrelated tool succeeded.
            append_session_event(
                tx,
                session_id=sid,
                event_type="llm_output",
                provenance="internal_workspace",
                payload={
                    "tool_calls": [
                        {"tool_call_id": "tc_done", "name": "task_query", "arguments": {}}
                    ]
                },
                clock=clock,
            )
            append_session_event(
                tx,
                session_id=sid,
                event_type="tool_result",
                provenance="internal_workspace",
                payload={"tool_call_id": "tc_done", "status": "ok"},
                clock=clock,
            )
            current = append_session_event(
                tx,
                session_id=sid,
                event_type="llm_output",
                provenance="internal_workspace",
                payload={
                    "text": "finishing",
                    "tool_calls": [
                        {"tool_call_id": "tc_done", "name": "task_complete", "arguments": {}}
                    ],
                },
                clock=clock,
                expected_lease_epoch=1,
                require_running=True,
            )

            # Only the matching receipt belongs to the commit being recovered.
            for merge_id, count in ((tsk, 1), ("another_merge", 2)):
                ev = append_session_event(
                    tx,
                    session_id=sid,
                    event_type="merge_gate_receipt",
                    provenance="internal_workspace",
                    clock=clock,
                    expected_lease_epoch=1,
                    require_running=True,
                    payload={
                        "merge_id": merge_id,
                        "tool_call_id": "tc_done",
                        "receipt": {
                            "checks_executed": count,
                            "checks_passed": count,
                            "coverage_complete": True,
                        },
                    },
                )
                if merge_id == tsk:
                    record_task_publication_settling(
                        tx,
                        task_id=tsk,
                        session_id=sid,
                        tool_call_id="tc_done",
                        receipt_event_seq=ev.event_seq,
                        submitted_title="Merge",
                        submitted_description="",
                        submitted_priority_lane=2,
                        clock=clock,
                    )

        # Legacy receipts omit the call ID. Only a result from this turn can
        # release the dependency set, even when a provider reuses a call ID.
        with db.read_conn() as ro, pytest.raises(ConflictError) as pending:
            require_settled_publication(ro, tsk)
        assert pending.value.code == "merge_in_progress"
        yielded = asyncio.run(
            converge_interrupted_tool_calls(
                db,
                recover_task_completion=gate.recover_task_completion,
                git=git,
                company_id=cid,
                session_id=sid,
                lease_epoch=1,
                trace_id="trc_merge",
                cancel_token=CancellationToken(),
                config=RuntimeConfig(),
                clock=clock,
                company_sink=SqlCompanyLifecycleSink(),
                sandbox=sbx,
            )
        )
        if not land:
            assert yielded is None
            assert git.head_sha(cid, "main") == main0
            assert git.head_sha(cid, "task/t1") is not None
            assert not sbx.destroyed_ids
            with db.read_conn() as ro:
                assert get_session(ro, sid).status == "running"
                assert get_trigger(ro, trigger.trigger_id).consecutive_failures == 2
                events = list_all_session_events(ro, session_id=sid)
                assert json.loads(events[-1].payload_json)["status"] == "interrupted"
                require_settled_publication(ro, tsk)
            return
        assert yielded is not None
        assert yielded.kind == "completed"
        assert yielded.reason == "converged_landed_merge"
        assert sbx.destroyed_ids == ["sbx_landed"]
        with db.read_conn() as ro:
            assert get_session(ro, sid).status == "completed"
            row = ro.fetchone("SELECT status, rollback_ref FROM tasks WHERE task_id = ?;", (tsk,))
            assert row is not None
            assert row["status"] == "done"
            assert row["rollback_ref"] == landed
            updated = get_trigger(ro, trigger.trigger_id)
            assert updated.consecutive_failures == 0
            assert updated.coalesced_since is None
            assert updated.spec["watermark_at"] == now_iso
            assert updated.spec["consecutive_deferred_days"] == 0
            assert updated.spec["last_seen_model_preference"] == "gpt-5"
            receipt = ro.fetchone("SELECT merge_receipt_json FROM tasks WHERE task_id=?;", (tsk,))
            assert receipt is not None
            assert json.loads(str(receipt["merge_receipt_json"]))["checks_executed"] == 1
            session = get_session(ro, sid)
            results = [
                e
                for e in list_all_session_events(ro, session_id=sid)
                if e.event_type == "tool_result" and e.event_seq > current.event_seq
            ]
            assert len(results) == 1
            assert json.loads(results[0].payload_json)["result"]["commit_sha"] == landed
        assert asyncio.run(gate.recover_task_completion(session, "tc_done", "trc_replay"))
        with db.read_conn() as ro:
            assert get_trigger(ro, trigger.trigger_id) == updated
            assert get_session(ro, sid).last_event_seq == session.last_event_seq
            audit = ro.fetchone(
                "SELECT COUNT(*) AS n FROM audit_log WHERE target_ref = ? "
                "AND event_name = 'task.merge.converged' AND actor_type = 'system' "
                "AND json_extract(details_json, '$.session_id') = ?;",
                (tsk, sid),
            )
            assert audit is not None
            assert audit["n"] == 1
        assert git.head_sha(cid, "main") == landed
        assert sbx.destroyed_ids == ["sbx_landed"]
    finally:
        db.close()


def test_converge_approved_held_dispatch_and_pending_repark(tmp_path: Path) -> None:
    """Dispatch once, re-park a new proposal, then honor a correction before its reclaim."""
    db, git, clock, cid, _agt, tsk, sid, mid, did = _setup_env(tmp_path)
    sbx = InProcessSandboxProvider(tmp_path / "sandboxes")
    gate = MergeGateService(
        company_id=cid, db=db, git=git, sandbox=sbx, config=RuntimeConfig(), clock=clock
    )
    dispatched: list[tuple[str, str]] = []

    async def _fake_dispatch(
        ctx: ToolContext,
        tool_name: str,
        conn_slug: str,
        arguments: JsonObject,
    ) -> JsonObject:
        _ = (ctx, arguments)
        dispatched.append((tool_name, conn_slug))
        return {"status": "confirmed", "upstream_ref": "ext_ok_1"}

    def _recover(epoch: int) -> SessionYield | None:
        return asyncio.run(
            converge_interrupted_tool_calls(
                db,
                recover_task_completion=gate.recover_task_completion,
                git=git,
                company_id=cid,
                session_id=sid,
                lease_epoch=epoch,
                trace_id="trc_pend",
                cancel_token=CancellationToken(),
                config=RuntimeConfig(),
                clock=clock,
                company_sink=SqlCompanyLifecycleSink(),
                external_dispatcher=_fake_dispatch,
                sandbox=sbx,
            )
        )

    try:
        with db.write_tx() as tx:
            conn = create_connector(
                tx,
                slug="crm",
                kind="http",
                config={
                    "base_url": "https://api.example.com",
                    "endpoints": [
                        {"method": "POST", "path": "/v1/notes", "action_risk": "external_write"}
                    ],
                },
                clock=clock,
            )
            ev = append_session_event(
                tx,
                session_id=sid,
                event_type="llm_output",
                provenance="internal_workspace",
                payload={
                    "text": "post note",
                    "tool_calls": [
                        {
                            "tool_call_id": "tc_ext_1",
                            "name": "connector_http_request",
                            "arguments": {
                                "connector": "crm",
                                "method": "POST",
                                "path": "/v1/notes",
                            },
                        },
                        {
                            "tool_call_id": "tc_tail",
                            "name": "workspace_read",
                            "arguments": {"path": "README.md"},
                        },
                    ],
                },
                clock=clock,
                expected_lease_epoch=1,
                require_running=True,
            )
            ea, _ = register_external_action(
                tx,
                session_id=sid,
                connector_id=conn.connector_id,
                lease_epoch=1,
                action_risk="external_write",
                idempotency_key=derive_external_idempotency_key(
                    company_id=cid,
                    session_id=sid,
                    llm_output_event_seq=ev.event_seq,
                    tool_call_id="tc_ext_1",
                ),
                request_payload={"tool_call_id": "tc_ext_1"},
                status="held",
                clock=clock,
            )
            prop = create_proposal(
                tx,
                task_id=tsk,
                session_id=sid,
                stop_kind="irreversible_external",
                action_kind="external_action",
                required_role="operator",
                summary="Send CRM note",
                proposed_action={"tool_call_id": "tc_ext_1"},
                payload_sha256_override=ea.request_sha256,
                clock=clock,
            )
            tx.execute(
                "UPDATE external_actions SET proposal_id = ? WHERE external_action_id = ?;",
                (prop.proposal_id, ea.external_action_id),
            )
            transition_proposal_human_decision(
                tx,
                proposal_id=prop.proposal_id,
                decision="approved",
                expected_payload_sha256=prop.payload_sha256,
                caller_role="owner",
                member_id=mid,
                device_id=did,
                signed_envelope_json='{"decision":"approved"}',
                signature_ed25519="sig-ed25519",
                resolution_note="Approved CRM note",
                clock=clock,
            )

        yielded = asyncio.run(
            converge_interrupted_tool_calls(
                db,
                recover_task_completion=gate.recover_task_completion,
                git=git,
                company_id=cid,
                session_id=sid,
                lease_epoch=1,
                trace_id="trc_ext",
                cancel_token=CancellationToken(),
                config=RuntimeConfig(),
                clock=clock,
                company_sink=SqlCompanyLifecycleSink(),
                external_dispatcher=_fake_dispatch,
                sandbox=sbx,
            )
        )
        assert yielded is None
        assert dispatched == [("connector_http_request", "crm")]
        with db.read_conn() as ro:
            assert get_external_action(ro, ea.external_action_id).status == "confirmed"
            evs = list_all_session_events(ro, session_id=sid)
            assert len(evs) == 3
            assert '"status":"confirmed"' in evs[1].payload_json
            assert '"status":"interrupted"' in evs[2].payload_json

        # Second scenario: pending held proposal cleanly re-parks session & defers trailing call.
        now_iso = format_utc(clock.now_utc())
        asyncio.run(sbx.create("sbx_pending", cid, sid, SandboxSpec(image="test")))
        with db.write_tx() as tx:
            tx.execute(
                "UPDATE sessions SET sandbox_id = 'sbx_pending', sandbox_created_at = ? "
                "WHERE session_id = ?;",
                (now_iso, sid),
            )
            ev2 = append_session_event(
                tx,
                session_id=sid,
                event_type="llm_output",
                provenance="internal_workspace",
                payload={
                    "text": "second call",
                    "tool_calls": [
                        {
                            "tool_call_id": "tc_pend_1",
                            "name": "connector_http_request",
                            "arguments": {
                                "connector": "crm",
                                "method": "POST",
                                "path": "/v1/notes",
                            },
                        },
                        {
                            "tool_call_id": "tc_pend_tail",
                            "name": "workspace_read",
                            "arguments": {"path": "README.md"},
                        },
                    ],
                },
                clock=clock,
                expected_lease_epoch=1,
                require_running=True,
            )
            ea2, _ = register_external_action(
                tx,
                session_id=sid,
                connector_id=conn.connector_id,
                lease_epoch=1,
                action_risk="external_write",
                idempotency_key=derive_external_idempotency_key(
                    company_id=cid,
                    session_id=sid,
                    llm_output_event_seq=ev2.event_seq,
                    tool_call_id="tc_pend_1",
                ),
                request_payload={"tool_call_id": "tc_pend_1"},
                status="held",
                clock=clock,
            )
            prop2 = create_proposal(
                tx,
                task_id=tsk,
                session_id=sid,
                stop_kind="irreversible_external",
                action_kind="external_action",
                required_role="operator",
                summary="Pending CRM note",
                proposed_action={"tool_call_id": "tc_pend_1"},
                payload_sha256_override=ea2.request_sha256,
                clock=clock,
            )
            tx.execute(
                "UPDATE external_actions SET proposal_id = ? WHERE external_action_id = ?;",
                (prop2.proposal_id, ea2.external_action_id),
            )

        reparked = _recover(1)
        assert reparked is not None
        assert reparked.kind == "waiting_proposal"
        assert reparked.proposal_id == prop2.proposal_id
        assert sbx.destroyed_ids == ["sbx_pending"]
        with db.read_conn() as ro:
            assert get_session(ro, sid).status == "waiting_proposal"
            evs2 = list_all_session_events(ro, session_id=sid)
            assert "deferred_due_to_proposal_yield" in evs2[-1].payload_json

        # Approval requeues the session. A later instruction still belongs to the next decision.
        with db.write_tx() as tx:
            (device,) = list_devices(tx, member_id=mid).items
            resolve_proposal_use_case(
                tx,
                proposal_id=prop2.proposal_id,
                decision="approved",
                expected_payload_sha256=prop2.payload_sha256,
                caller=AuthenticatedCaller(
                    company_id=cid, member=get_member(tx, mid), device=device
                ),
                signature_ed25519="sig-ed25519",
                signed_envelope_json='{"decision":"approved"}',
                resolution_note=None,
                cancel_task=False,
                trace_id="trc_approve",
                clock=clock,
            )
        correction = "The recipient changed. Review the new address."
        with db.write_tx() as tx:
            assert get_session(tx, sid).status == "queued"
            _, target = steer_task(
                tx,
                task_id=tsk,
                message=correction,
                member_id=mid,
                device_id=did,
                trace_id="trc_update",
                clock=clock,
            )
            assert target == sid
        with db.write_tx() as tx:
            resumed = claim_next_runnable_session(
                tx,
                worker_id="worker-2",
                lease_ttl_seconds=60,
                max_concurrent_sessions=4,
                clock=clock,
            )
            assert resumed is not None
            assert resumed.session_id == sid
            assert resumed.lease_epoch > 1
        for _ in range(2):
            assert _recover(resumed.lease_epoch) is None
        assert dispatched == [("connector_http_request", "crm")]
        with db.read_conn() as ro:
            assert get_external_action(ro, ea2.external_action_id).status == "cancelled"
            assert get_proposal(ro, prop2.proposal_id).status == "approved"
            events = list_all_session_events(ro, session_id=sid)
        messages = assemble_session_messages(
            company_id=cid,
            session=resumed,
            agent_slug="worker",
            agent_role_summary="",
            events=events,
            git=git,
            connectors=(),
            recent_proposals=(),
            config=RuntimeConfig(),
            now_utc_iso=format_utc(clock.now_utc()),
        )
        (result,) = [m for m in messages if m.tool_call_id == "tc_pend_1"]
        assert json.loads(result.content)["status"] == "interrupted_by_input"
        assert sum(m.tool_call_id == "tc_pend_tail" for m in messages) == 1
        assert messages[-2].content == correction
    finally:
        db.close()
