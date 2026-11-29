"""Connected Flow 10: Multi-agent draft, shared publication, conversation, handoff, and unattended follow-up."""

import json
import sqlite3
import subprocess
import sys
import unittest
from contextlib import closing
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time, time_ns

from sourdough.desk.workspace import resolve_desk, save_draft
from sourdough.collaboration.assets import (
    Selection,
    assign_project,
    project_access,
    publish_selection,
    read_shared_asset,
)
from sourdough.collaboration.delivery import acknowledge_delivery, read_inbox
from sourdough.collaboration.conversations import Post, append_message, read_messages
from sourdough.work.claims import ASSESSMENT_REVIEW, WorkRunClaim
from sourdough.company.onboarding import (
    accept_first_duty,
    claim_hired_first,
    provision_hire,
    read_first_duty,
)
from sourdough.runtime.engine import CompanyRuntime, build_default_registry
from sourdough.runtime.registry import DutyContext, DutyOutcome
from sourdough.work import DecisionEvidence, create_work_item, record_work_decision
from sourdough.company.staffing import (
    HireCommitment,
    StaffingChoice,
    claim_staffing,
    read_need,
    submit_staffing_decision,
)
from sourdough.storage.db import open_writer, scoped_reader, write_tx
from sourdough.collaboration.handoff import (
    HandoffOffer,
    accept_handoff,
    accepted_handoff,
    discover_handoffs,
    offer_handoff,
)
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


def seed_assessment_reviews(store, company, profile, now):
    company_id, manager = company["company_id"], company["grant_id"]
    now_ns = int(now) * 1_000_000_000
    with hold_company_writer(store, company_id) as writer:
        with closing(open_writer(store, lease=writer)) as database, write_tx(database):
            database.execute(
                "INSERT INTO staffing_authority VALUES (?,?,'assessment',2,4,'manage-company')",
                (manager, profile),
            )
            for idx, agent in enumerate(("author", "recipient")):
                request_id, choice, grant, review = (
                    f"{agent}-{suffix}"
                    for suffix in ("request", "choice", "grant", "review")
                )
                history, run_id = f"{agent}-hire-history", f"{agent}-hire-run"
                database.execute(
                    """INSERT INTO work_items (
                           work_item_id, company_id, owner_agent_id, duty_kind, state,
                           source_kind, source_id, payload_json, created_at_ns, updated_at_ns
                       ) VALUES (?, ?, ?, 'work.staffing', 'settled', 'staffing', ?, '{}', ?, ?)""",
                    (
                        history,
                        company_id,
                        company["founder_id"],
                        history,
                        now_ns,
                        now_ns,
                    ),
                )
                database.execute(
                    """INSERT INTO work_runs (
                           run_id, company_id, work_item_id, agent_id, duty_kind, status,
                           fencing_token, budget_ceiling_minor, created_at_ns, updated_at_ns
                       ) VALUES (?, ?, ?, ?, 'work.staffing', 'completed', 1, 0, ?, ?)""",
                    (
                        run_id,
                        company_id,
                        history,
                        company["founder_id"],
                        now_ns,
                        now_ns,
                    ),
                )
                database.execute(
                    "INSERT INTO staffing_assignment VALUES (?,?,?,'fixture',?)",
                    (history, manager, "{}", now),
                )
                database.execute(
                    "INSERT INTO staffing_read VALUES (?,'{}','fixture',?)",
                    (run_id, now),
                )
                database.execute(
                    "INSERT INTO staffing_choice VALUES (?,?,?,'{}',?)",
                    (history, run_id, choice, now),
                )
                database.execute(
                    "INSERT INTO agent VALUES (?,?,?)", (agent, company_id, profile)
                )
                database.execute(
                    "INSERT INTO standing_grant VALUES (?,?,'assessment')",
                    (grant, agent),
                )
                database.execute(
                    "INSERT INTO hire_receipt VALUES (?,?,?,?,?,4,'{}',?)",
                    (request_id, choice, manager, agent, grant, now),
                )
                database.execute(
                    "INSERT INTO private_desk VALUES (?,?)", (agent, f"{agent}-desk")
                )
                create_work_item(
                    database,
                    company_id=company_id,
                    owner_agent_id=agent,
                    duty_kind="work.assessment_review",
                    source_kind="shared_asset",
                    source_id=f"{agent}-input",
                    work_item_id=review,
                    payload={"asset_id": f"{agent}-input"},
                    state="due",
                    actor_id=company["founder_id"],
                    now_ns=now_ns + idx,
                )
        assign_project(
            writer, manager, "analysis", ("author", "recipient"), publishers=("author",)
        )
        with closing(open_writer(store, lease=writer)) as database, write_tx(database):
            for agent in ("author", "recipient"):
                database.execute(
                    """INSERT INTO shared_publication
                       (asset_id,company_id,project_id,author_id,work_item_id,content,request_id,request_digest,audience) VALUES
                       (?,?,'analysis',?,?,?,'seed','seed',?)""",
                    (
                        f"{agent}-input",
                        company_id,
                        agent,
                        f"{agent}-hire-history",
                        agent,
                        json.dumps([agent]),
                    ),
                )


