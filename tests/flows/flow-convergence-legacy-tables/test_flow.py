"""Connected Flow (Wave 3B): Canonical Work Kernel lifecycle with zero Gen-1 SQLite tables."""

from __future__ import annotations

import sqlite3
import unittest
from contextlib import closing
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time, time_ns

from sourdough.desk.workspace import resolve_desk, save_draft
from sourdough.company.founding import FoundingTerms, found, reopen
from sourdough.collaboration.assets import (
    Selection,
    assign_project,
    publish_selection,
    read_shared_asset,
)
from sourdough.collaboration.delivery import acknowledge_delivery, read_inbox
from sourdough.collaboration.conversations import Post, append_message, read_messages
from sourdough.work.claims import ASSESSMENT_REVIEW, DutyRefused, WorkRunClaim
from sourdough.company.onboarding import (
    accept_first_duty,
    claim_hired_first,
    provision_hire,
    read_first_duty,
)
from sourdough.company.retirement import (
    TERMINATION_SCOPE,
    Retirement,
    employment_revision,
    retire_agent,
)
from sourdough.runtime.engine import CompanyRuntime, build_default_registry
from sourdough.runtime.registry import DutyContext, DutyOutcome
from sourdough.work import (
    DecisionEvidence,
    RunFenced,
    claim_work_run,
    complete_work_run,
    create_work_item,
    mark_peer_request_resumed,
    open_peer_request,
    read_peer_request_outcome,
    record_peer_request_read,
    record_work_decision,
    resolve_peer_request,
)
from sourdough.company.staffing import (
    HireCommitment,
    StaffingAuthority,
    StaffingChoice,
    StaffingNeed,
    claim_staffing,
    read_need,
    stage_staffing,
    submit_staffing_decision,
)
from sourdough.storage.db import open_reader, open_writer, read_tx, write_tx
from sourdough.collaboration.handoff import (
    HandoffOffer,
    accept_handoff,
    discover_handoffs,
    offer_handoff,
)
from sourdough.ipc.projections.work_timeline import read_local_board_timeline
from sourdough.storage.lease import hold_company_writer


