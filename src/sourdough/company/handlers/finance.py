"""7 workflow-consolidated finance/oversight actions: ledger.* (4) + usage/outbox/audit (3)."""

from __future__ import annotations

import functools
import json
from collections import defaultdict
from collections.abc import Mapping
from typing import Any, Literal

from pydantic import Field, StrictInt, model_validator

from sourdough.company.handlers.common import (
    ActionArgsModel,
    ActionSpec,
    NonEmptyStr,
    paginate_items,
    typed_action,
)
from sourdough.company.handlers.oversight import build_oversight_actions
from sourdough.foundation.contracts.events import EventEnvelope, EventTransport
from sourdough.foundation.contracts.proxy import ActionCallRequest, ActionDescriptor
from sourdough.foundation.contracts.state import StateStore
from sourdough.foundation.contracts.state_models import (
    AccountType,
    EntryDirection,
    LedgerAccountRecord,
    LedgerEntryRecord,
    LedgerTransactionRecord,
    LedgerTxStatus,
)
from sourdough.foundation.contracts.types import Clock, IdGenerator, SystemClock, UuidIdGenerator
from sourdough.foundation.errors import NotFoundError, ValidationFailedError


class LedgerAccountsArgs(ActionArgsModel):
    mode: Literal["list", "create"] = "list"
    code: str | None = None
    name: str | None = None
    account_type: AccountType | None = None
    currency: str = "USD"
    minor_exponent: StrictInt = 6
    owner_id: str | None = None

    @model_validator(mode="after")
    def _validate_create_fields(self) -> LedgerAccountsArgs:
        if self.mode == "create":
            if not self.code or not self.code.strip():
                raise ValueError("code is required when mode='create'")
            if not self.name or not self.name.strip():
                raise ValueError("name is required when mode='create'")
            if self.account_type is None:
                raise ValueError("account_type is required when mode='create'")
            self.code = self.code.strip()
            self.name = self.name.strip()
        return self


class LedgerEntryArg(ActionArgsModel):
    account_id: NonEmptyStr
    direction: EntryDirection
    amount_minor: StrictInt = Field(gt=0)
    currency: NonEmptyStr


class LedgerPostArgs(ActionArgsModel):
    mode: Literal["posted", "pending", "finalize", "void", "reverse"] = "posted"
    description: str = ""
    source_ref: str = "manual"
    tx_id: str | None = None
    reversal_of_tx_id: str | None = None
    idempotency_key: str | None = None
    outbox_id: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    entries: tuple[LedgerEntryArg, ...] = ()

    @model_validator(mode="after")
    def _validate_mode_fields(self) -> LedgerPostArgs:
        if self.mode in {"finalize", "void"}:
            if not self.tx_id or not self.tx_id.strip():
                raise ValueError(f"tx_id is required when mode='{self.mode}'")
            self.tx_id = self.tx_id.strip()
        elif self.mode == "reverse":
            if not self.reversal_of_tx_id or not self.reversal_of_tx_id.strip():
                raise ValueError("reversal_of_tx_id is required when mode='reverse'")
            self.reversal_of_tx_id = self.reversal_of_tx_id.strip()
        elif len(self.entries) < 2:
            raise ValueError("entries must contain at least 2 legs for posted/pending transactions")
        return self


class LedgerTransactionsArgs(ActionArgsModel):
    status: LedgerTxStatus | None = None
    cursor: str | None = None
    limit: StrictInt | None = None


class LedgerReportArgs(ActionArgsModel):
    kind: Literal["trial_balance", "income_statement"] = "trial_balance"


def _to_ledger_entries(
    raw_entries: tuple[LedgerEntryArg, ...], *, tx_id: str, idg: IdGenerator
) -> list[LedgerEntryRecord]:
    return [
        LedgerEntryRecord(
            entry_id=idg.new_id("ent"),
            tx_id=tx_id,
            account_id=item.account_id,
            direction=item.direction,
            amount_minor=item.amount_minor,
            currency=item.currency,
        )
        for item in raw_entries
    ]


