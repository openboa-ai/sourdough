import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from sourdough.abandoned_work import requeue_uncommitted_work
from sourdough.company import FoundingTerms, found
from sourdough.duty_run import DutyRefused
from sourdough.trading.accounts import open_company_paper_book
from functools import partial

from sourdough.first_duty import (
    claim_first_duty as _claim_first_duty,
    require_scope_authority,
)
from sourdough.trading.ledger import submit_company_paper_book_order
from sourdough.trading.policy import (
    FIRST_DUTY_SCOPE,
    PAPER_EXECUTION,
    POSITION_REVIEW,
    allow_trading_review_transition,
    has_trading_committed_result,
)
from sourdough.work import (
    ResultReference,
    ReviewDecision,
    claim_follow_up as _claim_follow_up,
    finish_first_duty as _finish_first_duty,
    read_follow_up_result,
    settle_review as _settle_review,
)
from sourdough.writer_lease import hold_company_writer

claim_first_duty = partial(
    _claim_first_duty, scope=FIRST_DUTY_SCOPE, purpose=PAPER_EXECUTION
)
require_paper_authority = partial(
    require_scope_authority, purpose=PAPER_EXECUTION, scope=FIRST_DUTY_SCOPE
)
finish_first_duty = partial(
    _finish_first_duty,
    purpose=POSITION_REVIEW,
    first_purpose=PAPER_EXECUTION,
    expected_scope=FIRST_DUTY_SCOPE,
    allowed_purposes=(PAPER_EXECUTION, POSITION_REVIEW),
)


def claim_follow_up(
    store,
    company_id,
    execution_profile,
    *,
    now,
    allow_paper_execution=False,
    eligible_paper_result=None,
):
    return _claim_follow_up(
        store,
        company_id,
        execution_profile,
        now=now,
        purposes=(
            (POSITION_REVIEW, PAPER_EXECUTION)
            if allow_paper_execution
            else (POSITION_REVIEW,)
        ),
        eligible_by_purpose=(
            {PAPER_EXECUTION: eligible_paper_result}
            if eligible_paper_result is not None
            else None
        ),
    )


def settle_review(
    store,
    follow_up,
    decision,
    *,
    now,
    successor_purpose=POSITION_REVIEW,
    successor_result=None,
    historical_paper=False,
    paper_review_only=False,
    eligible_result=None,
):
    return _settle_review(
        store,
        follow_up,
        decision,
        now=now,
        successor_purpose=successor_purpose,
        successor_result=successor_result,
        eligible_result=eligible_result,
        allow_transition=lambda frm, to, res: allow_trading_review_transition(
            frm,
            to,
            res,
            historical_paper=historical_paper,
            paper_review_only=paper_review_only,
        ),
    )


class RecoverAbandonedWork(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.store = self.root / "company.sqlite"
        self.company_id = found(
            self.store, FoundingTerms("setup", "charter", "paper", "profile")
        ).company_id

    def requeue(self, **filters):
        with hold_company_writer(
            self.store, self.company_id, lease_directory=self.root / "lease"
        ) as writer:
            return requeue_uncommitted_work(
                writer,
                committed_predicates=(has_trading_committed_result,),
                **filters,
            )

    def start(self):
        return claim_first_duty(self.store, self.company_id, "profile")

    def scheduled(self):
        return claim_follow_up(self.store, self.company_id, "profile", now=100)

    def test_original_duty_requeued_once_and_old_claim_cannot_add_risk(self):
        departed = self.start()
        self.assertEqual(self.requeue(), (departed.run_id,))
        self.assertEqual(self.requeue(), ())
        recovered = self.start()
        self.assertEqual(recovered.duty_id, departed.duty_id)
        self.assertEqual(recovered.founder_id, departed.founder_id)
        self.assertNotEqual(recovered.run_id, departed.run_id)
        with closing(sqlite3.connect(self.store)) as connection:
            with self.assertRaisesRegex(DutyRefused, "no longer current"):
                require_paper_authority(connection, departed)
            require_paper_authority(connection, recovered)

    def test_requeued_review_keeps_previous_read_but_requires_a_new_read(self):
        opening = self.start()
        result = ResultReference("document", "result", "observed", 100)
        finish_first_duty(self.store, opening, result, due_at=100)
        old = self.scheduled()

        def project(connection, ref):
            return {"revision": ref.revision}

        read_follow_up_result(self.store, old, now=100, read=project)
        self.assertEqual(self.requeue(), (old.claim.run_id,))
        new = self.scheduled()
        proposal = ReviewDecision(
            "new-decision", result.revision, "hold", "Checked.", 60
        )
        with self.assertRaisesRegex(DutyRefused, "no longer current"):
            settle_review(self.store, old, proposal, now=101)
        with self.assertRaisesRegex(DutyRefused, "authorized result read"):
            settle_review(self.store, new, proposal, now=101)
        read_follow_up_result(self.store, new, now=101, read=project)
        follow_up = settle_review(self.store, new, proposal, now=102)
        self.assertEqual(follow_up.due_at, 162)
        with closing(sqlite3.connect(self.store)) as connection:
            self.assertCountEqual(
                connection.execute("SELECT run_id FROM work_result_read").fetchall(),
                [(old.claim.run_id,), (new.claim.run_id,)],
            )

    def test_duty_with_external_effect_is_not_requeued(self):
        with hold_company_writer(
            self.store, self.company_id, lease_directory=self.root / "lease"
        ) as writer:
            binding = open_company_paper_book(
                writer,
                binding_id="paper-main",
                book_name="Main Paper",
                account_id="paper-acct",
                currency="USD",
                starting_minor_units=10_000,
                exposure_limit_minor_units=5_000,
            )
            opening = self.start()
            order = submit_company_paper_book_order(
                writer,
                binding_id=binding.binding_id,
                actor_id=opening.founder_id,
                action_id="action-1",
                instrument_id="BTC-USDT",
                side="buy",
                quantity=1,
                limit_minor_units=200,
                market_price_minor_units=100,
                fill_mode="immediate",
                run_id=opening.run_id,
            )
        self.assertEqual(order["status"], "filled")
        self.assertEqual(self.requeue(), ())
        with closing(sqlite3.connect(self.store)) as connection:
            self.assertEqual(
                connection.execute("SELECT count(*) FROM duty_run").fetchone(), (1,)
            )
            self.assertEqual(
                connection.execute("SELECT state FROM duty").fetchone(), ("running",)
            )

    def test_core_only_requeue_ignores_unregistered_domain_tables(self):
        core_store = self.root / "core-only.sqlite"
        core_receipt = found(
            core_store, FoundingTerms("core", "charter-v1", "manage", "profile-v1")
        )
        from sourdough.first_duty import claim_first_duty

        claim = claim_first_duty(
            core_store,
            core_receipt.company_id,
            "profile-v1",
            scope="manage",
            purpose="core_duty",
        )
        with hold_company_writer(core_store, core_receipt.company_id) as writer:
            self.assertEqual(requeue_uncommitted_work(writer), (claim.run_id,))

    def test_hired_review_recovery_does_not_fence_the_founder_review(self):
        opening = self.start()
        result = ResultReference("document", "result", "observed", 100)
        finish_first_duty(self.store, opening, result, due_at=100)
        work = self.scheduled()
        self.assertEqual(self.requeue(purpose=POSITION_REVIEW, hired_only=True), ())
        self.assertEqual(self.requeue(purpose=POSITION_REVIEW), (work.claim.run_id,))