class ConnectedFlow(unittest.TestCase):
    def test_end_to_end(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = root / "company.sqlite"
            profile = "wave3b/canonical@1"
            now = int(time())

            # 1. Found company -> canonical company.founding anchor in work_items & clean reopen
            founded = found(
                store,
                FoundingTerms("wave3b-co", "charter-v1", "manage-company", profile),
            )
            reopened = reopen(store, founded.company_id)
            self.assertEqual(reopened.due_work_ids, (founded.due_work_id,))

            company_id = founded.company_id
            founder_id = founded.founder_id

            # 2. Staff & onboard a reviewer + peer colleague on canonical WorkRunClaim
            with hold_company_writer(store, company_id) as writer:
                proj_rev0 = assign_project(
                    writer,
                    founded.grant_id,
                    "audit-proj",
                    (founder_id,),
                    publishers=(founder_id,),
                    peer_responders=(founder_id,),
                )
                stage_staffing(
                    writer,
                    StaffingAuthority(
                        manager_grant_id=founded.grant_id,
                        execution_profile=profile,
                        allowed_scope="assessment",
                        slots=1,
                        turns=5,
                    ),
                    StaffingNeed(
                        duty_id="staff-reviewer",
                        summary="Hire reviewer for audit-proj",
                        backlog=3,
                        available_capacity=0,
                        assigned_capacity=1,
                        available_at=now,
                        project_id="audit-proj",
                    ),
                )
                staff_claim = claim_staffing(writer, profile, now=now)
                self.assertIsNotNone(staff_claim)
                need = read_need(writer, staff_claim)
                choice = StaffingChoice(
                    evidence_revision=need["revision"],
                    action="hire",
                    rationale="Need dedicated reviewer.",
                    alternatives=("reassign", "defer"),
                    next_check_seconds=300,
                )
                commitment = HireCommitment(
                    request_id="hire-1", role="reviewer", turns=5
                )
                admitted = submit_staffing_decision(
                    writer, staff_claim, choice, commitment
                )
                self.assertEqual(
                    submit_staffing_decision(writer, staff_claim, choice, commitment),
                    admitted,
                )
                _, hire_receipt = admitted
                assert hire_receipt is not None
                reviewer_id = hire_receipt.agent_id
                reviewer_grant = hire_receipt.grant_id

                # Add a colleague with assessment grant + HR custodian for retirement check
                colleague_id = "colleague-signoff"
                colleague_grant = "grant-colleague-signoff"
                with closing(open_writer(store, lease=writer)) as db, write_tx(db):
                    db.execute(
                        "INSERT INTO agent VALUES (?, ?, ?)",
                        (colleague_id, company_id, profile),
                    )
                    db.execute(
                        "INSERT INTO standing_grant VALUES (?, ?, 'assessment')",
                        (colleague_grant, colleague_id),
                    )
                    db.execute(
                        "INSERT INTO private_desk VALUES (?, ?)",
                        (colleague_id, "colleague-desk"),
                    )
                    db.execute(
                        "INSERT INTO agent VALUES ('hr-custodian', ?, ?)",
                        (company_id, profile),
                    )
                    db.execute(
                        "INSERT INTO standing_grant VALUES ('hr-grant', 'hr-custodian', ?)",
                        (TERMINATION_SCOPE,),
                    )
                assign_project(
                    writer,
                    founded.grant_id,
                    "audit-proj",
                    (founder_id, reviewer_id, colleague_id),
                    publishers=(founder_id, reviewer_id),
                    peer_responders=(founder_id,),
                    expected_revision=proj_rev0,
                )

                provision_hire(
                    writer, reviewer_id, "assessment", lambda _p: True, now=now
                )
                first_claim = claim_hired_first(writer, reviewer_id, profile)
                self.assertIsNotNone(first_claim)
                desk_snap = read_first_duty(writer, first_claim)
                accept_first_duty(
                    writer,
                    first_claim,
                    desk_snap["revision"],
                    "Accepted audit review.",
                )

                # 3. Private draft -> selective publish -> project conversation -> blocking peer request
                draft = save_draft(
                    writer,
                    first_claim,
                    first_claim.purpose,
                    name="audit-notes",
                    content="Public finding summary. Private scratchpad.",
                    expected_revision=None,
                )
                with closing(open_reader(store)) as rdb, read_tx(rdb):
                    proj_rev = str(
                        rdb.execute(
                            "SELECT revision FROM shared_project WHERE company_id = ? AND project_id = 'audit-proj'",
                            (company_id,),
                        ).fetchone()[0]
                    )
                asset = publish_selection(
                    writer,
                    first_claim,
                    first_claim.purpose,
                    Selection(
                        request_id="pub-audit-1",
                        draft_name=draft.name,
                        draft_revision=draft.revision,
                        project_id="audit-proj",
                        project_revision=proj_rev,
                        audience=(founder_id, reviewer_id, colleague_id),
                        start=0,
                        end=23,
                    ),
                )
                append_message(
                    writer,
                    first_claim,
                    first_claim.purpose,
                    Post(
                        project_id="audit-proj",
                        project_revision=proj_rev,
                        request_id="msg-1",
                        body="Please confirm audit finding.",
                        asset_id=asset.asset_id,
                    ),
                )
                ts0 = time_ns()
                asset_digest = sha256(asset.content.encode("utf-8")).hexdigest()
                with closing(open_writer(store, lease=writer)) as db, write_tx(db):
                    open_peer_request(
                        db,
                        company_id=company_id,
                        requester_work_item_id=first_claim.duty_id,
                        requester_run_id=first_claim.run_id,
                        fencing_token=first_claim.fencing_token,
                        recipient_agent_id=founder_id,
                        question="Confirm finding scope?",
                        expected_decision="confirmed/revised",
                        evidence_refs=[
                            f"shared_publication:{asset.asset_id}@{asset_digest}"
                        ],
                        deadline_ns=ts0 + 60_000_000_000,
                        request_id="req-audit-1",
                        request_key="audit-confirm",
                        project_id="audit-proj",
                        now_ns=ts0,
                    )

            # 4. Canonical CompanyRuntime runs peer response -> wakes reviewer -> reviewer offers handoff
            handoff_offer_id: list[str] = []

            def handle_peer(ctx: DutyContext) -> DutyOutcome:
                founder_claim = WorkRunClaim(
                    company_id=ctx.company_id,
                    founder_id=founder_id,
                    duty_id=ctx.work_item.work_item_id,
                    run_id=ctx.run.run_id,
                    fencing_token=ctx.run.fencing_token,
                    grant_id=founded.grant_id,
                    grant_scope="manage-company",
                    purpose="peer_response",
                    execution_profile=profile,
                )
                deliveries, _ = read_inbox(
                    ctx.writer, founder_claim, "peer_response", ""
                )
                self.assertEqual(len(deliveries), 1)
                acknowledge_delivery(
                    ctx.writer,
                    founder_claim,
                    "peer_response",
                    deliveries[0].delivery_id,
                )
                msgs, _ = read_messages(
                    ctx.writer, founder_claim, "peer_response", "audit-proj", ""
                )
                self.assertEqual(msgs[0].asset_id, asset.asset_id)
                ts = time_ns()
                with closing(open_writer(store, lease=ctx.writer)) as db, write_tx(db):
                    record_peer_request_read(
                        db,
                        company_id=ctx.company_id,
                        request_id="req-audit-1",
                        actor_id=founder_id,
                        response_run_id=ctx.run.run_id,
                        response_fencing_token=ctx.run.fencing_token,
                        now_ns=ts,
                    )
                    resolve_peer_request(
                        db,
                        company_id=ctx.company_id,
                        request_id="req-audit-1",
                        actor_id=founder_id,
                        resolution_state="answered",
                        response_payload={"answer": "Confirmed scope."},
                        response_run_id=ctx.run.run_id,
                        response_fencing_token=ctx.run.fencing_token,
                        now_ns=ts + 1,
                    )
                return DutyOutcome(disposition="completed", result={"ok": True})

            def handle_reviewer(ctx: DutyContext) -> DutyOutcome:
                resumed_claim = WorkRunClaim(
                    company_id=ctx.company_id,
                    founder_id=reviewer_id,
                    duty_id=ctx.work_item.work_item_id,
                    run_id=ctx.run.run_id,
                    fencing_token=ctx.run.fencing_token,
                    grant_id=reviewer_grant,
                    grant_scope="assessment",
                    purpose="assessment",
                    execution_profile=profile,
                )
                ts = time_ns()
                with closing(open_writer(store, lease=ctx.writer)) as db, write_tx(db):
                    mark_peer_request_resumed(
                        db,
                        company_id=ctx.company_id,
                        request_id="req-audit-1",
                        resumed_run_id=ctx.run.run_id,
                    )
                    outcome = read_peer_request_outcome(
                        db,
                        company_id=ctx.company_id,
                        requester_work_item_id=ctx.work_item.work_item_id,
                        actor_id=reviewer_id,
                    )
                self.assertEqual(outcome["answer"], "Confirmed scope.")
                _, drafts = resolve_desk(
                    ctx.writer,
                    resumed_claim,
                    resumed_claim.purpose,
                    include_drafts=True,
                )
                self.assertEqual(len(drafts), 1)
                offer_id = offer_handoff(
                    ctx.writer,
                    resumed_claim,
                    HandoffOffer(
                        request_id="ho-audit-1",
                        recipient_id=colleague_id,
                        asset_id=asset.asset_id,
                        expires_at=now + 3600,
                        expected_result="Sign off final audit.",
                    ),
                    now=now,
                )
                handoff_offer_id.append(offer_id)
                with closing(open_writer(store, lease=ctx.writer)) as db, write_tx(db):
                    record_work_decision(
                        db,
                        company_id=ctx.company_id,
                        work_item_id=ctx.work_item.work_item_id,
                        run_id=ctx.run.run_id,
                        fencing_token=ctx.run.fencing_token,
                        agent_id=reviewer_id,
                        action_kind="delegate",
                        rationale="Peer confirmed scope; handed off to founder.",
                        evidence=(
                            DecisionEvidence(
                                kind="shared_publication",
                                resource_id=asset.asset_id,
                                revision=asset_digest,
                                observed_at_ns=ts - 10,
                                available_at_ns=ts - 20,
                            ),
                        ),
                        now_ns=ts,
                    )
                return DutyOutcome(disposition="completed", result={"handed_off": True})

            runtime = CompanyRuntime(
                store,
                company_id,
                build_default_registry(
                    {
                        "work.peer_response": handle_peer,
                        "work.assessment": handle_reviewer,
                    }
                ),
            )
            summary = runtime.step(max_dispatches=4, now_ns=time_ns())
            self.assertEqual(len(summary.executed_runs), 2)
            self.assertEqual(len(handoff_offer_id), 1)

            # 5. Colleague accepts handoff, HR retires reviewer, verifies fencing + preserved asset
            with hold_company_writer(store, company_id) as writer:
                with closing(open_writer(store, lease=writer)) as db, write_tx(db):
                    accept_item, _ = create_work_item(
                        db,
                        company_id=company_id,
                        owner_agent_id=colleague_id,
                        duty_kind="work.assessment_review",
                        source_kind="manual",
                        source_id="accept-handoff",
                    )
                    accept_run = claim_work_run(
                        db,
                        company_id=company_id,
                        work_item_id=accept_item.work_item_id,
                        lease_owner="wave3b-colleague",
                        lease_ttl_ns=60_000_000_000,
                    )
                colleague_claim = WorkRunClaim(
                    company_id=company_id,
                    founder_id=colleague_id,
                    duty_id=accept_item.work_item_id,
                    run_id=accept_run.run_id,
                    fencing_token=accept_run.fencing_token,
                    grant_id=colleague_grant,
                    grant_scope="assessment",
                    purpose=ASSESSMENT_REVIEW,
                    execution_profile=profile,
                )
                offers = discover_handoffs(
                    writer, colleague_claim, ASSESSMENT_REVIEW, now=now
                )
                self.assertEqual([o["offer_id"] for o in offers], handoff_offer_id)
                successor_id = accept_handoff(
                    writer,
                    colleague_claim,
                    ASSESSMENT_REVIEW,
                    offers[0]["offer_id"],
                    now=now,
                )
                self.assertTrue(successor_id)

                # Retire reviewer -> stale claim refused, published asset survives
                emp_rev = employment_revision(
                    writer, "hr-custodian", "hr-grant", reviewer_id
                )
                retire_agent(
                    writer,
                    "hr-custodian",
                    "hr-grant",
                    Retirement("ret-1", reviewer_id, emp_rev, "Completed engagement."),
                )
                with self.assertRaises((DutyRefused, RunFenced)):
                    resolve_desk(writer, first_claim, first_claim.purpose)
                preserved = read_shared_asset(
                    writer, colleague_claim, ASSESSMENT_REVIEW, asset.asset_id
                )
                self.assertEqual(preserved.content, "Public finding summary.")
                with closing(open_writer(store, lease=writer)) as db, write_tx(db):
                    complete_work_run(
                        db,
                        accept_run.run_id,
                        accept_run.fencing_token,
                        outcome={"accepted": successor_id},
                    )

            # 6. Verify work-timeline-v1 projection + strict 56-table Core schema & FK integrity
            timeline = read_local_board_timeline(store, company_id)
            self.assertEqual(timeline["contract_revision"], "work-timeline-v1")
            self.assertEqual(timeline["company_id"], company_id)
            self.assertGreaterEqual(len(timeline["duties"]), 4)

            with closing(sqlite3.connect(store.as_uri() + "?mode=ro", uri=True)) as db:
                tables = {
                    str(r[0])
                    for r in db.execute(
                        """SELECT name FROM sqlite_schema
                           WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"""
                    ).fetchall()
                }
                self.assertEqual(len(tables), 56)
                self.assertEqual(
                    tables
                    & {
                        "duty",
                        "duty_run",
                        "work_follow_up",
                        "work_result_read",
                        "work_review_decision",
                        "assessment_source",
                        "assessment_read",
                        "assessment_publication",
                    },
                    set(),
                )
                self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])


if __name__ == "__main__":
    unittest.main()
