"""Corporate General Ledger unit + Hypothesis conservation & immutability suite (REQ-FIN)."""

from __future__ import annotations

import pathlib
from typing import Literal

import pytest
from hypothesis import settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule

from sourdough.company.ledger import LedgerService
from sourdough.foundation.config import ConfigManager, RateCardConfig
from sourdough.foundation.contracts.proxy import UsageRecordInput
from sourdough.foundation.contracts.state_models import (
    AgentRecord,
    ConnectorRecord,
    LedgerAccountRecord,
    LedgerEntryRecord,
    LedgerTransactionRecord,
    ShiftRecord,
)
from sourdough.foundation.errors import ValidationFailedError
from sourdough.foundation.storage import SqlStateStore


def _seed_starter_accounts(state: SqlStateStore) -> dict[str, str]:
    accts = [
        ("asset:cash:operating", "Cash", "asset"),
        ("liability:accounts_payable", "AP", "liability"),
        ("equity:capital", "Capital", "equity"),
        ("revenue:operations", "Revenue", "revenue"),
        ("expense:ai:api_usage", "AI API Expense", "expense"),
        ("expense:external:fees", "External Fees", "expense"),
    ]
    ids: dict[str, str] = {}
    with state.begin_write() as uow:
        for i, (code, name, atype) in enumerate(accts):
            aid = f"acct-{i}"
            ids[code] = aid
            uow.ledger.create_account(
                LedgerAccountRecord(aid, code, name, atype, "USD", 6, "active", 1)  # type: ignore[arg-type]
            )
        uow.commit()
    return ids


def test_ledger_service_billing_mode_separation_and_external_settlement(
    tmp_path: pathlib.Path,
) -> None:
    cfg_mgr = ConfigManager(tmp_path / "config.json", environ={})
    snap = cfg_mgr.get()
    cfg_mgr.patch(
        {
            "llm": {
                "rate_cards": {
                    "gpt-6-luna": RateCardConfig(
                        input_per_1m_minor=1_000_000, output_per_1m_minor=2_000_000
                    ).model_dump(mode="json")
                }
            }
        },
        base_hash=snap.base_hash,
    )
    state = SqlStateStore.from_data_dir(tmp_path / "db")
    try:
        _seed_starter_accounts(state)
        with state.begin_write() as uow:
            uow.agents.insert(
                AgentRecord(
                    "ceo",
                    "CEO",
                    "agents/ceo",
                    "M",
                    "acp",
                    "openai_codex",
                    "default",
                    1,
                    "active",
                    1,
                )
            )
            uow.scheduler.insert_shift(ShiftRecord("sh-api", "ceo", 1, "{}", "running", 1))
            uow.scheduler.insert_shift(ShiftRecord("sh-sub", "ceo", 2, "{}", "running", 2))
            uow.commit()

        ledger = LedgerService(state=state, config_provider=lambda: cfg_mgr.get().config)

        # 1. billing_mode='api_usage' -> records usage + auto-posts balanced double-entry expense!
        ledger.record_shift_usage(
            UsageRecordInput(
                agent_id="ceo",
                shift_id="sh-api",
                provider="openai_codex",
                model="gpt-6-luna",
                billing_mode="api_usage",
                request_count=2,
                input_tokens=500_000,
                output_tokens=250_000,
            )
        )
        # 2. billing_mode='subscription' -> records tokens ONLY (cost_minor=None, 0 ledger txs)!
        ledger.record_shift_usage(
            UsageRecordInput(
                agent_id="ceo",
                shift_id="sh-sub",
                provider="openai_codex",
                model="gpt-6-luna",
                billing_mode="subscription",
                request_count=3,
                input_tokens=900_000,
                output_tokens=400_000,
            )
        )

        with state.begin_read() as ro:
            usages = {u.shift_id: u for u in ro.ledger.list_usage()}
            txs = ro.ledger.list_transactions()
        assert usages["sh-api"].cost_minor == 1_000_000
        assert usages["sh-sub"].cost_minor is None
        assert len(txs) == 1  # ONLY sh-api auto-posted!

        # 3. External financial.settled uses deterministic ext:<conn>:<ref> idempotency key!
        with state.begin_write() as uow:
            uow.connectors.upsert_connector(
                ConnectorRecord(
                    connector_id="conn-stripe-auth",
                    name="stripe",
                    adapter_type="http_webhook",
                    ledger_authority="authoritative",
                    config_json="{}",
                    auth_kind="none",
                    inbound_mode="webhook",
                    call_policy_json="{}",
                    status="active",
                    created_at_ns=1,
                    updated_at_ns=1,
                )
            )
            uow.commit()
        payload = {
            "idempotency_key": "ext-evt-1",
            "external_ref": "settle_001",
            "kind": "revenue",
            "currency": "USD",
            "minor_exponent": 6,
            "amount_minor": 12_500_000,
            "settled_at_ns": 100,
            "summary": "Settled payout",
        }
        tx1 = ledger.post_external_settlement("stripe", payload, actor_id="agent:finance")
        tx2 = ledger.post_external_settlement("stripe", payload, actor_id="agent:finance")
        assert tx1.tx_id == tx2.tx_id
        assert tx1.idempotency_key == "ext:stripe:settle_001"
        assert ledger.verify_conservation() == {"USD": (13_500_000, 13_500_000)}

        # 4. Invalid settlement payload raises ValidationFailedError (not raw ValidationError).
        with pytest.raises(ValidationFailedError):
            ledger.post_external_settlement("stripe", {"kind": "invalid"}, actor_id="agent:finance")
    finally:
        state.close()


