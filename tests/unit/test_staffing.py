import json
import sqlite3
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from unittest.mock import patch

from sourdough.company.founding import FoundingTerms, found
from sourdough.work.claims import DutyRefused, count_company_runs
from sourdough.company.onboarding import (
    accept_first_duty,
    claim_hired_first,
    invoke_onboarding,
    pending_onboarding,
    provision_hire,
    read_first_duty,
)
from sourdough.work import (
    WorkKernelRefused,
    claim_work_run,
    complete_work_run,
    create_work_item,
)
from sourdough.company.staffing import (
    HireRequest,
    StaffingAuthority,
    StaffingChoice,
    StaffingNeed,
    admit_hire,
    claim_staffing,
    read_need,
    read_staffing_outcome,
    record_choice,
    stage_staffing,
)
from sourdough.company.staffing_tools import StaffingTools
from sourdough.storage.db import write_uow
from sourdough.trading.policy import FIRST_DUTY_SCOPE, PAPER_EXECUTION
from sourdough.storage.lease import hold_company_writer


class Staffing(unittest.TestCase):
    def setUp(self):
        self.store = Path(self.enterContext(TemporaryDirectory())) / "company.sqlite"
        self.founding = found(
            self.store, FoundingTerms("setup", "charter", "paper", "profile")
        )
        self.lease = self.enterContext(ExitStack())
        self.writer = self.lease.enter_context(
            hold_company_writer(self.store, self.founding.company_id)
        )
        self.authority = StaffingAuthority(
            self.founding.grant_id, "profile", "assessment", slots=1, turns=4
        )
        self.now = int(time())

    def rows(self, query, arguments=()):
        with closing(sqlite3.connect(self.store.as_uri() + "?mode=ro", uri=True)) as db:
            return db.execute(query, arguments).fetchall()

    def stage(self, name):
        return stage_staffing(
            self.writer,
            self.authority,
            StaffingNeed(name, "Investigate book exceptions", 5, 1, 1, self.now),
        )

    def ready(self, name):
        revision = self.stage(name)
        claim = claim_staffing(self.writer, "profile", now=self.now)
        self.assertIsNotNone(claim)
        self.assertEqual(claim.duty_id, name)
        self.assertEqual(claim.founder_id, self.founding.founder_id)
        choice = StaffingChoice(
            revision,
            "hire",
            "The five cases exceed available capacity.",
            ("reassign", "defer"),
            120,
        )
        return claim, choice

    def test_staffing_choice_is_not_a_hire_and_request_replays(self):
        claim, choice = self.ready("capacity")
        with self.assertRaisesRegex(DutyRefused, "evidence read"):
            record_choice(self.writer, claim, choice)
        observation = read_need(self.writer, claim)
        self.assertEqual(observation["backlog"], 5)
        choice = replace(choice, evidence_revision=observation["revision"])
        choice_id = record_choice(self.writer, claim, choice)
        self.assertEqual(record_choice(self.writer, claim, choice), choice_id)
        self.assertEqual(self.rows("SELECT count(*) FROM agent"), [(1,)])
        request = HireRequest(
            "request", choice_id, "reviewer", "profile", "assessment", 4
        )
        with self.assertRaisesRegex(DutyRefused, "delegated scope"):
            admit_hire(self.writer, claim, replace(request, scope="paper"))
        receipt = admit_hire(self.writer, claim, request)
        self.assertNotEqual(receipt.agent_id, self.founding.founder_id)
        self.assertEqual(receipt, admit_hire(self.writer, claim, request))
        with self.assertRaisesRegex(DutyRefused, "replay conflicts"):
            admit_hire(self.writer, claim, replace(request, execution_profile="other"))
        self.assertEqual(self.rows("SELECT count(*) FROM agent"), [(2,)])
        self.assertEqual(self.rows("SELECT count(*) FROM standing_grant"), [(2,)])
        self.assertEqual(self.rows("SELECT allocated_turns FROM hire_receipt"), [(4,)])
        self.assertEqual(self.rows("SELECT count(*) FROM work_items"), [(2,)])
        self.assertEqual(self.rows("PRAGMA foreign_key_check"), [])

    def test_staffing_submission_admits_one_hire_or_preserves_the_precommit_state(self):
        claim, _ = self.ready("capacity")
        tools = StaffingTools(self.writer, claim)
        observed = tools.invoke("read_staffing_need", {})
        submit = "submit_staffing_decision"
        request = {"request_id": "one-hire", "role": "reviewer", "turns": 3}
        choice = {
            "evidence_revision": observed["revision"],
            "action": "hire",
            "rationale": "Assigned staff cannot cover the exceptions.",
            "alternatives": ["reassign", "defer"],
            "next_check_seconds": 120,
        }
        with self.assertRaisesRegex(DutyRefused, "explicit hire request"):
            tools.invoke(submit, choice | {"hire": None})
        with self.assertRaisesRegex(DutyRefused, "delegated scope or allocation"):
            tools.invoke(submit, choice | {"hire": request | {"turns": 5}})
        with self.assertRaisesRegex(DutyRefused, "Unexpected explicit hire"):
            tools.invoke(submit, choice | {"hire": request | {"scope": "paper"}})
        self.assertEqual(self.rows("SELECT count(*) FROM staffing_choice"), [(0,)])
        self.assertEqual(self.rows("SELECT count(*) FROM hire_receipt"), [(0,)])

        terms = choice | {"hire": request}
        result = tools.invoke(submit, terms)
        self.assertEqual(tools.invoke(submit, terms), result)
        with self.assertRaisesRegex(DutyRefused, "replay conflicts"):
            tools.invoke(submit, terms | {"hire": request | {"turns": 2}})
        self.assertEqual(
            self.rows(
                """SELECT h.choice_id,g.scope,a.execution_profile,h.allocated_turns
                   FROM hire_receipt h JOIN standing_grant g ON g.id=h.grant_id
                   JOIN agent a ON a.id=h.agent_id"""
            ),
            [(result["choice_id"], "assessment", "profile", 3)],
        )
        self.assertEqual(self.rows("SELECT count(*) FROM agent"), [(2,)])
        self.assertEqual(self.rows("PRAGMA foreign_key_check"), [])

    def test_staffing_submission_without_hire_keeps_the_manager_next_review(self):
        claim, _ = self.ready("capacity")
        tools = StaffingTools(self.writer, claim)
        observed = tools.invoke("read_staffing_need", {})
        terms = {
            "evidence_revision": observed["revision"],
            "action": "defer",
            "rationale": "Wait for the next coverage review.",
            "alternatives": ["hire", "reassign"],
            "next_check_seconds": 120,
            "hire": None,
        }
        response = tools.invoke("submit_staffing_decision", terms)
        self.assertIsNone(response["hire"])
        self.assertEqual(tools.invoke("submit_staffing_decision", terms), response)
        self.assertEqual(self.rows("SELECT count(*) FROM hire_receipt"), [(0,)])
        self.assertEqual(
            self.rows(
                """SELECT wi.owner_agent_id, wi.state
                   FROM work_items wi
                   JOIN staffing_follow_up f ON f.duty_id = wi.work_item_id
                   WHERE f.previous_duty_id = ?""",
                (claim.duty_id,),
            ),
            [(claim.founder_id, "scheduled")],
        )

    def test_second_committed_choice_cannot_reuse_the_first_allocation(self):
        first, first_choice = self.ready("first")
        obs1 = read_need(self.writer, first)
        self.assertEqual(obs1["available_slots"], 1)
        first_id = record_choice(
            self.writer,
            first,
            replace(first_choice, evidence_revision=obs1["revision"]),
        )
        request = HireRequest(
            "request", first_id, "reviewer", "profile", "assessment", 4
        )
        # Concurrent conflicting hire requests against the same single-slot choice
        # must converge to at most one admitted hire.
        contenders = (
            (first, request),
            (first, replace(request, request_id="later")),
        )

        def try_hire(contender):
            claim, terms = contender
            try:
                return admit_hire(self.writer, claim, terms)
            except DutyRefused:
                return None

        with ThreadPoolExecutor(max_workers=2) as workers:
            results = list(workers.map(try_hire, contenders))
        self.assertEqual(sum(result is not None for result in results), 1)
        self.assertEqual(self.rows("SELECT count(*) FROM agent"), [(2,)])
        self.assertEqual(self.rows("SELECT count(*) FROM hire_receipt"), [(1,)])

        # A subsequent staffing assignment after slot exhaustion still cannot hire.
        second, second_choice = self.ready("second")
        obs2 = read_need(self.writer, second)
        self.assertEqual(obs2["available_slots"], 0)
        second_id = record_choice(
            self.writer,
            second,
            replace(second_choice, evidence_revision=obs2["revision"]),
        )
        with self.assertRaisesRegex(DutyRefused, "delegated scope or allocation"):
            admit_hire(
                self.writer,
                second,
                replace(request, request_id="second-req", choice_id=second_id),
            )
        self.assertEqual(self.rows("SELECT count(*) FROM hire_receipt"), [(1,)])

    def test_revocation_before_claim_does_not_reissue_staffing_authority(self):
        self.stage("due-before-revocation")
        self.revoke_manager()
        self.assertIsNone(claim_staffing(self.writer, "profile", now=self.now))
        self.assertEqual(self.rows("SELECT count(*) FROM work_runs"), [(0,)])
        self.assertEqual(self.rows("SELECT count(*) FROM agent"), [(1,)])

    def test_historical_receipt_reopens_after_revocation_without_new_admission(self):
        first, first_choice = self.ready("first")
        first_id = record_choice(
            self.writer,
            first,
            replace(
                first_choice,
                evidence_revision=read_need(self.writer, first)["revision"],
            ),
        )
        request = HireRequest(
            "original", first_id, "reviewer", "profile", "assessment", 4
        )
        original = admit_hire(self.writer, first, request)

        later, later_choice = self.ready("later")
        later_id = record_choice(
            self.writer,
            later,
            replace(
                later_choice,
                evidence_revision=read_need(self.writer, later)["revision"],
            ),
        )
        self.revoke_manager()
        self.assertEqual(admit_hire(self.writer, first, request), original)
        with self.assertRaisesRegex(DutyRefused, "replay conflicts"):
            admit_hire(self.writer, first, replace(request, turns=3))
        with self.assertRaisesRegex(DutyRefused, "no longer current"):
            admit_hire(
                self.writer,
                later,
                replace(request, request_id="second", choice_id=later_id),
            )
        self.assertEqual(self.rows("SELECT count(*) FROM hire_receipt"), [(1,)])

    def revoke_manager(self):
        with closing(sqlite3.connect(self.store)) as db, db:
            db.execute(
                "UPDATE standing_grant SET scope='revoked' WHERE id=?",
                (self.founding.grant_id,),
            )

    def test_hired_identity_reopens_the_same_private_desk_and_accepts_its_duty(self):
        manager, choice = self.ready("hire")
        choice = replace(
            choice, evidence_revision=read_need(self.writer, manager)["revision"]
        )
        choice_id = record_choice(self.writer, manager, choice)
        receipt = admit_hire(
            self.writer,
            manager,
            HireRequest("hire", choice_id, "reviewer", "profile", "assessment", 4),
        )
        self.assertIsNone(claim_hired_first(self.writer, receipt.agent_id, "profile"))
        probes = []

        def blocked(profile):
            probes.append(profile)
            return False

        first = provision_hire(
            self.writer, receipt.agent_id, "assessment", blocked, now=self.now
        )
        self.assertEqual(first.state, "blocked")
        self.assertIsNone(claim_hired_first(self.writer, receipt.agent_id, "profile"))
        self.assertEqual(
            provision_hire(
                self.writer, receipt.agent_id, "assessment", blocked, now=self.now + 1
            ),
            first,
        )
        self.assertEqual(probes, ["profile"])
        prepared = provision_hire(
            self.writer,
            receipt.agent_id,
            "assessment",
            lambda profile: profile == "profile",
            now=first.retry_at,
        )
        self.assertEqual(prepared.state, "ready")
        self.assertIsNone(
            claim_hired_first(self.writer, receipt.agent_id, "replacement")
        )
        hire = claim_hired_first(self.writer, receipt.agent_id, "profile")
        self.assertIsNotNone(hire)
        self.assertEqual(hire.duty_id, prepared.first_duty_id)
        self.assertEqual(hire.founder_id, receipt.agent_id)
        with self.assertRaises(DutyRefused):
            read_first_duty(self.writer, replace(hire, founder_id=manager.founder_id))
        with self.assertRaisesRegex(DutyRefused, "own current desk"):
            accept_first_duty(self.writer, hire, "unread", "Accept the work.")
        context = read_first_duty(self.writer, hire)
        self.assertEqual(context["charter_revision"], "charter")
        self.assertEqual(context["assignment_summary"], "Investigate book exceptions")
        self.assertEqual(context["granted_scope"], "assessment")
        with self.assertRaisesRegex(DutyRefused, "not available|unavailable"):
            invoke_onboarding(self.writer, hire, "paper_buy", {"quantity": 1})
        self.assertEqual(read_first_duty(self.writer, hire), context)
        for _ in range(2):
            self.assertEqual(
                accept_first_duty(
                    self.writer,
                    hire,
                    context["revision"],
                    "Accept the capacity review.",
                ),
                hire.duty_id,
            )
        self.assertEqual(self.rows("SELECT count(*) FROM private_desk"), [(2,)])
        self.assertEqual(
            self.rows("SELECT count(*) FROM onboarding_acceptance"), [(1,)]
        )
        self.assertEqual(
            self.rows("SELECT state FROM hire_onboarding"), [("accepted",)]
        )
        self.assertEqual(self.rows("PRAGMA foreign_key_check"), [])

    def arrange_hire(self, turns):
        manager, choice = self.ready("initial-staffing")
        choice_id = record_choice(
            self.writer,
            manager,
            replace(
                choice, evidence_revision=read_need(self.writer, manager)["revision"]
            ),
        )
        return manager, admit_hire(
            self.writer,
            manager,
            HireRequest(
                "hire",
                choice_id,
                "reviewer",
                "profile",
                self.authority.allowed_scope,
                turns,
            ),
        )

    def test_kernel_scheduler_cannot_claim_beyond_a_hire_allocation(self):
        self.authority = replace(self.authority, allowed_scope="paper")
        _, hire = self.arrange_hire(turns=1)
        paper_scopes = {PAPER_EXECUTION: FIRST_DUTY_SCOPE}
        provision_hire(
            self.writer,
            hire.agent_id,
            PAPER_EXECUTION,
            lambda _: True,
            now=self.now,
            purpose_scopes=paper_scopes,
        )
        started = claim_hired_first(
            self.writer,
            hire.agent_id,
            "profile",
            purpose_scopes=paper_scopes,
        )
        self.assertIsNotNone(started)
        first = read_first_duty(self.writer, started)
        accept_first_duty(self.writer, started, first["revision"], "Review the market.")
        with write_uow(self.writer) as db:
            complete_work_run(
                db,
                started.run_id,
                started.fencing_token,
                outcome={"disposition": "completed"},
            )
            second_item, _ = create_work_item(
                db,
                company_id=self.founding.company_id,
                owner_agent_id=hire.agent_id,
                duty_kind="quant.paper_decision",
                source_kind="unit",
                source_id="over-turn-limit",
            )
            with self.assertRaisesRegex(WorkKernelRefused, "remaining turn allocation"):
                claim_work_run(
                    db,
                    company_id=self.founding.company_id,
                    work_item_id=second_item.work_item_id,
                    lease_owner="test-worker",
                    lease_ttl_ns=60_000_000_000,
                )
        self.assertEqual(
            self.rows(
                "SELECT state FROM work_items WHERE work_item_id = ?",
                (second_item.work_item_id,),
            ),
            [("due",)],
        )
        self.assertEqual(count_company_runs(self.store, self.founding.company_id), 2)

    def test_committed_hire_resumes_before_another_staffing_turn(self):
        original, hire = self.arrange_hire(turns=2)
        self.stage("second-need")
        pending = pending_onboarding(self.writer, "profile", "assessment")
        self.assertEqual(pending, original)
        outcome = read_staffing_outcome(self.writer, pending)
        self.assertEqual(outcome.hire, hire)
        provision_hire(
            self.writer, hire.agent_id, "assessment", lambda _: True, now=self.now
        )
        hire_claim = claim_hired_first(self.writer, hire.agent_id, "profile")
        self.assertIsNotNone(hire_claim)
        self.assertEqual(hire_claim.founder_id, hire.agent_id)
        first = read_first_duty(self.writer, hire_claim)
        accept_first_duty(
            self.writer, hire_claim, first["revision"], "Accept the original work."
        )
        self.assertEqual(self.rows("SELECT count(*) FROM hire_receipt"), [(1,)])
        self.assertEqual(self.rows("SELECT count(*) FROM private_desk"), [(2,)])
        self.assertEqual(
            self.rows("SELECT state FROM work_items WHERE work_item_id='second-need'"),
            [("due",)],
        )

    def test_interrupted_first_claim_is_fenced_and_reopens_the_same_desk(self):
        _, hire = self.arrange_hire(turns=2)
        provision_hire(
            self.writer, hire.agent_id, "assessment", lambda _: True, now=self.now
        )
        departed = claim_hired_first(self.writer, hire.agent_id, "profile")
        self.assertIsNotNone(departed)
        before = read_first_duty(self.writer, departed)
        replacement = claim_hired_first(
            self.writer, hire.agent_id, "profile", resume=True
        )
        self.assertIsNotNone(replacement)
        self.assertEqual(replacement.duty_id, departed.duty_id)
        self.assertEqual(replacement.founder_id, departed.founder_id)
        self.assertNotEqual(replacement.run_id, departed.run_id)
        refreshed = read_first_duty(self.writer, replacement)
        accept_first_duty(
            self.writer,
            replacement,
            refreshed["revision"],
            "Accept the original work.",
        )
        self.assertEqual(
            self.rows("SELECT run_id, revision FROM onboarding_acceptance"),
            [(replacement.run_id, before["revision"])],
        )
        self.assertIn(
            (departed.run_id, "fenced"),
            self.rows("SELECT run_id, status FROM work_runs"),
        )

    def test_non_hiring_judgment_atomically_arms_one_later_review(self):
        first, choice = self.ready("staffing")
        evidence = read_need(self.writer, first)
        judgment = replace(
            choice,
            evidence_revision=evidence["revision"],
            action="defer",
            rationale="Re-check available capacity before spending.",
            alternatives=("hire", "reassign"),
        )
        with patch("sourdough.company.staffing.time", return_value=self.now):
            original = record_choice(self.writer, first, judgment)
        self.assertEqual(record_choice(self.writer, first, judgment), original)
        outcome = read_staffing_outcome(self.writer, first)
        self.assertIsNone(outcome.hire)
        self.assertIsNone(
            claim_staffing(self.writer, "profile", now=outcome.next_due_at - 1)
        )
        resumed = claim_staffing(self.writer, "profile", now=outcome.next_due_at)
        self.assertIsNotNone(resumed)
        self.assertNotEqual(resumed.duty_id, first.duty_id)
        self.assertEqual(resumed.founder_id, first.founder_id)
        self.assertEqual(read_need(self.writer, resumed)["available_at"], self.now)
        self.assertEqual(
            self.rows("SELECT previous_duty_id,duty_id FROM staffing_follow_up"),
            [(first.duty_id, resumed.duty_id)],
        )
        self.assertEqual(self.rows("SELECT count(*) FROM agent"), [(1,)])

    def test_no_unassigned_staff_preserves_the_delegated_hiring_allowance(self):
        stage_staffing(
            self.writer,
            self.authority,
            StaffingNeed("overloaded", "Review the backlog", 5, 0, 1, self.now),
        )
        manager = claim_staffing(self.writer, "profile", now=self.now)
        observation = StaffingTools(self.writer, manager).invoke(
            "read_staffing_need", {}
        )
        self.assertEqual(
            observation["existing_staff_capacity"], {"unassigned": 0, "assigned": 1}
        )
        self.assertNotIn("available_capacity", observation)
        self.assertEqual(
            (observation["available_slots"], observation["available_turns"]), (1, 4)
        )

    def test_manager_sees_only_staffing_tools_and_requires_a_separate_hire(self):
        manager, _ = self.ready("need")
        tools = StaffingTools(self.writer, manager)
        observation = tools.invoke("read_staffing_need", {})
        request = tools.invoke(
            "record_staffing_choice",
            {
                "action": "defer",
                "alternatives": ["reassign", "hire"],
                "evidence_revision": observation["revision"],
                "rationale": "Defer while testing the current team's capacity.",
                "next_check_seconds": 300,
            },
        )
        with self.assertRaisesRegex(DutyRefused, "choice to hire"):
            tools.invoke(
                "request_hire",
                {
                    "request_id": "unwarranted",
                    "choice_id": request["choice_id"],
                    "role": "reviewer",
                    "execution_profile": observation["profile"],
                    "scope": observation["scope"],
                    "turns": 2,
                },
            )
        with self.assertRaisesRegex(DutyRefused, "not available"):
            tools.invoke("paper_buy", {"quantity": 1, "limit_minor_units": 100})
        self.assertEqual(self.rows("SELECT count(*) FROM agent"), [(1,)])
        script = Path(__file__).resolve().parents[2] / "tools/codex_employee.py"
        response = subprocess.run(
            [
                sys.executable,
                "-IB",
                script,
                "--mcp-staffing",
                "unused",
                self.store.with_suffix(".json"),
            ],
            input='{"jsonrpc":"2.0","id":1,"method":"tools/list"}\n',
            capture_output=True,
            check=True,
            text=True,
            timeout=5,
        )
        registered = json.loads(response.stdout)["result"]["tools"]
        self.assertEqual(
            [definition["name"] for definition in registered],
            ["read_staffing_need", "submit_staffing_decision"],
        )
        hire_schema = registered[1]["inputSchema"]["properties"]["hire"]["anyOf"][1]
        self.assertEqual(set(hire_schema["required"]), {"request_id", "role", "turns"})
        self.assertFalse(hire_schema["additionalProperties"])
