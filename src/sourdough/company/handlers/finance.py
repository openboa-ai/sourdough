"""7 workflow-consolidated finance/oversight actions: ledger.* (4) + usage/outbox/audit (3)."""

from __future__ import annotations

import functools
from dataclasses import dataclass
from typing import Literal

from pydantic import Field, StrictInt, model_validator

from sourdough.company.handlers.common import (
    ActionArgsModel,
    ActionSpec,
    NonEmptyStr,
    typed_action,
)
from sourdough.company.handlers.oversight import build_oversight_actions
from sourdough.company.ledger.service import (
    LedgerLegInput,
    LedgerService,
    ManualTransactionInput,
)
from sourdough.foundation.config import RuntimeConfig
from sourdough.foundation.contracts.events import EventEnvelope, EventTransport
from sourdough.foundation.contracts.proxy import ActionCallRequest, ActionDescriptor
from sourdough.foundation.contracts.state import StateStore
from sourdough.foundation.contracts.state_models import AccountType, EntryDirection, LedgerTxStatus
from sourdough.foundation.contracts.types import Clock, IdGenerator, SystemClock, UuidIdGenerator
from sourdough.foundation.errors import ValidationFailedError
from sourdough.foundation.json_codec import JsonMapping, JsonObject


@dataclass(frozen=True, slots=True)
class _FinanceRuntime:
    """Collaborators bound into mutating finance action handlers."""

    ledger: LedgerService
    clk: Clock
    idg: IdGenerator
    transport: EventTransport | None = None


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
    metadata: JsonObject = Field(default_factory=dict)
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


async def _emit_ledger(
    rt: _FinanceRuntime,
    *,
    tx_id: str,
    status: str,
    actor_id: str,
) -> None:
    if rt.transport is None:
        return
    await rt.transport.publish(
        EventEnvelope(
            event_id=rt.idg.new_id("ev"),
            topic="ledger.posted",
            source="core.finance",
            actor_id=actor_id,
            resource_ref=f"tx:{tx_id}",
            dedupe_key=f"ledger:{tx_id}:{status}",
            occurred_at_ns=rt.clk.now_ns(),
            payload={"tx_id": tx_id, "status": status},
        )
    )


async def _ledger_accounts(
    req: ActionCallRequest,
    args: LedgerAccountsArgs,
    *,
    ledger: LedgerService,
) -> JsonMapping:
    if args.mode == "create":
        if args.code is None or args.name is None or args.account_type is None:
            raise ValidationFailedError(
                "ledger.accounts mode='create' requires 'code', 'name', and 'account_type'."
            )
        if req.dry_run:
            return {"dry_run": True, "code": args.code, "account_type": args.account_type}
        rec = ledger.create_account(
            code=args.code,
            name=args.name,
            account_type=args.account_type,
            currency=args.currency,
            minor_exponent=args.minor_exponent,
            owner_id=args.owner_id,
        )
        return {"account_id": rec.account_id, "code": rec.code, "currency": rec.currency}
    return {"accounts": ledger.list_account_balances()}


async def _ledger_post_finalize_or_void(
    req: ActionCallRequest,
    args: LedgerPostArgs,
    rt: _FinanceRuntime,
) -> JsonMapping:
    if args.tx_id is None:
        raise ValidationFailedError(f"ledger.post mode='{args.mode}' requires 'tx_id'.")
    if req.dry_run:
        return {"dry_run": True, "mode": args.mode, "tx_id": args.tx_id}
    new_st: Literal["posted", "voided"] = "posted" if args.mode == "finalize" else "voided"
    tx = rt.ledger.transition_pending_transaction(args.tx_id, new_status=new_st)
    await _emit_ledger(rt, tx_id=tx.tx_id, status=tx.status, actor_id=req.actor_id)
    return {"tx_id": tx.tx_id, "status": tx.status}


async def _ledger_post_reverse(
    req: ActionCallRequest,
    args: LedgerPostArgs,
    *,
    idem: str,
    rt: _FinanceRuntime,
) -> JsonMapping:
    if args.reversal_of_tx_id is None:
        raise ValidationFailedError("ledger.post mode='reverse' requires 'reversal_of_tx_id'.")
    if req.dry_run:
        return {"dry_run": True, "mode": "reverse", "reversal_of_tx_id": args.reversal_of_tx_id}
    saved = rt.ledger.reverse_transaction(
        args.reversal_of_tx_id,
        idempotency_key=idem,
        description=args.description,
        actor_id=req.actor_id,
        shift_id=req.shift_id,
    )
    await _emit_ledger(rt, tx_id=saved.tx_id, status=saved.status, actor_id=req.actor_id)
    return {
        "tx_id": saved.tx_id,
        "status": saved.status,
        "reversal_of_tx_id": args.reversal_of_tx_id,
    }


