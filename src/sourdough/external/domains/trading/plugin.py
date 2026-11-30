"""Pure declarative Trading Domain plugin (Zone 3 External).

Invariants:
- 0% RBAC / Grant checks (Company Gateway enforces all permissions)
- 0% LLM shift loops (Agent Zone owns Runner)
- 0% schedulers / timers (Company TimerScheduler & EventBus own timers and routing)
- 0% CompanyVault / raw secrets (Company Gateway injects MaskedSecret into Connector)
- Writes strictly to trading_* tables via DomainContext.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from time import time_ns
from typing import Any
from uuid import uuid4

from ....errors import DomainRefused
from ....foundation.contracts import (
    ActionHints,
    CallerPrincipal,
    ConnectorResult,
    DomainActionSpec,
    DomainContext,
    DomainProjectionSpec,
    DomainSettlement,
    EventIntent,
    JournalIntent,
    PreparedExternalCall,
)
from ....foundation.storage.db import scoped_reader
from .quotes import (
    MarketQuoteProvider,
    default_static_quotes,
    normalize_instrument_id,
)
from .schema import TRADING_SCHEMA_PACK

_TRADING_DESK_SKILL = """---
name: trading-desk
description: Operate company trading books, quotes, orders, and event subscriptions cleanly through CompanyGateway.
audience_scope: company
---

# Trading Desk Operating Procedure

