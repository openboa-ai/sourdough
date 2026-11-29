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
