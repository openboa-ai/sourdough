"""LedgerService implementing UsageSink, billing_mode separation & settlement posting."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Mapping
from typing import Any

from pydantic import ValidationError

from sourdough.company.ledger.settlement import (
    FinancialSettledEvent,
    deterministic_external_idempotency_key,
)
from sourdough.foundation.config import RuntimeConfig
from sourdough.foundation.contracts.proxy import UsageRecordInput
from sourdough.foundation.contracts.state import StateStore
from sourdough.foundation.contracts.state_models import (
    LedgerEntryRecord,
    LedgerTransactionRecord,
    UsageRecord,
)
from sourdough.foundation.contracts.types import Clock, IdGenerator, SystemClock, UuidIdGenerator
from sourdough.foundation.errors import PreconditionFailedError, ValidationFailedError


def compute_api_cost_minor(
    usage: UsageRecordInput, config: RuntimeConfig
) -> tuple[int | None, str | None, int | None]:
    """Compute integer minor-unit cost ONLY for billing_mode='api_usage' (REQ-FIN-03)."""
    if usage.billing_mode == "subscription":
        return None, None, None
    card = config.llm.rate_cards.get(usage.model) or config.llm.rate_cards.get(
        f"{usage.provider}/{usage.model}"
    )
    if card is None:
        return 0, "USD", 6
    cost = (
        usage.input_tokens * card.input_per_1m_minor
        + usage.output_tokens * card.output_per_1m_minor
        + usage.cached_tokens * card.cached_per_1m_minor
    ) // 1_000_000
    return max(0, cost), card.currency, card.minor_exponent


class LedgerService:
    """Corporate General Ledger domain service & shift UsageSink (strictly pure-clock)."""

    def __init__(
        self,
        *,
        state: StateStore,
        config_provider: Callable[[], RuntimeConfig],
        clock: Clock | None = None,
        ids: IdGenerator | None = None,
    ) -> None:
        self._state = state
        self._config_provider = config_provider
        self._clock: Clock = clock or SystemClock()
        self._ids: IdGenerator = ids or UuidIdGenerator()

    def record_shift_usage(self, usage: UsageRecordInput) -> None:
        """Record usage_records idempotently; auto-post ONLY billing_mode='api_usage' costs."""
        cfg = self._config_provider()
        now_ns = self._clock.now_ns()
        cost_minor, currency, minor_exp = compute_api_cost_minor(usage, cfg)
        rec = UsageRecord(
            usage_id=self._ids.new_id("usg"),
            recorded_at_ns=now_ns,
            agent_id=usage.agent_id,
            shift_id=usage.shift_id,
            provider=usage.provider,
            model=usage.model,
            billing_mode=usage.billing_mode,
            request_count=usage.request_count,
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            cached_tokens=usage.cached_tokens,
            peak_context_tokens=usage.peak_context_tokens,
            reasoning_tokens=usage.reasoning_tokens,
            cost_minor=cost_minor,
            currency=currency,
            minor_exponent=minor_exp,
        )
        with self._state.begin_write() as uow:
            inserted = uow.ledger.record_usage(rec)
            if inserted and usage.billing_mode == "api_usage" and cost_minor and cost_minor > 0:
                exp_acct = uow.ledger.get_account_by_code("expense:ai:api_usage")
                ap_acct = uow.ledger.get_account_by_code("liability:accounts_payable")
                if exp_acct is not None and ap_acct is not None:
                    tx_id = self._ids.new_id("tx")
                    ccy = currency or exp_acct.currency
                    uow.ledger.post_transaction(
                        LedgerTransactionRecord(
                            tx_id=tx_id,
                            idempotency_key=f"usage:{usage.shift_id}:{usage.provider}:{usage.model}",
                            status="posted",
                            description=f"AI API usage ({usage.provider}/{usage.model})",
                            actor_id="system",
                            source_ref=f"shift:{usage.shift_id}",
                            metadata_json="{}",
                            created_at_ns=now_ns,
                            shift_id=usage.shift_id,
                            posted_at_ns=now_ns,
                        ),
                        [
                            LedgerEntryRecord(
                                self._ids.new_id("ent"),
                                tx_id,
                                exp_acct.account_id,
                                "debit",
                                cost_minor,
                                ccy,
                            ),
                            LedgerEntryRecord(
                                self._ids.new_id("ent"),
                                tx_id,
                                ap_acct.account_id,
                                "credit",
                                cost_minor,
                                ccy,
                            ),
                        ],
                    )
            uow.commit()

    def post_external_settlement(
        self,
        connector_name: str,
        raw_payload: Mapping[str, Any],
        *,
        actor_id: str,
        shift_id: str | None = None,
    ) -> LedgerTransactionRecord:
        """Validate connector.<name>.financial.settled & post balanced double-entry (ADR-27)."""
        try:
            event = FinancialSettledEvent.model_validate(dict(raw_payload))
        except ValidationError as exc:
            raise ValidationFailedError(f"Invalid external settlement payload: {exc}") from exc
        idem_key = deterministic_external_idempotency_key(connector_name, event.external_ref)
        now_ns = self._clock.now_ns()

        acct_map = {
            "revenue": ("asset:cash:operating", "revenue:operations"),
            "fee": ("expense:external:fees", "asset:cash:operating"),
            "refund": ("revenue:operations", "asset:cash:operating"),
            "transfer": ("asset:cash:operating", "equity:capital"),
        }
        debit_code, credit_code = acct_map[event.kind]

        with self._state.begin_write() as uow:
            d_acct = uow.ledger.get_account_by_code(debit_code)
            c_acct = uow.ledger.get_account_by_code(credit_code)
            if d_acct is None or c_acct is None:
                raise PreconditionFailedError(
                    f"Required starter accounts '{debit_code}' and '{credit_code}' missing."
                )
            tx_id = self._ids.new_id("tx")
            saved = uow.ledger.post_transaction(
                LedgerTransactionRecord(
                    tx_id=tx_id,
                    idempotency_key=idem_key,
                    status="posted",
                    description=event.summary or f"{connector_name} {event.kind}",
                    actor_id=actor_id,
                    source_ref=f"{connector_name}:{event.external_ref}",
                    metadata_json="{}",
                    created_at_ns=now_ns,
                    shift_id=shift_id,
                    posted_at_ns=now_ns,
                ),
                [
                    LedgerEntryRecord(
                        self._ids.new_id("ent"),
                        tx_id,
                        d_acct.account_id,
                        "debit",
                        event.amount_minor,
                        event.currency,
                    ),
                    LedgerEntryRecord(
                        self._ids.new_id("ent"),
                        tx_id,
                        c_acct.account_id,
                        "credit",
                        event.amount_minor,
                        event.currency,
                    ),
                ],
            )
            uow.commit()
            return saved

    def verify_conservation(self) -> dict[str, tuple[int, int]]:
        """Assert per-currency posted & pending debit == credit conservation."""
        totals: dict[str, list[int]] = defaultdict(lambda: [0, 0, 0, 0])
        with self._state.begin_read() as ro:
            for b in ro.ledger.compute_balances():
                totals[b.currency][0] += b.posted_debit_minor
                totals[b.currency][1] += b.posted_credit_minor
                totals[b.currency][2] += b.pending_debit_minor
                totals[b.currency][3] += b.pending_credit_minor
        summary: dict[str, tuple[int, int]] = {}
        for ccy, (pd, pc, pend_d, pend_c) in totals.items():
            if pd != pc or pend_d != pend_c:
                raise PreconditionFailedError(
                    f"Ledger conservation violated for {ccy}: "
                    f"posted=({pd},{pc}) pending=({pend_d},{pend_c})"
                )
            summary[ccy] = (pd, pc)
        return summary
