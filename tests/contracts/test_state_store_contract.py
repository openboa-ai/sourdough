"""Backend-agnostic Port 3 StateStore Contract Test Suite covering all 19 Core OS tables."""

from __future__ import annotations

import pathlib
import sqlite3
from collections.abc import Iterator

import pytest
import sqlalchemy as sa

from sourdough.foundation.contracts.state_models import (
    AgentRecord,
    AuditLogRecord,
    ConnectorOutboxRecord,
    ConnectorRecord,
    InboxItemRecord,
    LedgerAccountRecord,
    LedgerEntryRecord,
    LedgerTransactionRecord,
    PolicyBindingRecord,
    PolicyRecord,
    PolicyStatementRecord,
    ShiftRecord,
    TimerRecord,
    UsageRecord,
    WorkEntryRecord,
    WorkItemRecord,
    WorkRelationRecord,
)
from sourdough.foundation.errors import (
    DomainRefused,
    PreconditionFailedError,
    StorageError,
    ValidationFailedError,
    VersionConflictError,
)
from sourdough.foundation.storage import CORE_METADATA, SqlStateStore


@pytest.fixture()
def state_store(tmp_path: pathlib.Path) -> Iterator[SqlStateStore]:
    store = SqlStateStore.from_data_dir(tmp_path / "instance-a")
    try:
        yield store
    finally:
        store.close()


def _seed_agent(store: SqlStateStore, agent_id: str = "ceo") -> None:
    with store.begin_write() as uow:
        uow.agents.insert(
            AgentRecord(
                agent_id=agent_id,
                name=agent_id.upper(),
                agent_dir=f"agents/{agent_id}",
                mission="Deliver charter",
                adapter="acp",
                provider="openai_codex",
                execution_profile_ref="default",
                fencing_token=1,
                status="active",
                created_at_ns=100,
            )
        )
        uow.commit()


def test_schema_has_exact_19_core_tables_and_enforces_writer_lease(
    tmp_path: pathlib.Path,
) -> None:
    assert len(CORE_METADATA.tables) == 22
    assert "artifacts" in CORE_METADATA.tables
    assert "approval_requests" in CORE_METADATA.tables
    assert "operational_signals" in CORE_METADATA.tables
    data_a = tmp_path / "inst-a"
    data_b = tmp_path / "inst-b"
    store_a = SqlStateStore.from_data_dir(data_a)
    try:
        # Second writer on same data dir fails closed via flock.
        with pytest.raises(DomainRefused, match="WriterLease"):
            SqlStateStore.from_data_dir(data_a)
        # Disjoint instance B succeeds independently.
        store_b = SqlStateStore.from_data_dir(data_b)
        store_b.close()
    finally:
        store_a.close()


def test_agents_policies_and_append_only_audit(state_store: SqlStateStore) -> None:
    _seed_agent(state_store, "ceo")
    with state_store.begin_write() as uow:
        assert not hasattr(uow.audit, "update")
        assert not hasattr(uow.audit, "delete")
        pol = uow.policies.upsert_policy(
            PolicyRecord("pol-1", "exec", "Exec policy", 1, "board:owner", 10, 10),
            [PolicyStatementRecord("st-1", "pol-1", "allow", "work.*")],
        )
        assert pol.version == 1
        with pytest.raises(VersionConflictError):
            uow.policies.upsert_policy(pol, [], expected_version=99)

        uow.policies.bind_policy(
            PolicyBindingRecord("b-1", "agent:ceo", "pol-1", "grant", "*", "board:owner", 10)
        )
        uow.policies.bind_policy(
            PolicyBindingRecord(
                "b-exp",
                "agent:ceo",
                "pol-1",
                "grant",
                "*",
                "board:owner",
                10,
                expires_at_ns=50,
            )
        )
        active = uow.policies.list_active_bindings("agent:ceo", now_ns=100)
        assert [b.binding_id for b in active] == ["b-1"]

        uow.audit.append(
            AuditLogRecord(
                "aud-1",
                100,
                "board:owner",
                "policy.upsert",
                "policy:pol-1",
                "allowed",
                "",
                "t1",
                "{}",
            )
        )
        uow.commit()

    with state_store.begin_read() as ro:
        assert len(ro.audit.list_entries(trace_id="t1")) == 1