class _LedgerConservationMachine(RuleBasedStateMachine):
    """Hypothesis stateful model proving double-entry conservation across arbitrary operations."""

    def __init__(self) -> None:
        super().__init__()
        self.state = SqlStateStore("sqlite:///:memory:", run_migrations=True)
        self.acct_ids = list(_seed_starter_accounts(self.state).values())
        self.tx_counter = 0
        self.posted_txs: list[str] = []
        self.pending_txs: list[str] = []

    @rule(
        debit_idx=st.integers(min_value=0, max_value=5),
        credit_idx=st.integers(min_value=0, max_value=5),
        amount=st.integers(min_value=1, max_value=10_000_000),
        pending=st.booleans(),
    )
    def post_balanced(self, debit_idx: int, credit_idx: int, amount: int, pending: bool) -> None:
        self.tx_counter += 1
        tid = f"tx-{self.tx_counter}"
        status: Literal["pending", "posted"] = "pending" if pending else "posted"
        with self.state.begin_write() as uow:
            uow.ledger.post_transaction(
                LedgerTransactionRecord(
                    tx_id=tid,
                    idempotency_key=f"ik-{tid}",
                    status=status,
                    description="model tx",
                    actor_id="agent:finance",
                    source_ref="test",
                    metadata_json="{}",
                    created_at_ns=self.tx_counter,
                    posted_at_ns=None if pending else self.tx_counter,
                ),
                [
                    LedgerEntryRecord(
                        f"e-{tid}-d", tid, self.acct_ids[debit_idx], "debit", amount, "USD"
                    ),
                    LedgerEntryRecord(
                        f"e-{tid}-c", tid, self.acct_ids[credit_idx], "credit", amount, "USD"
                    ),
                ],
            )
            uow.commit()
        if pending:
            self.pending_txs.append(tid)
        else:
            self.posted_txs.append(tid)

    @rule(finalize=st.booleans())
    def resolve_pending(self, finalize: bool) -> None:
        if not self.pending_txs:
            return
        tid = self.pending_txs.pop(0)
        with self.state.begin_write() as uow:
            uow.ledger.transition_pending_transaction(
                tid, new_status="posted" if finalize else "voided", at_ns=self.tx_counter + 1
            )
            uow.commit()
        if finalize:
            self.posted_txs.append(tid)

    @rule()
    def reverse_posted(self) -> None:
        if not self.posted_txs:
            return
        orig_id = self.posted_txs.pop(0)
        self.tx_counter += 1
        rev_id = f"tx-rev-{self.tx_counter}"
        with self.state.begin_write() as uow:
            orig_entries = uow.ledger.list_entries(orig_id)
            flipped = [
                LedgerEntryRecord(
                    f"e-{rev_id}-{i}",
                    rev_id,
                    e.account_id,
                    "credit" if e.direction == "debit" else "debit",
                    e.amount_minor,
                    e.currency,
                )
                for i, e in enumerate(orig_entries)
            ]
            uow.ledger.post_transaction(
                LedgerTransactionRecord(
                    tx_id=rev_id,
                    idempotency_key=f"ik-{rev_id}",
                    status="posted",
                    description="reversal",
                    actor_id="agent:finance",
                    source_ref=f"rev:{orig_id}",
                    metadata_json="{}",
                    created_at_ns=self.tx_counter,
                    reversal_of_tx_id=orig_id,
                    posted_at_ns=self.tx_counter,
                ),
                flipped,
            )
            uow.commit()

    @invariant()
    def per_currency_conservation_holds(self) -> None:
        with self.state.begin_read() as ro:
            balances = ro.ledger.compute_balances()
        posted_d = sum(b.posted_debit_minor for b in balances)
        posted_c = sum(b.posted_credit_minor for b in balances)
        pending_d = sum(b.pending_debit_minor for b in balances)
        pending_c = sum(b.pending_credit_minor for b in balances)
        assert posted_d == posted_c
        assert pending_d == pending_c

    def teardown(self) -> None:
        self.state.close()


_LedgerConservationMachine.TestCase.settings = settings(
    max_examples=40, stateful_step_count=20, deadline=None
)
TestLedgerConservationStateMachine = _LedgerConservationMachine.TestCase