class ConnectedFlow(unittest.TestCase):
    def test_end_to_end(self):
        with TemporaryDirectory() as scratch:
            root = Path(scratch)
            store = root / "company.sqlite"
            profile = "fixture/collaboration-script@1"
            company = cli(
                "found",
                store,
                "--setup-identity",
                "collaboration",
                "--charter-revision",
                "work",
                "--founder-scope",
                "manage-company",
                "--execution-profile",
                profile,
            )
            company_id = company["company_id"]
            now = int(time())
            seed_assessment_reviews(store, company, profile, now)

            executed: list[dict] = []

            def handle_review(ctx: DutyContext) -> DutyOutcome:
                agent_id = ctx.work_item.owner_agent_id
                grant_id = f"{agent_id}-grant"
                claim = WorkRunClaim(
                    company_id=ctx.company_id,
                    founder_id=agent_id,
                    duty_id=ctx.work_item.work_item_id,
                    run_id=ctx.run.run_id,
                    fencing_token=ctx.run.fencing_token,
                    grant_id=grant_id,
                    grant_scope="assessment",
                    purpose=ASSESSMENT_REVIEW,
                    execution_profile=profile,
                )
                payload = json.loads(ctx.work_item.payload_json)
                asset_id = str(payload["asset_id"])
                writer = ctx.writer

                if asset_id == "author-input":
                    [project] = project_access(writer, claim, ASSESSMENT_REVIEW)
                    draft = save_draft(
                        writer,
                        claim,
                        ASSESSMENT_REVIEW,
                        name="review",
                        content="Checked discrepancy. Private details.",
                        expected_revision=None,
                    )
                    asset = publish_selection(
                        writer,
                        claim,
                        ASSESSMENT_REVIEW,
                        Selection(
                            request_id="selected",
                            draft_name=draft.name,
                            draft_revision=draft.revision,
                            project_id=project.project_id,
                            project_revision=project.revision,
                            audience=("author", "recipient"),
                            start=0,
                            end=20,
                        ),
                    )
                    append_message(
                        writer,
                        claim,
                        ASSESSMENT_REVIEW,
                        Post(
                            project_id=project.project_id,
                            project_revision=project.revision,
                            request_id="question",
                            body="Can you check the discrepancy?",
                            asset_id=asset.asset_id,
                        ),
                    )
                    offer_handoff(
                        writer,
                        claim,
                        HandoffOffer(
                            request_id="transfer",
                            recipient_id="recipient",
                            asset_id=asset.asset_id,
                            expires_at=4102444800,
                            expected_result="Independently check the discrepancy.",
                        ),
                        now=now,
                    )
                    rationale = "Pass the check to another Agent."
                    evidence_id = asset.asset_id
                    evidence_rev = sha256(asset.content.encode("utf-8")).hexdigest()
                elif asset_id == "recipient-input":
                    [project] = project_access(writer, claim, ASSESSMENT_REVIEW)
                    deliveries, _ = read_inbox(writer, claim, ASSESSMENT_REVIEW, "")
                    [delivery] = deliveries
                    self.assertIsNone(delivery.read_run)
                    messages, _ = read_messages(
                        writer, claim, ASSESSMENT_REVIEW, project.project_id, ""
                    )
                    [message] = messages
                    self.assertEqual(message.sender_id, "author")
                    self.assertEqual(message.body, "Can you check the discrepancy?")
                    self.assertEqual(message.message_id, delivery.message_id)
                    ack = acknowledge_delivery(
                        writer, claim, ASSESSMENT_REVIEW, delivery.delivery_id
                    )
                    self.assertTrue(ack.read_run)
                    append_message(
                        writer,
                        claim,
                        ASSESSMENT_REVIEW,
                        Post(
                            project_id=project.project_id,
                            project_revision=project.revision,
                            request_id="answer",
                            body="I will check the discrepancy.",
                            asset_id="",
                        ),
                    )
                    [offer] = discover_handoffs(
                        writer, claim, ASSESSMENT_REVIEW, now=now
                    )
                    self.assertEqual(offer["sender_id"], "author")
                    accept_handoff(
                        writer, claim, ASSESSMENT_REVIEW, offer["offer_id"], now=now
                    )
                    rationale = "Accepted the offered check in a separate review."
                    evidence_id = offer["asset_id"]
                    evidence_rev = sha256(
                        read_shared_asset(
                            writer, claim, ASSESSMENT_REVIEW, evidence_id
                        ).content.encode("utf-8")
                    ).hexdigest()
                else:
                    evidence = read_shared_asset(
                        writer, claim, ASSESSMENT_REVIEW, asset_id
                    )
                    self.assertEqual(evidence.author_id, "author")
                    self.assertEqual(evidence.content, "Checked discrepancy.")
                    _, drafts = resolve_desk(
                        writer, claim, ASSESSMENT_REVIEW, include_drafts=True
                    )
                    self.assertEqual(drafts, ())
                    with scoped_reader(store) as rdb:
                        handoff = accepted_handoff(rdb, claim, asset_id)
                    self.assertIsNotNone(handoff)
                    self.assertEqual(
                        handoff["expected_result"],
                        "Independently check the discrepancy.",
                    )
                    rationale = "Independently reviewed the shared discrepancy."
                    evidence_id = evidence.asset_id
                    evidence_rev = sha256(evidence.content.encode("utf-8")).hexdigest()

                ts = time_ns()
                with closing(open_writer(store, lease=writer)) as db, write_tx(db):
                    record_work_decision(
                        db,
                        company_id=ctx.company_id,
                        work_item_id=claim.duty_id,
                        run_id=claim.run_id,
                        fencing_token=claim.fencing_token,
                        agent_id=agent_id,
                        action_kind="hold",
                        rationale=rationale,
                        evidence=(
                            DecisionEvidence(
                                kind="shared_publication",
                                resource_id=evidence_id,
                                revision=evidence_rev,
                                observed_at_ns=ts,
                                available_at_ns=ts,
                            ),
                        ),
                        now_ns=ts,
                    )
                executed.append(
                    {
                        "agent_id": agent_id,
                        "duty_id": claim.duty_id,
                        "run_id": claim.run_id,
                    }
                )
                return DutyOutcome(
                    disposition="completed", result={"rationale": rationale}
                )

            runtime = CompanyRuntime(
                store,
                company_id,
                build_default_registry({"work.assessment_review": handle_review}),
            )
            summary = runtime.step(max_dispatches=4, now_ns=time_ns())
            self.assertEqual(len(summary.executed_runs), 3)
            self.assertEqual(len(executed), 3)
            sender, recipient, next_review = executed
            self.assertEqual(
                [item["agent_id"] for item in (sender, recipient, next_review)],
                ["author", "recipient", "recipient"],
            )
            self.assertEqual(
                len({item["run_id"] for item in (sender, recipient, next_review)}),
                3,
            )
            self.assertEqual(
                rows(
                    store,
                    "SELECT successor_work_item_id, accepted_run_id FROM work_handoff",
                ),
                [(next_review["duty_id"], recipient["run_id"])],
            )
            self.assertEqual(
                rows(
                    store,
                    "SELECT sender_id, run_id, body FROM project_message ORDER BY rowid",
                ),
                [
                    ("author", sender["run_id"], "Can you check the discrepancy?"),
                    ("recipient", recipient["run_id"], "I will check the discrepancy."),
                ],
            )
            self.assertEqual(
                rows(
                    store,
                    """SELECT m.sender_id, d.recipient_id, d.read_run_id
                       FROM project_delivery d JOIN project_message m USING(message_id)
                       ORDER BY d.rowid""",
                ),
                [
                    ("author", "recipient", recipient["run_id"]),
                    ("recipient", "author", None),
                ],
            )
            self.assertEqual(
                rows(
                    store,
                    "SELECT state FROM work_items WHERE work_item_id = ?",
                    (sender["duty_id"],),
                ),
                [("cancelled",)],
            )
            self.assertEqual(
                rows(
                    store,
                    """SELECT a.author_id, a.content, wi.owner_agent_id, wi.state
                       FROM work_handoff h
                       JOIN shared_publication a ON a.asset_id = h.asset_id
                       JOIN work_items wi ON wi.work_item_id = h.successor_work_item_id
                       WHERE h.successor_work_item_id = ?""",
                    (next_review["duty_id"],),
                ),
                [("author", "Checked discrepancy.", "recipient", "settled")],
            )
            self.assertEqual(rows(store, "PRAGMA foreign_key_check"), [])

    def test_one_company_start_runs_two_due_reviews_without_a_market_or_client(self):
        with TemporaryDirectory() as scratch:
            root = Path(scratch)
            store, envelope = root / "company.sqlite", root / "staffing.json"
            profile = "fixture/scripted@1"
            company = cli(
                "found",
                store,
                "--setup-identity",
                "company-only",
                "--charter-revision",
                "work",
                "--founder-scope",
                "manage-company",
                "--execution-profile",
                profile,
            )
            company_id = company["company_id"]
            identity = ("--company-id", company_id)
            now = int(time())
            envelope.write_text(
                json.dumps(
                    {
                        "authority": {
                            "manager_grant_id": company["grant_id"],
                            "execution_profile": profile,
                            "allowed_scope": "assessment",
                            "slots": 1,
                            "turns": 4,
                        },
                        "need": {
                            "duty_id": "records",
                            "summary": "Check company records",
                            "backlog": 4,
                            "available_capacity": 0,
                            "assigned_capacity": 1,
                            "available_at": now,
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
                _, hire_receipt = submit_staffing_decision(
                    writer,
                    staffing_claim,
                    StaffingChoice(
                        evidence_revision=need["revision"],
                        action="hire",
                        rationale="Backlog exceeds capacity.",
                        alternatives=("reassign", "defer"),
                        next_check_seconds=300,
                    ),
                    HireCommitment(
                        request_id="fixture-hire",
                        role="reviewer",
                        turns=4,
                    ),
                )
                assert hire_receipt is not None
                hired_agent = hire_receipt.agent_id
                hired_grant = hire_receipt.grant_id
                provision_hire(
                    writer, hired_agent, "assessment", lambda _p: True, now=now
                )
                first_claim = claim_hired_first(writer, hired_agent, profile)
                self.assertIsNotNone(first_claim)
                first_desk = read_first_duty(writer, first_claim)
                accept_first_duty(
                    writer,
                    first_claim,
                    first_desk["revision"],
                    first_desk["assignment_summary"],
                )
                save_draft(
                    writer,
                    first_claim,
                    first_claim.purpose,
                    name="private-research",
                    content="Private comparison notes.",
                    expected_revision=None,
                )
                ts = time_ns()
                with closing(open_writer(store, lease=writer)) as db, write_tx(db):
                    create_work_item(
                        db,
                        company_id=company_id,
                        owner_agent_id=hired_agent,
                        duty_kind="work.assessment_review",
                        source_kind="follow_up",
                        source_id="review-1",
                        payload={"sequence": 1},
                        state="due",
                        actor_id=hired_agent,
                        now_ns=ts,
                    )
                    db.execute(
                        "UPDATE work_runs SET status = 'completed', updated_at_ns = ? WHERE run_id = ?",
                        (ts, first_claim.run_id),
                    )
                    db.execute(
                        "UPDATE work_items SET state = 'settled', updated_at_ns = ? WHERE work_item_id = ?",
                        (ts, first_claim.duty_id),
                    )

            reviews: list[dict] = []

            def handle_review(ctx: DutyContext) -> DutyOutcome:
                payload = json.loads(ctx.work_item.payload_json)
                seq = int(payload["sequence"])
                claim = WorkRunClaim(
                    company_id=ctx.company_id,
                    founder_id=hired_agent,
                    duty_id=ctx.work_item.work_item_id,
                    run_id=ctx.run.run_id,
                    fencing_token=ctx.run.fencing_token,
                    grant_id=hired_grant,
                    grant_scope="assessment",
                    purpose=ASSESSMENT_REVIEW,
                    execution_profile=profile,
                )
                _, drafts = resolve_desk(
                    ctx.writer, claim, ASSESSMENT_REVIEW, include_drafts=True
                )
                self.assertEqual(len(drafts), 1)
                self.assertEqual(drafts[0].content, "Private comparison notes.")
                ts_now = time_ns()
                next_id = None
                with closing(open_writer(store, lease=ctx.writer)) as db, write_tx(db):
                    record_work_decision(
                        db,
                        company_id=ctx.company_id,
                        work_item_id=claim.duty_id,
                        run_id=claim.run_id,
                        fencing_token=claim.fencing_token,
                        agent_id=hired_agent,
                        action_kind="hold",
                        rationale=f"Check review #{seq}",
                        evidence=(
                            DecisionEvidence(
                                kind="private_draft",
                                resource_id="private-research",
                                revision=drafts[0].revision,
                                observed_at_ns=ts_now - 10,
                                available_at_ns=ts_now - 20,
                            ),
                        ),
                        now_ns=ts_now,
                    )
                    next_item, _ = create_work_item(
                        db,
                        company_id=ctx.company_id,
                        owner_agent_id=hired_agent,
                        duty_kind="work.assessment_review",
                        source_kind="follow_up",
                        source_id=f"review-{seq + 1}",
                        parent_work_item_id=claim.duty_id,
                        payload={"sequence": seq + 1},
                        state="due" if seq == 1 else "scheduled",
                        actor_id=hired_agent,
                        now_ns=ts_now + 1,
                    )
                    next_id = next_item.work_item_id
                reviews.append(
                    {
                        "agent_id": hired_agent,
                        "duty_id": claim.duty_id,
                        "run_id": claim.run_id,
                        "next_duty_id": next_id,
                    }
                )
                return DutyOutcome(disposition="completed", result={"sequence": seq})

            runtime = CompanyRuntime(
                store,
                company_id,
                build_default_registry({"work.assessment_review": handle_review}),
            )
            summary = runtime.step(max_dispatches=4, now_ns=time_ns())
            self.assertEqual(len(summary.executed_runs), 2)
            first, later = reviews
            self.assertEqual(first["agent_id"], later["agent_id"])
            self.assertEqual(first["next_duty_id"], later["duty_id"])
            self.assertNotEqual(first["run_id"], later["run_id"])
            self.assertEqual(
                rows(
                    store,
                    "SELECT state FROM work_items WHERE work_item_id = ?",
                    (later["next_duty_id"],),
                ),
                [("scheduled",)],
            )
            self.assertEqual(
                rows(store, "SELECT count(*) FROM work_decision"),
                [(2,)],
            )
            self.assertEqual(
                rows(
                    store,
                    "SELECT name FROM sqlite_schema WHERE name IN ('paper_binding', 'paper_order')",
                ),
                [],
            )
            self.assertEqual(rows(store, "PRAGMA foreign_key_check"), [])
