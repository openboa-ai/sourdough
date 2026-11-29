import argparse
import inspect
import json
import threading
import unittest
from contextlib import closing, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time_ns
from unittest.mock import patch

from sourdough.company import FoundingTerms, found
from sourdough.general_ledger import JournalRefused
from sourdough.runtime.registry import DutyContext, DutyRegistry
from sourdough.runtime.work_kernel import WorkItem, WorkRun, create_work_item
from sourdough.storage.db import open_writer, write_tx
from sourdough.trading.accounts import register_company_paper_tier
from sourdough.trading.cli import (
    TRADING_CLI_COMMANDS,
    _run_paper_window,
    _start_supervisor,
)
from sourdough.trading.engine import VERSION
from sourdough.trading.fee_bridge import FeeChart, deliver_managed_paper_fee
from sourdough.trading.market_worker import SpotInstrumentTerms
from sourdough.trading.nautilus_paper import (
    NautilusPaperVenue,
    SandboxFeeEvidence,
    SandboxPlan,
)
from sourdough.trading.nautilus_runtime import VALUATION_SOURCE_REVISION, paper_venue
from sourdough.trading.plugin import TradingDomainPlugin
from sourdough.trading.quotes import MarketJournalQuoteProvider
from sourdough.trading.valuation import (
    BEST_BID_POLICY,
    ValuationRefused,
    ValuationRequest,
)
from sourdough.trading.window import WindowPlan, WindowRefused, register_window
from sourdough.trading.window_run import (
    RECONCILE_DUTY_KIND,
    WINDOW_CLOSE_DUTY_KIND,
    register_window_duties,
)
from sourdough.trading.window_sampler import WindowSampler
from sourdough.trading.window_worker import (
    _resolve_journal_quote_provider,
    run_paper_window_segment,
)
from sourdough.writer_lease import hold_company_writer


class WindowRunDutiesTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.store = self.root / "company.sqlite"
        self.engine = self.root / "engine"
        self.engine.mkdir()
        self.leases = self.root / "leases"
        self.company = found(
            self.store, FoundingTerms("window-duties", "charter", "paper", "employee")
        ).company_id
        self.terms = SpotInstrumentTerms(
            "BTCUSDT", "BTC", "USDT", "0.01", "0.00001", "0.00001", "5"
        )
        self.venue = paper_venue(self.store, self.engine)
        self.venue.journal.parent.mkdir(parents=True, exist_ok=True)
        self.venue.provision(
            SandboxPlan(self.company, "paper", self.terms, 100_000_000_000, 0)
        )
        self.venue.prove_account(
            "original", "BINANCE-001", "USDT", self.venue.start_generation()
        )
        self.account = self.venue.observe_account("paper")
        with hold_company_writer(
            self.store, self.company, lease_directory=self.leases
        ) as writer:
            self.binding = register_company_paper_tier(
                writer,
                account_id="paper",
                destination_id=self.account.destination_id,
                connector_revision=self.account.connector_revision,
                instrument_rules_digest=self.account.instrument_rules_digest,
                currency=self.account.currency,
                starting_minor_units=self.account.starting_minor_units,
                exposure_limit_minor_units=10_000_000_000,
                fee_bps=0,
                slippage_bps=0,
                binding_revision="binding-1",
            )

    def _context(self, writer, duty_kind: str, payload_json: str) -> DutyContext:
        now = time_ns()
        item = WorkItem(
            work_item_id="item-1",
            company_id=self.company,
            owner_agent_id="agent-1",
            duty_kind=duty_kind,
            state="running",
            source_kind="manual",
            source_id="src-1",
            parent_work_item_id=None,
            dedupe_key=None,
            payload_json=payload_json,
            created_at_ns=now,
            updated_at_ns=now,
        )
        run = WorkRun(
            run_id="run-1",
            company_id=self.company,
            work_item_id="item-1",
            agent_id="agent-1",
            duty_kind=duty_kind,
            status="running",
            fencing_token=1,
            lease_owner="worker-1",
            lease_expires_at_ns=now + 60 * 10**9,
            wait_until_ns=None,
            wait_event_key=None,
            budget_ceiling_minor=0,
            dedupe_key=None,
            outcome_json=None,
            created_at_ns=now,
            updated_at_ns=now,
        )
        return DutyContext(
            writer=writer,
            company_id=self.company,
            work_item=item,
            run=run,
            _clock=now,
        )

    def test_ops_reconcile_handler_runs_with_clock_and_recovered_count(self):
        registry = DutyRegistry()
        register_window_duties(registry, engine_directory=self.engine)
        descriptor = registry.get(RECONCILE_DUTY_KIND)
        with hold_company_writer(
            self.store, self.company, lease_directory=self.leases
        ) as writer:
            outcome = descriptor.execute(
                self._context(writer, RECONCILE_DUTY_KIND, "{}")
            )
        self.assertEqual(outcome.disposition, "completed")
        self.assertEqual(outcome.result, {"settled_orders": 0, "unresolved": 0})

    def test_quant_window_close_rejects_malformed_and_non_string_payloads(self):
        registry = DutyRegistry()
        register_window_duties(registry, engine_directory=self.engine)
        descriptor = registry.get(WINDOW_CLOSE_DUTY_KIND)
        bad_payloads = (
            "{not-json",
            "[]",
            json.dumps({"request_id": None, "window_id": "w1"}),
            json.dumps({"request_id": "r1", "window_id": 123}),
            json.dumps(
                {"request_id": "r1", "window_id": "w1", "accounting_close_id": 42}
            ),
            json.dumps({"request_id": "r1", "window_id": "w1", "supersedes": {}}),
        )
        with hold_company_writer(
            self.store, self.company, lease_directory=self.leases
        ) as writer:
            for raw in bad_payloads:
                with self.assertRaises(WindowRefused):
                    descriptor.execute(
                        self._context(writer, WINDOW_CLOSE_DUTY_KIND, raw)
                    )

    def test_run_paper_window_keeps_idle_seconds_through_reconciliation_runway(self):
        captured: list[int] = []

        def fake_start(options, *, emit):
            captured.append(options.idle_seconds)
            return {"ok": True}

        now = 1_000 * 10**9
        through_ns = now + 120 * 10**9
        work_before_ns = through_ns - 150 * 10**9

        def fake_run_window(
            store, company_id, directory, window_id, company, *, segment_seconds, emit
        ):
            company(through_ns, work_before_ns, 120)
            return {"done": True}

        args = argparse.Namespace(
            store=self.store,
            company_id=self.company,
            directory=self.engine,
            window_id="w1",
            segment_seconds=600,
            profiles_json=None,
            lease_dir=self.leases,
            turn_budget=1,
        )
        with (
            patch("sourdough.trading.cli.run_window", side_effect=fake_run_window),
            patch("sourdough.trading.cli._start_supervisor", side_effect=fake_start),
            patch("sourdough.trading.cli.time_ns", return_value=now),
        ):
            _run_paper_window(args)
        self.assertEqual(captured, [120])

    def test_start_supervisor_spawns_canonical_paper_window_worker(self):
        self.assertIn("_paper-window-worker", TRADING_CLI_COMMANDS)
        seen_commands: list[list[str]] = []

        def fake_supervise(command, store, company_id, **kwargs):
            seen_commands.append(list(command))
            return {"ok": True}

        profiles = self.root / "profiles.json"
        profiles.write_text("{}", encoding="utf-8")
        options = argparse.Namespace(
            store=self.store,
            company_id=self.company,
            directory=self.engine,
            observe_window="win-1",
            observe_through_ns=2_000_000_000_000,
            start_work_before_ns=1_850_000_000_000,
            turn_budget=3,
            idle_seconds=60,
            profiles_json=profiles,
            lease_dir=self.leases,
            max_restarts=1,
            startup_seconds=35,
            max_seconds=120,
        )
        with patch(
            "sourdough.trading.cli.supervise_worker", side_effect=fake_supervise
        ):
            _start_supervisor(options)
        self.assertEqual(len(seen_commands), 1)
        cmd = seen_commands[0]
        self.assertIn("_paper-window-worker", cmd)
        self.assertNotIn("_assessment-worker", cmd)
        self.assertNotIn("--employee", cmd)
        self.assertNotIn("--repeat-paper", cmd)
        self.assertIn("--directory", cmd)
        self.assertIn("--observe-window", cmd)
        self.assertIn("--observe-through-ns", cmd)
        self.assertIn("--start-work-before-ns", cmd)
        self.assertIn("--budget-from", cmd)
        self.assertIn("--profiles-json", cmd)

    def test_window_sampler_collect_keeps_three_arg_signature_and_accepts_tx_lock(self):
        params = list(inspect.signature(WindowSampler._collect).parameters)
        self.assertEqual(params, ["self", "writer", "window", "stop"])
        activate_params = inspect.signature(WindowSampler.activate).parameters
        self.assertIn("tx_lock", activate_params)

    def test_window_worker_enforces_runway_turn_budget_shared_lock_and_market_quotes(
        self,
    ):
        market_file = self.engine / f"nautilus-{VERSION}" / "market.sqlite"
        market_file.parent.mkdir(parents=True, exist_ok=True)
        market_file.write_bytes(b"")
        provider = _resolve_journal_quote_provider(self.engine)
        self.assertIsInstance(provider, MarketJournalQuoteProvider)

        now = time_ns()
        opens = now + 10 * 10**9
        closes = opens + 600 * 10**9
        plan = WindowPlan(
            window_id="win-canon-1",
            binding_revision=self.binding.binding_revision,
            operating_revision="op-1",
            evaluation_mandate_revision="eval-1",
            source_revision=VALUATION_SOURCE_REVISION,
            valuation_revision=BEST_BID_POLICY,
            cost_inventory_revision="cost-1",
            execution_assumptions_revision="exec-1",
            cash_reference_revision="cash-1",
            contingency_revision="cont-1",
            opens_ns=opens,
            closes_ns=closes,
            cadence_ns=60 * 10**9,
            minimum_observations=2,
            max_exposure_minor=10_000_000_000,
            max_spend_minor=100_000,
            max_drawdown_bps=500,
            hurdle_bps=10,
            agent_turn_limit=1,
        )
        with hold_company_writer(
            self.store, self.company, lease_directory=self.leases
        ) as writer:
            registered = register_window(writer, plan)
            with closing(open_writer(self.store, lease=writer)) as conn, write_tx(conn):
                agent_id = conn.execute(
                    "SELECT id FROM agent WHERE company_id = ? LIMIT 1",
                    (self.company,),
                ).fetchone()[0]
                for idx in range(2):
                    create_work_item(
                        conn,
                        company_id=self.company,
                        owner_agent_id=str(agent_id),
                        duty_kind=RECONCILE_DUTY_KIND,
                        source_kind="manual",
                        source_id=f"rec-{idx}",
                        now_ns=opens + idx,
                    )

        seen_tx_locks: list[object] = []

        class _FakeSampler:
            def __init__(self, directory, window_id, observe_through_ns):
                self.window_id = window_id
                self.observe_through_ns = observe_through_ns

            @contextmanager
            def activate(self, writer, venue, *, tx_lock=None):
                seen_tx_locks.append(tx_lock)
                yield registered

        # Clock advances past start_work_before_ns after first tick, and agent_turn_limit=1 caps total runs to 1
        clock_ticks = iter(
            [
                opens + 1 * 10**9,  # started_ns
                opens + 2 * 10**9,  # tick 1 now_ns (< start_work_before_ns)
                opens + 10 * 10**9,  # step internal
                opens + 11 * 10**9,  # step internal
                opens + 12 * 10**9,  # step internal
                opens + 13 * 10**9,  # step internal
                opens + 20 * 10**9,  # after tick 1
                opens + 500 * 10**9,  # tick 2 now_ns (>= start_work_before_ns)
                opens + 501 * 10**9,
                opens + 502 * 10**9,
                opens + 601 * 10**9,  # past observe_through_ns -> break
            ]
        )
        last_ts = opens + 601 * 10**9

        def _fake_clock() -> int:
            nonlocal last_ts
            try:
                last_ts = next(clock_ticks)
            except StopIteration:
                pass
            return last_ts

        res = run_paper_window_segment(
            self.store,
            self.company,
            self.engine,
            plan.window_id,
            observe_through_ns=closes,
            start_work_before_ns=closes - 150 * 10**9,
            budget_from=0,
            turn_budget=4,
            idle_seconds=0,
            lease_directory=self.leases,
            domain_plugins=(TradingDomainPlugin(quote_provider=provider),),
            clock=_fake_clock,
            poll_interval_seconds=0.01,
            sampler_factory=_FakeSampler,
        )
        self.assertEqual(len(seen_tx_locks), 1)
        self.assertIsInstance(seen_tx_locks[0], type(threading.RLock()))
        # Sealed agent_turn_limit=1 caps dispatched work items to 1 even though 2 items were due and turn_budget=4
        self.assertEqual(len(res.executed_runs), 1)
        self.assertEqual(res.runs_at_end, 1)

    def test_managed_nautilus_paper_order_routes_to_venue_and_fails_closed_without_venue(
        self,
    ):
        from sourdough.runtime.work_kernel import claim_work_run
        from sourdough.trading.company_tools import CompanyTradingTools
        from sourdough.trading.domain import ExecutionTierRefused
        from sourdough.trading.execution import PaperOrderSizing, VenueExecution
        from sourdough.trading.quotes import MarketQuote, StaticQuoteProvider
        from sourdough.trading.reconcile import reconcile_trading_books

        with hold_company_writer(
            self.store, self.company, lease_directory=self.leases
        ) as writer:
            with closing(open_writer(self.store, lease=writer)) as conn, write_tx(conn):
                agent_id = str(
                    conn.execute(
                        "SELECT id FROM agent WHERE company_id = ? LIMIT 1",
                        (self.company,),
                    ).fetchone()[0]
                )
                item, _ = create_work_item(
                    conn,
                    company_id=self.company,
                    owner_agent_id=agent_id,
                    duty_kind="quant.paper_decision",
                    source_kind="manual",
                    source_id="managed-venue-test",
                    now_ns=time_ns(),
                )
                run = claim_work_run(
                    conn,
                    company_id=self.company,
                    work_item_id=item.work_item_id,
                    lease_owner="test-worker",
                    lease_ttl_ns=60_000_000_000,
                    now_ns=time_ns(),
                )

            # Without a bound managed_paper_venue, trading a nautilus-paper-v1 binding MUST fail closed
            unwired = CompanyTradingTools(
                writer=writer, agent_id=agent_id, run_id=run.run_id
            )
            with self.assertRaisesRegex(
                ExecutionTierRefused, "active managed paper venue"
            ):
                unwired.invoke(
                    "submit_company_paper_order",
                    {
                        "binding_id": self.binding.binding_id,
                        "action_id": "act-unwired",
                        "instrument_id": "BTC-USDT",
                        "side": "buy",
                        "quantity": 100,
                        "limit_minor_units": 50_000_000,
                    },
                )

            # With a bound managed_paper_venue, order submits to the venue and records exact venue fill
            submitted: list[tuple[str, str, int, int]] = []
            delayed_fills: dict[str, tuple[VenueExecution, ...]] = {}

            class _StubManagedVenue:
                def __init__(self, account) -> None:
                    self.account = account
                    self.quote_atoms = 49_000_000

                def observe_account(self, account_id: str):
                    return self.account

                def observe_order_sizing(self, account_id: str):
                    return PaperOrderSizing(
                        instrument="BTCUSDT",
                        base_units_per_lot="0.00001",
                        quote_currency="USDT",
                        quote_units_per_whole=10**8,
                        price_step_per_lot=1_000,
                        minimum_lots=1,
                        minimum_notional=5 * 10**8,
                    )

                def observe_quote(self, account_id: str) -> int:
                    return self.quote_atoms

                def check_order_terms(self, account_id: str, intent):
                    return self.account

                def submit(self, order_id: str, account_id: str, intent) -> None:
                    submitted.append(
                        (
                            order_id,
                            account_id,
                            intent.quantity,
                            intent.limit_minor_units,
                        )
                    )

                def read_fills(
                    self, account_id: str, order_id: str, *, account_sync: bool = False
                ):
                    if order_id in delayed_fills:
                        return delayed_fills[order_id]
                    return (
                        VenueExecution(
                            order_id=order_id,
                            account_id=account_id,
                            instrument_rules_digest=self.account.instrument_rules_digest,
                            quantity=100,
                            limit_minor_units=50_000_000,
                            fill_id="naut-fill-1",
                            fill_price_minor_units=49_500_000,
                            fee_minor_units=1_250,
                            filled_quantity=100,
                        ),
                    )

                def read_cancellation(
                    self, account_id: str, order_id: str, *, account_sync: bool = False
                ):
                    return None

            stub_venue = _StubManagedVenue(self.account)
            cents_quotes = StaticQuoteProvider(
                {
                    "BTC-USDT": MarketQuote(
                        instrument_id="BTC-USDT",
                        price_minor_units=5_000_000,  # $50,000 in cents (incompatible unit scale!)
                        observed_at_ns=time_ns(),
                        source="test_cents_feed",
                    )
                }
            )
            wired = CompanyTradingTools(
                writer=writer,
                agent_id=agent_id,
                run_id=run.run_id,
                quote_provider=cents_quotes,
                managed_paper_venue=stub_venue,  # type: ignore[arg-type]
            )
            # P1-B: read_market_quote returns venue atoms-per-lot (NOT cents-per-whole) for managed instrument
            quoted = wired.invoke("read_market_quote", {"instrument_id": "BTC-USDT"})
            self.assertEqual(quoted["price_minor_units"], 49_000_000)
            self.assertEqual(quoted["source"], "nautilus_managed_venue")
            self.assertEqual(quoted["quote_units_per_whole"], 10**8)

            # P1-A: Mismatched instrument (ETH-USDT on BTCUSDT managed venue) is rejected before venue.submit
            with self.assertRaisesRegex(
                ExecutionTierRefused, "does not match managed venue instrument"
            ):
                wired.invoke(
                    "submit_company_paper_order",
                    {
                        "binding_id": self.binding.binding_id,
                        "action_id": "act-wrong-inst",
                        "instrument_id": "ETH-USDT",
                        "side": "buy",
                        "quantity": 100,
                        "limit_minor_units": 50_000_000,
                    },
                )
            self.assertEqual(len(submitted), 0)

            # Sell is refused on buy-only Nautilus spot paper venue
            with self.assertRaisesRegex(ExecutionTierRefused, "immediate buy"):
                wired.invoke(
                    "submit_company_paper_order",
                    {
                        "binding_id": self.binding.binding_id,
                        "action_id": "act-sell",
                        "instrument_id": "BTC-USDT",
                        "side": "sell",
                        "quantity": 100,
                        "limit_minor_units": 50_000_000,
                    },
                )
            receipt = wired.invoke(
                "submit_company_paper_order",
                {
                    "binding_id": self.binding.binding_id,
                    "action_id": "act-buy-1",
                    "instrument_id": "BTC-USDT",
                    "side": "buy",
                    "quantity": 100,
                    "limit_minor_units": 50_000_000,
                },
            )
            self.assertEqual(len(submitted), 1)
            self.assertEqual(receipt["status"], "filled")
            self.assertEqual(receipt["fill_price_minor_units"], 49_500_000)
            self.assertEqual(receipt["fee_minor_units"], 1_250)

            # P1-B: reconcile_trading_books NEVER applies cents-per-whole quotes to nautilus-paper-v1 bindings
            skip_rec = reconcile_trading_books(
                writer, quote_provider=cents_quotes, managed_paper_venue=None
            )
            self.assertEqual(skip_rec["books_marked"], [])
            venue_rec = reconcile_trading_books(
                writer,
                quote_provider=cents_quotes,
                managed_paper_venue=stub_venue,  # type: ignore[arg-type]
            )
            self.assertEqual(len(venue_rec["books_marked"]), 1)
            # NAV = (100_000_000_000 - 100 * 49_500_000 - 1_250) + 100 * 49_000_000
            expected_nav = 100_000_000_000 - 100 * 49_500_000 - 1_250 + 100 * 49_000_000
            self.assertEqual(
                venue_rec["books_marked"][0]["nav_minor_units"], expected_nav
            )

            # Idempotent replay does NOT re-submit to the venue
            replay = wired.invoke(
                "submit_company_paper_order",
                {
                    "binding_id": self.binding.binding_id,
                    "action_id": "act-buy-1",
                    "instrument_id": "BTC-USDT",
                    "side": "buy",
                    "quantity": 100,
                    "limit_minor_units": 50_000_000,
                },
            )
            self.assertEqual(len(submitted), 1)
            self.assertTrue(replay["replayed"])

            # P1-C: Delayed fill arrives after initial empty read_fills -> reconciled on replay & reconcile_trading_books
            from sourdough.trading.company_tools import opaque_trading_action_id

            delayed_opaque = opaque_trading_action_id(
                self.company, self.binding.binding_id, "act-delayed-1"
            )
            delayed_order_id = f"cpbo-{delayed_opaque.removeprefix('ordact:')}"
            delayed_fills[delayed_order_id] = ()
            open_receipt = wired.invoke(
                "submit_company_paper_order",
                {
                    "binding_id": self.binding.binding_id,
                    "action_id": "act-delayed-1",
                    "instrument_id": "BTC-USDT",
                    "side": "buy",
                    "quantity": 20,
                    "limit_minor_units": 50_000_000,
                },
            )
            self.assertEqual(open_receipt["status"], "open")
            self.assertEqual(open_receipt["filled_quantity"], 0)
            # Venue now delivers the late fill -> replay settles it atomically without re-submitting
            delayed_fills[delayed_order_id] = (
                VenueExecution(
                    order_id=delayed_order_id,
                    account_id=self.account.account_id,
                    instrument_rules_digest=self.account.instrument_rules_digest,
                    quantity=20,
                    limit_minor_units=50_000_000,
                    fill_id="naut-fill-late-1",
                    fill_price_minor_units=49_200_000,
                    fee_minor_units=600,
                    filled_quantity=20,
                ),
            )
            settled_replay = wired.invoke(
                "submit_company_paper_order",
                {
                    "binding_id": self.binding.binding_id,
                    "action_id": "act-delayed-1",
                    "instrument_id": "BTC-USDT",
                    "side": "buy",
                    "quantity": 20,
                    "limit_minor_units": 50_000_000,
                },
            )
            self.assertEqual(len(submitted), 2)
            self.assertEqual(settled_replay["status"], "filled")
            self.assertEqual(settled_replay["filled_quantity"], 20)
            self.assertEqual(settled_replay["fill_price_minor_units"], 49_200_000)
            self.assertEqual(settled_replay["fee_minor_units"], 600)

            # Second delayed order is settled via reconcile_trading_books
            delayed2_opaque = opaque_trading_action_id(
                self.company, self.binding.binding_id, "act-delayed-2"
            )
            delayed2_order_id = f"cpbo-{delayed2_opaque.removeprefix('ordact:')}"
            delayed_fills[delayed2_order_id] = ()
            open2 = wired.invoke(
                "submit_company_paper_order",
                {
                    "binding_id": self.binding.binding_id,
                    "action_id": "act-delayed-2",
                    "instrument_id": "BTC-USDT",
                    "side": "buy",
                    "quantity": 10,
                    "limit_minor_units": 50_000_000,
                },
            )
            self.assertEqual(open2["status"], "open")
            delayed_fills[delayed2_order_id] = (
                VenueExecution(
                    order_id=delayed2_order_id,
                    account_id=self.account.account_id,
                    instrument_rules_digest=self.account.instrument_rules_digest,
                    quantity=10,
                    limit_minor_units=50_000_000,
                    fill_id="naut-fill-late-2",
                    fill_price_minor_units=49_100_000,
                    fee_minor_units=300,
                    filled_quantity=10,
                ),
            )
            late_rec = reconcile_trading_books(
                writer,
                quote_provider=cents_quotes,
                managed_paper_venue=stub_venue,  # type: ignore[arg-type]
            )
            self.assertEqual(late_rec["managed_paper_settled"], 1)
            self.assertEqual(late_rec["managed_paper_unresolved"], 0)

            # Local cancellation on managed Nautilus paper binding is refused
            with self.assertRaisesRegex(
                ExecutionTierRefused, "reconciled through the venue"
            ):
                wired.invoke(
                    "cancel_company_paper_order",
                    {
                        "binding_id": self.binding.binding_id,
                        "order_id": receipt["order_id"],
                    },
                )

            # Code P2: Partial fill + terminal cancellation preserves requested quantity (20) on replay
            from sourdough.trading.execution import VenueCancellation

            partial_opaque = opaque_trading_action_id(
                self.company, self.binding.binding_id, "act-partial-1"
            )
            partial_order_id = f"cpbo-{partial_opaque.removeprefix('ordact:')}"
            delayed_fills[partial_order_id] = (
                VenueExecution(
                    order_id=partial_order_id,
                    account_id=self.account.account_id,
                    instrument_rules_digest=self.account.instrument_rules_digest,
                    quantity=20,
                    limit_minor_units=50_000_000,
                    fill_id="naut-fill-partial-1",
                    fill_price_minor_units=49_400_000,
                    fee_minor_units=200,
                    filled_quantity=12,
                ),
            )
            orig_read_cancel = stub_venue.read_cancellation

            def _partial_cancel(account_id: str, order_id: str, *, account_sync=False):
                if order_id == partial_order_id:
                    return VenueCancellation(
                        order_id=order_id,
                        account_id=account_id,
                        instrument_rules_digest=self.account.instrument_rules_digest,
                        event_id="cancel-ev-1",
                        filled_quantity=12,
                        outcome="cancelled",
                    )
                return orig_read_cancel(account_id, order_id, account_sync=account_sync)

            stub_venue.read_cancellation = _partial_cancel  # type: ignore[method-assign]
            partial_res = wired.invoke(
                "submit_company_paper_order",
                {
                    "binding_id": self.binding.binding_id,
                    "action_id": "act-partial-1",
                    "instrument_id": "BTC-USDT",
                    "side": "buy",
                    "quantity": 20,
                    "limit_minor_units": 50_000_000,
                },
            )
            self.assertFalse(partial_res["replayed"])
            self.assertEqual(partial_res["status"], "filled")
            self.assertEqual(partial_res["quantity"], 20)
            self.assertEqual(partial_res["filled_quantity"], 12)
            # Identical replay MUST match stored requested quantity (20) cleanly
            partial_replay = wired.invoke(
                "submit_company_paper_order",
                {
                    "binding_id": self.binding.binding_id,
                    "action_id": "act-partial-1",
                    "instrument_id": "BTC-USDT",
                    "side": "buy",
                    "quantity": 20,
                    "limit_minor_units": 50_000_000,
                },
            )
            self.assertTrue(partial_replay["replayed"])
            self.assertEqual(partial_replay["quantity"], 20)
            self.assertEqual(partial_replay["filled_quantity"], 12)

            # Security P2: TimeoutError leaves durable open intent that blocks a second action_id until reconciled
            timeout_opaque = opaque_trading_action_id(
                self.company, self.binding.binding_id, "act-timeout-1"
            )
            timeout_order_id = f"cpbo-{timeout_opaque.removeprefix('ordact:')}"
            delayed_fills[timeout_order_id] = ()
            orig_submit = stub_venue.submit

            def _timeout_submit(order_id: str, account_id: str, intent) -> None:
                if order_id == timeout_order_id:
                    raise TimeoutError("venue timed out")
                orig_submit(order_id, account_id, intent)

            stub_venue.submit = _timeout_submit  # type: ignore[method-assign]
            with self.assertRaisesRegex(
                ExecutionTierRefused, "remains open pending reconciliation"
            ):
                wired.invoke(
                    "submit_company_paper_order",
                    {
                        "binding_id": self.binding.binding_id,
                        "action_id": "act-timeout-1",
                        "instrument_id": "BTC-USDT",
                        "side": "buy",
                        "quantity": 10,
                        "limit_minor_units": 50_000_000,
                    },
                )
            # Attempting a new action_id MUST fail closed while timeout order is unresolved
            with self.assertRaisesRegex(
                ExecutionTierRefused, "has an unresolved order"
            ):
                wired.invoke(
                    "submit_company_paper_order",
                    {
                        "binding_id": self.binding.binding_id,
                        "action_id": "act-bypass-attempt",
                        "instrument_id": "BTC-USDT",
                        "side": "buy",
                        "quantity": 10,
                        "limit_minor_units": 50_000_000,
                    },
                )
            # Once the timed-out order settles on the venue, reconciliation closes it cleanly
            delayed_fills[timeout_order_id] = (
                VenueExecution(
                    order_id=timeout_order_id,
                    account_id=self.account.account_id,
                    instrument_rules_digest=self.account.instrument_rules_digest,
                    quantity=10,
                    limit_minor_units=50_000_000,
                    fill_id="naut-fill-timeout-recovered",
                    fill_price_minor_units=49_300_000,
                    fee_minor_units=100,
                    filled_quantity=10,
                ),
            )
            rec_timeout = reconcile_trading_books(
                writer,
                quote_provider=cents_quotes,
                managed_paper_venue=stub_venue,  # type: ignore[arg-type]
            )
            self.assertEqual(rec_timeout["managed_paper_settled"], 1)
            self.assertEqual(rec_timeout["managed_paper_unresolved"], 0)

            # Code P2: Projected exposure revalues existing position at limit_minor_units before dispatch
            # Current position = 100 + 20 + 10 + 12 + 10 = 152 lots; requesting 20 lots at 60M -> 172 * 60M = 10.32B > 10B ceiling!
            submissions_before_exp = len(submitted)
            with self.assertRaisesRegex(ExecutionTierRefused, "exceeds exposure limit"):
                wired.invoke(
                    "submit_company_paper_order",
                    {
                        "binding_id": self.binding.binding_id,
                        "action_id": "act-rising-exposure",
                        "instrument_id": "BTC-USDT",
                        "side": "buy",
                        "quantity": 20,
                        "limit_minor_units": 60_000_000,
                    },
                )
            self.assertEqual(len(submitted), submissions_before_exp)

            # Code P2: Multi-fill order with non-divisible notional preserves exact cash debit (0 atom rounding drift)
            from sourdough.trading.ledger import read_trading_book_state_from_db

            with closing(open_writer(self.store, lease=writer)) as conn:
                cash_before_multi = read_trading_book_state_from_db(
                    conn, self.company, self.binding.binding_id
                )["cash_minor_units"]
            multi_opaque = opaque_trading_action_id(
                self.company, self.binding.binding_id, "act-multi-fill"
            )
            multi_order_id = f"cpbo-{multi_opaque.removeprefix('ordact:')}"
            delayed_fills[multi_order_id] = (
                VenueExecution(
                    order_id=multi_order_id,
                    account_id=self.account.account_id,
                    instrument_rules_digest=self.account.instrument_rules_digest,
                    quantity=3,
                    limit_minor_units=50_000_000,
                    fill_id="naut-multi-1",
                    fill_price_minor_units=49_000_000,
                    fee_minor_units=10,
                    filled_quantity=1,
                ),
                VenueExecution(
                    order_id=multi_order_id,
                    account_id=self.account.account_id,
                    instrument_rules_digest=self.account.instrument_rules_digest,
                    quantity=3,
                    limit_minor_units=50_000_000,
                    fill_id="naut-multi-2",
                    fill_price_minor_units=49_000_010,
                    fee_minor_units=20,
                    filled_quantity=2,
                ),
            )
            multi_res = wired.invoke(
                "submit_company_paper_order",
                {
                    "binding_id": self.binding.binding_id,
                    "action_id": "act-multi-fill",
                    "instrument_id": "BTC-USDT",
                    "side": "buy",
                    "quantity": 3,
                    "limit_minor_units": 50_000_000,
                },
            )
            self.assertEqual(multi_res["status"], "filled")
            self.assertEqual(multi_res["filled_quantity"], 3)
            with closing(open_writer(self.store, lease=writer)) as conn:
                cash_after_multi = read_trading_book_state_from_db(
                    conn, self.company, self.binding.binding_id
                )["cash_minor_units"]
            exact_debit = 1 * 49_000_000 + 2 * 49_000_010 + 10 + 20
            self.assertEqual(cash_before_multi - cash_after_multi, exact_debit)

            # Code P2: deliver_managed_paper_fee translates venue fill_id + order_id to local records
            buy1_opaque = opaque_trading_action_id(
                self.company, self.binding.binding_id, "act-buy-1"
            )
            buy1_ext_order_id = f"cpbo-{buy1_opaque.removeprefix('ordact:')}"
            fee_chart = FeeChart(
                "chart-managed",
                "paper-quote-fee-v1",
                "USDT",
                100_000_000,
                "fees",
                "cash",
            )
            fee_evidence = SandboxFeeEvidence(
                self.account.destination_id,
                self.account.account_id,
                buy1_ext_order_id,
                "naut-fill-1",
                time_ns(),
                "USDT",
                100_000_000,
                1_250,
            )
            with patch.object(
                NautilusPaperVenue, "read_fill_fee", return_value=fee_evidence
            ):
                delivered = deliver_managed_paper_fee(
                    writer, self.venue, "paper", "naut-fill-1", fee_chart
                )
            self.assertEqual(delivered.amount_minor, 1_250)
            self.assertIsNotNone(delivered.journal_id)

            # Code P2: Replay recovers a persisted open managed intent that crashed before venue.submit
            from sourdough.trading.ledger import submit_company_paper_book_order

            crash_opaque = opaque_trading_action_id(
                self.company, self.binding.binding_id, "act-crash-before-submit"
            )
            crash_ext_order_id = f"cpbo-{crash_opaque.removeprefix('ordact:')}"
            # Simulate Phase 1 persisted open order without venue.submit having run
            submit_company_paper_book_order(
                writer,
                binding_id=self.binding.binding_id,
                actor_id=agent_id,
                action_id=crash_opaque,
                instrument_id="BTC-USDT",
                side="buy",
                quantity=2,
                limit_minor_units=50_000_000,
                market_price_minor_units=49_000_000,
                fill_mode="resting",
                run_id=run.run_id,
                external_order_id=crash_ext_order_id,
            )
            # Venue only produces a fill once venue.submit is actually invoked for crash_ext_order_id
            delayed_fills[crash_ext_order_id] = ()

            def _recover_submit(order_id: str, account_id: str, intent) -> None:
                orig_submit(order_id, account_id, intent)
                if order_id == crash_ext_order_id:
                    delayed_fills[crash_ext_order_id] = (
                        VenueExecution(
                            order_id=crash_ext_order_id,
                            account_id=account_id,
                            instrument_rules_digest=self.account.instrument_rules_digest,
                            quantity=2,
                            limit_minor_units=50_000_000,
                            fill_id="naut-fill-recovered-intent",
                            fill_price_minor_units=49_000_000,
                            fee_minor_units=50,
                            filled_quantity=2,
                        ),
                    )

            stub_venue.submit = _recover_submit  # type: ignore[method-assign]
            subs_before_recovery = len(submitted)
            recovered = wired.invoke(
                "submit_company_paper_order",
                {
                    "binding_id": self.binding.binding_id,
                    "action_id": "act-crash-before-submit",
                    "instrument_id": "BTC-USDT",
                    "side": "buy",
                    "quantity": 2,
                    "limit_minor_units": 50_000_000,
                },
            )
            self.assertEqual(len(submitted), subs_before_recovery + 1)
            self.assertEqual(submitted[-1][0], crash_ext_order_id)
            self.assertEqual(recovered["status"], "filled")
            self.assertEqual(recovered["filled_quantity"], 2)

    def test_window_worker_preserves_advancing_live_clock_inside_duty_execution(self):
        from sourdough.runtime.engine import CompanyRuntime

        now = time_ns()
        opens = now + 10 * 10**9
        closes = opens + 600 * 10**9
        plan = WindowPlan(
            window_id="win-live-clock",
            binding_revision=self.binding.binding_revision,
            operating_revision="op-1",
            evaluation_mandate_revision="eval-1",
            source_revision=VALUATION_SOURCE_REVISION,
            valuation_revision=BEST_BID_POLICY,
            cost_inventory_revision="cost-1",
            execution_assumptions_revision="exec-1",
            cash_reference_revision="cash-1",
            contingency_revision="cont-1",
            opens_ns=opens,
            closes_ns=closes,
            cadence_ns=60 * 10**9,
            minimum_observations=2,
            max_exposure_minor=10_000_000_000,
            max_spend_minor=100_000,
            max_drawdown_bps=500,
            hurdle_bps=10,
            agent_turn_limit=1,
        )
        with hold_company_writer(
            self.store, self.company, lease_directory=self.leases
        ) as writer:
            registered = register_window(writer, plan)

        class _FakeSampler:
            def __init__(self, directory, window_id, observe_through_ns):
                pass

            @contextmanager
            def activate(self, writer, venue, *, tx_lock=None):
                yield registered

        step_kwargs_seen: list[dict] = []
        orig_step = CompanyRuntime.step_with_writer

        def _spy_step(runtime_self, writer, **kwargs):
            step_kwargs_seen.append(dict(kwargs))
            return orig_step(runtime_self, writer, **kwargs)

        ticks = iter([opens + 1, opens + 2, opens + 3, closes + 1])
        last_t = closes + 1

        def _advancing_clock() -> int:
            nonlocal last_t
            try:
                last_t = next(ticks)
            except StopIteration:
                pass
            return last_t

        with patch.object(CompanyRuntime, "step_with_writer", _spy_step):
            run_paper_window_segment(
                self.store,
                self.company,
                self.engine,
                plan.window_id,
                observe_through_ns=closes,
                start_work_before_ns=closes - 150 * 10**9,
                budget_from=0,
                turn_budget=1,
                idle_seconds=0,
                lease_directory=self.leases,
                domain_plugins=(TradingDomainPlugin(),),
                clock=_advancing_clock,
                poll_interval_seconds=0.01,
                sampler_factory=_FakeSampler,
            )
        self.assertGreaterEqual(len(step_kwargs_seen), 1)
        # step_with_writer must NOT receive a frozen now_ns override
        self.assertNotIn("now_ns", step_kwargs_seen[0])

    def test_whitespace_padded_identifiers_and_overflow_timestamps_are_refused(self):
        with self.assertRaises(WindowRefused):
            WindowPlan(
                window_id=" " * 200 + "w1",
                binding_revision="b",
                operating_revision="o",
                evaluation_mandate_revision="e",
                source_revision="s",
                valuation_revision="v",
                cost_inventory_revision="c",
                execution_assumptions_revision="x",
                cash_reference_revision="r",
                contingency_revision="k",
                opens_ns=100,
                closes_ns=200,
                cadence_ns=25,
                minimum_observations=2,
                max_exposure_minor=500,
                max_spend_minor=50,
                max_drawdown_bps=250,
                hurdle_bps=10,
            )
        with self.assertRaises(ValuationRefused):
            ValuationRequest(" " * 200 + "cap", "binding", BEST_BID_POLICY)
        chart = FeeChart(
            "chart", "paper-quote-fee-v1", "USDT", 100_000_000, "fees", "cash"
        )
        overflow_evidence = SandboxFeeEvidence(
            self.account.destination_id,
            self.account.account_id,
            "order-1",
            "fill-1",
            10**22,
            "USDT",
            100_000_000,
            10,
        )
        with (
            hold_company_writer(
                self.store, self.company, lease_directory=self.leases
            ) as writer,
            patch.object(
                NautilusPaperVenue, "read_fill_fee", return_value=overflow_evidence
            ),
            self.assertRaisesRegex(JournalRefused, "outside calendar range"),
        ):
            deliver_managed_paper_fee(writer, self.venue, "paper", "fill-1", chart)

    def test_paper_window_context_omits_live_resolvers_and_preserves_opt_in(self):
        import os
        from types import SimpleNamespace

        from sourdough.trading.plugin import TradingDomainPlugin

        # 1. Default plugin cloned via with_quote_provider must NOT turn on live resolution
        with patch.dict(os.environ, {"SOURDOUGH_TRADING_LIVE_ENV": ""}, clear=False):
            default_plugin = TradingDomainPlugin()
            self.assertFalse(default_plugin._auto_resolve_live_venues)
            self.assertIsNone(
                default_plugin._effective_live_venue_resolver(self.store, self.company)
            )
            quoted = default_plugin.with_quote_provider(None)
            self.assertFalse(quoted._auto_resolve_live_venues)
            self.assertIsNone(
                quoted._effective_live_venue_resolver(self.store, self.company)
            )

        # 2. Paper-window context MUST disable live resolution even if host env or parent enabled it
        with patch.dict(
            os.environ, {"SOURDOUGH_TRADING_LIVE_ENV": "live"}, clear=False
        ):
            live_parent = TradingDomainPlugin(
                live_venue_resolver=lambda _binding_id: object(),  # type: ignore[arg-type]
                auto_resolve_live_venues=True,
            )
            window_plugin = live_parent.with_window_context(
                managed_paper_venue=self.venue
            )
            self.assertTrue(window_plugin._paper_only)
            self.assertFalse(window_plugin._auto_resolve_live_venues)
            self.assertIsNone(
                window_plugin._effective_live_venue_resolver(self.store, self.company)
            )
            self.assertIsNone(
                window_plugin._effective_live_venue_resolver(
                    self.store, self.company, for_recovery=True
                )
            )

            # 3. quant.paper_decision in a paper-window context MUST omit submit_company_live_order
            captured: dict[str, object] = {}

            class _CaptureShiftRunner:
                def run(self, _ctx, **kwargs):
                    captured.update(kwargs)
                    return SimpleNamespace(
                        shift_result=SimpleNamespace(
                            provider="stub",
                            model="stub",
                            tool_calls_executed=0,
                            output_text="ok",
                        ),
                        settlement=SimpleNamespace(
                            cost_minor_units=0,
                            journal_entry_id=None,
                        ),
                    )

            services = SimpleNamespace(
                shift_runner=_CaptureShiftRunner(),
                read_company_status=lambda _store, _cid: {},
            )
            descriptors = {
                d.duty_kind: d
                for d in window_plugin.contribute_duties(services)  # type: ignore[arg-type]
            }
            with hold_company_writer(
                self.store, self.company, lease_directory=self.leases
            ) as writer:
                fake_ctx = SimpleNamespace(
                    writer=writer,
                    company_id=self.company,
                    work_item=SimpleNamespace(
                        owner_agent_id="agent-1",
                        payload_json="{}",
                    ),
                    run=SimpleNamespace(run_id="run-sec-1"),
                    tx_lock=None,
                    now_ns=1_000_000_000,
                )
                descriptors["quant.paper_decision"].execute(fake_ctx)  # type: ignore[arg-type]
            tool_names = {s.name for s in captured["base_tools"]}  # type: ignore[attr-defined]
            handler_names = set(captured["base_handlers"].keys())  # type: ignore[attr-defined]
            self.assertNotIn("submit_company_live_order", tool_names)
            self.assertNotIn("submit_company_live_order", handler_names)
            self.assertIn("submit_company_paper_order", tool_names)
            self.assertIn("submit_company_paper_order", handler_names)
