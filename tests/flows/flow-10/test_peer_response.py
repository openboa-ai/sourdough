"""Flow 10: Dependent peer-response yield, answer, and resume without a second start."""

import json
import sqlite3
import subprocess
import sys
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time, time_ns

from sourdough.collaboration.assets import assign_project
from sourdough.company.onboarding import (
    accept_first_duty,
    claim_hired_first,
    provision_hire,
    read_first_duty,
)
from sourdough.runtime.engine import CompanyRuntime, build_default_registry
from sourdough.runtime.registry import DutyContext, DutyOutcome
from sourdough.work import (
    mark_peer_request_resumed,
    open_peer_request,
    read_peer_request_outcome,
    record_peer_request_read,
    record_work_decision,
    resolve_peer_request,
)
from sourdough.company.staffing import (
    HireCommitment,
    StaffingChoice,
    claim_staffing,
    read_need,
    submit_staffing_decision,
)
from sourdough.storage.db import open_writer, write_tx
from sourdough.storage.lease import hold_company_writer


def cli(command, *arguments):
    result = subprocess.run(
        [sys.executable, "-IB", "-m", "sourdough.cli", command, *map(str, arguments)],
        capture_output=True,
        text=True,
        timeout=10,
    )
    if result.returncode != 0:
        raise AssertionError(result.stderr)
    return json.loads(result.stdout)


def rows(store, sql, parameters=()):
    with closing(sqlite3.connect(store.as_uri() + "?mode=ro", uri=True)) as db:
        return db.execute(sql, parameters).fetchall()