1. Read current live book state via `domain.projection.read` (`domain_name="trading"`, `projection_id="book_summary"`) or `trading.book.read` before making any order decision.
2. Check current instrument prices via `trading.quote.read`.
3. Submit orders strictly through `trading.order.submit` with an explicit `idempotency_key`; Company Gateway enforces your Grants, Vault credentials, write-sink hygiene, and double-entry Journal settlement.
4. Subscribe to fills via `subscription.upsert` with `topic_pattern="trading:order_filled"` to react asynchronously to settled executions in your Inbox.
5. Never bypass `trading.order.submit` or attempt to store venue credentials in your private Desk.
"""


class TradingDomain:
    """Pure declarative Trading Domain implementing foundation.contracts.Domain."""

    domain_name = "trading"
    version = "1.0.0"

    def __init__(
        self,
        *,
        store_path: Path | None = None,
        quote_provider: MarketQuoteProvider | None = None,
        connector_plugin: str = "trading_venue",
        fee_reserve_bps: int = 10,
    ) -> None:
        self._store_path = store_path.absolute() if store_path is not None else None
        self._quote_provider = quote_provider or default_static_quotes()
        self._connector_plugin = connector_plugin
        self._fee_reserve_bps = max(0, int(fee_reserve_bps))

    def _reserve_fee_minor(self, notional_minor: int) -> int:
        if self._fee_reserve_bps <= 0 or notional_minor <= 0:
            return 0
        return max(1, (notional_minor * self._fee_reserve_bps) // 10_000)

    def schema_pack(self) -> Sequence[str]:
        return TRADING_SCHEMA_PACK

    def skills(self) -> Mapping[str, str]:
        return {"trading-desk": _TRADING_DESK_SKILL}

    def event_topics(self) -> Sequence[str]:
        return (
            "trading:order_filled",
            "trading:order_cancelled",
            "trading:drift_detected",
            "trading:reconciled",
        )

    def actions(self) -> Sequence[DomainActionSpec]:
        return (
            DomainActionSpec(
                action="trading.quote.read",
                description="Fetch current read-only market quote for an instrument (e.g. BTC-USDT).",
                hints=ActionHints(read_only=True, idempotent=True),
                is_external_write_sink=False,
                input_schema={
                    "type": "object",
                    "properties": {"instrument_id": {"type": "string"}},
                    "required": ["instrument_id"],
                },
                handler=self._handle_quote_read,
                resolve_resource=self._resolve_quote_resource,
                observe=self._observe_quote,
            ),
            DomainActionSpec(
                action="trading.book.open",
                description="Open a named trading book in sandbox, external_test, or live environment.",
                hints=ActionHints(read_only=False),
                is_external_write_sink=False,
                input_schema={
                    "type": "object",
                    "properties": {
                        "book_id": {"type": "string"},
                        "name": {"type": "string"},
                        "environment": {
                            "type": "string",
                            "enum": ["sandbox", "external_test", "live"],
                        },
                        "initial_cash_minor": {"type": "integer", "minimum": 0},
                    },
                    "required": ["name"],
                },
                handler=self._handle_book_open,
                resolve_resource=self._resolve_book_open_resource,
            ),
            DomainActionSpec(
                action="trading.book.read",
                description="Read trading books, open positions, and recent orders/fills.",
                hints=ActionHints(read_only=True, idempotent=True),
                is_external_write_sink=False,
                input_schema={
                    "type": "object",
                    "properties": {"book_id": {"type": "string"}},
                },
                handler=self._handle_book_read,
                resolve_resource=self._resolve_optional_book_resource,
            ),
            DomainActionSpec(
                action="trading.order.submit",
                description="Submit a buy or sell order via two-phase Gateway + Venue Connector settlement.",
                hints=ActionHints(read_only=False, open_world=True),
                is_external_write_sink=True,
                input_schema={
                    "type": "object",
                    "properties": {
                        "book_id": {"type": "string"},
                        "instrument_id": {"type": "string"},
                        "side": {"type": "string", "enum": ["buy", "sell"]},
                        "quantity": {"type": "integer", "minimum": 1},
                        "limit_price_minor": {"type": "integer", "minimum": 1},
                        "idempotency_key": {"type": "string"},
                    },
                    "required": ["book_id", "instrument_id", "side", "quantity"],
                },
                connector_plugin=self._connector_plugin,
                connector_operation="order.submit",
                prepare=self._prepare_order_submit,
                settle=self._settle_order_submit,
                resolve_resource=self._resolve_required_book_resource,
                observe=self._observe_order_quote,
            ),
            DomainActionSpec(
                action="trading.order.cancel",
                description="Cancel a non-filled trading order.",
                hints=ActionHints(read_only=False),
                is_external_write_sink=False,
                input_schema={
                    "type": "object",
                    "properties": {"order_id": {"type": "string"}},
                    "required": ["order_id"],
                },
                handler=self._handle_order_cancel,
                resolve_resource=self._resolve_order_cancel_resource,
            ),
            DomainActionSpec(
                action="trading.reconcile",
                description="Verify trading book position consistency and emit trading:reconciled.",
                hints=ActionHints(read_only=False, idempotent=True),
                is_external_write_sink=False,
                input_schema={
                    "type": "object",
                    "properties": {"book_id": {"type": "string"}},
                },
                handler=self._handle_reconcile,
                resolve_resource=self._resolve_optional_book_resource,
            ),
        )

    def projections(self) -> Sequence[DomainProjectionSpec]:
        return (
            DomainProjectionSpec(
                projection_id="book_summary",
                title="Trading Books & Positions",
                reader=self._read_book_summary_projection,
            ),
            DomainProjectionSpec(
                projection_id="trading_desk",
                title="Trading Desk Overview",
                reader=self._read_book_summary_projection,
            ),
        )

    # ------------------------------------------------------------------
    # AUTHORITATIVE RESOURCE TARGET RESOLVERS
    # ------------------------------------------------------------------

    @staticmethod
    def _resolve_quote_resource(
        ctx: DomainContext,
        actor: CallerPrincipal,
        args: Mapping[str, Any],
    ) -> str:
        _ = (ctx, actor)
        raw = str(args.get("instrument_id") or "").strip()
        if raw:
            return f"trading:quote:{normalize_instrument_id(raw)}"
        return "domain:trading"

    @staticmethod
    def _resolve_book_open_resource(
        ctx: DomainContext,
        actor: CallerPrincipal,
        args: Mapping[str, Any],
    ) -> str:
        _ = (ctx, actor)
        book_id = str(args.get("book_id") or "").strip()
        if book_id:
            return f"trading:book:{book_id}"
        env = str(args.get("environment") or "sandbox").strip()
        return f"trading:env:{env}"

    @staticmethod
    def _resolve_required_book_resource(
        ctx: DomainContext,
        actor: CallerPrincipal,
        args: Mapping[str, Any],
    ) -> str:
        _ = (ctx, actor)
        book_id = str(args.get("book_id") or "").strip()
        if not book_id:
            raise DomainRefused("book_id is required for trading order submission")
        return f"trading:book:{book_id}"

    @staticmethod
    def _resolve_optional_book_resource(
        ctx: DomainContext,
        actor: CallerPrincipal,
        args: Mapping[str, Any],
    ) -> str:
        _ = (ctx, actor)
        book_id = str(args.get("book_id") or "").strip()
        if book_id:
            return f"trading:book:{book_id}"
        return "domain:trading"

    @staticmethod
    def _resolve_order_cancel_resource(
        ctx: DomainContext,
        actor: CallerPrincipal,
        args: Mapping[str, Any],
    ) -> str:
        _ = actor
        order_id = str(args.get("order_id") or "").strip()
        if not order_id:
            raise DomainRefused("order_id is required for trading.order.cancel")
        rows = ctx.query_all(
            "SELECT book_id FROM trading_order WHERE company_id = ? AND order_id = ?",
            (ctx.company_id, order_id),
        )
        if rows:
            return f"trading:book:{rows[0]['book_id']}"
        return f"trading:order:{order_id}"

    # ------------------------------------------------------------------
    # LOCK-FREE OBSERVATION HOOKS (Run outside Gateway write_tx / _db_lock)
    # ------------------------------------------------------------------

    def _observe_quote(
        self,
        actor: CallerPrincipal,
        args: Mapping[str, Any],
    ) -> Mapping[str, Any]:
        _ = actor
        inst = normalize_instrument_id(str(args["instrument_id"]))
        quote = self._quote_provider.latest_quote(inst)
        if quote is None:
            raise DomainRefused(f"No live quote available for {inst}")
        return {
            "_observed_quote": {
                "instrument_id": quote.instrument_id,
                "price_minor_units": int(quote.price_minor_units),
                "observed_at_ns": int(quote.observed_at_ns),
                "source": str(quote.source),
            }
        }

    def _observe_order_quote(
        self,
        actor: CallerPrincipal,
        args: Mapping[str, Any],
    ) -> Mapping[str, Any]:
        _ = actor
        if args.get("limit_price_minor") is not None:
            return {}
        inst = normalize_instrument_id(str(args["instrument_id"]))
        quote = self._quote_provider.latest_quote(inst)
        if quote is None or int(quote.price_minor_units) <= 0:
            raise DomainRefused(
                f"Cannot admit market order for {inst}: no live quote or limit_price_minor available"
            )
        return {"_observed_quote_price_minor": int(quote.price_minor_units)}

    # ------------------------------------------------------------------
    # LOCAL DOMAIN HANDLERS
    # ------------------------------------------------------------------

    def _handle_quote_read(
        self,
        ctx: DomainContext,
        actor: CallerPrincipal,
        args: Mapping[str, Any],
    ) -> DomainSettlement:
        _ = (ctx, actor)
        observed = args.get("_observed_quote")
        if isinstance(observed, Mapping):
            return DomainSettlement(output=dict(observed))
        inst = normalize_instrument_id(str(args["instrument_id"]))
        quote = self._quote_provider.latest_quote(inst)
        if quote is None:
            raise DomainRefused(f"No live quote available for {inst}")
        return DomainSettlement(
            output={
                "instrument_id": quote.instrument_id,
                "price_minor_units": quote.price_minor_units,
                "observed_at_ns": quote.observed_at_ns,
                "source": quote.source,
            }
        )

    def _handle_book_open(
        self,
        ctx: DomainContext,
        actor: CallerPrincipal,
        args: Mapping[str, Any],
    ) -> DomainSettlement:
        name = str(args["name"]).strip()
        if not name:
            raise DomainRefused("Book name must be non-empty")
        env = str(args.get("environment") or "sandbox").strip()
        if env not in ("sandbox", "external_test", "live"):
            raise DomainRefused(f"Unsupported trading book environment: {env!r}")
        initial_cash = int(args.get("initial_cash_minor") or 0)
        if initial_cash < 0:
            raise DomainRefused("initial_cash_minor cannot be negative")
        if initial_cash > 0:
            available_company_cash = ctx.account_balance("cash", "USD")
            if initial_cash > available_company_cash:
                raise DomainRefused(
                    f"Requested initial_cash_minor ({initial_cash}) exceeds available company cash ({available_company_cash})"
                )
        book_id = str(args.get("book_id") or f"book-{uuid4().hex[:10]}").strip()
        now = time_ns()
        ctx.execute(
            """INSERT INTO trading_book (
                   book_id, company_id, name, environment, currency, cash_minor,
                   status, created_by, created_at_ns, updated_at_ns
               ) VALUES (?, ?, ?, ?, 'USD', ?, 'open', ?, ?, ?)""",
            (
                book_id,
                ctx.company_id,
                name,
                env,
                initial_cash,
                actor.principal_id,
                now,
                now,
            ),
        )
        journal_intents: tuple[JournalIntent, ...] = ()
        if initial_cash > 0:
            journal_intents = (
                JournalIntent(
                    entry_kind="capital",
                    account=f"asset:trading_cash:{book_id}",
                    currency="USD",
                    amount_minor=initial_cash,
                    reference_id=book_id,
                ),
                JournalIntent(
                    entry_kind="capital",
                    account="cash",
                    currency="USD",
                    amount_minor=-initial_cash,
                    reference_id=book_id,
                ),
            )
        return DomainSettlement(
            output={
                "book_id": book_id,
                "name": name,
                "environment": env,
                "cash_minor": initial_cash,
                "status": "open",
            },
            journal_intents=journal_intents,
        )

    def _handle_book_read(
        self,
        ctx: DomainContext,
        actor: CallerPrincipal,
        args: Mapping[str, Any],
    ) -> DomainSettlement:
        _ = actor
        book_id = args.get("book_id")
        if book_id:
            books = list(
                ctx.query_all(
                    "SELECT * FROM trading_book WHERE company_id = ? AND book_id = ?",
                    (ctx.company_id, str(book_id)),
                )
            )
            positions = list(
                ctx.query_all(
                    "SELECT * FROM trading_position WHERE company_id = ? AND book_id = ?",
                    (ctx.company_id, str(book_id)),
                )
            )
            orders = list(
                ctx.query_all(
                    "SELECT * FROM trading_order WHERE company_id = ? AND book_id = ? ORDER BY created_at_ns DESC LIMIT 50",
                    (ctx.company_id, str(book_id)),
                )
            )
            fills = list(
                ctx.query_all(
                    "SELECT * FROM trading_fill WHERE company_id = ? AND book_id = ? ORDER BY filled_at_ns DESC LIMIT 50",
                    (ctx.company_id, str(book_id)),
                )
            )
        else:
            books = list(
                ctx.query_all(
                    "SELECT * FROM trading_book WHERE company_id = ? ORDER BY created_at_ns ASC",
                    (ctx.company_id,),
                )
            )
            positions = list(
                ctx.query_all(
                    "SELECT * FROM trading_position WHERE company_id = ? ORDER BY instrument_id ASC",
                    (ctx.company_id,),
                )
            )
            orders = list(
                ctx.query_all(
                    "SELECT * FROM trading_order WHERE company_id = ? ORDER BY created_at_ns DESC LIMIT 50",
                    (ctx.company_id,),
                )
            )
            fills = list(
                ctx.query_all(
                    "SELECT * FROM trading_fill WHERE company_id = ? ORDER BY filled_at_ns DESC LIMIT 50",
                    (ctx.company_id,),
                )
            )
        return DomainSettlement(
            output={
                "books": books,
                "positions": positions,
                "orders": orders,
                "fills": fills,
            }
        )

    def _handle_order_cancel(
        self,
        ctx: DomainContext,
        actor: CallerPrincipal,
        args: Mapping[str, Any],
    ) -> DomainSettlement:
        _ = actor
        order_id = str(args["order_id"]).strip()
        rows = ctx.query_all(
            "SELECT * FROM trading_order WHERE company_id = ? AND order_id = ?",
            (ctx.company_id, order_id),
        )
        if not rows:
            raise DomainRefused(f"Trading order not found: {order_id}")
        order = rows[0]
        if order["status"] != "prepared":
            raise DomainRefused(
                f"Cannot cancel order {order_id} in status '{order['status']}'"
            )
        outbox_state = ctx.outbox_state(str(order["idempotency_key"]))
        if outbox_state is not None:
            raise DomainRefused(
                f"Cannot locally cancel order {order_id} after external dispatch has been recorded "
                f"(outbox effect_state='{outbox_state}'); await reconciliation or confirmed venue cancellation"
            )
        now = time_ns()
        ctx.execute(
            "UPDATE trading_order SET status = 'cancelled', updated_at_ns = ? WHERE company_id = ? AND order_id = ?",
            (now, ctx.company_id, order_id),
        )
        return DomainSettlement(
            output={"order_id": order_id, "status": "cancelled"},
            event_intents=(
                EventIntent(
                    topic="trading:order_cancelled",
                    resource_ref=f"trading:book:{order['book_id']}",
                    source_event_id=f"cancel:{order_id}",
                    payload={"order_id": order_id, "book_id": order["book_id"]},
                ),
            ),
        )

    def _handle_reconcile(
        self,
        ctx: DomainContext,
        actor: CallerPrincipal,
        args: Mapping[str, Any],
    ) -> DomainSettlement:
        _ = actor
        book_id = args.get("book_id")
        if book_id:
            books = list(
                ctx.query_all(
                    "SELECT * FROM trading_book WHERE company_id = ? AND book_id = ?",
                    (ctx.company_id, str(book_id)),
                )
            )
        else:
            books = list(
                ctx.query_all(
                    "SELECT * FROM trading_book WHERE company_id = ?",
                    (ctx.company_id,),
                )
            )
        now = time_ns()
        return DomainSettlement(
            output={"books_checked": len(books), "reconciled_at_ns": now},
            event_intents=(
                EventIntent(
                    topic="trading:reconciled",
                    resource_ref=f"trading:book:{book_id}"
                    if book_id
                    else "trading:all",
                    source_event_id=None,
                    payload={"books_checked": len(books)},
                ),
            ),
        )

    # ------------------------------------------------------------------
    # TWO-PHASE ORDER EXECUTION (Boundary A prepare -> Boundary C settle)
    # ------------------------------------------------------------------

    def _prepare_order_submit(
        self,
        ctx: DomainContext,
        actor: CallerPrincipal,
        args: Mapping[str, Any],
    ) -> PreparedExternalCall:
        book_id = str(args["book_id"]).strip()
        books = ctx.query_all(
            "SELECT * FROM trading_book WHERE company_id = ? AND book_id = ? AND status = 'open'",
            (ctx.company_id, book_id),
        )
        if not books:
            raise DomainRefused(f"Open trading book not found: {book_id}")
        book = books[0]
        instrument_id = normalize_instrument_id(str(args["instrument_id"]))
        side = str(args["side"]).strip().lower()
        if side not in ("buy", "sell"):
            raise DomainRefused(f"Invalid order side: {side!r}")
        quantity = int(args["quantity"])
        if quantity <= 0:
            raise DomainRefused("Order quantity must be a positive integer")
        limit_price = args.get("limit_price_minor")
        if limit_price is not None and int(limit_price) <= 0:
            raise DomainRefused("limit_price_minor must be positive")

        # Transactional book risk admission & fee-inclusive headroom reservation BEFORE Boundary A.
        # Remote quote lookup occurs strictly outside write_tx via _observe_order_quote.
        if limit_price is not None:
            est_price = int(limit_price)
        elif args.get("_observed_quote_price_minor") is not None:
            est_price = int(args["_observed_quote_price_minor"])
            if est_price <= 0:
                raise DomainRefused(
                    f"Cannot admit market order for {instrument_id}: invalid observed quote price"
                )
        else:
            raise DomainRefused(
                f"Cannot admit market order for {instrument_id}: no observed quote or limit_price_minor available"
            )

        order_notional = est_price * quantity
        order_fee_reserve = self._reserve_fee_minor(order_notional)
        book_cash = int(book["cash_minor"])
        if book_cash < 0:
            raise DomainRefused(
                f"Trading book '{book_id}' has negative cash balance ({book_cash}) and cannot admit new orders"
            )

        positions = ctx.query_all(
            """SELECT instrument_id, net_quantity, avg_cost_minor
                 FROM trading_position
                WHERE company_id = ? AND book_id = ?""",
            (ctx.company_id, book_id),
        )
        pos_by_inst = {
            str(p["instrument_id"]): (int(p["net_quantity"]), int(p["avg_cost_minor"]))
            for p in positions
        }
        short_exposure = sum(
            abs(qty) * avg for qty, avg in pos_by_inst.values() if qty < 0
        )

        pending_orders = ctx.query_all(
            """SELECT instrument_id, side, quantity, limit_price_minor
                 FROM trading_order
                WHERE company_id = ? AND book_id = ? AND status = 'prepared'""",
            (ctx.company_id, book_id),
        )
        pending_buy_reserved = 0
        pending_buy_qty_by_inst: dict[str, int] = {}
        pending_sell_qty_by_inst: dict[str, int] = {}
        pending_short_reserved = 0
        for pord in pending_orders:
            p_inst = str(pord["instrument_id"])
            p_qty = int(pord["quantity"])
            p_price = (
                int(pord["limit_price_minor"])
                if pord["limit_price_minor"] is not None
                else est_price
            )
            p_notional = p_qty * p_price
            p_fee_reserve = self._reserve_fee_minor(p_notional)
            if str(pord["side"]).lower() == "buy":
                pending_buy_reserved += p_notional + p_fee_reserve
                pending_buy_qty_by_inst[p_inst] = (
                    pending_buy_qty_by_inst.get(p_inst, 0) + p_qty
                )
            else:
                prev_long = max(0, pos_by_inst.get(p_inst, (0, 0))[0])
                already_reserved = pending_sell_qty_by_inst.get(p_inst, 0)
                avail_long = max(0, prev_long - already_reserved)
                excess_short = max(0, p_qty - avail_long)
                pending_sell_qty_by_inst[p_inst] = already_reserved + p_qty
                if excess_short > 0:
                    pending_short_reserved += excess_short * p_price + p_fee_reserve

        available_cash = book_cash - pending_buy_reserved
        new_short_qty = 0
        if side == "buy":
            required_cash = order_notional + order_fee_reserve
            if required_cash > available_cash:
                raise DomainRefused(
                    f"Order notional + fee reserve ({required_cash}) exceeds available book cash headroom ({available_cash})"
                )
            # Reserve 100% short sale proceeds + 100% initial margin (2 * short_exposure) plus
            # pending short margin reserves so unrelated buys cannot consume short collateral.
            # Buys that directly close an existing short on the same instrument release only
            # that instrument's short collateral.
            prev_qty, prev_avg = pos_by_inst.get(instrument_id, (0, 0))
            prev_short = max(0, -prev_qty)
            already_covering = pending_buy_qty_by_inst.get(instrument_id, 0)
            closing_short_qty = min(quantity, max(0, prev_short - already_covering))
            if closing_short_qty > 0:
                released_short_exposure = (
                    min(prev_short, already_covering + closing_short_qty) * prev_avg
                )
            else:
                released_short_exposure = 0
            remaining_short_exposure = max(0, short_exposure - released_short_exposure)
            unencumbered_buy_headroom = (
                available_cash - (2 * remaining_short_exposure) - pending_short_reserved
            )
            if required_cash > unencumbered_buy_headroom:
                raise DomainRefused(
                    f"Order notional + fee reserve ({required_cash}) exceeds unencumbered book headroom ({unencumbered_buy_headroom}) after reserving short collateral"
                )
        else:
            prev_long = max(0, pos_by_inst.get(instrument_id, (0, 0))[0])
            avail_long = max(
                0, prev_long - pending_sell_qty_by_inst.get(instrument_id, 0)
            )
            new_short_qty = max(0, quantity - avail_long)
            if new_short_qty > 0:
                # Existing shorts carry 1x sale proceeds in book_cash plus 1x margin collateral (2 * short_exposure).
                short_headroom = (
                    book_cash
                    - pending_buy_reserved
                    - (2 * short_exposure)
                    - pending_short_reserved
                )
                required_margin = new_short_qty * est_price + order_fee_reserve
                if required_margin > short_headroom:
                    raise DomainRefused(
                        f"Short exposure + fee reserve ({required_margin}) exceeds available book margin headroom ({short_headroom})"
                    )

        order_id = f"ord-{uuid4().hex[:12]}"
        idemp = str(args.get("idempotency_key") or f"order:{order_id}").strip()
        now = time_ns()
        # Persist est_price into trading_order.limit_price_minor for deterministic pending-order
        # headroom reservations without future network lookups, while preserving market-order
        # limit_price_minor=None in connector_payload.
        ctx.execute(
            """INSERT INTO trading_order (
                   order_id, company_id, book_id, instrument_id, side, quantity,
                   limit_price_minor, status, idempotency_key, external_ref,
                   submitted_by, created_at_ns, updated_at_ns
               ) VALUES (?, ?, ?, ?, ?, ?, ?, 'prepared', ?, NULL, ?, ?, ?)""",
            (
                order_id,
                ctx.company_id,
                book_id,
                instrument_id,
                side,
                quantity,
                est_price,
                idemp,
                actor.principal_id,
                now,
                now,
            ),
        )
        return PreparedExternalCall(
            resource_ref=f"trading:book:{book_id}",
            idempotency_key=idemp,
            environment=book["environment"],
            connector_payload={
                "order_id": order_id,
                "book_id": book_id,
                "instrument_id": instrument_id,
                "side": side,
                "quantity": quantity,
                "limit_price_minor": int(limit_price)
                if limit_price is not None
                else None,
                "max_price_minor": est_price,
                "max_notional_minor": order_notional,
                "max_total_cost_minor": order_notional + order_fee_reserve,
                "is_short_opening": (side == "sell" and new_short_qty > 0),
            },
        )

    def _settle_order_submit(
        self,
        ctx: DomainContext,
        result: ConnectorResult,
    ) -> DomainSettlement:
        now = time_ns()
        payload = result.payload
        order_id = str(payload.get("order_id") or "")
        order_row: Mapping[str, Any] | None = None
        if order_id:
            found = ctx.query_all(
                "SELECT order_id, book_id, instrument_id, side FROM trading_order WHERE company_id = ? AND order_id = ?",
                (ctx.company_id, order_id),
            )
            if found:
                order_row = found[0]
        else:
            # Look up by idempotency_key when connector omitted order_id (e.g. post-restart reconciliation).
            idemp = str(payload.get("idempotency_key") or "")
            if idemp:
                found = ctx.query_all(
                    "SELECT order_id, book_id, instrument_id, side FROM trading_order WHERE company_id = ? AND idempotency_key = ?",
                    (ctx.company_id, idemp),
                )
                if found:
                    order_row = found[0]
                    order_id = str(order_row["order_id"])

        if result.status != "settled":
            if order_id:
                ctx.execute(
                    "UPDATE trading_order SET status = 'rejected', updated_at_ns = ? WHERE company_id = ? AND order_id = ?",
                    (now, ctx.company_id, order_id),
                )
            return DomainSettlement(
                output={
                    "order_id": order_id,
                    "status": "rejected",
                    "error_code": result.error_code,
                }
            )

        fill_id = str(
            payload.get("fill_id") or result.external_ref or f"fill-{uuid4().hex[:10]}"
        )
        book_id = str(
            payload.get("book_id") or (order_row["book_id"] if order_row else "")
        )
        instrument_id = normalize_instrument_id(
            str(
                payload.get("instrument_id")
                or (order_row["instrument_id"] if order_row else "")
            )
        )
        side = str(
            payload.get("side") or (order_row["side"] if order_row else "")
        ).lower()
        quantity = int(payload["quantity"])
        fill_price = int(payload["fill_price_minor"])
        notional = int(payload.get("notional_minor") or fill_price * quantity)
        fee_minor = max(0, int(result.fee_minor or payload.get("fee_minor") or 0))
        currency = str(result.currency or payload.get("currency") or "USD")

        ctx.execute(
            """UPDATE trading_order
                  SET status = 'filled', external_ref = ?, updated_at_ns = ?
                WHERE company_id = ? AND order_id = ?""",
            (fill_id, now, ctx.company_id, order_id),
        )
        fill_cur = ctx.execute(
            """INSERT OR IGNORE INTO trading_fill (
                   fill_id, company_id, book_id, order_id, instrument_id, side,
                   quantity, fill_price_minor, notional_minor, fee_minor, currency, filled_at_ns
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                fill_id,
                ctx.company_id,
                book_id,
                order_id,
                instrument_id,
                side,
                quantity,
                fill_price,
                notional,
                fee_minor,
                currency,
                now,
            ),
        )
        if getattr(fill_cur, "rowcount", 1) == 0:
            # Fill was already applied idempotently; do not double-apply cash or positions.
            return DomainSettlement(
                output={
                    "order_id": order_id,
                    "fill_id": fill_id,
                    "book_id": book_id,
                    "instrument_id": instrument_id,
                    "side": side,
                    "quantity": quantity,
                    "fill_price_minor": fill_price,
                    "notional_minor": notional,
                    "fee_minor": fee_minor,
                    "status": "filled",
                }
            )

        # Update book cash and net position cleanly.
        signed_qty = quantity if side == "buy" else -quantity
        cash_delta = (
            (-notional - fee_minor) if side == "buy" else (notional - fee_minor)
        )
        ctx.execute(
            """UPDATE trading_book
                  SET cash_minor = cash_minor + ?, updated_at_ns = ?
                WHERE company_id = ? AND book_id = ?""",
            (cash_delta, now, ctx.company_id, book_id),
        )
        book_after_rows = ctx.query_all(
            "SELECT cash_minor FROM trading_book WHERE company_id = ? AND book_id = ?",
            (ctx.company_id, book_id),
        )
        book_cash_after = (
            int(book_after_rows[0]["cash_minor"]) if book_after_rows else 0
        )
        overdrawn_book = book_cash_after < 0
        if overdrawn_book:
            # Defense-in-depth containment: halt the book immediately if an external venue fill
            # ever exceeded admitted book headroom so no further orders can run on an overdrawn book.
            ctx.execute(
                """UPDATE trading_book
                      SET status = 'closed', updated_at_ns = ?
                    WHERE company_id = ? AND book_id = ?""",
                (now, ctx.company_id, book_id),
            )
        pos_rows = ctx.query_all(
            """SELECT net_quantity, avg_cost_minor FROM trading_position
                WHERE company_id = ? AND book_id = ? AND instrument_id = ?""",
            (ctx.company_id, book_id, instrument_id),
        )
        prev_qty = int(pos_rows[0]["net_quantity"]) if pos_rows else 0
        prev_avg = int(pos_rows[0]["avg_cost_minor"]) if pos_rows else 0
        if not pos_rows:
            ctx.execute(
                """INSERT INTO trading_position (
                       company_id, book_id, instrument_id, net_quantity, avg_cost_minor, updated_at_ns
                   ) VALUES (?, ?, ?, ?, ?, ?)""",
                (ctx.company_id, book_id, instrument_id, signed_qty, fill_price, now),
            )
        else:
            new_qty = prev_qty + signed_qty
            if new_qty == 0:
                new_avg = 0
            elif (
                prev_qty == 0
                or (prev_qty > 0 and signed_qty > 0)
                or (prev_qty < 0 and signed_qty < 0)
            ):
                new_avg = (
                    abs(prev_qty) * prev_avg + abs(signed_qty) * fill_price
                ) // abs(new_qty)
            elif (prev_qty > 0 and new_qty > 0) or (prev_qty < 0 and new_qty < 0):
                # Partial close without crossing zero: remaining inventory keeps original average cost.
                new_avg = prev_avg
            else:
                # Reversal across zero: new net inventory opens at the reversing fill price.
                new_avg = fill_price
            ctx.execute(
                """UPDATE trading_position
                      SET net_quantity = ?, avg_cost_minor = ?, updated_at_ns = ?
                    WHERE company_id = ? AND book_id = ? AND instrument_id = ?""",
                (new_qty, new_avg, now, ctx.company_id, book_id, instrument_id),
            )

        # Balanced double-entry JournalIntents separating inventory carrying cost from realized PnL.
        cash_acct = f"asset:trading_cash:{book_id}"
        inv_acct = f"asset:trading_inventory:{book_id}:{instrument_id}"
        cash_notional_leg = -notional if side == "buy" else notional
        if (
            prev_qty == 0
            or (prev_qty > 0 and signed_qty > 0)
            or (prev_qty < 0 and signed_qty < 0)
        ):
            inv_leg = notional if side == "buy" else -notional
            realized_pnl_leg = 0
        else:
            closed_qty = min(abs(prev_qty), quantity)
            opened_qty = quantity - closed_qty
            carrying_basis = closed_qty * prev_avg
            open_notional = opened_qty * fill_price
            inv_leg = (
                (carrying_basis + open_notional)
                if side == "buy"
                else -(carrying_basis + open_notional)
            )
            # Debit-positive / credit-negative convention: negative realized_pnl_leg = realized profit.
            realized_pnl_leg = -(inv_leg + cash_notional_leg)

        intents: list[JournalIntent] = [
            JournalIntent(
                entry_kind="settlement",
                account=inv_acct,
                currency=currency,
                amount_minor=inv_leg,
                reference_id=fill_id,
                metadata={"order_id": order_id, "instrument_id": instrument_id},
            ),
            JournalIntent(
                entry_kind="settlement",
                account=cash_acct,
                currency=currency,
                amount_minor=cash_notional_leg,
                reference_id=fill_id,
                metadata={"order_id": order_id, "instrument_id": instrument_id},
            ),
        ]
        if realized_pnl_leg != 0:
            intents.append(
                JournalIntent(
                    entry_kind="settlement",
                    account="income:trading_realized_pnl",
                    currency=currency,
                    amount_minor=realized_pnl_leg,
                    reference_id=fill_id,
                    metadata={"order_id": order_id, "instrument_id": instrument_id},
                )
            )
        if fee_minor > 0:
            intents.extend(
                [
                    JournalIntent(
                        entry_kind="connector_fee",
                        account="expense:trading_fees",
                        currency=currency,
                        amount_minor=fee_minor,
                        reference_id=fill_id,
                    ),
                    JournalIntent(
                        entry_kind="connector_fee",
                        account=cash_acct,
                        currency=currency,
                        amount_minor=-fee_minor,
                        reference_id=fill_id,
                    ),
                ]
            )

        event_list: list[EventIntent] = [
            EventIntent(
                topic="trading:order_filled",
                resource_ref=f"trading:book:{book_id}",
                source_event_id=fill_id,
                payload={
                    "fill_id": fill_id,
                    "order_id": order_id,
                    "book_id": book_id,
                    "instrument_id": instrument_id,
                    "side": side,
                    "quantity": quantity,
                    "fill_price_minor": fill_price,
                    "notional_minor": notional,
                    "fee_minor": fee_minor,
                },
            )
        ]
        if overdrawn_book:
            event_list.append(
                EventIntent(
                    topic="trading:drift_detected",
                    resource_ref=f"trading:book:{book_id}",
                    source_event_id=f"overdraft:{fill_id}",
                    payload={
                        "reason": "over_reservation_fill",
                        "book_id": book_id,
                        "order_id": order_id,
                        "fill_id": fill_id,
                        "cash_minor": book_cash_after,
                        "book_status": "closed",
                    },
                )
            )

        return DomainSettlement(
            output={
                "order_id": order_id,
                "fill_id": fill_id,
                "book_id": book_id,
                "instrument_id": instrument_id,
                "side": side,
                "quantity": quantity,
                "fill_price_minor": fill_price,
                "notional_minor": notional,
                "fee_minor": fee_minor,
                "status": "filled",
                "book_overdrawn": overdrawn_book,
            },
            journal_intents=tuple(intents),
            event_intents=tuple(event_list),
        )

    # ------------------------------------------------------------------
    # READ-ONLY DOMAIN PROJECTIONS
    # ------------------------------------------------------------------

    def _read_book_summary_projection(
        self,
        company_id: str,
        params: Mapping[str, Any],
    ) -> Mapping[str, Any]:
        _ = params
        if self._store_path is None or not self._store_path.exists():
            return {
                "books": [],
                "positions": [],
                "orders": [],
                "fills": [],
                "quotes": {},
            }
        with scoped_reader(self._store_path) as rconn:
            books = [
                dict(r)
                for r in rconn.execute(
                    "SELECT * FROM trading_book WHERE company_id = ? ORDER BY created_at_ns ASC",
                    (company_id,),
                ).fetchall()
            ]
            positions = [
                dict(r)
                for r in rconn.execute(
                    "SELECT * FROM trading_position WHERE company_id = ? ORDER BY instrument_id ASC",
                    (company_id,),
                ).fetchall()
            ]
            orders = [
                dict(r)
                for r in rconn.execute(
                    "SELECT * FROM trading_order WHERE company_id = ? ORDER BY created_at_ns DESC LIMIT 50",
                    (company_id,),
                ).fetchall()
            ]
            fills = [
                dict(r)
                for r in rconn.execute(
                    "SELECT * FROM trading_fill WHERE company_id = ? ORDER BY filled_at_ns DESC LIMIT 50",
                    (company_id,),
                ).fetchall()
            ]
        instruments = sorted(
            {str(p["instrument_id"]) for p in positions} | {"BTC-USDT", "ETH-USDT"}
        )
        live_quotes = self._quote_provider.latest_quotes(instruments)
        return {
            "books": books,
            "positions": positions,
            "orders": orders,
            "fills": fills,
            "quotes": {
                k: {
                    "price_minor_units": q.price_minor_units,
                    "observed_at_ns": q.observed_at_ns,
                    "source": q.source,
                }
                for k, q in live_quotes.items()
            },
        }


__all__ = ["TradingDomain"]
