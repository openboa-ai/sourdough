"""Flow 10: Interrupted review fails independently without blocking peer due work."""

import json
import unittest
from contextlib import closing
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time, time_ns

from sourdough.agent_desk import resolve_desk, save_draft
from sourdough.duty_run import ASSESSMENT_REVIEW, DutyRefused, WorkRunClaim
from sourdough.runtime.engine import CompanyRuntime, build_default_registry
from sourdough.runtime.registry import DutyContext, DutyOutcome
from sourdough.runtime.work_kernel import (
    DecisionEvidence,
    RunFenced,
    record_work_decision,
)
from sourdough.storage.db import open_writer, write_tx
from sourdough.writer_lease import hold_company_writer

from test_flow import cli, rows, seed_assessment_reviews


class IndependentReview(unittest.TestCase):
    def test_interrupted_review_does_not_stop_other_due_work(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        store = root / "company.sqlite"
        profile = "fixture/independent-reviews@1"
        company = cli(
            "found",
            store,
            "--setup-identity",
            "independent-review",
            "--charter-revision",
            "work",
            "--founder-scope",
            "manage-company",
            "--execution-profile",
            profile,
        )
        company_id = company["company_id"]
        seed_assessment_reviews(store, company, profile, int(time()))

        executed: list[dict] = []

        def handle_review(ctx: DutyContext) -> DutyOutcome:
            agent_id = ctx.work_item.owner_agent_id
            claim = WorkRunClaim(
                company_id=ctx.company_id,
                founder_id=agent_id,
                duty_id=ctx.work_item.work_item_id,
                run_id=ctx.run.run_id,
                fencing_token=ctx.run.fencing_token,
                grant_id=f"{agent_id}-grant",
                grant_scope="assessment",
                purpose=ASSESSMENT_REVIEW,
                execution_profile=profile,
            )
            payload = json.loads(ctx.work_item.payload_json)
            _, drafts = resolve_desk(
                ctx.writer, claim, ASSESSMENT_REVIEW, include_drafts=True
            )
            if payload["asset_id"] == "author-input":
                if not drafts:
                    save_draft(
                        ctx.writer,
                        claim,
                        ASSESSMENT_REVIEW,
                        name="report",
                        content="Keep the unfinished review.",
                        expected_revision=None,
                    )
                    raise ValueError("Simulated review crash before decision")
                self.assertEqual(len(drafts), 1)
                self.assertEqual(drafts[0].content, "Keep the unfinished review.")
                ev = DecisionEvidence(
                    kind="private_draft",
                    resource_id="report",
                    revision=drafts[0].revision,
                    observed_at_ns=time_ns(),
                    available_at_ns=time_ns(),
                )
            else:
                self.assertEqual(payload["asset_id"], "recipient-input")
                self.assertEqual(drafts, ())
                ev = DecisionEvidence(
                    kind="shared_publication",
                    resource_id="recipient-input",
                    revision=sha256(b"recipient").hexdigest(),
                    observed_at_ns=time_ns(),
                    available_at_ns=time_ns(),
                )

            ts = time_ns()
            with closing(open_writer(store, lease=ctx.writer)) as db, write_tx(db):
                record_work_decision(
                    db,
                    company_id=ctx.company_id,
                    work_item_id=claim.duty_id,
                    run_id=claim.run_id,
                    fencing_token=claim.fencing_token,
                    agent_id=agent_id,
                    action_kind="hold",
                    rationale="Verified my assigned company record.",
                    evidence=(ev,),
                    now_ns=ts,
                )
            executed.append(
                {
                    "agent_id": agent_id,
                    "duty_id": claim.duty_id,
                    "run_id": claim.run_id,
                }
            )
            return DutyOutcome(disposition="completed", result={"ok": True})

        runtime = CompanyRuntime(
            store,
            company_id,
            build_default_registry({"work.assessment_review": handle_review}),
        )

        # First pass: author fails after saving private draft, recipient commits independently!
        errors: list[Exception] = []
        for _ in range(2):
            try:
                runtime.step(max_dispatches=1, now_ns=time_ns())
            except ValueError as err:
                errors.append(err)
        self.assertEqual(len(errors), 1)
        self.assertEqual(
            rows(store, "SELECT work_item_id FROM work_decision"),
            [("recipient-review",)],
        )
        self.assertEqual(
            rows(
                store,
                "SELECT state FROM work_items WHERE work_item_id = 'author-review'",
            ),
            [("blocked",)],
        )
        [(old_run, old_token)] = rows(
            store,
            "SELECT run_id, fencing_token FROM work_runs WHERE work_item_id = 'author-review'",
        )
        old_claim = WorkRunClaim(
            company_id=company_id,
            founder_id="author",
            duty_id="author-review",
            run_id=old_run,
            fencing_token=int(old_token),
            grant_id="author-grant",
            grant_scope="assessment",
            purpose=ASSESSMENT_REVIEW,
            execution_profile=profile,
        )
        with hold_company_writer(store, company_id) as writer:
            with self.assertRaises((DutyRefused, RunFenced)):
                resolve_desk(writer, old_claim, ASSESSMENT_REVIEW, include_drafts=True)
            # Requeue failed item for retry on a fresh run
            with closing(open_writer(store, lease=writer)) as db, write_tx(db):
                db.execute(
                    "UPDATE work_items SET state = 'due', updated_at_ns = ? WHERE work_item_id = 'author-review'",
                    (time_ns(),),
                )

        # Second pass: author recovers on a new run, sees preserved draft, and commits!
        executed.clear()
        second_step = runtime.step(max_dispatches=4, now_ns=time_ns())
        self.assertEqual(len(second_step.executed_runs), 1)
        [recovered] = executed
        self.assertEqual(
            (recovered["agent_id"], recovered["duty_id"]), ("author", "author-review")
        )
        self.assertNotEqual(recovered["run_id"], old_run)
        self.assertEqual(
            rows(
                store,
                "SELECT run_id, status FROM work_runs WHERE work_item_id = 'author-review' ORDER BY rowid",
            ),
            [(old_run, "failed"), (recovered["run_id"], "completed")],
        )
        self.assertEqual(
            rows(store, "SELECT work_item_id FROM work_decision ORDER BY rowid"),
            [("recipient-review",), ("author-review",)],
        )
        self.assertEqual(rows(store, "PRAGMA foreign_key_check"), [])