class PeerResponse(unittest.TestCase):
    def test_company_runs_response_and_resumes_original_duty_without_a_second_start(
        self,
    ):
        with TemporaryDirectory() as scratch:
            root = Path(scratch)
            store, envelope = root / "company.sqlite", root / "staffing.json"
            profile = "fixture/dependent-work@1"
            company = cli(
                "found",
                store,
                "--setup-identity",
                "peer-decision",
                "--charter-revision",
                "work",
                "--founder-scope",
                "manage-company",
                "--execution-profile",
                profile,
            )
            company_id = company["company_id"]
            founder_id = company["founder_id"]
            identity = ("--company-id", company_id)
            with hold_company_writer(store, company_id) as writer:
                assign_project(
                    writer,
                    company["grant_id"],
                    "records",
                    (founder_id,),
                    publishers=(),
                    peer_responders=(founder_id,),
                )
            now = int(time())
            envelope.write_text(
                json.dumps(
                    {
                        "authority": {
                            "manager_grant_id": company["grant_id"],
                            "execution_profile": profile,
                            "allowed_scope": "assessment",
                            "slots": 1,
                            "turns": 3,
                        },
                        "need": {
                            "duty_id": "check-records",
                            "summary": "Review records in the project.",
                            "backlog": 4,
                            "available_capacity": 0,
                            "assigned_capacity": 1,
                            "available_at": now,
                            "project_id": "records",
                        },
                    }
                ),
                encoding="utf-8",
            )
            cli("stage-staffing", store, envelope, *identity)

            with hold_company_writer(store, company_id) as writer:
                staffing_claim = claim_staffing(writer, profile, now=now)
                self.assertIsNotNone(staffing_claim)
                need = read_need(writer, staffing_claim)
                choice = StaffingChoice(
                    evidence_revision=need["revision"],
                    action="hire",
                    rationale="No available reviewer.",
                    alternatives=("reassign", "defer"),
                    next_check_seconds=300,
                )
                commitment = HireCommitment(
                    request_id="hire-reviewer", role="reviewer", turns=3
                )
                first_submit = submit_staffing_decision(
                    writer, staffing_claim, choice, commitment
                )
                replay_submit = submit_staffing_decision(
                    writer, staffing_claim, choice, commitment
                )
                self.assertEqual(replay_submit, first_submit)
                _, hire_receipt = first_submit
                assert hire_receipt is not None
                self.assertEqual(hire_receipt.allocated_turns, 3)
                requester = hire_receipt.agent_id

                provision_hire(
                    writer, requester, "assessment", lambda _p: True, now=now
                )
                first_claim = claim_hired_first(writer, requester, profile)
                self.assertIsNotNone(first_claim)
                first_desk = read_first_duty(writer, first_claim)
                accept_first_duty(
                    writer,
                    first_claim,
                    first_desk["revision"],
                    "Review the count.",
                )

                # Requester yields first duty to waiting on a blocking peer request to founder
                ts0 = time_ns()
                with closing(open_writer(store, lease=writer)) as db, write_tx(db):
                    open_peer_request(
                        db,
                        company_id=company_id,
                        requester_work_item_id=first_claim.duty_id,
                        requester_run_id=first_claim.run_id,
                        fencing_token=first_claim.fencing_token,
                        recipient_agent_id=founder_id,
                        question="Reconcile now or await the next batch?",
                        expected_decision="Choose the timing.",
                        evidence_refs=[],
                        deadline_ns=ts0 + 60_000_000_000,
                        request_id="peer-req-timing",
                        request_key="timing",
                        project_id="records",
                        now_ns=ts0,
                    )

            def handle_peer(ctx: DutyContext) -> DutyOutcome:
                ts = time_ns()
                with closing(open_writer(store, lease=ctx.writer)) as db, write_tx(db):
                    req = record_peer_request_read(
                        db,
                        company_id=ctx.company_id,
                        request_id="peer-req-timing",
                        actor_id=founder_id,
                        response_run_id=ctx.run.run_id,
                        response_fencing_token=ctx.run.fencing_token,
                        now_ns=ts,
                    )
                    self.assertEqual(
                        req.question, "Reconcile now or await the next batch?"
                    )
                    resolve_peer_request(
                        db,
                        company_id=ctx.company_id,
                        request_id="peer-req-timing",
                        actor_id=founder_id,
                        resolution_state="answered",
                        response_payload={"answer": "Check after the next batch."},
                        response_run_id=ctx.run.run_id,
                        response_fencing_token=ctx.run.fencing_token,
                        now_ns=ts + 1,
                    )
                return DutyOutcome(disposition="completed", result={"answered": True})

            def handle_resumed_assessment(ctx: DutyContext) -> DutyOutcome:
                ts = time_ns()
                with closing(open_writer(store, lease=ctx.writer)) as db, write_tx(db):
                    mark_peer_request_resumed(
                        db,
                        company_id=ctx.company_id,
                        request_id="peer-req-timing",
                        resumed_run_id=ctx.run.run_id,
                    )
                    reply = read_peer_request_outcome(
                        db,
                        company_id=ctx.company_id,
                        requester_work_item_id=ctx.work_item.work_item_id,
                        actor_id=requester,
                    )
                    self.assertIsNotNone(reply)
                    self.assertEqual(reply["outcome"], "answered")
                    record_work_decision(
                        db,
                        company_id=ctx.company_id,
                        work_item_id=ctx.work_item.work_item_id,
                        run_id=ctx.run.run_id,
                        fencing_token=ctx.run.fencing_token,
                        agent_id=requester,
                        action_kind="investigate",
                        rationale=str(reply["answer"]),
                        evidence=(),
                        now_ns=ts,
                    )
                return DutyOutcome(disposition="completed", result={"resumed": True})

            runtime = CompanyRuntime(
                store,
                company_id,
                build_default_registry(
                    {
                        "work.peer_response": handle_peer,
                        "work.assessment": handle_resumed_assessment,
                    }
                ),
            )
            summary = runtime.step(max_dispatches=4, now_ns=time_ns())
            self.assertEqual(len(summary.executed_runs), 2)

            [(stored_requester,)] = rows(store, "SELECT agent_id FROM hire_receipt")
            self.assertEqual(stored_requester, requester)
            [
                (
                    first_duty,
                    original_run,
                    response_duty,
                    answer_run,
                    resumed_run,
                    outcome,
                )
            ] = rows(
                store,
                """SELECT requester_work_item_id, requester_run_id, response_work_item_id,
                          answered_run_id, resumed_run_id, state
                   FROM work_peer_requests""",
            )
            self.assertEqual(outcome, "answered")
            self.assertEqual(
                rows(
                    store,
                    """SELECT agent_id, work_item_id, run_id, duty_kind
                       FROM work_runs ORDER BY rowid""",
                )[1:],
                [
                    (requester, first_duty, original_run, "work.assessment"),
                    (founder_id, response_duty, answer_run, "work.peer_response"),
                    (requester, first_duty, resumed_run, "work.assessment"),
                ],
            )
            self.assertNotEqual(original_run, resumed_run)
            self.assertEqual(
                rows(
                    store,
                    "SELECT work_item_id, run_id, rationale FROM work_decision",
                ),
                [(first_duty, resumed_run, "Check after the next batch.")],
            )
            self.assertEqual(rows(store, "PRAGMA foreign_key_check"), [])
