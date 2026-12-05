"""7 workflow-consolidated finance/oversight actions: ledger.* (4) + usage/outbox/audit (3)."""

from __future__ import annotations

import functools
import json
from collections import defaultdict
from collections.abc import Mapping
from typing import Any, Literal

from sourdough.company.handlers.common import (
    ActionSpec,
    optional_int,
    optional_str,
    paginate_items,
    require_str,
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


def _build_entries(raw_entries: Any, *, tx_id: str, idg: IdGenerator) -> list[LedgerEntryRecord]:
    if not isinstance(raw_entries, list) or len(raw_entries) < 2:
        raise ValidationFailedError("ledger.post requires 'entries' list with at least 2 legs.")
    out: list[LedgerEntryRecord] = []
    for item in raw_entries:
        if not isinstance(item, Mapping):
            raise ValidationFailedError("Each ledger entry must be a JSON object.")
        direction = item.get("direction")
        if direction not in {"debit", "credit"}:
            raise ValidationFailedError(f"Invalid entry direction '{direction}'.")
        dir_lit: EntryDirection = direction
        amt = item.get("amount_minor")
        if isinstance(amt, bool) or not isinstance(amt, int) or amt <= 0:
            raise ValidationFailedError("Ledger entry 'amount_minor' must be a positive integer.")
        out.append(
            LedgerEntryRecord(
                entry_id=idg.new_id("ent"),
                tx_id=tx_id,
                account_id=require_str(item, "account_id"),
                direction=dir_lit,
                amount_minor=amt,
                currency=require_str(item, "currency"),
            )
        )
    return out


async def _ledger_accounts(
    req: ActionCallRequest, *, state: StateStore, clk: Clock, idg: IdGenerator
) -> Mapping[str, Any]:
    mode = optional_str(req.args, "mode") or "list"
    if mode == "create":
        code = require_str(req.args, "code")
        name = require_str(req.args, "name")
        raw_type = require_str(req.args, "account_type")
        if raw_type not in {"asset", "liability", "equity", "revenue", "expense"}:
            raise ValidationFailedError(f"Invalid account_type '{raw_type}'.")
        acct_type: AccountType = raw_type  # type: ignore[assignment]
        currency = optional_str(req.args, "currency") or "USD"
        minor_exp = optional_int(req.args, "minor_exponent")
        if req.dry_run:
            return {"dry_run": True, "code": code, "account_type": acct_type}
        rec = LedgerAccountRecord(
            account_id=idg.new_id("acct"),
            code=code,
            name=name,
            account_type=acct_type,
            currency=currency,
            minor_exponent=6 if minor_exp is None else minor_exp,
            status="active",
            created_at_ns=clk.now_ns(),
            owner_id=optional_str(req.args, "owner_id"),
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
    req: ActionCallRequest, *, state: StateStore, clk: Clock, idg: IdGenerator, idem: str
) -> Mapping[str, Any]:
    orig_id = require_str(req.args, "reversal_of_tx_id")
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
                description=optional_str(req.args, "description") or f"Reversal of {orig_id}",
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
    *,
    state: StateStore,
    clk: Clock,
    idg: IdGenerator,
    transport: EventTransport | None = None,
) -> Mapping[str, Any]:
    mode = optional_str(req.args, "mode") or "posted"
    if mode in {"finalize", "void"}:
        tx_id = require_str(req.args, "tx_id")
        if req.dry_run:
            return {"dry_run": True, "mode": mode, "tx_id": tx_id}
        new_st: Literal["posted", "voided"] = "posted" if mode == "finalize" else "voided"
        with state.begin_write() as uow:
            tx = uow.ledger.transition_pending_transaction(
                tx_id, new_status=new_st, at_ns=clk.now_ns()
            )
            uow.commit()
        await _emit_ledger(
            transport, tx_id=tx.tx_id, status=tx.status, actor_id=req.actor_id, clk=clk, idg=idg
        )
        return {"tx_id": tx.tx_id, "status": tx.status}
    idem = req.idempotency_key or optional_str(req.args, "idempotency_key")
    if not idem:
        raise ValidationFailedError("ledger.post requires a deterministic 'idempotency_key'.")
    if mode == "reverse":
        rev_res = _post_reversal(req, state=state, clk=clk, idg=idg, idem=idem)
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
    if mode not in {"posted", "pending"}:
        raise ValidationFailedError(
            "ledger.post mode must be 'posted', 'pending', 'finalize', 'void', or 'reverse'."
        )
    tx_id = idg.new_id("tx")
    entries = _build_entries(req.args.get("entries"), tx_id=tx_id, idg=idg)
    if req.dry_run:
        return {"dry_run": True, "mode": mode, "entry_count": len(entries)}
    now_ns = clk.now_ns()
    st_lit: LedgerTxStatus = mode  # type: ignore[assignment]
    meta = req.args.get("metadata")
    with state.begin_write() as uow:
        saved = uow.ledger.post_transaction(
            LedgerTransactionRecord(
                tx_id=tx_id,
                idempotency_key=idem,
                status=st_lit,
                description=optional_str(req.args, "description") or "",
                actor_id=req.actor_id,
                source_ref=optional_str(req.args, "source_ref") or "manual",
                metadata_json=json.dumps(dict(meta) if isinstance(meta, Mapping) else {}),
                created_at_ns=now_ns,
                shift_id=req.shift_id,
                outbox_id=optional_str(req.args, "outbox_id"),
                posted_at_ns=now_ns if st_lit == "posted" else None,
            ),
            entries,
        )
        uow.commit()
    await _emit_ledger(
        transport, tx_id=saved.tx_id, status=saved.status, actor_id=req.actor_id, clk=clk, idg=idg
    )
    return {"tx_id": saved.tx_id, "status": saved.status, "idempotency_key": saved.idempotency_key}