def test_scheduler_inbox_batching_single_running_and_reclaim(state_store: SqlStateStore) -> None:
    _seed_agent(state_store, "ceo")
    with state_store.begin_write() as uow:
        item1 = InboxItemRecord(
            "i-1", "ceo", "ev-1", "message.posted", "{}", 1, "queued", 0, 100, 100, 100
        )
        item2 = InboxItemRecord(
            "i-2", "ceo", "ev-2", "work.assigned", "{}", 0, "queued", 0, 100, 101, 101
        )
        assert uow.scheduler.enqueue_inbox_idempotent(item1) is True
        assert uow.scheduler.enqueue_inbox_idempotent(item1) is False
        assert uow.scheduler.enqueue_inbox_idempotent(item2) is True

        token, batch = uow.scheduler.claim_next_batch(
            "ceo", shift_id="sh-1", now_ns=200, lease_expires_at_ns=500, max_batch_size=10
        )
        assert token == 2
        assert [b.item_id for b in batch] == ["i-2", "i-1"]
        assert batch[0].state == "running"
        assert batch[1].state == "batched"

        # Second claim while shift is active returns empty (single-active-shift lock).
        token2, batch2 = uow.scheduler.claim_next_batch(
            "ceo", shift_id="sh-2", now_ns=200, lease_expires_at_ns=500, max_batch_size=10
        )
        assert token2 == 0
        assert batch2 == ()

        uow.scheduler.insert_shift(ShiftRecord("sh-1", "ceo", token, "{}", "running", 200))
        reclaimed = uow.scheduler.reclaim_expired_shifts(now_ns=600)
        assert reclaimed == ["sh-1"]
        uow.commit()


