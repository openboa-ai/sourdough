"""LedgerService implementing UsageSink, double-entry accounting & settlement posting."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Literal, TypedDict, Unpack

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from sourdough.company.handlers.common import paginate_items
from sourdough.company.ledger.guards import assert_authoritative_connector_for_ledger
from sourdough.foundation.config import RuntimeConfig
from sourdough.foundation.contracts.proxy import UsageRecordInput
from sourdough.foundation.contracts.state import StateStore
from sourdough.foundation.contracts.state_models import (
    AccountType,
    EntryDirection,
    LedgerAccountRecord,
    LedgerEntryRecord,
    LedgerTransactionRecord,
    LedgerTxStatus,
    UsageRecord,
)
from sourdough.foundation.contracts.types import (
    Clock,
    IdGenerator,
    SystemClock,
    UuidIdGenerator,
    normalize_usd_micro,
)
from sourdough.foundation.errors import (
    NotFoundError,
    PreconditionFailedError,
    ValidationFailedError,
)
from sourdough.foundation.json_codec import JsonMapping, dump_json


class FinancialSettledEvent(BaseModel):
    """Domain-neutral settled external financial event validated before ledger posting."""

    model_config = ConfigDict(extra="forbid")
    idempotency_key: str = Field(min_length=1)
    external_ref: str = Field(min_length=1)
    kind: Literal["revenue", "fee", "transfer", "refund"]
    currency: str = Field(default="USD", min_length=3, max_length=8)
    minor_exponent: int = Field(default=6, ge=0, le=9)
    amount_minor: int = Field(gt=0)
    settled_at_ns: int = Field(ge=0)
    summary: str = Field(default="")


@dataclass(frozen=True, slots=True)
class LedgerLegInput:
    """Single debit or credit leg passed into LedgerService.post_manual_transaction."""

    account_id: str
    direction: EntryDirection
    amount_minor: int
    currency: str


class AccountBalanceRow(TypedDict):
    """Structured account balance snapshot returned by LedgerService.list_account_balances."""

    account_id: str
    code: str
    name: str
    account_type: AccountType
    currency: str
    minor_exponent: int
    posted_debit_minor: int
    posted_credit_minor: int
    pending_debit_minor: int
    pending_credit_minor: int


class TrialBalanceRow(TypedDict):
    """Single account row inside a trial balance report."""

    code: str
    name: str
    account_type: AccountType
    currency: str
    posted_debit_minor: int
    posted_credit_minor: int


class TrialBalanceReport(TypedDict):
    """Double-entry trial balance report grouped by currency."""

    kind: Literal["trial_balance"]
    rows: list[TrialBalanceRow]
    totals_by_currency: dict[str, dict[str, int]]
    balanced: bool


class IncomeStatementCurrencyRow(TypedDict):
    """Revenue, expense, and net income totals for one currency."""

    revenue_minor: int
    expense_minor: int
    net_income_minor: int


class IncomeStatementReport(TypedDict):
    """Income statement report grouped by currency."""

    kind: Literal["income_statement"]
    by_currency: dict[str, IncomeStatementCurrencyRow]


class CreateAccountOptions(TypedDict, total=False):
    """Optional currency and ownership metadata for LedgerService.create_account."""

    currency: str
    minor_exponent: int
    owner_id: str | None


@dataclass(frozen=True, slots=True)
class ManualTransactionInput:
    """Validated input for posting a manual posted/pending double-entry transaction."""

    status: Literal["posted", "pending"]
    idempotency_key: str
    description: str
    actor_id: str
    source_ref: str
    entries: Sequence[LedgerLegInput]
    metadata: JsonMapping | None = None
    shift_id: str | None = None
    outbox_id: str | None = None


def deterministic_external_idempotency_key(connector_name: str, external_ref: str) -> str:
    """Deterministic double-booking-proof ledger idempotency key."""
    return f"ext:{connector_name}:{external_ref}"


def compute_api_cost_minor(
    usage: UsageRecordInput, config: RuntimeConfig
) -> tuple[int | None, str | None, int | None]:
    """Compute integer minor-unit cost ONLY for billing_mode='api_usage'."""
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
        on_usage_recorded: Callable[[str, int, int, int], None] | None = None,
    ) -> None:
        self._state = state
        self._config_provider = config_provider
        self._clock: Clock = clock or SystemClock()
        self._ids: IdGenerator = ids or UuidIdGenerator()
        self._on_usage_recorded: Callable[[str, int, int, int], None] | None = on_usage_recorded

    def create_account(
        self,
        *,
        code: str,
        name: str,
        account_type: AccountType,
        **opts: Unpack[CreateAccountOptions],
    ) -> LedgerAccountRecord:
        currency = opts.get("currency", "USD")
        minor_exponent = opts.get("minor_exponent", 6)
        owner_id = opts.get("owner_id")
        rec = LedgerAccountRecord(
            account_id=self._ids.new_id("acct"),
            code=code,
            name=name,
            account_type=account_type,
            currency=currency or "USD",
            minor_exponent=minor_exponent,
            status="active",
            created_at_ns=self._clock.now_ns(),
            owner_id=owner_id,
        )
        with self._state.begin_write() as uow:
            uow.ledger.create_account(rec)
            uow.commit()
        return rec

    def list_account_balances(self) -> list[AccountBalanceRow]:
        with self._state.begin_read() as ro:
            accts = {a.account_id: a for a in ro.ledger.list_accounts()}
            balances = ro.ledger.compute_balances()
        return [
            {
                "account_id": b.account_id,
                "code": b.code,
                "name": accts[b.account_id].name,
                "account_type": accts[b.account_id].account_type,
                "currency": b.currency,
                "minor_exponent": b.minor_exponent,
                "posted_debit_minor": b.posted_debit_minor,
                "posted_credit_minor": b.posted_credit_minor,
                "pending_debit_minor": b.pending_debit_minor,
                "pending_credit_minor": b.pending_credit_minor,
            }
            for b in balances
        ]

    def post_manual_transaction(self, req: ManualTransactionInput) -> LedgerTransactionRecord:
        tx_id = self._ids.new_id("tx")
        now_ns = self._clock.now_ns()
        legs = [
            LedgerEntryRecord(
                entry_id=self._ids.new_id("ent"),
                tx_id=tx_id,
                account_id=leg.account_id,
                direction=leg.direction,
                amount_minor=leg.amount_minor,
                currency=leg.currency,
            )
            for leg in req.entries
        ]
        with self._state.begin_write() as uow:
            assert_authoritative_connector_for_ledger(
                uow,
                outbox_id=req.outbox_id,
                source_ref=req.source_ref,
                idempotency_key=req.idempotency_key,
            )
            saved = uow.ledger.post_transaction(
                LedgerTransactionRecord(
                    tx_id=tx_id,
                    idempotency_key=req.idempotency_key,
                    status=req.status,
                    description=req.description,
                    actor_id=req.actor_id,
                    source_ref=req.source_ref or "manual",
                    metadata_json=dump_json(dict(req.metadata or {}), sort_keys=True),
                    created_at_ns=now_ns,
                    shift_id=req.shift_id,
                    outbox_id=req.outbox_id,
                    posted_at_ns=now_ns if req.status == "posted" else None,
                ),
                legs,
            )
            uow.commit()
        return saved

    def transition_pending_transaction(
        self, tx_id: str, *, new_status: Literal["posted", "voided"]
    ) -> LedgerTransactionRecord:
        with self._state.begin_write() as uow:
            tx = uow.ledger.transition_pending_transaction(
                tx_id, new_status=new_status, at_ns=self._clock.now_ns()
            )
            uow.commit()
        return tx

    def reverse_transaction(
        self,
        orig_tx_id: str,
        *,
        idempotency_key: str,
        description: str,
        actor_id: str,
        shift_id: str | None = None,
    ) -> LedgerTransactionRecord:
        now_ns = self._clock.now_ns()
        new_tx_id = self._ids.new_id("tx")
        with self._state.begin_write() as uow:
            orig_entries = uow.ledger.list_entries(orig_tx_id)
            if not orig_entries:
                raise NotFoundError(f"Original transaction '{orig_tx_id}' not found.")
            flipped = [
                LedgerEntryRecord(
                    entry_id=self._ids.new_id("ent"),
                    tx_id=new_tx_id,
                    account_id=e.account_id,
                    direction="credit" if e.direction == "debit" else "debit",
                    amount_minor=e.amount_minor,
                    currency=e.currency,
                )
                for e in orig_entries
            ]
            saved = uow.ledger.post_transaction(
                LedgerTransactionRecord(
                    tx_id=new_tx_id,
                    idempotency_key=idempotency_key,
                    status="posted",
                    description=description or f"Reversal of {orig_tx_id}",
                    actor_id=actor_id,
                    source_ref=f"reversal:{orig_tx_id}",
                    metadata_json="{}",
                    created_at_ns=now_ns,
                    shift_id=shift_id,
                    reversal_of_tx_id=orig_tx_id,
                    posted_at_ns=now_ns,
                ),
                flipped,
            )
            uow.commit()
        return saved

    def list_transactions(
        self,
        *,
        status: LedgerTxStatus | None = None,
        cursor: str | None = None,
        limit: int | None = None,
    ) -> tuple[
        Sequence[LedgerTransactionRecord],
        str | None,
        dict[str, Sequence[LedgerEntryRecord]],
    ]:
        with self._state.begin_read() as ro:
            txs = ro.ledger.list_transactions(status=status, limit=5000)
            page, nxt = paginate_items(txs, cursor=cursor, limit=limit)
            entries = {t.tx_id: ro.ledger.list_entries(t.tx_id) for t in page}
        return page, nxt, entries

    def generate_report(
        self, kind: Literal["trial_balance", "income_statement"]
    ) -> TrialBalanceReport | IncomeStatementReport:
        with self._state.begin_read() as ro:
            accts = {a.account_id: a for a in ro.ledger.list_accounts()}
            balances = ro.ledger.compute_balances()
        if kind == "trial_balance":
            totals: dict[str, dict[str, int]] = defaultdict(lambda: {"debit": 0, "credit": 0})
            rows: list[TrialBalanceRow] = []
            for b in balances:
                totals[b.currency]["debit"] += b.posted_debit_minor
                totals[b.currency]["credit"] += b.posted_credit_minor
                rows.append(
                    {
                        "code": b.code,
                        "name": accts[b.account_id].name,
                        "account_type": accts[b.account_id].account_type,
                        "currency": b.currency,
                        "posted_debit_minor": b.posted_debit_minor,
                        "posted_credit_minor": b.posted_credit_minor,
                    }
                )
            return {
                "kind": "trial_balance",
                "rows": rows,
                "totals_by_currency": dict(totals),
                "balanced": all(v["debit"] == v["credit"] for v in totals.values()),
            }
        rev: dict[str, int] = defaultdict(int)
        exp: dict[str, int] = defaultdict(int)
        for b in balances:
            at = accts[b.account_id].account_type
            if at == "revenue":
                rev[b.currency] += b.posted_credit_minor - b.posted_debit_minor
            elif at == "expense":
                exp[b.currency] += b.posted_debit_minor - b.posted_credit_minor
        currencies = sorted(set(rev) | set(exp))
        return {
            "kind": "income_statement",
            "by_currency": {
                c: {
                    "revenue_minor": rev[c],
                    "expense_minor": exp[c],
                    "net_income_minor": rev[c] - exp[c],
                }
                for c in currencies
            },
        }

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
            router_reason=usage.router_reason,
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
        if inserted and self._on_usage_recorded is not None:
            usd_micro = (
                normalize_usd_micro(cost_minor, currency, minor_exp)
                if usage.billing_mode == "api_usage" and cost_minor
                else 0
            )
            self._on_usage_recorded(
                usage.agent_id,
                usd_micro,
                usage.input_tokens + usage.output_tokens,
                now_ns,
            )

    def post_external_settlement(
        self,
        connector_name: str,
        raw_payload: JsonMapping,
        *,
        actor_id: str,
        shift_id: str | None = None,
    ) -> LedgerTransactionRecord:
        """Validate connector.<name>.financial.settled & post balanced double-entry."""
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
            assert_authoritative_connector_for_ledger(
                uow,
                source_ref=f"{connector_name}:{event.external_ref}",
                idempotency_key=idem_key,
                connector_name=connector_name,
            )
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
