import unittest
from contextlib import closing
from dataclasses import asdict, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time, time_ns

from sourdough.desk.workspace import save_draft
from sourdough.company.founding import FoundingTerms, found
from sourdough.collaboration.assets import (
    Selection,
    assign_project,
    discover_project_references,
    project_access,
    project_review_instruction,
    publish_selection,
    read_shared_asset,
    seal_project_review,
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
from sourdough.work import (
    WorkKernelRefused,
    claim_work_run,
    complete_work_run,
    create_work_item,
    mark_peer_request_resumed,
    open_peer_request,
    read_peer_request_outcome,
    record_peer_request_read,
    resolve_peer_request,
    wake_waiting_runs,
)
from sourdough.company.staffing import (
    HireRequest,
    StaffingAuthority,
    StaffingChoice,
    StaffingNeed,
    admit_hire,
    claim_staffing,
    read_need,
    record_choice,
    stage_staffing,
)
from sourdough.storage.db import open_reader, open_writer, write_tx
from sourdough.collaboration.handoff import (
    HandoffOffer,
    accept_handoff,
    accepted_handoff,
    discover_handoffs,
    offer_handoff,
)
from sourdough.storage.lease import hold_company_writer


class CompanyAssets(unittest.TestCase):
    def setUp(self):
        scratch = Path(self.enterContext(TemporaryDirectory()))
        store = scratch / "company.sqlite"
        company = found(
            store, FoundingTerms("assets", "charter", "manage-company", "profile")
        )
        self.company_id = company.company_id
        self.manager = company.grant_id
        self.founder = company.founder_id
        self.writer = self.enterContext(
            hold_company_writer(
                store, company.company_id, lease_directory=scratch / "leases"
            )
        )
        with (
            closing(open_writer(store, lease=self.writer)) as database,
            write_tx(database),
        ):
            self.claims: dict[str, WorkRunClaim] = {}
            for agent in ("author", "peer", "outsider"):
                grant, duty = f"{agent}-grant", f"{agent}-duty"
                database.execute(
                    "INSERT INTO agent VALUES (?,?,'profile')",
                    (agent, company.company_id),
                )
                database.execute(
                    "INSERT INTO standing_grant VALUES (?,?,'assessment')",
                    (grant, agent),
                )
                database.execute(
                    "INSERT INTO private_desk VALUES (?,?)", (agent, f"{agent}-desk")
                )
                item, _ = create_work_item(
                    database,
                    company_id=company.company_id,
                    owner_agent_id=agent,
                    duty_kind="work.assessment_review",
                    source_kind="unit",
                    source_id=duty,
                    work_item_id=duty,
                )
                run = claim_work_run(
                    database,
                    company_id=company.company_id,
                    work_item_id=item.work_item_id,
                    lease_owner="assets-test",
                    lease_ttl_ns=3_600 * 10**9,
                )
                self.claims[agent] = WorkRunClaim(
                    company_id=company.company_id,
                    founder_id=agent,
                    duty_id=duty,
                    run_id=run.run_id,
                    fencing_token=run.fencing_token,
                    grant_id=grant,
                    grant_scope="assessment",
                    purpose="assessment",
                    execution_profile="profile",
                )
        self.members = ("peer", "author", "outsider")
        self.project = assign_project(
            self.writer, self.manager, "project", self.members, publishers=("author",)
        )

    def prepare_project_hire(self):
        revision = assign_project(
            self.writer,
            self.manager,
            "onboarding",
            (self.founder, "author"),
            publishers=("author",),
            peer_responders=(self.founder,),
        )
        draft = save_draft(
            self.writer,
            self.claims["author"],
            "assessment",
            name="source",
            content="Restricted",
            expected_revision=None,
        )
        asset = publish_selection(
            self.writer,
            self.claims["author"],
            "assessment",
            Selection(
                "old-source",
                draft.name,
                draft.revision,
                "onboarding",
                revision,
                (self.founder,),
                0,
                len(draft.content),
            ),
        )
        now = int(time())
        stage_staffing(
            self.writer,
            StaffingAuthority(self.manager, "profile", "assessment", 1, 4),
            StaffingNeed(
                "hire-for-project",
                "Check records",
                5,
                0,
                1,
                now,
                project_id="onboarding",
            ),
        )
        manager = claim_staffing(self.writer, "profile", now=now)
        self.assertIsNotNone(manager)
        observed = read_need(self.writer, manager)
        self.assertEqual(observed["project_id"], "onboarding")
        choice = record_choice(
            self.writer,
            manager,
            StaffingChoice(
                observed["revision"],
                "hire",
                "There is no free reviewer.",
                ("reassign", "defer"),
                60,
            ),
        )
        hire = admit_hire(
            self.writer,
            manager,
            HireRequest("one-hire", choice, "reviewer", "profile", "assessment", 2),
        )
        return now, revision, asset.asset_id, hire

    def test_first_duty_gets_only_participation_in_the_designated_project(self):
        now, old_revision, asset_id, hire = self.prepare_project_hire()
        ready = provision_hire(
            self.writer, hire.agent_id, "assessment", lambda _: True, now=now
        )
        self.assertIsNotNone(ready.first_duty_id)
        self.assertEqual(
            provision_hire(
                self.writer, hire.agent_id, "assessment", lambda _: True, now=now
            ),
            ready,
        )
        claim = claim_hired_first(self.writer, hire.agent_id, "profile")
        self.assertIsNotNone(claim)
        (project,) = project_access(self.writer, claim, "assessment")
        self.assertEqual(project.project_id, "onboarding")
        self.assertNotEqual(project.revision, old_revision)
        self.assertFalse(project.can_publish)
        with self.assertRaises(DutyRefused):
            read_shared_asset(self.writer, claim, "assessment", asset_id)

    def test_withdrawn_project_authority_blocks_start_without_discarding_the_hire(self):
        now, revision, _, hire = self.prepare_project_hire()
        assign_project(
            self.writer,
            self.manager,
            "onboarding",
            ("author",),
            publishers=("author",),
            expected_revision=revision,
        )
        status = provision_hire(
            self.writer, hire.agent_id, "assessment", lambda _: True, now=now
        )
        self.assertEqual(
            (status.state, status.reason, status.first_duty_id),
            ("blocked", "project_access_unavailable", None),
        )
        self.assertIsNone(claim_hired_first(self.writer, hire.agent_id, "profile"))
        with closing(open_reader(self.writer.store)) as database:
            retained = database.execute(
                "SELECT agent_id,allocated_turns FROM hire_receipt WHERE agent_id=?",
                (hire.agent_id,),
            ).fetchone()
            self.assertEqual(retained, (hire.agent_id, 2))

    def prepare_peer_question(self):
        now, _, manager_only_asset, hire = self.prepare_project_hire()
        provision_hire(
            self.writer, hire.agent_id, "assessment", lambda _: True, now=now
        )
        claim = claim_hired_first(self.writer, hire.agent_id, "profile")
        self.assertIsNotNone(claim)
        mandate = read_first_duty(self.writer, claim)
        accept_first_duty(self.writer, claim, mandate["revision"], "Review the count.")
        return now, claim, manager_only_asset

    def test_peer_question_resumes_the_same_owner_before_publication(self):
        now, claim, manager_only_asset = self.prepare_peer_question()
        (project,) = project_access(self.writer, claim, "assessment")
        append_message(
            self.writer,
            claim,
            "assessment",
            Post(
                project.project_id,
                project.revision,
                "discussion",
                "Reconcile now or wait for the next batch?",
                "",
            ),
        )
        now_ns = time_ns()
        deadline_ns = now_ns + 60 * 10**9
        with (
            closing(open_writer(self.writer.store, lease=self.writer)) as db,
            write_tx(db),
        ):
            with self.assertRaises(WorkKernelRefused):
                open_peer_request(
                    db,
                    company_id=self.company_id,
                    requester_work_item_id=claim.duty_id,
                    requester_run_id=claim.run_id,
                    fencing_token=claim.fencing_token,
                    recipient_agent_id="outsider",
                    question="Reconcile now or wait for the next batch?",
                    expected_decision="Choose when to reconcile.",
                    evidence_refs=[],
                    deadline_ns=deadline_ns,
                    request_id="req-bad-outsider",
                    request_key="reconcile-timing",
                    project_id=project.project_id,
                    now_ns=now_ns,
                )
            with self.assertRaises(WorkKernelRefused):
                open_peer_request(
                    db,
                    company_id=self.company_id,
                    requester_work_item_id=claim.duty_id,
                    requester_run_id=claim.run_id,
                    fencing_token=claim.fencing_token,
                    recipient_agent_id=self.founder,
                    question="Reconcile now or wait for the next batch?",
                    expected_decision="Choose when to reconcile.",
                    evidence_refs=[f"asset:{manager_only_asset}"],
                    deadline_ns=deadline_ns,
                    request_id="req-bad-asset",
                    request_key="reconcile-timing",
                    project_id=project.project_id,
                    now_ns=now_ns,
                )
            req, replayed = open_peer_request(
                db,
                company_id=self.company_id,
                requester_work_item_id=claim.duty_id,
                requester_run_id=claim.run_id,
                fencing_token=claim.fencing_token,
                recipient_agent_id=self.founder,
                question="Reconcile now or wait for the next batch?",
                expected_decision="Choose when to reconcile.",
                evidence_refs=[],
                deadline_ns=deadline_ns,
                request_id="req-reconcile",
                request_key="reconcile-timing",
                project_id=project.project_id,
                now_ns=now_ns,
            )
            self.assertFalse(replayed)
            req2, replayed2 = open_peer_request(
                db,
                company_id=self.company_id,
                requester_work_item_id=claim.duty_id,
                requester_run_id=claim.run_id,
                fencing_token=claim.fencing_token,
                recipient_agent_id=self.founder,
                question="Reconcile now or wait for the next batch?",
                expected_decision="Choose when to reconcile.",
                evidence_refs=[],
                deadline_ns=deadline_ns,
                request_id="req-reconcile",
                request_key="reconcile-timing",
                project_id=project.project_id,
                now_ns=now_ns,
            )
            self.assertTrue(replayed2)
            self.assertEqual(req2.request_id, req.request_id)
            with self.assertRaises(WorkKernelRefused):
                open_peer_request(
                    db,
                    company_id=self.company_id,
                    requester_work_item_id=claim.duty_id,
                    requester_run_id=claim.run_id,
                    fencing_token=claim.fencing_token,
                    recipient_agent_id=self.founder,
                    question="Different question.",
                    expected_decision="Choose when to reconcile.",
                    evidence_refs=[],
                    deadline_ns=deadline_ns,
                    request_id="req-reconcile",
                    request_key="reconcile-timing",
                    project_id=project.project_id,
                    now_ns=now_ns,
                )
            self.assertEqual(
                db.execute(
                    "SELECT owner_agent_id, state FROM work_items WHERE work_item_id = ?",
                    (claim.duty_id,),
                ).fetchone(),
                (claim.founder_id, "waiting"),
            )
            resp_run = claim_work_run(
                db,
                company_id=self.company_id,
                work_item_id=req.response_work_item_id,
                lease_owner="assets-test",
                lease_ttl_ns=60 * 10**9,
                now_ns=now_ns + 1_000,
            )
            with self.assertRaises(WorkKernelRefused):
                resolve_peer_request(
                    db,
                    company_id=self.company_id,
                    request_id=req.request_id,
                    actor_id=self.founder,
                    resolution_state="answered",
                    response_payload={"answer": "Wait."},
                    response_run_id=resp_run.run_id,
                    response_fencing_token=resp_run.fencing_token,
                    now_ns=now_ns + 2_000,
                )
            record_peer_request_read(
                db,
                company_id=self.company_id,
                request_id=req.request_id,
                actor_id=self.founder,
                response_run_id=resp_run.run_id,
                response_fencing_token=resp_run.fencing_token,
                now_ns=now_ns + 3_000,
            )
            resolved, woken = resolve_peer_request(
                db,
                company_id=self.company_id,
                request_id=req.request_id,
                actor_id=self.founder,
                resolution_state="answered",
                response_payload={"answer": "Wait."},
                response_run_id=resp_run.run_id,
                response_fencing_token=resp_run.fencing_token,
                strict_replay=True,
                now_ns=now_ns + 4_000,
            )
            self.assertEqual(resolved.state, "answered")
            self.assertTrue(woken)
            resolved_again, woken_again = resolve_peer_request(
                db,
                company_id=self.company_id,
                request_id=req.request_id,
                actor_id=self.founder,
                resolution_state="answered",
                response_payload={"answer": "Wait."},
                response_run_id=resp_run.run_id,
                response_fencing_token=resp_run.fencing_token,
                strict_replay=True,
                now_ns=now_ns + 4_000,
            )
            self.assertEqual(resolved_again.state, "answered")
            self.assertFalse(woken_again)

            resumed = claim_work_run(
                db,
                company_id=self.company_id,
                work_item_id=claim.duty_id,
                lease_owner="assets-test",
                lease_ttl_ns=60 * 10**9,
                now_ns=now_ns + 5_000,
            )
            self.assertNotEqual(resumed.run_id, claim.run_id)
            mark_peer_request_resumed(
                db,
                company_id=self.company_id,
                request_id=req.request_id,
                resumed_run_id=resumed.run_id,
            )
            outcome = read_peer_request_outcome(
                db,
                company_id=self.company_id,
                requester_work_item_id=claim.duty_id,
                actor_id=claim.founder_id,
            )
            self.assertEqual(
                outcome,
                {
                    "request_key": "reconcile-timing",
                    "outcome": "answered",
                    "answer": "Wait.",
                },
            )

    def test_peer_expiry_resumes_without_waking_a_withdrawn_recipient(self):
        _, claim, _ = self.prepare_peer_question()
        (project,) = project_access(self.writer, claim, "assessment")
        now_ns = time_ns()
        deadline_ns = now_ns + 60 * 10**9
        with (
            closing(open_writer(self.writer.store, lease=self.writer)) as db,
            write_tx(db),
        ):
            req, _ = open_peer_request(
                db,
                company_id=self.company_id,
                requester_work_item_id=claim.duty_id,
                requester_run_id=claim.run_id,
                fencing_token=claim.fencing_token,
                recipient_agent_id=self.founder,
                question="Reconcile now?",
                expected_decision="yes_no",
                evidence_refs=[],
                deadline_ns=deadline_ns,
                request_id="req-withdraw-exp",
                request_key="reconcile-timing",
                project_id=project.project_id,
                now_ns=now_ns,
            )
        assign_project(
            self.writer,
            self.manager,
            project.project_id,
            ("author", claim.founder_id),
            publishers=("author",),
            expected_revision=project.revision,
        )
        with (
            closing(open_writer(self.writer.store, lease=self.writer)) as db,
            write_tx(db),
        ):
            # Withdrawn recipient cannot claim the response item
            with self.assertRaises(WorkKernelRefused):
                claim_work_run(
                    db,
                    company_id=self.company_id,
                    work_item_id=req.response_work_item_id,
                    lease_owner="assets-test",
                    lease_ttl_ns=60 * 10**9,
                    now_ns=now_ns + 1_000,
                )
            woken = wake_waiting_runs(db, self.company_id, now_ns=deadline_ns)
            self.assertEqual(woken, (claim.duty_id,))
            resumed = claim_work_run(
                db,
                company_id=self.company_id,
                work_item_id=claim.duty_id,
                lease_owner="assets-test",
                lease_ttl_ns=60 * 10**9,
                now_ns=deadline_ns + 1_000,
            )
            mark_peer_request_resumed(
                db,
                company_id=self.company_id,
                request_id=req.request_id,
                resumed_run_id=resumed.run_id,
            )
            outcome = read_peer_request_outcome(
                db,
                company_id=self.company_id,
                requester_work_item_id=claim.duty_id,
                actor_id=claim.founder_id,
            )
            self.assertEqual(outcome["outcome"], "expired")
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM work_runs WHERE work_item_id = ?",
                    (req.response_work_item_id,),
                ).fetchone(),
                (0,),
            )
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_interrupted_peer_response_releases_recipient_slot_after_expiry_wake(self):
        _, claim, _ = self.prepare_peer_question()
        now_ns = time_ns()
        deadline_ns = now_ns + 60 * 10**9
        with (
            closing(open_writer(self.writer.store, lease=self.writer)) as db,
            write_tx(db),
        ):
            req, _ = open_peer_request(
                db,
                company_id=self.company_id,
                requester_work_item_id=claim.duty_id,
                requester_run_id=claim.run_id,
                fencing_token=claim.fencing_token,
                recipient_agent_id=self.founder,
                question="Reconcile now?",
                expected_decision="yes_no",
                evidence_refs=[],
                deadline_ns=deadline_ns,
                request_id="req-int-exp",
                request_key="reconcile-timing",
                project_id="onboarding",
                now_ns=now_ns,
            )
            response = claim_work_run(
                db,
                company_id=self.company_id,
                work_item_id=req.response_work_item_id,
                lease_owner="assets-test",
                lease_ttl_ns=60 * 10**9,
                now_ns=now_ns + 1_000,
            )
            woken = wake_waiting_runs(db, self.company_id, now_ns=deadline_ns)
            self.assertEqual(woken, (claim.duty_id,))
            self.assertEqual(
                db.execute(
                    "SELECT status FROM work_runs WHERE run_id = ?",
                    (response.run_id,),
                ).fetchone(),
                ("fenced",),
            )
            self.assertEqual(
                db.execute(
                    "SELECT state FROM work_items WHERE work_item_id = ?",
                    (req.response_work_item_id,),
                ).fetchone(),
                ("cancelled",),
            )
            self.assertEqual(
                db.execute(
                    "SELECT COUNT(*) FROM work_runs WHERE agent_id = ? AND status = 'running'",
                    (self.founder,),
                ).fetchone(),
                (0,),
            )
            resumed = claim_work_run(
                db,
                company_id=self.company_id,
                work_item_id=claim.duty_id,
                lease_owner="assets-test",
                lease_ttl_ns=60 * 10**9,
                now_ns=deadline_ns + 1_000,
            )
            mark_peer_request_resumed(
                db,
                company_id=self.company_id,
                request_id=req.request_id,
                resumed_run_id=resumed.run_id,
            )
            outcome = read_peer_request_outcome(
                db,
                company_id=self.company_id,
                requester_work_item_id=claim.duty_id,
                actor_id=claim.founder_id,
            )
            self.assertEqual(outcome["outcome"], "expired")

    def publish(self, selection, author="author"):
        return publish_selection(
            self.writer, self.claims[author], "assessment", selection
        )

    def test_publication_moves_only_excerpts_to_the_selected_audience(self):
        self.assertEqual(
            assign_project(
                self.writer,
                self.manager,
                "project",
                self.members,
                publishers=("author",),
            ),
            self.project,
        )
        excerpt = "    Reviewed conclusion\n"
        content = f"Private notes\n{excerpt}Unshared attachment details"
        draft = save_draft(
            self.writer,
            self.claims["author"],
            "assessment",
            name="owner-only",
            content=content,
            expected_revision=None,
        )
        start = content.index(excerpt)
        selection = Selection(
            "selection",
            draft.name,
            draft.revision,
            "project",
            self.project,
            ("peer",),
            start,
            start + len(excerpt),
        )
        asset = self.publish(selection)
        self.assertEqual(asset.content, excerpt)
        self.assertEqual(self.publish(selection), asset)
        self.assertNotIn(draft.name, str(asdict(asset)))
        self.assertEqual(
            read_shared_asset(
                self.writer, self.claims["peer"], "assessment", asset.asset_id
            ),
            asset,
        )
        with self.assertRaisesRegex(DutyRefused, "asset is unavailable"):
            read_shared_asset(
                self.writer, self.claims["outsider"], "assessment", asset.asset_id
            )
        with self.assertRaisesRegex(DutyRefused, "original selection"):
            self.publish(replace(selection, end=selection.end + 1))
        with self.assertRaisesRegex(DutyRefused, "project audience"):
            self.publish(selection, "peer")
        assign_project(
            self.writer,
            self.manager,
            "project",
            ("author", "outsider"),
            publishers=("author",),
            expected_revision=self.project,
        )
        with self.assertRaisesRegex(DutyRefused, "asset is unavailable"):
            read_shared_asset(
                self.writer, self.claims["peer"], "assessment", asset.asset_id
            )
        with self.assertRaisesRegex(DutyRefused, "project audience"):
            self.publish(selection)
        with closing(open_reader(self.writer.store)) as database:
            self.assertEqual(
                database.execute("SELECT count(*) FROM shared_publication").fetchone(),
                (1,),
            )
            self.assertEqual(
                database.execute(
                    "SELECT owner_agent_id, state FROM work_items WHERE work_item_id = ?",
                    (asset.duty_id,),
                ).fetchone(),
                ("author", "running"),
            )

    def test_project_discovery_pagination_and_revocation_scope_enforced(self):
        (assigned,) = project_access(self.writer, self.claims["author"], "assessment")
        self.assertTrue(assigned.can_publish)
        with self.assertRaisesRegex(DutyRefused, "Current private draft"):
            publish_selection(
                self.writer,
                self.claims["author"],
                "assessment",
                Selection(
                    "first",
                    "journal",
                    "not-saved",
                    assigned.project_id,
                    assigned.revision,
                    ("peer",),
                    0,
                    16,
                ),
            )
        draft = save_draft(
            self.writer,
            self.claims["author"],
            "assessment",
            name="journal",
            content="Share only this. Private.",
            expected_revision=None,
        )
        base_sel = Selection(
            "first",
            draft.name,
            draft.revision,
            assigned.project_id,
            assigned.revision,
            ("peer",),
            0,
            16,
        )
        published = publish_selection(
            self.writer, self.claims["author"], "assessment", base_sel
        )
        peer_refs, peer_receipts, _ = discover_project_references(
            self.writer, self.claims["peer"], "assessment", ""
        )
        self.assertEqual(peer_receipts, ())
        self.assertEqual([r.asset_id for r in peer_refs], [published.asset_id])
        self.assertEqual(
            read_shared_asset(
                self.writer, self.claims["peer"], "assessment", published.asset_id
            ).content,
            "Share only this.",
        )
        with self.assertRaisesRegex(DutyRefused, "project audience"):
            publish_selection(self.writer, self.claims["peer"], "assessment", base_sel)
        outsider_refs, _, _ = discover_project_references(
            self.writer, self.claims["outsider"], "assessment", ""
        )
        self.assertEqual(outsider_refs, ())
        hidden = publish_selection(
            self.writer,
            self.claims["author"],
            "assessment",
            replace(base_sel, request_id="outsider-only", audience=("outsider",)),
        )
        for index in range(32):
            publish_selection(
                self.writer,
                self.claims["author"],
                "assessment",
                replace(base_sel, request_id=f"peer-{index}"),
            )
        first_refs, _, first_cursor = discover_project_references(
            self.writer, self.claims["peer"], "assessment", ""
        )
        self.assertEqual(len(first_refs), 32)
        self.assertNotIn(published.asset_id, {r.asset_id for r in first_refs})
        last_refs, _, last_cursor = discover_project_references(
            self.writer, self.claims["peer"], "assessment", first_cursor
        )
        self.assertEqual([r.asset_id for r in last_refs], [published.asset_id])
        self.assertEqual(last_cursor, "")
        hidden_page, _, _ = discover_project_references(
            self.writer, self.claims["peer"], "assessment", hidden.asset_id
        )
        self.assertEqual(hidden_page, ())

        own_refs, own_receipts, own_cursor = discover_project_references(
            self.writer, self.claims["author"], "assessment", ""
        )
        self.assertEqual(own_refs, ())
        self.assertEqual(len(own_receipts), 32)
        _, tail_receipts, tail_cursor = discover_project_references(
            self.writer, self.claims["author"], "assessment", own_cursor
        )
        self.assertEqual(tail_cursor, "")
        self.assertEqual(tail_receipts[-1].asset_id, published.asset_id)
        self.assertEqual(tail_receipts[-1].request_id, "first")
        with self.assertRaisesRegex(DutyRefused, "asset is unavailable"):
            read_shared_asset(
                self.writer, self.claims["author"], "assessment", published.asset_id
            )
        new_revision = assign_project(
            self.writer,
            self.manager,
            "project",
            ("author", "outsider"),
            publishers=("author",),
            expected_revision=self.project,
        )
        revoked_refs, _, _ = discover_project_references(
            self.writer, self.claims["peer"], "assessment", first_cursor
        )
        self.assertEqual(revoked_refs, ())
        assign_project(
            self.writer,
            self.manager,
            "project",
            ("author", "outsider"),
            publishers=(),
            expected_revision=new_revision,
        )
        _, no_pub_receipts, _ = discover_project_references(
            self.writer, self.claims["author"], "assessment", ""
        )
        self.assertEqual(no_pub_receipts, ())

    def test_discussion_reopens_in_order_without_transferring_work_or_asset_access(
        self,
    ):
        self.assertEqual(
            read_messages(
                self.writer, self.claims["author"], "assessment", "project", ""
            )[0],
            (),
        )
        draft = save_draft(
            self.writer,
            self.claims["author"],
            "assessment",
            name="summary",
            content="Approved fact. Private rationale.",
            expected_revision=None,
        )
        asset = self.publish(
            Selection(
                "asset",
                draft.name,
                draft.revision,
                "project",
                self.project,
                ("author", "peer"),
                0,
                14,
            )
        )
        post = Post(
            "project",
            self.project,
            "question",
            "Can you verify the record?",
            asset.asset_id,
        )
        question = append_message(
            self.writer, self.claims["author"], "assessment", post
        )
        self.assertEqual(
            append_message(self.writer, self.claims["author"], "assessment", post),
            question,
        )
        with self.assertRaisesRegex(DutyRefused, "original post"):
            append_message(
                self.writer,
                self.claims["author"],
                "assessment",
                replace(post, body="Changed message."),
            )
        reply = append_message(
            self.writer,
            self.claims["peer"],
            "assessment",
            Post("project", self.project, "answer", "I will review it.", ""),
        )
        self.assertEqual(
            read_messages(
                self.writer, self.claims["peer"], "assessment", "project", ""
            )[0],
            (question, reply),
        )
        self.assertEqual(
            read_messages(
                self.writer,
                self.claims["peer"],
                "assessment",
                "project",
                question.message_id,
            )[0],
            (reply,),
        )
        self.assertEqual(
            read_messages(
                self.writer, self.claims["outsider"], "assessment", "project", ""
            )[0],
            (replace(question, asset_id=None), reply),
        )
        (delivery,) = read_inbox(self.writer, self.claims["peer"], "assessment", "")[0]
        self.assertEqual(delivery.message_id, question.message_id)
        self.assertIsNone(delivery.read_run)
        with self.assertRaisesRegex(DutyRefused, "unavailable"):
            acknowledge_delivery(
                self.writer,
                self.claims["author"],
                "assessment",
                delivery.delivery_id,
            )
        seen = acknowledge_delivery(
            self.writer, self.claims["peer"], "assessment", delivery.delivery_id
        )
        self.assertEqual(seen.read_run, self.claims["peer"].run_id)
        self.assertEqual(
            acknowledge_delivery(
                self.writer, self.claims["peer"], "assessment", delivery.delivery_id
            ),
            seen,
        )
        self.assertEqual(
            read_inbox(
                self.writer, self.claims["peer"], "assessment", delivery.delivery_id
            )[0],
            (),
        )
        assign_project(
            self.writer,
            self.manager,
            "project",
            ("author", "outsider"),
            publishers=("author",),
            expected_revision=self.project,
        )
        with self.assertRaisesRegex(DutyRefused, "discussion is unavailable"):
            read_messages(self.writer, self.claims["peer"], "assessment", "project", "")
        self.assertEqual(
            read_inbox(self.writer, self.claims["peer"], "assessment", "")[0], ()
        )
        with self.assertRaisesRegex(DutyRefused, "unavailable"):
            acknowledge_delivery(
                self.writer, self.claims["peer"], "assessment", delivery.delivery_id
            )

    def test_review_briefs_follow_the_assigned_claim_not_the_project_audience(self):
        with (
            closing(open_writer(self.writer.store, lease=self.writer)) as db,
            write_tx(db),
        ):
            for agent in ("author", "peer"):
                complete_work_run(
                    db,
                    self.claims[agent].run_id,
                    self.claims[agent].fencing_token,
                    outcome={"disposition": "completed"},
                )
                create_work_item(
                    db,
                    company_id=self.company_id,
                    owner_agent_id=agent,
                    duty_kind="work.assessment_review",
                    source_kind="unit",
                    source_id=f"{agent}-review",
                    work_item_id=f"{agent}-review",
                    state="due",
                )
        with self.assertRaisesRegex(DutyRefused, "requires current company management"):
            seal_project_review(
                self.writer, "peer-grant", "author-review", "project", "Wrong grant."
            )
        for _attempt in range(2):
            seal_project_review(
                self.writer,
                self.manager,
                "author-review",
                "project",
                "Prepare a private draft.",
            )
        with self.assertRaisesRegex(DutyRefused, "already has a brief"):
            seal_project_review(
                self.writer,
                self.manager,
                "author-review",
                "project",
                "Replace the original brief.",
            )
        seal_project_review(
            self.writer,
            self.manager,
            "peer-review",
            "project",
            "Review only shared material.",
        )
        claims: dict[str, WorkRunClaim] = {}
        with (
            closing(open_writer(self.writer.store, lease=self.writer)) as db,
            write_tx(db),
        ):
            for agent in ("author", "peer"):
                run = claim_work_run(
                    db,
                    company_id=self.company_id,
                    work_item_id=f"{agent}-review",
                    lease_owner="assets-test",
                    lease_ttl_ns=3_600 * 10**9,
                )
                claims[agent] = WorkRunClaim(
                    company_id=self.company_id,
                    founder_id=agent,
                    duty_id=f"{agent}-review",
                    run_id=run.run_id,
                    fencing_token=run.fencing_token,
                    grant_id=f"{agent}-grant",
                    grant_scope="assessment",
                    purpose=ASSESSMENT_REVIEW,
                    execution_profile="profile",
                )
        self.assertIn(
            "Prepare a private draft.",
            project_review_instruction(self.writer, claims["author"]) or "",
        )
        self.assertIn(
            "Review only shared material.",
            project_review_instruction(self.writer, claims["peer"]) or "",
        )
        assign_project(
            self.writer,
            self.manager,
            "project",
            ("peer",),
            publishers=(),
            expected_revision=self.project,
        )
        self.assertIsNone(project_review_instruction(self.writer, claims["author"]))
        self.assertIn(
            "Review only shared material.",
            project_review_instruction(self.writer, claims["peer"]) or "",
        )
        with closing(open_reader(self.writer.store)) as database:
            self.assertEqual(
                database.execute(
                    "SELECT count(*) FROM project_review_brief"
                ).fetchone(),
                (2,),
            )

    def test_explicit_acceptance_fences_the_old_owner_and_schedules_the_recipient(self):
        now = int(time())
        sender = self.claims["author"]
        draft = save_draft(
            self.writer,
            sender,
            "assessment",
            name="report",
            content="Reviewed finding. Private notes.",
            expected_revision=None,
        )
        asset = publish_selection(
            self.writer,
            sender,
            "assessment",
            Selection(
                "share",
                draft.name,
                draft.revision,
                "project",
                self.project,
                ("peer",),
                0,
                17,
            ),
        )
        offered = HandoffOffer(
            "offer", "peer", asset.asset_id, now + 160, "Recheck the finding."
        )
        offer_id = offer_handoff(self.writer, sender, offered, now=now)
        self.assertEqual(
            offer_handoff(self.writer, sender, offered, now=now + 1), offer_id
        )
        competing_id = offer_handoff(
            self.writer, sender, replace(offered, request_id="competing"), now=now + 1
        )
        expired_id = offer_handoff(
            self.writer,
            sender,
            replace(offered, request_id="expiring", expires_at=now + 2),
            now=now + 1,
        )
        target = self.claims["peer"]
        self.assertEqual(
            {
                offer["offer_id"]
                for offer in discover_handoffs(
                    self.writer, target, "assessment", now=now + 3
                )
            },
            {offer_id, competing_id},
        )
        with self.assertRaisesRegex(DutyRefused, "offer is unavailable"):
            accept_handoff(
                self.writer,
                self.claims["outsider"],
                "assessment",
                offer_id,
                now=now + 3,
            )
        with self.assertRaisesRegex(DutyRefused, "not actionable"):
            accept_handoff(self.writer, target, "assessment", expired_id, now=now + 3)
        successor = accept_handoff(
            self.writer, target, "assessment", offer_id, now=now + 3
        )
        self.assertEqual(
            accept_handoff(self.writer, target, "assessment", offer_id, now=now + 4),
            successor,
        )
        with self.assertRaisesRegex(DutyRefused, "not actionable"):
            accept_handoff(self.writer, target, "assessment", competing_id, now=now + 4)
        with closing(open_reader(self.writer.store)) as database:
            self.assertEqual(
                database.execute(
                    "SELECT state FROM work_items WHERE work_item_id = ?",
                    (sender.duty_id,),
                ).fetchone(),
                ("cancelled",),
            )
            self.assertEqual(
                database.execute(
                    "SELECT status FROM work_runs WHERE run_id = ?",
                    (sender.run_id,),
                ).fetchone(),
                ("fenced",),
            )
            self.assertEqual(
                database.execute(
                    "SELECT owner_agent_id, state FROM work_items WHERE work_item_id = ?",
                    (successor,),
                ).fetchone(),
                ("peer", "due"),
            )
        with (
            closing(open_writer(self.writer.store, lease=self.writer)) as db,
            write_tx(db),
        ):
            complete_work_run(
                db,
                target.run_id,
                target.fencing_token,
                outcome={"disposition": "completed"},
            )
            succ_run = claim_work_run(
                db,
                company_id=self.company_id,
                work_item_id=successor,
                lease_owner="assets-test",
                lease_ttl_ns=3_600 * 10**9,
            )
            succ_claim = WorkRunClaim(
                company_id=self.company_id,
                founder_id="peer",
                duty_id=successor,
                run_id=succ_run.run_id,
                fencing_token=succ_run.fencing_token,
                grant_id="peer-grant",
                grant_scope="assessment",
                purpose=ASSESSMENT_REVIEW,
                execution_profile="profile",
            )
            self.assertEqual(
                accepted_handoff(db, succ_claim, asset.asset_id),
                {
                    "offer_id": offer_id,
                    "sender_id": "author",
                    "expected_result": "Recheck the finding.",
                },
            )