def test_collab_entries_single_level_replies_cas_relations_and_shift_stats(
    state_store: SqlStateStore,
) -> None:
    _seed_agent(state_store, "ceo")
    with state_store.begin_write() as uow:
        w1 = uow.collab.create_work_item(
            WorkItemRecord(
                work_id="W-1",
                title="Task 1",
                description="",
                priority=2,
                status="open",
                created_by="board:owner",
                links_json="[]",
                version=1,
                created_at_ns=10,
                updated_at_ns=10,
            )
        )
        w2 = uow.collab.create_work_item(
            WorkItemRecord(
                work_id="W-2",
                title="Task 2",
                description="",
                priority=2,
                status="open",
                created_by="board:owner",
                links_json="[]",
                version=1,
                created_at_ns=11,
                updated_at_ns=11,
            )
        )
        # Idempotent work_entries + single-level reply cap.
        e1, dup1 = uow.collab.add_work_entry(
            WorkEntryRecord(
                entry_id=0,
                work_id="W-1",
                author_id="board:owner",
                kind="comment",
                body="Hello",
                created_at_ns=20,
                idempotency_key="k1",
            )
        )
        e1_dup, dup2 = uow.collab.add_work_entry(
            WorkEntryRecord(
                entry_id=0,
                work_id="W-1",
                author_id="board:owner",
                kind="comment",
                body="Hello",
                created_at_ns=21,
                idempotency_key="k1",
            )
        )
        assert dup1 is False and dup2 is True
        assert e1.entry_id == e1_dup.entry_id

        reply, _ = uow.collab.add_work_entry(
            WorkEntryRecord(
                entry_id=0,
                work_id="W-1",
                author_id="agent:ceo",
                kind="comment",
                body="Reply",
                reply_to_entry_id=e1.entry_id,
                created_at_ns=22,
            )
        )
        with pytest.raises(ValidationFailedError, match="single-level"):
            uow.collab.add_work_entry(
                WorkEntryRecord(
                    entry_id=0,
                    work_id="W-1",
                    author_id="agent:ceo",
                    kind="comment",
                    body="Sub-reply",
                    reply_to_entry_id=reply.entry_id,
                    created_at_ns=23,
                )
            )

        # Acyclic directed work_relations for blocks & follows_up.
        uow.collab.add_relation(WorkRelationRecord("W-1", "W-2", "blocks", "board:owner", 25))
        with pytest.raises(PreconditionFailedError, match="cycle"):
            uow.collab.add_relation(WorkRelationRecord("W-2", "W-1", "blocks", "board:owner", 26))
        uow.collab.add_relation(WorkRelationRecord("W-2", "W-1", "follows_up", "board:owner", 27))
        with pytest.raises(PreconditionFailedError, match="cycle"):
            uow.collab.add_relation(
                WorkRelationRecord("W-1", "W-2", "follows_up", "board:owner", 28)
            )

        # CAS version check.
        updated = uow.collab.update_work_item_cas(
            WorkItemRecord(
                work_id="W-1",
                title="Task 1",
                description="",
                priority=2,
                status="in_progress",
                created_by="board:owner",
                links_json="[]",
                version=1,
                created_at_ns=10,
                updated_at_ns=30,
            ),
            expected_version=1,
        )
        assert updated.version == 2
        with pytest.raises(VersionConflictError):
            uow.collab.update_work_item_cas(w1, expected_version=1)
        assert w2.work_id == "W-2"

        # Shift work_id attribution & execution_stats rollup.
        uow.scheduler.insert_shift(
            ShiftRecord(
                "sh-w1",
                "ceo",
                1,
                "{}",
                "succeeded",
                100,
                finished_at_ns=200,
                work_id="W-1",
                session_scope="work:W-1",
            )
        )
        uow.ledger.record_usage(
            UsageRecord(
                "u-w1",
                200,
                "ceo",
                "sh-w1",
                "openai_codex",
                "gpt-6-luna",
                "api_usage",
                2,
                1000,
                250,
                cached_tokens=400,
                cost_minor=1500,
            )
        )
        stats = uow.collab.get_work_execution_stats("W-1")
        assert stats.shift_count == 1
        assert stats.total_input_tokens == 1000
        assert stats.total_cached_tokens == 400
        assert stats.total_output_tokens == 250
        assert stats.total_api_cost_minor == 1500
        assert stats.last_shift_id == "sh-w1"
        uow.commit()


