import json
import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import date
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep, time_ns
from unittest.mock import Mock, patch

from sourdough.accounting_close import CloseRequest, ExpectedCost, close_period
from sourdough.company import FoundingTerms, found
from sourdough.duty_run import count_company_runs
from sourdough.general_ledger import JournalEntry, JournalLine, post_journal
from sourdough.runtime.work_kernel import claim_work_run, create_work_item
from sourdough.storage.db import write_uow
from sourdough.supervisor import SupervisionResult
from sourdough.trading.accounts import register_company_paper_tier
from sourdough.trading.engine import VERSION
from sourdough.trading.execution import PaperIntent, VenueRefused
from sourdough.trading.market_worker import SpotInstrumentTerms
from sourdough.trading.nautilus_paper import NautilusPaperVenue, SandboxPlan
from sourdough.trading.nautilus_runtime import VALUATION_SOURCE_REVISION
from sourdough.trading.statement_store import (
    StatementRequest,
    read_retained_statement,
    retain_paper_statement,
)
from sourdough.trading.valuation import (
    BEST_BID_POLICY,
    ValuationRefused,
    ValuationRequest,
    capture_paper_valuation,
    capture_window_sample,
    read_paper_valuation,
    read_window_samples,
    read_window_valuation,
)
from sourdough.trading.venue import FixedQuoteVenue
from sourdough.trading.window import WindowPlan, WindowRefused, register_window
from sourdough.trading.window_costs import CostInventory
from sourdough.trading.window_movement import read_paper_movement
from sourdough.trading.window_run import run_window
from sourdough.trading.window_sampler import WindowSampler, register_managed_window
from sourdough.trading.window_statement import read_paper_statement
from sourdough.writer_lease import hold_company_writer


def _record_paper_run(store: Path, company_id: str) -> None:
    with hold_company_writer(store, company_id) as writer:
        with write_uow(writer) as db:
            founder_id = str(
                db.execute(
                    "SELECT founder_id FROM founding_receipt WHERE company_id = ?",
                    (company_id,),
                ).fetchone()[0]
            )
            item, _ = create_work_item(
                db,
                company_id=company_id,
                owner_agent_id=founder_id,
                duty_kind="quant.paper_decision",
                source_kind="unit",
                source_id=f"paper-run-{time_ns()}",
            )
            claim_work_run(
                db,
                company_id=company_id,
                work_item_id=item.work_item_id,
                lease_owner="valuation-test",
                lease_ttl_ns=60_000_000_000,
            )


class PaperValuationTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        store, engine = root / "company.sqlite", root / "engine"
        runtime = engine / f"nautilus-{VERSION}"
        runtime.mkdir(parents=True)
        venue = NautilusPaperVenue(runtime / "sandbox.sqlite")
        company = found(store, FoundingTerms("nav", "paper", "paper", "profile"))
        company_id = company.company_id
        terms = SpotInstrumentTerms(
            "BTCUSDT", "BTC", "USDT", "0.01", "0.00001", "0.00001", "5"
        )
        initial = 100_000_000_000
        venue.provision(SandboxPlan(company_id, "paper", terms, initial, 0))
        venue.prove_account("venue", "BINANCE-001", "USDT", venue.start_generation())
        account = venue.observe_account("paper")
        with hold_company_writer(store, company_id) as writer:
            register_company_paper_tier(
                writer,
                account_id="paper",
                destination_id=account.destination_id,
                connector_revision=account.connector_revision,
                instrument_rules_digest=account.instrument_rules_digest,
                currency=account.currency,
                starting_minor_units=account.starting_minor_units,
                exposure_limit_minor_units=10**10,
                fee_bps=0,
                slippage_bps=0,
                binding_revision="binding",
            )
        self.store, self.engine, self.venue = store, engine, venue
        self.company_id, self.terms, self.initial = company_id, terms, initial
        self.opening = ValuationRequest("opening", "binding", BEST_BID_POLICY)

    def capture(self, request):
        with hold_company_writer(self.store, self.company_id) as writer:
            return capture_paper_valuation(writer, self.engine, request)

    def plan(self, opens, closes, *, cadence=20):
        return WindowPlan(
            window_id="first",
            binding_revision="binding",
            operating_revision="incumbent",
            evaluation_mandate_revision="mandate",
            source_revision=VALUATION_SOURCE_REVISION,
            valuation_revision=BEST_BID_POLICY,
            cost_inventory_revision="costs",
            execution_assumptions_revision="simulation",
            cash_reference_revision="reference",
            contingency_revision="contingency",
            opens_ns=opens,
            closes_ns=closes,
            cadence_ns=cadence,
            minimum_observations=2,
            max_exposure_minor=10**10,
            max_spend_minor=1,
            max_drawdown_bps=100,
            hurdle_bps=1,
        )

    def test_capture_pins_independent_cash_and_bid_without_revaluing_a_retry(self):
        store, venue = self.store, self.venue
        company_id, terms, initial = self.company_id, self.terms, self.initial
        opening = self.opening
        closing_cut = replace(opening, capture_id="closing")
        now = time_ns()
        plan = self.plan(now, now + 10**10, cadence=10**9)
        with (
            patch("sourdough.trading.window.time_ns", return_value=now - 1),
            hold_company_writer(store, company_id) as writer,
        ):
            window = register_window(writer, plan)
        stamp = time_ns()
        ask = 59_000_000
        venue.publish_quote("venue", ask, stamp, stamp, bid_atoms_per_lot=ask - 100)
        before = self.capture(opening)
        self.assertEqual(before.trading_nav_atoms, initial)
        _record_paper_run(store, company_id)
        intent = PaperIntent("order", terms.revision, 20, ask)
        with ThreadPoolExecutor(max_workers=1) as pool:
            submission = pool.submit(venue.submit, "ord-capture-1", "paper", intent)
            command = None
            deadline = monotonic() + 4
            while command is None and monotonic() < deadline:
                command = venue.claim_command("venue")
                sleep(0.01)
            self.assertIsNotNone(command)
            fill_time = time_ns()
            venue.record_fill(
                "venue", command.order_id, "fill", 20, ask, 4, effective_ns=fill_time
            )
            submission.result(timeout=2)
        with self.assertRaisesRegex(VenueRefused, "missing a corroborated"):
            self.capture(closing_cut)
        self.assertIsNone(read_paper_valuation(store, company_id, closing_cut))
        cash = initial - 20 * ask - 4
        self.assertTrue(venue.record_account("venue", command.order_id, 20, cash))
        stamp = time_ns()
        bid = ask + 30
        venue.publish_quote("venue", ask + 50, stamp, stamp, bid_atoms_per_lot=bid)
        after = self.capture(closing_cut)
        self.assertEqual(after.trading_nav_atoms, initial + 596)
        witness = json.loads(after.evidence)["observation"]
        self.assertEqual(witness["balance"], {"cash_atoms": cash, "position_lots": 20})
        self.assertEqual(
            (witness["quote_event_ns"], witness["bid_atoms_per_lot"]), (stamp, bid)
        )
        venue.invalidate_quote()
        self.assertEqual(self.capture(closing_cut), after)
        self.assertEqual(read_paper_valuation(store, company_id, opening), before)
        movement = read_paper_movement(
            store, company_id, self.engine, plan.window_id, opening, closing_cut
        )
        self.assertEqual(movement.window_revision, window.revision)
        self.assertEqual(
            (movement.opening_revision, movement.closing_revision),
            (before.revision, after.revision),
        )
        self.assertEqual(
            (
                movement.currency,
                movement.cash_change_atoms,
                movement.lot_change,
                movement.fee_atoms,
                movement.fill_ids,
            ),
            ("USDT", cash - initial, 20, 4, ("fill",)),
        )
        with self.assertRaisesRegex(ValuationRefused, "ordered cuts"):
            read_paper_movement(
                store, company_id, self.engine, plan.window_id, closing_cut, opening
            )
        with closing(sqlite3.connect(venue.journal)) as db, db:
            db.execute(
                "UPDATE sandbox_fill_time SET effective_ns=? WHERE fill_id='fill'",
                (fill_time - 1,),
            )
        with self.assertRaisesRegex(VenueRefused, "no longer matches the cut"):
            read_paper_movement(
                store, company_id, self.engine, plan.window_id, opening, closing_cut
            )
        with self.assertRaisesRegex(ValuationRefused, "original request"):
            self.capture(replace(closing_cut, binding_revision="new"))
        with self.assertRaisesRegex(ValuationRefused, "another company"):
            read_paper_valuation(store, "unrelated", closing_cut)
        with closing(sqlite3.connect(store)) as database:
            self.assertEqual(
                database.execute(
                    "SELECT count(*) FROM trading_book_valuation WHERE source='window_cut'"
                ).fetchone(),
                (2,),
            )

    def test_window_keeps_both_receipt_revisions_and_rejects_outside_evidence(self):
        now = time_ns()
        opens, closes = now + 10, now + 100
        plan = self.plan(opens, closes)
        with (
            patch("sourdough.trading.window.time_ns", return_value=now),
            hold_company_writer(self.store, self.company_id) as writer,
        ):
            window = register_window(writer, plan)
            register_window(
                writer,
                replace(
                    plan,
                    window_id="other-source",
                    source_revision="unsupported-source",
                    opens_ns=closes + 1,
                    closes_ns=closes + 100,
                ),
            )

        def observe(name, event, received, trade, observed):
            self.venue.publish_quote(
                "venue",
                50_000_000,
                received,
                trade,
                event_ns=event,
                bid_atoms_per_lot=49_900_000,
            )
            request = replace(self.opening, capture_id=name)
            with patch(
                "sourdough.trading.nautilus_paper.time_ns", return_value=observed
            ):
                return self.capture(request)

        def qualified(window_id, request):
            return read_window_valuation(
                self.store, self.company_id, window_id, request
            )

        with self.assertRaisesRegex(ValuationRefused, "no registered receipt"):
            qualified("not-registered", self.opening)
        with self.assertRaisesRegex(ValuationRefused, "no captured receipt"):
            qualified(plan.window_id, self.opening)
        inside = observe("inside", opens, opens + 1, opens, opens + 2)
        admitted = qualified(plan.window_id, inside.request)
        self.assertEqual(admitted.window_revision, window.revision)
        self.assertEqual(admitted.valuation, inside)
        with self.assertRaisesRegex(ValuationRefused, "sealed account and policies"):
            qualified("other-source", inside.request)

        before = observe("before", opens - 1, opens, opens, opens + 1)
        trade_before = observe("old-trade", opens, opens, opens - 1, opens + 1)
        late = observe("late", closes - 2, closes - 1, closes - 2, closes + 1)
        for cut in (before, trade_before, late):
            with (
                self.subTest(cut=cut.request.capture_id),
                self.assertRaisesRegex(ValuationRefused, "outside the sealed window"),
            ):
                qualified(plan.window_id, cut.request)
        self.venue.invalidate_quote()
        self.assertEqual(qualified(plan.window_id, inside.request), admitted)

    def test_schedule_keeps_first_evidence_and_reports_unfilled_slots(self):
        now = time_ns()
        opens = now + 100
        plan = self.plan(opens, opens + 98)
        with (
            patch("sourdough.trading.window.time_ns", return_value=now),
            hold_company_writer(self.store, self.company_id) as writer,
        ):
            window = register_window(writer, plan)

        def report():
            return read_window_samples(self.store, self.company_id, plan.window_id)

        def capture_at(slot, event, available, observed, bid=49_900_000):
            self.venue.publish_quote(
                "venue",
                50_000_000,
                available,
                opens,
                event_ns=event,
                bid_atoms_per_lot=bid,
            )
            with (
                patch(
                    "sourdough.trading.nautilus_paper.time_ns", return_value=observed
                ),
                hold_company_writer(self.store, self.company_id) as writer,
            ):
                return capture_window_sample(writer, self.engine, plan.window_id, slot)

        self.assertEqual(report().missing_ranges, ((0, 4),))
        first = capture_at(0, opens, opens + 1, opens + 2)
        self.assertEqual(
            capture_at(0, opens + 3, opens + 4, opens + 5, bid=49_950_000), first
        )
        with self.assertRaisesRegex(ValuationRefused, "outside its scheduled slot"):
            capture_at(1, opens + 19, opens + 20, opens + 21)
        third = capture_at(2, opens + 40, opens + 41, opens + 42)
        with self.assertRaisesRegex(ValuationRefused, "outside its scheduled slot"):
            capture_at(1, opens + 43, opens + 44, opens + 45)
        self.assertEqual(capture_at(0, opens + 100, opens + 101, opens + 102), first)
        with self.assertRaisesRegex(ValuationRefused, "outside the sealed window"):
            capture_at(1, opens + 100, opens + 101, opens + 102)
        with self.assertRaisesRegex(ValuationRefused, "not part of this sealed window"):
            capture_at(5, opens + 100, opens + 101, opens + 102)
        with self.assertRaisesRegex(ValuationRefused, "cannot be assigned explicitly"):
            self.capture(first.valuation.request)
        self.venue.invalidate_quote()
        coverage = report()
        self.assertEqual(coverage.window_revision, window.revision)
        self.assertEqual(
            coverage.captures, ((0, first.valuation), (2, third.valuation))
        )
        self.assertEqual(coverage.missing_ranges, ((1, 1), (3, 4)))

    def test_sampler_uses_the_active_managed_destination_and_stops_with_writer(self):
        now = time_ns()
        plan = self.plan(now + 100, now + 198)
        started, stopped = Event(), Event()
        sampler = WindowSampler(self.engine, plan.window_id)

        def collect(writer, window, stop):
            self.assertEqual(window.plan, plan)
            writer.verify()
            started.set()
            self.assertTrue(stop.wait(2))
            writer.verify()
            stopped.set()

        with (
            patch("sourdough.trading.window.time_ns", return_value=now),
            hold_company_writer(self.store, self.company_id) as writer,
        ):
            with self.assertRaisesRegex(WindowRefused, "original managed"):
                register_managed_window(
                    writer, self.engine, replace(plan, source_revision="other")
                )
            window = register_managed_window(writer, self.engine, plan)
            with self.assertRaisesRegex(
                WindowRefused, "separate execution destination"
            ):
                with sampler.activate(
                    writer, FixedQuoteVenue(self.store.parent / "fixture.sqlite")
                ):
                    self.fail("Started a sampler for a fixture destination")
            with (
                patch.object(WindowSampler, "_collect", side_effect=collect),
                sampler.activate(writer, self.venue),
            ):
                self.assertTrue(started.wait(2))
                self.assertFalse(stopped.is_set())
            self.assertTrue(stopped.is_set())
            self.assertEqual(window, register_managed_window(writer, self.engine, plan))

    def test_sampler_retries_only_the_current_slot_and_skips_elapsed_slots(self):
        now = time_ns()
        opens = now + 100
        plan = self.plan(opens, opens + 98)
        sampler = WindowSampler(self.engine, plan.window_id)
        with (
            patch("sourdough.trading.window.time_ns", return_value=now),
            hold_company_writer(self.store, self.company_id) as writer,
        ):
            window = register_managed_window(writer, self.engine, plan)
            stop = Mock(spec=Event)
            stop.is_set.return_value = False
            with (
                patch(
                    "sourdough.trading.window_sampler.time_ns",
                    side_effect=(
                        opens - 1,
                        opens + 1,
                        opens + 2,
                        opens + 3,
                        opens + 45,
                        opens + 100,
                    ),
                ),
                patch(
                    "sourdough.trading.window_sampler.capture_window_sample",
                    side_effect=(VenueRefused("no fresh quote"), None, None),
                ) as capture,
            ):
                sampler._collect(writer, window, stop)
            self.assertEqual(
                [call.args[-1] for call in capture.call_args_list], [0, 0, 2]
            )

    def test_sampler_waits_until_the_final_slot_can_cover_the_close(self):
        now = time_ns()
        second = 10**9
        opens = now + second
        closes = opens + 120 * second - 1
        plan = self.plan(opens, closes, cadence=60 * second)
        sampler = WindowSampler(self.engine, plan.window_id)
        with (
            patch("sourdough.trading.window.time_ns", return_value=now),
            hold_company_writer(self.store, self.company_id) as writer,
        ):
            window = register_managed_window(writer, self.engine, plan)
            stop = Mock(spec=Event)
            stop.is_set.return_value = False
            with (
                patch(
                    "sourdough.trading.window_sampler.time_ns",
                    side_effect=(
                        opens,
                        opens + 60 * second,
                        closes - 15 * second,
                        closes - 1,
                        closes + 1,
                    ),
                ),
                patch(
                    "sourdough.trading.window_sampler.capture_window_sample",
                    side_effect=(
                        None,
                        ValuationRefused("late quote unavailable"),
                        None,
                    ),
                ) as capture,
            ):
                sampler._collect(writer, window, stop)
            self.assertEqual(
                [call.args[-1] for call in capture.call_args_list], [0, 1, 1]
            )
            self.assertEqual(stop.wait.call_args_list[1].args, (1,))

    def test_new_activations_do_not_reset_the_window_turn_ceiling(self):
        now = time_ns()
        plan = replace(self.plan(now + 100, now + 198), agent_turn_limit=1)
        with (
            patch("sourdough.trading.window.time_ns", return_value=now),
            hold_company_writer(self.store, self.company_id) as writer,
        ):
            window = register_managed_window(writer, self.engine, plan)
        self.assertEqual(window.run_count_at_seal, 0)
        _record_paper_run(self.store, self.company_id)
        self.assertEqual(count_company_runs(self.store, self.company_id), 1)
        with hold_company_writer(self.store, self.company_id) as writer:
            self.assertEqual(register_managed_window(writer, self.engine, plan), window)

    def test_bounded_observation_continues_after_the_turn_allowance_is_exhausted(self):
        second = 10**9
        opens = time_ns() + second // 2
        closes = opens + 2 * second - 1
        plan = replace(self.plan(opens, closes, cadence=second), agent_turn_limit=0)
        with hold_company_writer(self.store, self.company_id) as writer:
            register_managed_window(writer, self.engine, plan)
            with self.assertRaisesRegex(WindowRefused, "outside the bounded window"):
                with WindowSampler(self.engine, plan.window_id, closes + 1).activate(
                    writer, self.venue
                ):
                    self.fail("Started after the declared window")

        stop = Event()

        def quote_source():
            while not stop.is_set():
                stamp = time_ns()
                self.venue.publish_quote(
                    "venue", 60_000_000, stamp, stamp, bid_atoms_per_lot=59_999_990
                )
                stop.wait(0.05)

        with ThreadPoolExecutor(max_workers=1) as pool:
            source = pool.submit(quote_source)
            try:
                with (
                    hold_company_writer(self.store, self.company_id) as writer,
                    WindowSampler(self.engine, plan.window_id, closes).activate(
                        writer, self.venue
                    ),
                ):
                    pass
            finally:
                stop.set()
                source.result(timeout=2)
        samples = read_window_samples(self.store, self.company_id, plan.window_id)
        self.assertEqual([slot for slot, _ in samples.captures], [0, 1])
        self.assertEqual(samples.missing_ranges, ())
        self.assertEqual(count_company_runs(self.store, self.company_id), 0)

    def test_automatic_window_rotates_after_both_previous_workers_finish(self):
        second = 10**9
        opens = time_ns() + second
        closes = opens + 13 * second
        plan = replace(self.plan(opens, closes, cadence=6 * second), agent_turn_limit=0)
        with hold_company_writer(self.store, self.company_id) as writer:
            registered = register_managed_window(writer, self.engine, plan)

        clock = opens
        stopped = Event()
        observations = []
        pids = iter((10, 20))

        def serve(store, company_id, directory, *, seconds, emit, max_restarts):
            nonlocal clock
            pid = next(pids)
            starts = clock
            self.assertEqual(
                (store, company_id, directory),
                (self.store, self.company_id, self.engine),
            )
            self.assertEqual(max_restarts, 0)
            observations.append(("ready", pid))
            emit({"event": "worker_ready", "pid": pid, "time_ns": starts})
            self.assertTrue(stopped.wait(3))
            stopped.clear()
            clock = max(starts + seconds * second, clock)
            observations.append(("venue-exit", pid))
            return SupervisionResult((), True)

        def company(through, work_before, limit):
            nonlocal clock
            self.assertLess(work_before, clock)
            self.assertGreater(limit * second, through - clock)
            observations.append(("company-exit", through))
            clock = through + 1
            stopped.set()
            return SupervisionResult((), True)

        with (
            patch("sourdough.trading.window_run.time_ns", side_effect=lambda: clock),
            patch("sourdough.trading.window_run.supervise_paper", side_effect=serve),
        ):
            result = run_window(
                self.store,
                self.company_id,
                self.engine,
                plan.window_id,
                company,
                segment_seconds=12,
                emit=Mock(),
            )
        self.assertTrue(result.completed)
        self.assertEqual(result.window_revision, registered.revision)
        self.assertEqual(result.missing_ranges, ((0, 2),))
        self.assertEqual(
            observations,
            [
                ("ready", 10),
                ("company-exit", opens + 3 * second),
                ("venue-exit", 10),
                ("ready", 20),
                ("company-exit", closes),
                ("venue-exit", 20),
            ],
        )

        company = Mock()
        with (
            patch("sourdough.trading.window_run.time_ns", return_value=opens),
            patch(
                "sourdough.trading.window_run.supervise_paper",
                return_value=SupervisionResult((), False),
            ),
        ):
            failed = run_window(
                self.store,
                self.company_id,
                self.engine,
                plan.window_id,
                company,
                segment_seconds=12,
                emit=Mock(),
            )
        self.assertFalse(failed.completed)
        self.assertEqual(failed.segments, ())
        company.assert_not_called()

    def test_closed_statement_uses_original_cash_and_deducts_only_operating_costs(self):
        day = date(2027, 1, 15)
        day_ns = 86_400 * 10**9
        opens = (day - date(1970, 1, 1)).days * day_ns
        closes = opens + day_ns - 1
        units = 100_000_000
        cost = ExpectedCost(
            "service", "charge-1", "operations", "accounting", "invoice", 3
        )
        request = CloseRequest(
            request_id="first-close",
            company_id=self.company_id,
            from_date=day,
            through_date=day,
            cash_account="operating-cash",
            currency="USDT",
            mapping_revision="operating-chart",
            statement_revision="original-operator-statement",
            opening_cash_minor=100,
            statement_cash_minor=97,
            expense_accounts=("operations",),
            expected_costs=(cost,),
            owner="accounting",
            recheck_at_ns=closes + 10**9,
            units_per_whole=units,
        )
        plan = replace(
            self.plan(opens, closes, cadence=day_ns // 2),
            cost_inventory_revision=CostInventory.for_close("first", request).revision,
        )
        with (
            patch("sourdough.trading.window.time_ns", return_value=opens - 100),
            hold_company_writer(self.store, self.company_id) as writer,
        ):
            window = register_managed_window(writer, self.engine, plan)

        def sample(slot, stamp, bid):
            self.venue.publish_quote(
                "venue",
                ask,
                stamp,
                stamp,
                bid_atoms_per_lot=bid,
            )
            with (
                patch(
                    "sourdough.trading.nautilus_paper.time_ns", return_value=stamp + 1
                ),
                hold_company_writer(self.store, self.company_id) as writer,
            ):
                return capture_window_sample(writer, self.engine, plan.window_id, slot)

        def statement(now, close_id=None):
            with patch("sourdough.trading.window_statement.time_ns", return_value=now):
                return read_paper_statement(
                    self.store,
                    self.company_id,
                    self.engine,
                    plan.window_id,
                    close_id=close_id,
                )

        def retain(now, terms):
            with (
                patch("sourdough.trading.statement_store.time_ns", return_value=now),
                patch("sourdough.trading.window_statement.time_ns", return_value=now),
                hold_company_writer(self.store, self.company_id) as writer,
            ):
                return retain_paper_statement(writer, self.engine, terms)

        period_request = StatementRequest("original-report", plan.window_id)
        ask = 60_000_000
        sample(0, opens + 10, ask - 10)
        ongoing = statement(opens + 11)
        self.assertIsNone(ongoing.trading.pnl_minor)
        self.assertIn("window-still-open", ongoing.trading.missing)
        self.assertIn("valuation-cadence", ongoing.company.missing)
        with self.assertRaisesRegex(WindowRefused, "Wait for the registered window"):
            retain(opens + 11, period_request)
        self.assertIsNone(
            read_retained_statement(self.store, self.company_id, "original-report")
        )
        _record_paper_run(self.store, self.company_id)
        with (
            patch("sourdough.trading.nautilus_paper.time_ns", return_value=opens + 13),
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            started = pool.submit(
                self.venue.submit,
                "statement-order-1",
                "paper",
                PaperIntent("statement-order", self.terms.revision, 20, ask),
            )
            order = None
            deadline = monotonic() + 4
            while order is None and monotonic() < deadline:
                order = self.venue.claim_command("venue")
                sleep(0.01)
            self.assertIsNotNone(order)
            self.venue.record_fill(
                "venue",
                order.order_id,
                "statement-fill",
                20,
                ask,
                4,
                effective_ns=opens + 13,
            )
            started.result(timeout=2)
        actual_cash = self.initial - 20 * ask - 4
        self.assertTrue(
            self.venue.record_account("venue", order.order_id, 20, actual_cash)
        )
        self.venue.publish_quote(
            "venue", ask + 50, closes - 4, closes - 4, bid_atoms_per_lot=ask + 30
        )
        with (
            patch("sourdough.trading.nautilus_paper.time_ns", return_value=closes - 3),
            hold_company_writer(self.store, self.company_id) as writer,
        ):
            capture_window_sample(writer, self.engine, plan.window_id, 1)
        self.venue.invalidate_quote()
        incomplete = statement(closes + 1)
        self.assertEqual(incomplete.trading.pnl_minor, 596)
        self.assertIsNone(incomplete.company.pnl_minor)
        self.assertIn("accounting-close", incomplete.company.missing)
        retained_original = retain(closes + 1, period_request)
        self.assertIsNone(
            retained_original.as_receipt()["statement"]["company"]["pnl_minor"]
        )
        with (
            patch("sourdough.accounting_close.time_ns", return_value=closes + 2),
            hold_company_writer(self.store, self.company_id) as writer,
        ):
            post_journal(
                writer,
                JournalEntry(
                    self.company_id,
                    cost.source,
                    cost.event_id,
                    "invoice",
                    day,
                    "USDT",
                    "operating-chart",
                    (JournalLine("operations", 3), JournalLine("operating-cash", -3)),
                    units_per_whole=units,
                ),
            )
            close_period(writer, request)
        completed = statement(closes + 3, request.request_id)
        self.assertEqual(completed.window_revision, window.revision)
        self.assertEqual(completed.trading.closing_minor, actual_cash + 20 * (ask + 30))
        self.assertEqual(
            (completed.venue_fees_atoms, completed.operating_cost_atoms), (4, 3)
        )
        self.assertEqual(completed.company.pnl_minor, 593)
        self.assertEqual(
            completed.company.time_weighted_return, Fraction(593, self.initial)
        )
        self.assertEqual(completed.company.missing, ())
        self.assertEqual(
            completed.as_report(), statement(closes + 4, request.request_id).as_report()
        )
        self.assertNotEqual(
            completed.as_report()["revision"], incomplete.as_report()["revision"]
        )
        corrected_request = StatementRequest(
            "corrected-report",
            plan.window_id,
            request.request_id,
            period_request.request_id,
        )
        corrected = retain(closes + 4, corrected_request)
        self.assertEqual(
            corrected.as_receipt()["statement"]["company"]["pnl_minor"], 593
        )
        self.assertEqual(
            read_retained_statement(
                self.store, self.company_id, period_request.request_id
            ),
            retained_original,
        )
        with self.assertRaisesRegex(WindowRefused, "original receipt"):
            retain(
                closes + 4,
                replace(period_request, accounting_close_id=request.request_id),
            )
        with self.assertRaisesRegex(WindowRefused, "latest report"):
            retain(
                closes + 4, replace(corrected_request, request_id="stale-correction")
            )
        with self.assertRaisesRegex(WindowRefused, "another company"):
            read_retained_statement(
                self.store, "unrelated", corrected_request.request_id
            )
        with closing(sqlite3.connect(self.venue.journal)) as db, db:
            db.execute("UPDATE sandbox_account_observation SET cash_atoms=cash_atoms+1")
        invalidated = statement(closes + 5, request.request_id)
        self.assertIn("venue-close", invalidated.trading.missing)
        self.assertIsNone(invalidated.company.pnl_minor)
        self.assertEqual(retain(closes + 6, corrected_request), corrected)