async def _ledger_accounts(
    req: ActionCallRequest,
    args: LedgerAccountsArgs,
    *,
    state: StateStore,
    clk: Clock,
    idg: IdGenerator,
) -> Mapping[str, Any]:
    if args.mode == "create":
        assert args.code is not None and args.name is not None and args.account_type is not None
        if req.dry_run:
            return {"dry_run": True, "code": args.code, "account_type": args.account_type}
        rec = LedgerAccountRecord(
            account_id=idg.new_id("acct"),
            code=args.code,
            name=args.name,
            account_type=args.account_type,
            currency=args.currency or "USD",
            minor_exponent=args.minor_exponent,
            status="active",
            created_at_ns=clk.now_ns(),
            owner_id=args.owner_id,
        )
        with state.begin_write() as uow:
            uow.ledger.create_account(rec)
            uow.commit()
        return {"account_id": rec.account_id, "code": rec.code, "currency": rec.currency}
    with state.begin_read() as ro:
        accts = {a.account_id: a for a in ro.ledger.list_accounts()}
        balances = ro.ledger.compute_balances()
    return {
        "accounts": [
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
    }


def _post_reversal(
    req: ActionCallRequest,
    args: LedgerPostArgs,
    *,
    state: StateStore,
    clk: Clock,
    idg: IdGenerator,
    idem: str,
) -> Mapping[str, Any]:
    assert args.reversal_of_tx_id is not None
    orig_id = args.reversal_of_tx_id
    if req.dry_run:
        return {"dry_run": True, "mode": "reverse", "reversal_of_tx_id": orig_id}
    now_ns = clk.now_ns()
    new_tx_id = idg.new_id("tx")
    with state.begin_write() as uow:
        orig_entries = uow.ledger.list_entries(orig_id)
        if not orig_entries:
            raise NotFoundError(f"Original transaction '{orig_id}' not found.")
        flipped = [
            LedgerEntryRecord(
                entry_id=idg.new_id("ent"),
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
                idempotency_key=idem,
                status="posted",
                description=args.description or f"Reversal of {orig_id}",
                actor_id=req.actor_id,
                source_ref=f"reversal:{orig_id}",
                metadata_json="{}",
                created_at_ns=now_ns,
                shift_id=req.shift_id,
                reversal_of_tx_id=orig_id,
                posted_at_ns=now_ns,
            ),
            flipped,
        )
        uow.commit()
    return {"tx_id": saved.tx_id, "status": saved.status, "reversal_of_tx_id": orig_id}


async def _emit_ledger(
    transport: EventTransport | None,
    *,
    tx_id: str,
    status: str,
    actor_id: str,
    clk: Clock,
    idg: IdGenerator,
) -> None:
    if transport is None:
        return
    await transport.publish(
        EventEnvelope(
            event_id=idg.new_id("ev"),
            topic="ledger.posted",
            source="core.finance",
            actor_id=actor_id,
            resource_ref=f"tx:{tx_id}",
            dedupe_key=f"ledger:{tx_id}:{status}",
            occurred_at_ns=clk.now_ns(),
            payload={"tx_id": tx_id, "status": status},
        )
    )


async def _ledger_post(
    req: ActionCallRequest,
    args: LedgerPostArgs,
    *,
    state: StateStore,
    clk: Clock,
    idg: IdGenerator,
    transport: EventTransport | None = None,
) -> Mapping[str, Any]:
    if args.mode in {"finalize", "void"}:
        assert args.tx_id is not None
        if req.dry_run:
            return {"dry_run": True, "mode": args.mode, "tx_id": args.tx_id}
        new_st: Literal["posted", "voided"] = "posted" if args.mode == "finalize" else "voided"
        with state.begin_write() as uow:
            tx = uow.ledger.transition_pending_transaction(
                args.tx_id, new_status=new_st, at_ns=clk.now_ns()
            )
            uow.commit()
        await _emit_ledger(
            transport, tx_id=tx.tx_id, status=tx.status, actor_id=req.actor_id, clk=clk, idg=idg
        )
        return {"tx_id": tx.tx_id, "status": tx.status}
    idem = req.idempotency_key or args.idempotency_key
    if not idem or not idem.strip():
        raise ValidationFailedError("ledger.post requires a deterministic 'idempotency_key'.")
    if args.mode == "reverse":
        rev_res = _post_reversal(req, args, state=state, clk=clk, idg=idg, idem=idem)
        if not req.dry_run and isinstance(rev_res.get("tx_id"), str):
            await _emit_ledger(
                transport,
                tx_id=str(rev_res["tx_id"]),
                status=str(rev_res.get("status", "posted")),
                actor_id=req.actor_id,
                clk=clk,
                idg=idg,
            )
        return rev_res
    tx_id = idg.new_id("tx")
    entries = _to_ledger_entries(args.entries, tx_id=tx_id, idg=idg)
    if req.dry_run:
        return {"dry_run": True, "mode": args.mode, "entry_count": len(entries)}
    now_ns = clk.now_ns()
    st_lit: LedgerTxStatus = "posted" if args.mode == "posted" else "pending"
    with state.begin_write() as uow:
        saved = uow.ledger.post_transaction(
            LedgerTransactionRecord(
                tx_id=tx_id,
                idempotency_key=idem,
                status=st_lit,
                description=args.description,
                actor_id=req.actor_id,
                source_ref=args.source_ref or "manual",
                metadata_json=json.dumps(args.metadata, sort_keys=True),
                created_at_ns=now_ns,
                shift_id=req.shift_id,
                outbox_id=args.outbox_id,
                posted_at_ns=now_ns if st_lit == "posted" else None,
            ),
            entries,
        )
        uow.commit()
    await _emit_ledger(
        transport, tx_id=saved.tx_id, status=saved.status, actor_id=req.actor_id, clk=clk, idg=idg
    )
    return {"tx_id": saved.tx_id, "status": saved.status, "idempotency_key": saved.idempotency_key}


async def _ledger_transactions(
    req: ActionCallRequest, args: LedgerTransactionsArgs, *, state: StateStore
) -> Mapping[str, Any]:
    del req
    with state.begin_read() as ro:
        txs = ro.ledger.list_transactions(status=args.status, limit=5000)
        page, nxt = paginate_items(txs, cursor=args.cursor, limit=args.limit)
        entries_by_tx = {t.tx_id: ro.ledger.list_entries(t.tx_id) for t in page}
    rows = []
    for t in page:
        ents = entries_by_tx.get(t.tx_id, ())
        amt = sum(e.amount_minor for e in ents if e.direction == "debit")
        cur = ents[0].currency if ents else "USD"
        rows.append(
            {
                "tx_id": t.tx_id,
                "status": t.status,
                "description": t.description,
                "actor_id": t.actor_id,
                "source_ref": t.source_ref,
                "shift_id": t.shift_id,
                "outbox_id": t.outbox_id,
                "amount_minor": amt,
                "currency": cur,
                "idempotency_key": t.idempotency_key,
                "created_at_ns": t.created_at_ns,
                "posted_at_ns": t.posted_at_ns,
            }
        )
    return {"transactions": rows, "next_cursor": nxt}


async def _ledger_report(
    req: ActionCallRequest, args: LedgerReportArgs, *, state: StateStore
) -> Mapping[str, Any]:
    del req
    with state.begin_read() as ro:
        accts = {a.account_id: a for a in ro.ledger.list_accounts()}
        balances = ro.ledger.compute_balances()
    if args.kind == "trial_balance":
        totals: dict[str, dict[str, int]] = defaultdict(lambda: {"debit": 0, "credit": 0})
        rows = []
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


def build_finance_and_oversight_actions(
    *,
    state: StateStore,
    transport: EventTransport | None = None,
    clock: Clock | None = None,
    ids: IdGenerator | None = None,
) -> list[ActionSpec]:
    """Build 4 ledger.* actions + 3 read-only reconciliation actions (usage, outbox, audit)."""
    clk: Clock = clock or SystemClock()
    idg: IdGenerator = ids or UuidIdGenerator()
    return [
        typed_action(
            LedgerAccountsArgs,
            functools.partial(_ledger_accounts, state=state, clk=clk, idg=idg),
            descriptor=ActionDescriptor(
                "ledger.accounts",
                "ledger",
                "List ledger accounts with derived balances, or create an account.",
                {},
                mutating=True,
                supports_dry_run=True,
            ),
        ),
        typed_action(
            LedgerPostArgs,
            functools.partial(_ledger_post, state=state, clk=clk, idg=idg, transport=transport),
            descriptor=ActionDescriptor(
                "ledger.post",
                "ledger",
                "Post/pending double-entry transaction, finalize/void hold, or reverse.",
                {},
                mutating=True,
                supports_dry_run=True,
            ),
        ),
        typed_action(
            LedgerTransactionsArgs,
            functools.partial(_ledger_transactions, state=state),
            descriptor=ActionDescriptor(
                "ledger.transactions",
                "ledger",
                "List ledger transactions with cursor pagination.",
                {},
            ),
        ),
        typed_action(
            LedgerReportArgs,
            functools.partial(_ledger_report, state=state),
            descriptor=ActionDescriptor(
                "ledger.report",
                "ledger",
                "Generate live Trial Balance or Income Statement from ledger entries.",
                {},
            ),
        ),
        *build_oversight_actions(state=state),
    ]