async def _ledger_post(
    req: ActionCallRequest,
    args: LedgerPostArgs,
    *,
    rt: _FinanceRuntime,
) -> JsonMapping:
    if args.mode in {"finalize", "void"}:
        return await _ledger_post_finalize_or_void(req, args, rt)
    idem = req.idempotency_key or args.idempotency_key
    if not idem or not idem.strip():
        raise ValidationFailedError("ledger.post requires a deterministic 'idempotency_key'.")
    if args.mode == "reverse":
        return await _ledger_post_reverse(req, args, idem=idem, rt=rt)
    if req.dry_run:
        return {"dry_run": True, "mode": args.mode, "entry_count": len(args.entries)}
    st_lit: Literal["posted", "pending"] = "posted" if args.mode == "posted" else "pending"
    legs = [
        LedgerLegInput(
            account_id=e.account_id,
            direction=e.direction,
            amount_minor=e.amount_minor,
            currency=e.currency,
        )
        for e in args.entries
    ]
    saved = rt.ledger.post_manual_transaction(
        ManualTransactionInput(
            status=st_lit,
            idempotency_key=idem,
            description=args.description,
            actor_id=req.actor_id,
            source_ref=args.source_ref,
            entries=legs,
            metadata=args.metadata,
            shift_id=req.shift_id,
            outbox_id=args.outbox_id,
        )
    )
    await _emit_ledger(rt, tx_id=saved.tx_id, status=saved.status, actor_id=req.actor_id)
    return {"tx_id": saved.tx_id, "status": saved.status, "idempotency_key": saved.idempotency_key}


async def _ledger_transactions(
    req: ActionCallRequest, args: LedgerTransactionsArgs, *, ledger: LedgerService
) -> JsonMapping:
    del req
    page, nxt, entries_by_tx = ledger.list_transactions(
        status=args.status, cursor=args.cursor, limit=args.limit
    )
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
    req: ActionCallRequest, args: LedgerReportArgs, *, ledger: LedgerService
) -> JsonMapping:
    del req
    return ledger.generate_report(args.kind)


def _is_ledger_accounts_read_only(args: JsonMapping) -> bool:
    return str(args.get("mode") or "list").strip().lower() == "list"


def build_finance_and_oversight_actions(
    *,
    state: StateStore,
    ledger: LedgerService | None = None,
    transport: EventTransport | None = None,
    clock: Clock | None = None,
    ids: IdGenerator | None = None,
) -> list[ActionSpec]:
    """Build 4 ledger.* actions (via LedgerService) + 3 read-only oversight actions."""
    clk: Clock = clock or SystemClock()
    idg: IdGenerator = ids or UuidIdGenerator()
    svc = ledger or LedgerService(state=state, config_provider=RuntimeConfig, clock=clk, ids=idg)
    rt = _FinanceRuntime(ledger=svc, clk=clk, idg=idg, transport=transport)
    return [
        typed_action(
            LedgerAccountsArgs,
            functools.partial(_ledger_accounts, ledger=svc),
            descriptor=ActionDescriptor(
                "ledger.accounts",
                "ledger",
                "List ledger accounts with derived balances, or create an account.",
                {},
                mutating=True,
                supports_dry_run=True,
            ),
            is_read_only_fn=_is_ledger_accounts_read_only,
        ),
        typed_action(
            LedgerPostArgs,
            functools.partial(_ledger_post, rt=rt),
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
            functools.partial(_ledger_transactions, ledger=svc),
            descriptor=ActionDescriptor(
                "ledger.transactions",
                "ledger",
                "List ledger transactions with cursor pagination.",
                {},
            ),
        ),
        typed_action(
            LedgerReportArgs,
            functools.partial(_ledger_report, ledger=svc),
            descriptor=ActionDescriptor(
                "ledger.report",
                "ledger",
                "Generate live Trial Balance or Income Statement from ledger entries.",
                {},
            ),
        ),
        *build_oversight_actions(state=state),
    ]
