"""Server-bound Outer Capability Broker tools for autonomous Company Trading shifts."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from hashlib import sha256
from time import time_ns
from typing import Any
from uuid import uuid4

from ..agent_runtime.protocol import ToolSpec
from ..runtime.work_kernel import register_responsibility, set_condition
from ..storage.db import open_reader, read_tx, write_uow
from ..writer_lease import WriterLease
from .domain import (
    _SELECT_BINDING_COLS,
    ENV_LIVE,
    ENV_PAPER,
    ExecutionBinding,
    ExecutionTierRefused,
    TIER_COMPANY_LIVE,
    TIER_COMPANY_PAPER,
    _row_to_binding,
)
from .execution import PaperExecution, PaperIntent, VenueRefused
from .external_venue import ExternalVenueAdapter
from .ledger import (
    _assert_active_agent,
    _compute_unified_book_metrics_in_tx,
    cancel_company_paper_book_order,
    cancel_refused_managed_paper_order,
    read_trading_book_state_from_db,
    reconcile_managed_paper_orders,
    submit_company_paper_book_order,
)
from .migration import propose_paper_to_live_migration
from .nautilus_paper import CONNECTOR as NAUTILUS_CONNECTOR
from .quotes import (
    MarketQuoteProvider,
    QuoteRefused,
    normalize_instrument_id,
    to_venue_symbol,
)
from .reconcile import submit_company_live_book_order
from .risk import require_trading_risk_clear

_ALLOWED_SCHEDULE_DUTIES = frozenset(
    {
        "quant.paper_decision",
        "trading.decision",
        "quant.reconcile",
        "trading.reconcile",
        "quant.agent_sandbox",
        "trading.agent_sandbox",
    }
)
_MIN_SHIFT_DELAY_SECONDS = 60
_MAX_SHIFT_DELAY_SECONDS = 86_400
_ALLOWED_CANCEL_REASONS = frozenset(
    {
        "agent_cancelled",
        "risk_limit",
        "quote_stale",
        "rebalance",
        "manual_cancel",
    }
)


def opaque_trading_action_id(company_id: str, scope_id: str, raw_action_id: str) -> str:
    """Derive a deterministic opaque order action ID so raw LLM text never reaches ledgers or Board projections."""
    if not isinstance(raw_action_id, str) or not raw_action_id.strip():
        raise ExecutionTierRefused("action_id must be a non-empty string")
    digest = sha256(
        f"sourdough:trading-action-id:v1\x1f{company_id}\x1f{scope_id}\x1f{raw_action_id.strip()}".encode(
            "utf-8"
        )
    ).hexdigest()[:16]
    return f"ordact:{digest}"


READ_MARKET_QUOTE_SPEC = ToolSpec(
    name="read_market_quote",
    description="Read the latest authoritative market price quote for an instrument from the host quote feed.",
    parameters={
        "type": "object",
        "properties": {
            "instrument_id": {
                "type": "string",
                "description": "Instrument identifier such as BTC-USDT or ETH-USDT.",
            }
        },
        "required": ["instrument_id"],
    },
)

READ_TRADING_BOOKS_SPEC = ToolSpec(
    name="read_trading_books",
    description="Inspect active Company Paper or Company Live trading books, NAV, cash, exposure, and open positions.",
    parameters={
        "type": "object",
        "properties": {
            "environment": {
                "type": "string",
                "enum": ["paper", "live"],
                "description": "Execution environment to inspect ('paper' or 'live').",
            }
        },
        "required": [],
    },
)

COMPANY_TRADING_TOOL_SPECS: tuple[ToolSpec, ...] = (
    READ_MARKET_QUOTE_SPEC,
    READ_TRADING_BOOKS_SPEC,
    ToolSpec(
        name="submit_company_paper_order",
        description="Submit a simulated order into an active Company Paper Book using authoritative host market quotes.",
        parameters={
            "type": "object",
            "properties": {
                "binding_id": {"type": "string"},
                "action_id": {"type": "string"},
                "instrument_id": {"type": "string"},
                "side": {"type": "string", "enum": ["buy", "sell"]},
                "quantity": {"type": "integer"},
                "limit_minor_units": {"type": "integer"},
                "fill_mode": {"type": "string", "enum": ["immediate", "resting"]},
            },
            "required": [
                "binding_id",
                "action_id",
                "instrument_id",
                "side",
                "quantity",
                "limit_minor_units",
            ],
        },
        flow_class="external_write_sink",
    ),
    ToolSpec(
        name="cancel_company_paper_order",
        description="Cancel an open resting order in an active Company Paper Book.",
        parameters={
            "type": "object",
            "properties": {
                "binding_id": {"type": "string"},
                "order_id": {"type": "string"},
                "reason": {"type": "string"},
            },
            "required": ["binding_id", "order_id"],
        },
        flow_class="external_write_sink",
    ),
    ToolSpec(
        name="submit_company_live_order",
        description="Submit a real-capital order to a Board-activated Company Live venue through the crash-safe two-phase outbox.",
        parameters={
            "type": "object",
            "properties": {
                "binding_id": {"type": "string"},
                "action_id": {"type": "string"},
                "instrument_id": {"type": "string"},
                "side": {"type": "string", "enum": ["buy", "sell"]},
                "quantity": {"type": "integer"},
                "limit_minor_units": {"type": "integer"},
                "time_in_force": {"type": "string", "enum": ["IOC", "GTC"]},
            },
            "required": [
                "binding_id",
                "action_id",
                "instrument_id",
                "side",
                "quantity",
                "limit_minor_units",
            ],
        },
        flow_class="external_write_sink",
    ),
    ToolSpec(
        name="propose_live_migration",
        description="Recommend a soak-ready Company Paper Book for Board-approved Clean Start Live migration (never activates live directly).",
        parameters={
            "type": "object",
            "properties": {
                "source_paper_binding_id": {"type": "string"},
                "target_live_binding_id": {"type": "string"},
                "qualification_receipt_id": {"type": "string"},
                "reason": {"type": "string"},
                "migration_mode": {
                    "type": "string",
                    "enum": ["clean_start", "drain_incumbent"],
                },
                "source_paper_disposition": {
                    "type": "string",
                    "enum": ["keep_shadow", "retire_source"],
                },
            },
            "required": [
                "source_paper_binding_id",
                "target_live_binding_id",
                "qualification_receipt_id",
            ],
        },
        flow_class="external_write_sink",
    ),
    ToolSpec(
        name="schedule_next_shift",
        description="Arm a bounded timer condition so the resident runtime wakes this agent for its next autonomous trading or reconciliation shift.",
        parameters={
            "type": "object",
            "properties": {
                "delay_seconds": {"type": "integer"},
                "duty_kind": {
                    "type": "string",
                    "enum": [
                        "quant.paper_decision",
                        "trading.decision",
                        "quant.reconcile",
                        "trading.reconcile",
                    ],
                },
            },
            "required": ["delay_seconds", "duty_kind"],
        },
    ),
)

_FORBIDDEN_IDENTITY_KEYS = frozenset(
    {"agent_id", "actor_id", "company_id", "run_id", "created_by_agent_id"}
)


def read_trading_books_summary(
    store_path: Any, company_id: str, *, environment: str = ENV_PAPER
) -> dict[str, Any]:
    """Read-only summary of all trading books in the requested environment."""
    if environment not in (ENV_PAPER, ENV_LIVE):
        raise ExecutionTierRefused("environment must be 'paper' or 'live'")
    target_tier = TIER_COMPANY_LIVE if environment == ENV_LIVE else TIER_COMPANY_PAPER
    with closing(open_reader(store_path)) as db, read_tx(db):
        rows = db.execute(
            """SELECT binding_id FROM execution_environment_binding
               WHERE company_id = ? AND tier = ? AND environment = ?
               ORDER BY CASE status WHEN 'active' THEN 0 ELSE 1 END, created_at_ns ASC""",
            (company_id, target_tier, environment),
        ).fetchall()
        books: list[dict[str, Any]] = []
        for (bid,) in rows:
            st = read_trading_book_state_from_db(db, company_id, str(bid))
            if st is None:
                continue
            books.append(
                {
                    "binding_id": st["binding_id"],
                    "account_id": st["account_id"],
                    "book_name": st["book_name"],
                    "environment": st["environment"],
                    "role": st["role"],
                    "status": st["status"],
                    "currency": st["currency"],
                    "nav_minor_units": st["nav_minor_units"],
                    "cash_minor_units": st["cash_minor_units"],
                    "gross_exposure_minor_units": st["gross_exposure_minor_units"],
                    "exposure_limit_minor_units": st["exposure_limit_minor_units"],
                    "return_pct": st["return_pct"],
                    "fill_count": st["fill_count"],
                    "soak_ready": st["soak_ready"],
                    "positions": st["positions"],
                }
            )
    return {"environment": environment, "books": books}


@dataclass(frozen=True)
class CompanyTradingTools:
    """Server-bound Outer Capability Broker handler for autonomous Company Trading shifts.

    Identity (`agent_id`, `company_id`, `run_id`) and market quotes are bound strictly by
    the host runtime so agents can never spoof actors, fabricate market prices, or bypass
    Board approval for Live activation.
    """

    writer: WriterLease
    agent_id: str
    run_id: str
    quote_provider: MarketQuoteProvider | None = None
    live_venue_resolver: Callable[[str], ExternalVenueAdapter | None] | None = None
    managed_paper_venue: PaperExecution | None = None
    tx_lock: object | None = None
    max_quote_age_ns: int = 60 * 10**9
    clock: Callable[[], int] = time_ns

    def _read_active_paper_binding(
        self, binding_id: str
    ) -> tuple[ExecutionBinding | None, bool, dict[str, int] | None]:
        with closing(open_reader(self.writer.store)) as db, read_tx(db):
            row = db.execute(
                f"""{_SELECT_BINDING_COLS}
                    WHERE company_id = ? AND binding_id = ? AND tier = ? AND status = 'active'""",
                (self.writer.company_id, binding_id, TIER_COMPANY_PAPER),
            ).fetchone()
            if row is None:
                return None, False, None
            binding = _row_to_binding(row)
            return binding, True, _compute_unified_book_metrics_in_tx(db, binding)

    def _submit_managed_paper_order(
        self,
        binding: ExecutionBinding,
        metrics_before: dict[str, int],
        *,
        opaque_action_id: str,
        instrument_id: str,
        side: str,
        quantity: int,
        limit_minor_units: int,
        fill_mode: str,
    ) -> dict[str, Any]:
        if self.managed_paper_venue is None:
            raise ExecutionTierRefused(
                "Managed Nautilus paper binding requires an active managed paper venue"
            )
        if side != "buy" or fill_mode != "immediate":
            raise ExecutionTierRefused(
                "Managed Nautilus paper venue only supports immediate buy limit orders"
            )
        try:
            norm_instrument = normalize_instrument_id(instrument_id)
        except QuoteRefused as exc:
            raise ExecutionTierRefused(str(exc)) from exc
        if type(quantity) is not int or quantity <= 0:
            raise ExecutionTierRefused("quantity must be a positive integer")
        if type(limit_minor_units) is not int or limit_minor_units <= 0:
            raise ExecutionTierRefused("limit_minor_units must be a positive integer")

        venue = self.managed_paper_venue
        venue_order_id = f"cpbo-{opaque_action_id.removeprefix('ordact:')}"

        def _dispatch_and_reconcile_managed(
            target_venue_order_id: str,
            target_intent: PaperIntent,
        ) -> None:
            try:
                venue.submit(target_venue_order_id, binding.account_id, target_intent)
            except TimeoutError as exc:
                raise ExecutionTierRefused(
                    f"Managed paper venue submission timed out; order '{target_venue_order_id}' "
                    "remains open pending reconciliation"
                ) from exc
            except VenueRefused as exc:
                reconcile_managed_paper_orders(
                    self.writer,
                    venue,
                    binding_id=binding.binding_id,
                    action_id=opaque_action_id,
                    now_ns=self.clock(),
                    tx_lock=self.tx_lock,
                )
                cancel_refused_managed_paper_order(
                    self.writer,
                    binding_id=binding.binding_id,
                    actor_id=self.agent_id,
                    action_id=opaque_action_id,
                    now_ns=self.clock(),
                    tx_lock=self.tx_lock,
                )
                raise ExecutionTierRefused(str(exc)) from exc
            reconcile_managed_paper_orders(
                self.writer,
                venue,
                binding_id=binding.binding_id,
                action_id=opaque_action_id,
                now_ns=self.clock(),
                tx_lock=self.tx_lock,
            )

        with closing(open_reader(self.writer.store)) as db, read_tx(db):
            _assert_active_agent(db, self.writer.company_id, self.agent_id)
            require_trading_risk_clear(db, self.writer.company_id, ENV_PAPER)
            existing = db.execute(
                """SELECT status, instrument_id, side, quantity, limit_minor_units,
                          external_order_id
                   FROM trading_book_order
                   WHERE binding_id = ? AND environment = ? AND action_id = ?""",
                (binding.binding_id, binding.environment, opaque_action_id),
            ).fetchone()
            other_open = db.execute(
                """SELECT 1 FROM trading_book_order
                   WHERE binding_id = ? AND environment = ? AND status = 'open'
                     AND action_id != ?
                   LIMIT 1""",
                (binding.binding_id, binding.environment, opaque_action_id),
            ).fetchone()
        if existing is not None:
            ex_status = str(existing[0])
            ex_terms = (
                str(existing[1]),
                str(existing[2]),
                int(existing[3]),
                int(existing[4]),
            )
            if ex_terms != (norm_instrument, side, quantity, limit_minor_units):
                raise ExecutionTierRefused(
                    "action_id already used for a different company paper order"
                )
            if ex_status == "open":
                reconcile_managed_paper_orders(
                    self.writer,
                    venue,
                    binding_id=binding.binding_id,
                    action_id=opaque_action_id,
                    now_ns=self.clock(),
                    tx_lock=self.tx_lock,
                )
                with closing(open_reader(self.writer.store)) as db, read_tx(db):
                    still_open_row = db.execute(
                        """SELECT status FROM trading_book_order
                           WHERE binding_id = ? AND environment = ? AND action_id = ?""",
                        (binding.binding_id, binding.environment, opaque_action_id),
                    ).fetchone()
                if still_open_row is not None and str(still_open_row[0]) == "open":
                    # Recover persisted intent that may have crashed before venue.submit
                    # completed by dispatching idempotently under its original venue ID.
                    recovery_order_id = (
                        str(existing[5]) if existing[5] else venue_order_id
                    )
                    recovery_intent = PaperIntent(
                        action_id=opaque_action_id,
                        instrument_rules_digest=binding.instrument_rules_digest,
                        quantity=quantity,
                        limit_minor_units=limit_minor_units,
                    )
                    _dispatch_and_reconcile_managed(recovery_order_id, recovery_intent)
            return submit_company_paper_book_order(
                self.writer,
                binding_id=binding.binding_id,
                actor_id=self.agent_id,
                action_id=opaque_action_id,
                instrument_id=norm_instrument,
                side=side,
                quantity=quantity,
                limit_minor_units=limit_minor_units,
                market_price_minor_units=limit_minor_units,
                quote_observed_at_ns=self.clock(),
                fill_mode=fill_mode,
                run_id=self.run_id,
                now_ns=self.clock(),
                tx_lock=self.tx_lock,
            )

        # Security P2: Reconcile any prior unresolved managed order and fail closed
        # before admitting a new order so in-flight venue exposure cannot stack.
        if other_open is not None:
            reconcile_managed_paper_orders(
                self.writer,
                venue,
                binding_id=binding.binding_id,
                now_ns=self.clock(),
                tx_lock=self.tx_lock,
            )
            with closing(open_reader(self.writer.store)) as db, read_tx(db):
                still_open = db.execute(
                    """SELECT 1 FROM trading_book_order
                       WHERE binding_id = ? AND environment = ? AND status = 'open'
                       LIMIT 1""",
                    (binding.binding_id, binding.environment),
                ).fetchone()
            if still_open is not None:
                raise ExecutionTierRefused(
                    "Managed paper book has an unresolved order; reconcile before submitting new orders"
                )

        # Compute settlement-equivalent projected exposure by marking existing
        # position in norm_instrument at limit_minor_units before dispatch.
        with closing(open_reader(self.writer.store)) as db, read_tx(db):
            metrics_at_limit = _compute_unified_book_metrics_in_tx(
                db, binding, mark_prices={norm_instrument: limit_minor_units}
            )
        notional = quantity * limit_minor_units
        if notional > metrics_at_limit["cash_minor_units"]:
            raise ExecutionTierRefused(
                "Company paper book order exceeds available virtual cash"
            )
        if (
            metrics_at_limit["gross_exposure_minor_units"] + notional
            > binding.exposure_limit_minor_units
        ):
            raise ExecutionTierRefused(
                "Company paper book order exceeds exposure limit"
            )

        try:
            observed_account = venue.observe_account(binding.account_id)
            if (
                observed_account.destination_id != binding.destination_id
                or observed_account.connector_revision != binding.connector_revision
                or observed_account.instrument_rules_digest
                != binding.instrument_rules_digest
                or observed_account.currency != binding.currency
            ):
                raise ExecutionTierRefused(
                    "Managed paper venue account does not match the active binding"
                )
            sizing = venue.observe_order_sizing(binding.account_id)
            if sizing is None:
                raise ExecutionTierRefused(
                    "Managed paper venue order sizing is unavailable"
                )
            try:
                req_sym = to_venue_symbol(norm_instrument)
                venue_sym = to_venue_symbol(sizing.instrument)
            except QuoteRefused as exc:
                raise ExecutionTierRefused(str(exc)) from exc
            if req_sym != venue_sym:
                raise ExecutionTierRefused(
                    f"Instrument '{norm_instrument}' does not match managed venue instrument '{sizing.instrument}'"
                )
            venue_quote = venue.observe_quote(binding.account_id)
            intent = PaperIntent(
                action_id=opaque_action_id,
                instrument_rules_digest=binding.instrument_rules_digest,
                quantity=quantity,
                limit_minor_units=limit_minor_units,
            )
            venue.check_order_terms(binding.account_id, intent)
        except (VenueRefused, TimeoutError) as exc:
            raise ExecutionTierRefused(str(exc)) from exc

        # Phase 1: Durably persist the open order intent BEFORE dispatching to the
        # managed venue so any TimeoutError or crash retains exposure reservation
        # and preserves the exact requested quantity across partial fills.
        open_now = self.clock()
        submit_company_paper_book_order(
            self.writer,
            binding_id=binding.binding_id,
            actor_id=self.agent_id,
            action_id=opaque_action_id,
            instrument_id=norm_instrument,
            side=side,
            quantity=quantity,
            limit_minor_units=limit_minor_units,
            market_price_minor_units=venue_quote,
            quote_observed_at_ns=open_now,
            fill_mode="resting",
            run_id=self.run_id,
            now_ns=open_now,
            external_order_id=venue_order_id,
            tx_lock=self.tx_lock,
        )

        # Phase 2 & 3: Dispatch to managed venue and settle through canonical reconciliation.
        _dispatch_and_reconcile_managed(venue_order_id, intent)
        settled = submit_company_paper_book_order(
            self.writer,
            binding_id=binding.binding_id,
            actor_id=self.agent_id,
            action_id=opaque_action_id,
            instrument_id=norm_instrument,
            side=side,
            quantity=quantity,
            limit_minor_units=limit_minor_units,
            market_price_minor_units=venue_quote,
            quote_observed_at_ns=open_now,
            fill_mode="resting",
            run_id=self.run_id,
            now_ns=self.clock(),
            external_order_id=venue_order_id,
            tx_lock=self.tx_lock,
        )
        return settled | {"replayed": False}

    def _require_fresh_quote(
        self, instrument_id: str, *, max_age_ns: int
    ) -> dict[str, Any]:
        if self.quote_provider is None:
            raise ExecutionTierRefused(
                "No authoritative MarketQuoteProvider is configured on this runtime"
            )
        try:
            norm = normalize_instrument_id(instrument_id)
        except QuoteRefused as exc:
            raise ExecutionTierRefused(str(exc)) from exc
        quote = self.quote_provider.latest_quote(norm)
        now = self.clock()
        if quote is None:
            raise ExecutionTierRefused(
                f"No market quote available for '{norm}' from host quote provider"
            )
        if not quote.is_fresh(now_ns=now, max_age_ns=max_age_ns):
            raise ExecutionTierRefused(
                f"Market quote for '{norm}' is stale and cannot be used for execution"
            )
        return {
            "instrument_id": quote.instrument_id,
            "price_minor_units": quote.price_minor_units,
            "observed_at_ns": quote.observed_at_ns,
            "source": quote.source,
        }

    def invoke(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(arguments, dict):
            raise ExecutionTierRefused("Expected JSON object tool arguments")
        if _FORBIDDEN_IDENTITY_KEYS & set(arguments):
            raise ExecutionTierRefused(
                "Server-bound identity fields cannot be supplied in trading tool arguments"
            )

        if name == "read_market_quote":
            if set(arguments) != {"instrument_id"}:
                raise ExecutionTierRefused("Invalid read_market_quote arguments")
            if self.managed_paper_venue is not None:
                try:
                    norm = normalize_instrument_id(arguments["instrument_id"])
                    req_sym = to_venue_symbol(norm)
                except QuoteRefused as exc:
                    raise ExecutionTierRefused(str(exc)) from exc
                with closing(open_reader(self.writer.store)) as db, read_tx(db):
                    managed_rows = db.execute(
                        """SELECT account_id FROM execution_environment_binding
                           WHERE company_id = ? AND tier = ? AND environment = ?
                             AND status = 'active' AND connector_revision = ?""",
                        (
                            self.writer.company_id,
                            TIER_COMPANY_PAPER,
                            ENV_PAPER,
                            NAUTILUS_CONNECTOR,
                        ),
                    ).fetchall()
                for (acct_id,) in managed_rows:
                    try:
                        sizing = self.managed_paper_venue.observe_order_sizing(
                            str(acct_id)
                        )
                        if (
                            sizing is not None
                            and to_venue_symbol(sizing.instrument) == req_sym
                        ):
                            venue_price = self.managed_paper_venue.observe_quote(
                                str(acct_id)
                            )
                            return {
                                "instrument_id": norm,
                                "price_minor_units": venue_price,
                                "observed_at_ns": self.clock(),
                                "source": "nautilus_managed_venue",
                                "quote_currency": sizing.quote_currency,
                                "quote_units_per_whole": sizing.quote_units_per_whole,
                                "base_units_per_lot": sizing.base_units_per_lot,
                                "price_step_per_lot": sizing.price_step_per_lot,
                                "minimum_lots": sizing.minimum_lots,
                                "minimum_notional": sizing.minimum_notional,
                            }
                    except (VenueRefused, QuoteRefused, TimeoutError):
                        continue
            return self._require_fresh_quote(
                arguments["instrument_id"], max_age_ns=self.max_quote_age_ns
            )

        if name == "read_trading_books":
            if not set(arguments).issubset({"environment"}):
                raise ExecutionTierRefused("Invalid read_trading_books arguments")
            env = str(arguments.get("environment", ENV_PAPER)).strip().lower()
            return read_trading_books_summary(
                self.writer.store, self.writer.company_id, environment=env
            )

        if name == "submit_company_paper_order":
            allowed = {
                "binding_id",
                "action_id",
                "instrument_id",
                "side",
                "quantity",
                "limit_minor_units",
                "fill_mode",
            }
            required = {
                "binding_id",
                "action_id",
                "instrument_id",
                "side",
                "quantity",
                "limit_minor_units",
            }
            if not set(arguments).issubset(allowed) or not required.issubset(arguments):
                raise ExecutionTierRefused(
                    "Invalid submit_company_paper_order arguments"
                )
            opaque_action_id = opaque_trading_action_id(
                self.writer.company_id,
                str(arguments["binding_id"]),
                arguments["action_id"],
            )
            binding, found_binding, metrics_before = self._read_active_paper_binding(
                str(arguments["binding_id"])
            )
            if (
                found_binding
                and binding is not None
                and metrics_before is not None
                and binding.connector_revision == NAUTILUS_CONNECTOR
            ):
                return self._submit_managed_paper_order(
                    binding,
                    metrics_before,
                    opaque_action_id=opaque_action_id,
                    instrument_id=arguments["instrument_id"],
                    side=arguments["side"],
                    quantity=arguments["quantity"],
                    limit_minor_units=arguments["limit_minor_units"],
                    fill_mode=arguments.get("fill_mode", "immediate"),
                )
            quote = self._require_fresh_quote(
                arguments["instrument_id"], max_age_ns=self.max_quote_age_ns
            )
            return submit_company_paper_book_order(
                self.writer,
                binding_id=arguments["binding_id"],
                actor_id=self.agent_id,
                action_id=opaque_action_id,
                instrument_id=quote["instrument_id"],
                side=arguments["side"],
                quantity=arguments["quantity"],
                limit_minor_units=arguments["limit_minor_units"],
                market_price_minor_units=quote["price_minor_units"],
                quote_observed_at_ns=quote["observed_at_ns"],
                fill_mode=arguments.get("fill_mode", "immediate"),
                run_id=self.run_id,
                now_ns=self.clock(),
                tx_lock=self.tx_lock,
            )

        if name == "cancel_company_paper_order":
            allowed = {"binding_id", "order_id", "reason"}
            if not set(arguments).issubset(allowed) or not {
                "binding_id",
                "order_id",
            }.issubset(arguments):
                raise ExecutionTierRefused(
                    "Invalid cancel_company_paper_order arguments"
                )
            binding, found_binding, _ = self._read_active_paper_binding(
                str(arguments["binding_id"])
            )
            if (
                found_binding
                and binding is not None
                and binding.connector_revision == NAUTILUS_CONNECTOR
            ):
                raise ExecutionTierRefused(
                    "Managed Nautilus paper orders must be reconciled through the venue"
                )
            raw_reason = arguments.get("reason", "agent_cancelled")
            if (
                not isinstance(raw_reason, str)
                or raw_reason not in _ALLOWED_CANCEL_REASONS
            ):
                raise ExecutionTierRefused(
                    "cancel_company_paper_order reason must be one of the allowed closed cancel reasons"
                )
            return cancel_company_paper_book_order(
                self.writer,
                binding_id=arguments["binding_id"],
                actor_id=self.agent_id,
                order_id=arguments["order_id"],
                reason=raw_reason,
                now_ns=self.clock(),
                tx_lock=self.tx_lock,
            )

        if name == "submit_company_live_order":
            allowed = {
                "binding_id",
                "action_id",
                "instrument_id",
                "side",
                "quantity",
                "limit_minor_units",
                "time_in_force",
            }
            required = {
                "binding_id",
                "action_id",
                "instrument_id",
                "side",
                "quantity",
                "limit_minor_units",
            }
            if not set(arguments).issubset(allowed) or not required.issubset(arguments):
                raise ExecutionTierRefused(
                    "Invalid submit_company_live_order arguments"
                )
            if self.live_venue_resolver is None:
                raise ExecutionTierRefused(
                    "No external live venue adapter resolver is configured on this runtime"
                )
            adapter = self.live_venue_resolver(arguments["binding_id"])
            if adapter is None:
                raise ExecutionTierRefused(
                    f"No external venue adapter bound for live binding '{arguments['binding_id']}'"
                )
            opaque_action_id = opaque_trading_action_id(
                self.writer.company_id,
                str(arguments["binding_id"]),
                arguments["action_id"],
            )
            return submit_company_live_book_order(
                self.writer,
                binding_id=arguments["binding_id"],
                actor_id=self.agent_id,
                action_id=opaque_action_id,
                instrument_id=arguments["instrument_id"],
                side=arguments["side"],
                quantity=arguments["quantity"],
                limit_minor_units=arguments["limit_minor_units"],
                adapter=adapter,
                quote_provider=self.quote_provider,
                time_in_force=arguments.get("time_in_force", "IOC"),
                run_id=self.run_id,
                now_ns=self.clock(),
            )

        if name == "propose_live_migration":
            allowed = {
                "source_paper_binding_id",
                "target_live_binding_id",
                "qualification_receipt_id",
                "reason",
                "migration_mode",
                "source_paper_disposition",
            }
            required = {
                "source_paper_binding_id",
                "target_live_binding_id",
                "qualification_receipt_id",
            }
            if not set(arguments).issubset(allowed) or not required.issubset(arguments):
                raise ExecutionTierRefused("Invalid propose_live_migration arguments")
            qid = f"q-mig-{uuid4().hex[:12]}"
            return propose_paper_to_live_migration(
                self.writer,
                question_id=qid,
                source_paper_binding_id=arguments["source_paper_binding_id"],
                target_live_binding_id=arguments["target_live_binding_id"],
                qualification_receipt_id=arguments["qualification_receipt_id"],
                created_by_agent_id=self.agent_id,
                migration_mode=arguments.get("migration_mode", "clean_start"),
                source_paper_disposition=arguments.get(
                    "source_paper_disposition", "keep_shadow"
                ),
                summary=arguments.get("reason"),
            )

        if name == "schedule_next_shift":
            if set(arguments) != {"delay_seconds", "duty_kind"}:
                raise ExecutionTierRefused("Invalid schedule_next_shift arguments")
            delay = arguments["delay_seconds"]
            duty_kind = arguments["duty_kind"]
            if (
                type(delay) is not int
                or not _MIN_SHIFT_DELAY_SECONDS <= delay <= _MAX_SHIFT_DELAY_SECONDS
            ):
                raise ExecutionTierRefused(
                    f"delay_seconds must be an integer between {_MIN_SHIFT_DELAY_SECONDS} and {_MAX_SHIFT_DELAY_SECONDS}"
                )
            if duty_kind not in _ALLOWED_SCHEDULE_DUTIES:
                raise ExecutionTierRefused(
                    f"Unsupported trading shift duty_kind '{duty_kind}'"
                )
            now = self.clock()
            due_at_ns = now + delay * 1_000_000_000
            with write_uow(self.writer) as db:
                resp_row = db.execute(
                    """SELECT responsibility_id FROM work_responsibilities
                       WHERE company_id = ? AND owner_agent_id = ?
                         AND duty_kind = ? AND status = 'active'
                       LIMIT 1""",
                    (self.writer.company_id, self.agent_id, duty_kind),
                ).fetchone()
                if resp_row is not None:
                    resp_id = str(resp_row[0])
                else:
                    resp = register_responsibility(
                        db,
                        company_id=self.writer.company_id,
                        owner_agent_id=self.agent_id,
                        duty_kind=duty_kind,
                        remit=f"Autonomous trading shift ({duty_kind})",
                        readable_scope=["trading_books", "market_quotes"],
                        now_ns=now,
                    )
                    resp_id = resp.responsibility_id
                cond = set_condition(
                    db,
                    company_id=self.writer.company_id,
                    owner_agent_id=self.agent_id,
                    responsibility_id=resp_id,
                    trigger_kind="timer",
                    due_at_ns=due_at_ns,
                    now_ns=now,
                )
            return {
                "condition_id": cond.condition_id,
                "responsibility_id": resp_id,
                "duty_kind": duty_kind,
                "due_at_ns": due_at_ns,
                "status": cond.status,
            }

        raise ExecutionTierRefused(f"Unsupported company trading tool: {name}")
