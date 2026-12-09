"""Bounded-context SQLAlchemy Core LedgerStore (immutable double-entry ledger & usage)."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from typing import Literal

import sqlalchemy as sa
from sqlalchemy.engine import Connection, RowMapping

from sourdough.foundation.contracts.state import DerivedAccountBalance
from sourdough.foundation.contracts.state_models import (
    LedgerAccountRecord,
    LedgerEntryRecord,
    LedgerTransactionRecord,
    LedgerTxStatus,
    UsageRecord,
)
from sourdough.foundation.contracts.types import normalize_usd_micro
from sourdough.foundation.errors import (
    NotFoundError,
    PreconditionFailedError,
    ValidationFailedError,
)
from sourdough.foundation.storage.dialect import MAX_STORAGE_ROWS
from sourdough.foundation.storage.schema import (
    connector_outbox_table,
    ledger_accounts_table,
    ledger_entries_table,
    ledger_transactions_table,
    usage_records_table,
)


def _row_to_account(row: RowMapping) -> LedgerAccountRecord:
    return LedgerAccountRecord(
        account_id=row["account_id"],
        code=row["code"],
        name=row["name"],
        account_type=row["account_type"],
        currency=row["currency"],
        minor_exponent=int(row["minor_exponent"]),
        owner_id=row["owner_id"],
        status=row["status"],
        created_at_ns=int(row["created_at_ns"]),
    )


def _row_to_tx(row: RowMapping) -> LedgerTransactionRecord:
    return LedgerTransactionRecord(
        tx_id=row["tx_id"],
        idempotency_key=row["idempotency_key"],
        status=row["status"],
        description=row["description"],
        actor_id=row["actor_id"],
        shift_id=row["shift_id"],
        outbox_id=row["outbox_id"],
        reversal_of_tx_id=row["reversal_of_tx_id"],
        source_ref=row["source_ref"],
        metadata_json=row["metadata_json"],
        created_at_ns=int(row["created_at_ns"]),
        posted_at_ns=int(row["posted_at_ns"]) if row["posted_at_ns"] is not None else None,
        voided_at_ns=int(row["voided_at_ns"]) if row["voided_at_ns"] is not None else None,
    )


def _row_to_entry(row: RowMapping) -> LedgerEntryRecord:
    return LedgerEntryRecord(
        entry_id=row["entry_id"],
        tx_id=row["tx_id"],
        account_id=row["account_id"],
        direction=row["direction"],
        amount_minor=int(row["amount_minor"]),
        currency=row["currency"],
    )


def _row_to_usage(row: RowMapping) -> UsageRecord:
    return UsageRecord(
        usage_id=row["usage_id"],
        recorded_at_ns=int(row["recorded_at_ns"]),
        agent_id=row["agent_id"],
        shift_id=row["shift_id"],
        provider=row["provider"],
        model=row["model"],
        billing_mode=row["billing_mode"],
        request_count=int(row["request_count"]),
        input_tokens=int(row["input_tokens"]),
        output_tokens=int(row["output_tokens"]),
        cached_tokens=int(row["cached_tokens"]),
        reasoning_tokens=int(row["reasoning_tokens"]),
        peak_context_tokens=int(row["peak_context_tokens"]),
        cost_minor=int(row["cost_minor"]) if row["cost_minor"] is not None else None,
        currency=row["currency"],
        minor_exponent=int(row["minor_exponent"]) if row["minor_exponent"] is not None else None,
        router_reason=str(row["router_reason"]) if row.get("router_reason") is not None else None,
    )


class SqlLedgerStore:
    """Immutable double-entry Corporate General Ledger & shift usage store."""

    def __init__(self, conn: Connection) -> None:
        self._conn = conn

    def create_account(self, account: LedgerAccountRecord) -> None:
        self._conn.execute(
            sa.insert(ledger_accounts_table).values(
                account_id=account.account_id,
                code=account.code,
                name=account.name,
                account_type=account.account_type,
                currency=account.currency,
                minor_exponent=account.minor_exponent,
                owner_id=account.owner_id,
                status=account.status,
                created_at_ns=account.created_at_ns,
            )
        )

    def get_account_by_code(self, code: str) -> LedgerAccountRecord | None:
        row = (
            self._conn.execute(
                sa.select(ledger_accounts_table).where(ledger_accounts_table.c.code == code)
            )
            .mappings()
            .first()
        )
        return _row_to_account(row) if row is not None else None

    def list_accounts(self) -> Sequence[LedgerAccountRecord]:
        stmt = (
            sa.select(ledger_accounts_table)
            .order_by(ledger_accounts_table.c.code.asc())
            .limit(MAX_STORAGE_ROWS)
        )
        return [_row_to_account(r) for r in self._conn.execute(stmt).mappings()]

    def _validate_entries(self, entries: Sequence[LedgerEntryRecord]) -> None:
        if len(entries) < 2:
            raise ValidationFailedError("Double-entry transaction requires at least 2 legs.")
        needed_ids = sorted({entry.account_id for entry in entries})
        acct_stmt = (
            sa.select(ledger_accounts_table)
            .where(ledger_accounts_table.c.account_id.in_(needed_ids))
            .limit(len(needed_ids))
        )
        accounts = {
            a.account_id: a
            for a in (_row_to_account(r) for r in self._conn.execute(acct_stmt).mappings())
        }
        totals: dict[str, list[int]] = defaultdict(lambda: [0, 0])
        exponents: dict[str, int] = {}
        for entry in entries:
            if entry.amount_minor <= 0:
                raise ValidationFailedError("Ledger entry amount_minor must be strictly positive.")
            acct = accounts.get(entry.account_id)
            if acct is None:
                raise NotFoundError(f"Ledger account '{entry.account_id}' not found.")
            if acct.currency != entry.currency:
                raise ValidationFailedError(
                    f"Currency mismatch on account '{acct.code}': "
                    f"expected {acct.currency}, got {entry.currency}."
                )
            prev_exp = exponents.setdefault(entry.currency, acct.minor_exponent)
            if prev_exp != acct.minor_exponent:
                raise ValidationFailedError(
                    f"Mixed minor_exponent for currency {entry.currency} within one transaction."
                )
            totals[entry.currency][0 if entry.direction == "debit" else 1] += entry.amount_minor
        for currency, (debits, credits) in totals.items():
            if debits != credits:
                raise ValidationFailedError(
                    f"Unbalanced double-entry transaction for {currency}: "
                    f"debits={debits} != credits={credits}."
                )

    def post_transaction(
        self, tx: LedgerTransactionRecord, entries: Sequence[LedgerEntryRecord]
    ) -> LedgerTransactionRecord:
        existing = self.get_transaction_by_key(tx.idempotency_key)
        if existing is not None:
            return existing
        self._validate_entries(entries)
        self._conn.execute(
            sa.insert(ledger_transactions_table).values(
                tx_id=tx.tx_id,
                idempotency_key=tx.idempotency_key,
                status=tx.status,
                description=tx.description,
                actor_id=tx.actor_id,
                shift_id=tx.shift_id,
                outbox_id=tx.outbox_id,
                reversal_of_tx_id=tx.reversal_of_tx_id,
                source_ref=tx.source_ref,
                metadata_json=tx.metadata_json,
                created_at_ns=tx.created_at_ns,
                posted_at_ns=tx.posted_at_ns,
                voided_at_ns=tx.voided_at_ns,
            )
        )
        for entry in entries:
            self._conn.execute(
                sa.insert(ledger_entries_table).values(
                    entry_id=entry.entry_id,
                    tx_id=tx.tx_id,
                    account_id=entry.account_id,
                    direction=entry.direction,
                    amount_minor=entry.amount_minor,
                    currency=entry.currency,
                )
            )
        return tx

    def transition_pending_transaction(
        self,
        tx_id: str,
        *,
        new_status: Literal["posted", "voided"],
        at_ns: int,
    ) -> LedgerTransactionRecord:
        row = (
            self._conn.execute(
                sa.select(ledger_transactions_table).where(
                    ledger_transactions_table.c.tx_id == tx_id
                )
            )
            .mappings()
            .first()
        )
        if row is None:
            raise NotFoundError(f"Ledger transaction '{tx_id}' not found.")
        tx = _row_to_tx(row)
        if tx.status != "pending":
            raise PreconditionFailedError(
                f"Cannot transition non-pending transaction '{tx_id}' (status={tx.status})."
            )
        if new_status == "voided" and tx.outbox_id is not None:
            outbox_state = self._conn.execute(
                sa.select(connector_outbox_table.c.state).where(
                    connector_outbox_table.c.outbox_id == tx.outbox_id
                )
            ).scalar_one_or_none()
            if outbox_state == "outcome_unknown":
                raise PreconditionFailedError(
                    "Cannot void pending ledger hold linked to an outcome_unknown outbox row "
                    "; reconcile external outcome first."
                )
        updates: dict[str, object] = {"status": new_status}
        if new_status == "posted":
            updates["posted_at_ns"] = at_ns
        else:
            updates["voided_at_ns"] = at_ns
        res = self._conn.execute(
            sa.update(ledger_transactions_table)
            .where(
                ledger_transactions_table.c.tx_id == tx_id,
                ledger_transactions_table.c.status == "pending",
            )
            .values(**updates)
        )
        if res.rowcount == 0:
            raise PreconditionFailedError(
                f"Cannot transition non-pending transaction '{tx_id}' concurrently."
            )
        refreshed = (
            self._conn.execute(
                sa.select(ledger_transactions_table).where(
                    ledger_transactions_table.c.tx_id == tx_id
                )
            )
            .mappings()
            .one()
        )
        return _row_to_tx(refreshed)

    def get_transaction_by_key(self, idempotency_key: str) -> LedgerTransactionRecord | None:
        row = (
            self._conn.execute(
                sa.select(ledger_transactions_table).where(
                    ledger_transactions_table.c.idempotency_key == idempotency_key
                )
            )
            .mappings()
            .first()
        )
        return _row_to_tx(row) if row is not None else None

    def list_transactions(
        self, *, status: LedgerTxStatus | None = None, limit: int = 50
    ) -> Sequence[LedgerTransactionRecord]:
        stmt = sa.select(ledger_transactions_table).order_by(
            ledger_transactions_table.c.created_at_ns.desc()
        )
        if status is not None:
            stmt = stmt.where(ledger_transactions_table.c.status == status)
        stmt = stmt.limit(max(1, min(limit, 5000)))
        return [_row_to_tx(r) for r in self._conn.execute(stmt).mappings()]

    def find_posted_tx_by_source_ref(self, source_ref: str) -> str | None:
        t = ledger_transactions_table
        stmt = (
            sa.select(t.c.tx_id)
            .where(t.c.status == "posted", t.c.source_ref == source_ref)
            .order_by(t.c.created_at_ns.desc())
            .limit(1)
        )
        row = self._conn.execute(stmt).scalar_one_or_none()
        return str(row) if row is not None else None

    def list_entries(self, tx_id: str) -> Sequence[LedgerEntryRecord]:
        stmt = (
            sa.select(ledger_entries_table)
            .where(ledger_entries_table.c.tx_id == tx_id)
            .limit(MAX_STORAGE_ROWS)
        )
        return [_row_to_entry(r) for r in self._conn.execute(stmt).mappings()]

    def compute_balances(self) -> Sequence[DerivedAccountBalance]:
        accounts = self.list_accounts()
        if not accounts:
            return ()
        e = ledger_entries_table
        t = ledger_transactions_table
        acct_ids = [a.account_id for a in accounts]
        stmt = (
            sa.select(
                e.c.account_id,
                sa.func.coalesce(
                    sa.func.sum(
                        sa.case(
                            (
                                sa.and_(t.c.status == "posted", e.c.direction == "debit"),
                                e.c.amount_minor,
                            ),
                            else_=0,
                        )
                    ),
                    0,
                ).label("posted_debit"),
                sa.func.coalesce(
                    sa.func.sum(
                        sa.case(
                            (
                                sa.and_(t.c.status == "posted", e.c.direction == "credit"),
                                e.c.amount_minor,
                            ),
                            else_=0,
                        )
                    ),
                    0,
                ).label("posted_credit"),
                sa.func.coalesce(
                    sa.func.sum(
                        sa.case(
                            (
                                sa.and_(t.c.status == "pending", e.c.direction == "debit"),
                                e.c.amount_minor,
                            ),
                            else_=0,
                        )
                    ),
                    0,
                ).label("pending_debit"),
                sa.func.coalesce(
                    sa.func.sum(
                        sa.case(
                            (
                                sa.and_(t.c.status == "pending", e.c.direction == "credit"),
                                e.c.amount_minor,
                            ),
                            else_=0,
                        )
                    ),
                    0,
                ).label("pending_credit"),
            )
            .join(t, e.c.tx_id == t.c.tx_id)
            .where(t.c.status.in_(["posted", "pending"]), e.c.account_id.in_(acct_ids))
            .group_by(e.c.account_id)
            .limit(MAX_STORAGE_ROWS)
        )
        agg: dict[str, tuple[int, int, int, int]] = {}
        for r in self._conn.execute(stmt).mappings():
            agg[str(r["account_id"])] = (
                int(r["posted_debit"] or 0),
                int(r["posted_credit"] or 0),
                int(r["pending_debit"] or 0),
                int(r["pending_credit"] or 0),
            )
        return [
            DerivedAccountBalance(
                account_id=a.account_id,
                code=a.code,
                currency=a.currency,
                minor_exponent=a.minor_exponent,
                posted_debit_minor=agg.get(a.account_id, (0, 0, 0, 0))[0],
                posted_credit_minor=agg.get(a.account_id, (0, 0, 0, 0))[1],
                pending_debit_minor=agg.get(a.account_id, (0, 0, 0, 0))[2],
                pending_credit_minor=agg.get(a.account_id, (0, 0, 0, 0))[3],
            )
            for a in accounts
        ]

    def record_usage(self, usage: UsageRecord) -> bool:
        exists = self._conn.execute(
            sa.select(usage_records_table.c.usage_id).where(
                usage_records_table.c.shift_id == usage.shift_id,
                usage_records_table.c.provider == usage.provider,
                usage_records_table.c.model == usage.model,
                usage_records_table.c.billing_mode == usage.billing_mode,
            )
        ).scalar_one_or_none()
        if exists is not None:
            return False
        self._conn.execute(
            sa.insert(usage_records_table).values(
                usage_id=usage.usage_id,
                recorded_at_ns=usage.recorded_at_ns,
                agent_id=usage.agent_id,
                shift_id=usage.shift_id,
                provider=usage.provider,
                model=usage.model,
                billing_mode=usage.billing_mode,
                request_count=usage.request_count,
                input_tokens=usage.input_tokens,
                output_tokens=usage.output_tokens,
                cached_tokens=usage.cached_tokens,
                reasoning_tokens=usage.reasoning_tokens,
                peak_context_tokens=usage.peak_context_tokens,
                cost_minor=usage.cost_minor,
                currency=usage.currency,
                minor_exponent=usage.minor_exponent,
                router_reason=usage.router_reason,
            )
        )
        return True

    def list_usage(
        self,
        *,
        agent_id: str | None = None,
        shift_id: str | None = None,
        since_ns: int | None = None,
        until_ns: int | None = None,
        limit: int = 50,
    ) -> Sequence[UsageRecord]:
        stmt = sa.select(usage_records_table).order_by(usage_records_table.c.recorded_at_ns.desc())
        if agent_id is not None:
            stmt = stmt.where(usage_records_table.c.agent_id == agent_id)
        if shift_id is not None:
            stmt = stmt.where(usage_records_table.c.shift_id == shift_id)
        if since_ns is not None:
            stmt = stmt.where(usage_records_table.c.recorded_at_ns >= since_ns)
        if until_ns is not None:
            stmt = stmt.where(usage_records_table.c.recorded_at_ns <= until_ns)
        stmt = stmt.limit(max(1, min(limit, 5000)))
        return [_row_to_usage(r) for r in self._conn.execute(stmt).mappings()]

    def summarize_usage_since(self, since_ns: int) -> dict[str, tuple[int, int]]:
        """Aggregate exact per-agent (USD-micro, input+output tokens) since since_ns."""
        u = usage_records_table
        api_cost_expr = sa.func.coalesce(
            sa.func.sum(
                sa.case(
                    (u.c.billing_mode == "api_usage", sa.func.coalesce(u.c.cost_minor, 0)),
                    else_=0,
                )
            ),
            0,
        )
        tok_expr = sa.func.coalesce(sa.func.sum(u.c.input_tokens + u.c.output_tokens), 0)
        stmt = (
            sa.select(
                u.c.agent_id,
                u.c.currency,
                u.c.minor_exponent,
                api_cost_expr.label("api_cost_minor"),
                tok_expr.label("total_tokens"),
            )
            .where(u.c.recorded_at_ns >= since_ns)
            .group_by(u.c.agent_id, u.c.currency, u.c.minor_exponent)
            .limit(MAX_STORAGE_ROWS)
        )
        totals: dict[str, tuple[int, int]] = {}
        for r in self._conn.execute(stmt).mappings():
            aid = str(r["agent_id"])
            raw_cost = int(r["api_cost_minor"] or 0)
            usd_micro = (
                normalize_usd_micro(
                    raw_cost,
                    str(r["currency"]) if r["currency"] is not None else None,
                    int(r["minor_exponent"]) if r["minor_exponent"] is not None else None,
                )
                if raw_cost > 0
                else 0
            )
            tok = int(r["total_tokens"] or 0)
            prev_usd, prev_tok = totals.get(aid, (0, 0))
            totals[aid] = (prev_usd + usd_micro, prev_tok + tok)
        return totals