async def _ledger_transactions(req: ActionCallRequest, *, state: StateStore) -> Mapping[str, Any]:
    raw_st = optional_str(req.args, "status")
    if raw_st is not None and raw_st not in {"pending", "posted", "voided"}:
        raise ValidationFailedError(f"Invalid ledger status '{raw_st}'.")
    st_lit: LedgerTxStatus | None = raw_st  # type: ignore[assignment]
    with state.begin_read() as ro:
        txs = ro.ledger.list_transactions(status=st_lit, limit=5000)
        page, nxt = paginate_items(
            txs, cursor=optional_str(req.args, "cursor"), limit=optional_int(req.args, "limit")
        )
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


async def _ledger_report(req: ActionCallRequest, *, state: StateStore) -> Mapping[str, Any]:
    kind = optional_str(req.args, "kind") or "trial_balance"
    with state.begin_read() as ro:
        accts = {a.account_id: a for a in ro.ledger.list_accounts()}
        balances = ro.ledger.compute_balances()
    if kind == "trial_balance":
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
    if kind == "income_statement":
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
    raise ValidationFailedError("ledger.report kind must be 'trial_balance' or 'income_statement'.")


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
        ActionSpec(
            descriptor=ActionDescriptor(
                "ledger.accounts",
                "ledger",
                "List ledger accounts with derived balances, or create an account.",
                {"type": "object", "properties": {"mode": {"type": "string"}}},
                mutating=True,
                supports_dry_run=True,
            ),
            handler=functools.partial(_ledger_accounts, state=state, clk=clk, idg=idg),
        ),
        ActionSpec(
            descriptor=ActionDescriptor(
                "ledger.post",
                "ledger",
                "Post/pending double-entry transaction, finalize/void hold, or reverse.",
                {"type": "object", "properties": {"mode": {"type": "string"}}},
                mutating=True,
                supports_dry_run=True,
            ),
            handler=functools.partial(
                _ledger_post, state=state, clk=clk, idg=idg, transport=transport
            ),
        ),
        ActionSpec(
            descriptor=ActionDescriptor(
                "ledger.transactions",
                "ledger",
                "List ledger transactions with cursor pagination.",
                {"type": "object", "properties": {"status": {"type": "string"}}},
            ),
            handler=functools.partial(_ledger_transactions, state=state),
        ),
        ActionSpec(
            descriptor=ActionDescriptor(
                "ledger.report",
                "ledger",
                "Generate trial_balance or income_statement from immutable entries.",
                {"type": "object", "properties": {"kind": {"type": "string"}}},
            ),
            handler=functools.partial(_ledger_report, state=state),
        ),
        *build_oversight_actions(state=state),
    ]
