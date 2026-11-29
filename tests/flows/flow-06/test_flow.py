"""Connected Flow 06: Core OS staffing, onboarding, private Desk, work decision, and SIGKILL recovery."""

import json
import signal
import sqlite3
import subprocess
import sys
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time

from sourdough.ops.supervisor import supervise_worker

WORKER = r'''
import argparse
import json
import os
import signal
import sys
from contextlib import closing
from pathlib import Path
from time import time, time_ns

from sourdough.desk.workspace import resolve_desk, save_draft
from sourdough.work.claims import WorkRunClaim
from sourdough.company.onboarding import (
    accept_first_duty,
    claim_hired_first,
    provision_hire,
    read_first_duty,
)
from sourdough.work import (
    DecisionEvidence,
    claim_work_run,
    complete_work_run,
    create_work_item,
    record_work_decision,
)
from sourdough.company.staffing import (
    HireRequest,
    StaffingChoice,
    admit_hire,
    claim_staffing,
    read_need,
    record_choice,
)
from sourdough.storage.db import open_reader, open_writer, read_tx, write_tx
from sourdough.ops.supervisor import announce_ready
from sourdough.storage.lease import hold_company_writer


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("store")
    parser.add_argument("company_id")
    parser.add_argument("profile")
    parser.add_argument("marker")
    parser.add_argument("fault_site")
    parser.add_argument("result_path")
    parser.add_argument("--ready-fd", type=int, required=True)
    parser.add_argument("--store-key", required=True)
    args = parser.parse_args()

    store = Path(args.store)
    marker = Path(args.marker)
    result_path = Path(args.result_path)
    fault_site = args.fault_site

    def crash_once() -> None:
        if not marker.exists():
            marker.touch()
            os.kill(os.getpid(), signal.SIGKILL)

    with hold_company_writer(store, args.company_id) as writer:
        announce_ready(args.ready_fd, writer)
        now = int(time())

        # 1. Staffing review & hire admission (with SIGKILL recovery after choice)
        staffing_claim = claim_staffing(
            writer, args.profile, now=now, resume_interrupted=True
        )
        if staffing_claim is not None:
            need = read_need(writer, staffing_claim)
            saved = need.get("saved_choice")
            if saved is None:
                choice_id = record_choice(
                    writer,
                    staffing_claim,
                    StaffingChoice(
                        evidence_revision=need["revision"],
                        action="hire",
                        rationale="Backlog exceeds available capacity.",
                        alternatives=("reassign", "defer"),
                        next_check_seconds=300,
                    ),
                )
                if fault_site == "after_staffing_choice":
                    crash_once()
            else:
                choice_id = saved["choice_id"]
            admit_hire(
                writer,
                staffing_claim,
                HireRequest(
                    request_id="fixture-hire",
                    choice_id=choice_id,
                    role="reviewer",
                    execution_profile=need["profile"],
                    scope=need["scope"],
                    turns=3,
                ),
            )

        # 2. Provision hired agent if pending
        def _needs_first_decision(conn, duty_id: str) -> bool:
            return (
                conn.execute(
                    "SELECT 1 FROM work_decision WHERE work_item_id = ?",
                    (duty_id,),
                ).fetchone()
                is None
            )

        with closing(open_reader(store)) as rdb, read_tx(rdb):
            hire_row = rdb.execute(
                "SELECT agent_id, grant_id FROM hire_receipt ORDER BY rowid LIMIT 1"
            ).fetchone()
        assert hire_row is not None
        hired_agent_id, hired_grant_id = str(hire_row[0]), str(hire_row[1])
        with closing(open_reader(store)) as rdb, read_tx(rdb):
            ob_row = rdb.execute(
                "SELECT state FROM hire_onboarding WHERE agent_id = ?",
                (hired_agent_id,),
            ).fetchone()
        if ob_row is None or str(ob_row[0]) not in ("ready", "accepted"):
            provision_hire(
                writer,
                hired_agent_id,
                "assessment",
                lambda _profile: True,
                now=now,
            )

        # 3. Hired agent's first duty (with SIGKILL recovery after acceptance or decision)
        first_claim = claim_hired_first(
            writer,
            hired_agent_id,
            args.profile,
            resume=True,
            resume_work=_needs_first_decision,
        )
        if first_claim is not None:
            first_desk = read_first_duty(writer, first_claim)
            with closing(open_reader(store)) as rdb, read_tx(rdb):
                accepted = (
                    rdb.execute(
                        "SELECT 1 FROM onboarding_acceptance WHERE duty_id = ?",
                        (first_claim.duty_id,),
                    ).fetchone()
                    is not None
                )
            if not accepted:
                accept_first_duty(
                    writer,
                    first_claim,
                    first_desk["revision"],
                    first_desk["assignment_summary"],
                )
                if fault_site == "after_acceptance":
                    crash_once()
            _, existing_drafts = resolve_desk(
                writer, first_claim, first_claim.purpose, include_drafts=True
            )
            if not existing_drafts:
                saved_draft = save_draft(
                    writer,
                    first_claim,
                    first_claim.purpose,
                    name="private-research",
                    content="Private comparison notes.",
                    expected_revision=None,
                )
                draft_rev = saved_draft.revision
            else:
                draft_rev = existing_drafts[0].revision
            ts = time_ns()
            with closing(open_writer(store, lease=writer)) as db, write_tx(db):
                record_work_decision(
                    db,
                    company_id=args.company_id,
                    work_item_id=first_claim.duty_id,
                    run_id=first_claim.run_id,
                    fencing_token=first_claim.fencing_token,
                    agent_id=hired_agent_id,
                    action_kind="investigate",
                    rationale="Observed six rather than eight.",
                    evidence=(
                        DecisionEvidence(
                            kind="private_draft",
                            resource_id="private-research",
                            revision=draft_rev,
                            observed_at_ns=ts - 10,
                            available_at_ns=ts - 20,
                        ),
                    ),
                    now_ns=ts,
                )
                complete_work_run(
                    db,
                    first_claim.run_id,
                    first_claim.fencing_token,
                    outcome={"disposition": "recommend_change"},
                    now_ns=ts + 1,
                )
                create_work_item(
                    db,
                    company_id=args.company_id,
                    owner_agent_id=hired_agent_id,
                    duty_kind="work.assessment_review",
                    source_kind="follow_up",
                    source_id=first_claim.duty_id,
                    parent_work_item_id=first_claim.duty_id,
                    dedupe_key=f"follow-up:{first_claim.duty_id}",
                    payload={"prior_work_item_id": first_claim.duty_id},
                    actor_id=hired_agent_id,
                    now_ns=ts + 2,
                )
            if fault_site == "after_decision":
                crash_once()

        # 4. Follow-up review on new work item (verifies private Desk draft survived across runs)
        ts2 = time_ns()
        with closing(open_writer(store, lease=writer)) as db, write_tx(db):
            follow_row = db.execute(
                """SELECT work_item_id FROM work_items
                   WHERE company_id = ? AND owner_agent_id = ?
                     AND duty_kind = 'work.assessment_review' AND state = 'due'
                   ORDER BY rowid LIMIT 1""",
                (args.company_id, hired_agent_id),
            ).fetchone()
            assert follow_row is not None
            follow_item_id = str(follow_row[0])
            follow_run = claim_work_run(
                db,
                company_id=args.company_id,
                work_item_id=follow_item_id,
                lease_owner="flow-06-worker",
                lease_ttl_ns=60_000_000_000,
                required_scope="assessment",
                now_ns=ts2,
            )
        review_claim = WorkRunClaim(
            company_id=args.company_id,
            founder_id=hired_agent_id,
            duty_id=follow_item_id,
            run_id=follow_run.run_id,
            fencing_token=follow_run.fencing_token,
            grant_id=hired_grant_id,
            grant_scope="assessment",
            purpose="assessment_review",
            execution_profile=args.profile,
        )
        _, drafts = resolve_desk(
            writer, review_claim, review_claim.purpose, include_drafts=True
        )
        assert len(drafts) == 1 and drafts[0].content == "Private comparison notes."
        with closing(open_writer(store, lease=writer)) as db, write_tx(db):
            record_work_decision(
                db,
                company_id=args.company_id,
                work_item_id=follow_item_id,
                run_id=follow_run.run_id,
                fencing_token=follow_run.fencing_token,
                agent_id=hired_agent_id,
                action_kind="hold",
                rationale="Check the original result.",
                evidence=(
                    DecisionEvidence(
                        kind="private_draft",
                        resource_id="private-research",
                        revision=drafts[0].revision,
                        observed_at_ns=ts2 + 1,
                        available_at_ns=ts2,
                    ),
                ),
                now_ns=ts2 + 2,
            )
            complete_work_run(
                db,
                follow_run.run_id,
                follow_run.fencing_token,
                outcome={"action": "hold"},
                now_ns=ts2 + 3,
            )
        result_path.write_text(
            json.dumps(
                {
                    "review": {
                        "claim": {
                            "agent_id": review_claim.founder_id,
                            "duty_id": review_claim.duty_id,
                            "run_id": review_claim.run_id,
                            "execution_profile": review_claim.execution_profile,
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''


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


class ConnectedFlow(unittest.TestCase):
    def test_end_to_end(self):
        for fault_site in (
            "after_decision",
            "after_acceptance",
            "after_staffing_choice",
        ):
            with (
                self.subTest(fault_site=fault_site),
                TemporaryDirectory() as local,
            ):
                root = Path(local)
                store = root / "company.sqlite"
                profile = "fixture/scripted@1"
                founded = cli(
                    "found",
                    store,
                    "--setup-identity",
                    "fixture",
                    "--charter-revision",
                    "synthetic",
                    "--founder-scope",
                    "manage-company",
                    "--execution-profile",
                    profile,
                )
                company_id = founded["company_id"]
                identity = ("--company-id", company_id)
                now = int(time())
                envelope = root / "envelope.json"
                envelope.write_text(
                    json.dumps(
                        {
                            "authority": {
                                "manager_grant_id": founded["grant_id"],
                                "execution_profile": profile,
                                "allowed_scope": "assessment",
                                "slots": 1,
                                "turns": 5,
                            },
                            "need": {
                                "duty_id": "capacity",
                                "summary": "Inspect available evidence",
                                "backlog": 5,
                                "available_capacity": 0,
                                "assigned_capacity": 1,
                                "available_at": now,
                            },
                        }
                    ),
                    encoding="utf-8",
                )
                cli("stage-staffing", store, envelope, *identity)

                marker = root / "cut"
                result_path = root / "result.json"
                events: list[dict] = []
                supervision = supervise_worker(
                    [
                        sys.executable,
                        "-IB",
                        "-c",
                        WORKER,
                        str(store),
                        company_id,
                        profile,
                        str(marker),
                        fault_site,
                        str(result_path),
                    ],
                    store,
                    company_id,
                    max_restarts=1,
                    startup_seconds=10,
                    max_seconds=20,
                    emit=events.append,
                )
                self.assertTrue(supervision.completed, events)
                self.assertEqual(len(supervision.attempts), 2)
                original, resumed = supervision.attempts
                self.assertEqual(original.returncode, -signal.SIGKILL)
                self.assertIsNotNone(resumed.ready_at_ns)
                self.assertLess(original.exited_at_ns, resumed.ready_at_ns)

                result = json.loads(result_path.read_text(encoding="utf-8"))
                claim = result["review"]["claim"]
                ((agent_id, first_duty),) = rows(
                    store,
                    """SELECT a.agent_id, a.first_duty_id FROM hire_onboarding a
                       JOIN onboarding_acceptance w ON w.duty_id = a.first_duty_id""",
                )
                self.assertNotEqual(agent_id, founded["founder_id"])
                self.assertEqual(claim["agent_id"], agent_id)
                self.assertNotEqual(claim["duty_id"], first_duty)
                self.assertEqual(claim["execution_profile"], profile)

                extra_run = fault_site in (
                    "after_acceptance",
                    "after_staffing_choice",
                )
                expected_runs = 4 if extra_run else 3
                self.assertEqual(
                    rows(store, "SELECT count(*) FROM work_runs"),
                    [(expected_runs,)],
                )
                if fault_site == "after_acceptance":
                    self.assertEqual(
                        rows(
                            store,
                            """SELECT accepted.status, count(resumed.run_id)
                               FROM onboarding_acceptance receipt
                               JOIN work_runs accepted ON accepted.run_id = receipt.run_id
                               JOIN work_runs resumed
                                 ON resumed.work_item_id = receipt.duty_id
                                AND resumed.status = 'completed'
                               GROUP BY accepted.run_id""",
                        ),
                        [("fenced", 1)],
                    )
                if fault_site == "after_staffing_choice":
                    self.assertEqual(
                        rows(
                            store,
                            """SELECT decision.run_id != admission.run_id, origin.status
                               FROM staffing_choice decision
                               JOIN work_runs origin ON origin.run_id = decision.run_id
                               JOIN hire_receipt hired ON hired.choice_id = decision.choice_id
                               JOIN hire_admission_run admission
                                 ON admission.request_id = hired.request_id""",
                        ),
                        [(1, "fenced")],
                    )
                self.assertEqual(
                    rows(store, "SELECT count(*) FROM work_decision"),
                    [(2,)],
                )
                self.assertEqual(rows(store, "PRAGMA foreign_key_check"), [])
                self.assertEqual(
                    rows(
                        store,
                        "SELECT domain FROM installed_domains ORDER BY domain",
                    ),
                    [("core",)],
                )