def test_connectors_outbox_request_hash_and_ledger_conservation(state_store: SqlStateStore) -> None:
    _seed_agent(state_store, "finance")
    with state_store.begin_write() as uow:
        uow.connectors.upsert_connector(
            ConnectorRecord(
                connector_id="c-1",
                name="billing",
                adapter_type="http_webhook",
                ledger_authority="simulated",
                config_json="{}",
                auth_kind="none",
                inbound_mode="none",
                call_policy_json="{}",
                status="active",
                created_at_ns=1,
                updated_at_ns=1,
            )
        )
        ob = uow.connectors.prepare_outbox(
            ConnectorOutboxRecord(
                "ob-1",
                "idem-1",
                "hash-a",
                "c-1",
                "charge",
                "agent:finance",
                "pending",
                0,
                "{}",
                1,
                1,
            )
        )
        assert uow.connectors.prepare_outbox(ob).outbox_id == "ob-1"
        with pytest.raises(PreconditionFailedError, match="idempotency_key_conflict"):
            uow.connectors.prepare_outbox(
                ConnectorOutboxRecord(
                    "ob-2",
                    "idem-1",
                    "hash-b",
                    "c-1",
                    "charge",
                    "agent:finance",
                    "pending",
                    0,
                    "{}",
                    2,
                    2,
                )
            )
        with pytest.raises(PreconditionFailedError, match="unreconciled"):
            uow.connectors.delete_connector("billing")
        uow.connectors.update_outbox_state("ob-1", state="outcome_unknown", updated_at_ns=5)

        uow.ledger.create_account(
            LedgerAccountRecord(
                "a-cash", "asset:cash:operating", "Cash", "asset", "USD", 6, "active", 1
            )
        )
        uow.ledger.create_account(
            LedgerAccountRecord(
                "a-rev", "revenue:operations", "Rev", "revenue", "USD", 6, "active", 1
            )
        )
        # Unbalanced fails closed.
        with pytest.raises(ValidationFailedError, match="Unbalanced"):
            uow.ledger.post_transaction(
                LedgerTransactionRecord(
                    "tx-bad",
                    "txk-bad",
                    "posted",
                    "bad",
                    "agent:finance",
                    "",
                    "{}",
                    1,
                    posted_at_ns=1,
                ),
                [
                    LedgerEntryRecord("e1", "tx-bad", "a-cash", "debit", 100, "USD"),
                    LedgerEntryRecord("e2", "tx-bad", "a-rev", "credit", 50, "USD"),
                ],
            )
        # Balanced pending tx linked to outcome_unknown outbox cannot be voided.
        uow.ledger.post_transaction(
            LedgerTransactionRecord(
                "tx-1", "txk-1", "pending", "hold", "agent:finance", "", "{}", 1, outbox_id="ob-1"
            ),
            [
                LedgerEntryRecord("e3", "tx-1", "a-cash", "debit", 1_000_000, "USD"),
                LedgerEntryRecord("e4", "tx-1", "a-rev", "credit", 1_000_000, "USD"),
            ],
        )
        with pytest.raises(PreconditionFailedError, match="outcome_unknown"):
            uow.ledger.transition_pending_transaction("tx-1", new_status="voided", at_ns=10)

        uow.ledger.transition_pending_transaction("tx-1", new_status="posted", at_ns=11)
        balances = {b.code: b for b in uow.ledger.compute_balances()}
        assert balances["asset:cash:operating"].posted_debit_minor == 1_000_000
        assert balances["revenue:operations"].posted_credit_minor == 1_000_000

        uow.scheduler.insert_shift(
            ShiftRecord("sh-fin", "finance", 1, "{}", "succeeded", 1, finished_at_ns=2)
        )
        usage = UsageRecord(
            "u-1", 2, "finance", "sh-fin", "openai_codex", "gpt-6-luna", "subscription", 1, 100, 50
        )
        assert uow.ledger.record_usage(usage) is True
        assert uow.ledger.record_usage(usage) is False

        # SchedulerStore.get_timer O(1) lookup contract (REQ-CW2-02).
        tmr = TimerRecord(
            timer_id="tmr-lookup-1",
            agent_id="finance",
            kind="once",
            label="check",
            due_at_ns=500,
            timezone="UTC",
            payload_json="{}",
            status="active",
            fire_count=0,
            created_by="board:owner",
            created_at_ns=10,
            updated_at_ns=10,
        )
        uow.scheduler.upsert_timer(tmr)
        fetched_tmr = uow.scheduler.get_timer("tmr-lookup-1")
        assert fetched_tmr is not None and fetched_tmr.agent_id == "finance"
        assert uow.scheduler.get_timer("tmr-missing") is None
        uow.commit()

    # Read-only connection blocks writes and translates backend OperationalError to StorageError.
    with state_store.begin_read() as ro, pytest.raises(StorageError) as ro_exc:
        ro.agents.insert(
            AgentRecord(
                "ro-fail", "RO", "agents/ro", "", "acp", "openai_codex", "default", 1, "active", 1
            )
        )
    assert isinstance(ro_exc.value.__cause__, (sqlite3.OperationalError, sa.exc.OperationalError))
