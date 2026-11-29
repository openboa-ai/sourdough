"""Flow 10: Publication crash-custody, idempotent recovery, and retired author fencing."""

import json
import os
import sys
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time

from sourdough.collaboration.assets import Selection, publish_selection
from sourdough.work.claims import ASSESSMENT_REVIEW, DutyRefused, WorkRunClaim
from sourdough.company.retirement import (
    TERMINATION_SCOPE,
    Retirement,
    employment_revision,
    retire_agent,
)
from sourdough.work import RunFenced
from sourdough.storage.db import open_writer, write_tx
from sourdough.ops.supervisor import supervise_worker
from sourdough.storage.lease import hold_company_writer

from test_flow import cli, rows, seed_assessment_reviews

WORKER = r'''
import argparse
import json
import os
from contextlib import closing
from dataclasses import asdict
from hashlib import sha256
from pathlib import Path
from time import time_ns

from sourdough.desk.workspace import resolve_desk, save_draft
from sourdough.collaboration.assets import (
    Selection,
    discover_project_references,
    project_access,
    publish_selection,
    read_shared_asset,
)
from sourdough.work.claims import ASSESSMENT_REVIEW, WorkRunClaim
from sourdough.work.employment import employment_cutoff
from sourdough.work import (
    DecisionEvidence,
    claim_work_run,
    complete_work_run,
    record_work_decision,
    sync_duty_terminal,
)
from sourdough.storage.db import open_writer, write_tx
from sourdough.ops.supervisor import announce_ready
from sourdough.storage.lease import hold_company_writer


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("store")
    parser.add_argument("company_id")
    parser.add_argument("profile")
    parser.add_argument("result_path")
    parser.add_argument("--ready-fd", type=int, required=True)
    parser.add_argument("--store-key", required=True)
    args = parser.parse_args()

    store = Path(args.store)
    result_path = Path(args.result_path)
    cut_marker = os.environ.get("SOURDOUGH_TEST_PUBLICATION_CUT")

    with hold_company_writer(store, args.company_id) as writer:
        announce_ready(args.ready_fd, writer)
        # Re-open any crashed running work items for active agents
        with closing(open_writer(store, lease=writer)) as db, write_tx(db):
            stale_rows = db.execute(
                """SELECT work_item_id, owner_agent_id FROM work_items
                   WHERE company_id = ? AND duty_kind = 'work.assessment_review'
                     AND state = 'running'""",
                (args.company_id,),
            ).fetchall()
            for item_id, owner_id in stale_rows:
                if employment_cutoff(db, str(owner_id)) is None:
                    sync_duty_terminal(
                        db, str(item_id), item_state="due", run_status="fenced"
                    )

        executed = []
        while True:
            ts = time_ns()
            with closing(open_writer(store, lease=writer)) as db, write_tx(db):
                row = db.execute(
                    """SELECT work_item_id, owner_agent_id, payload_json
                       FROM work_items
                       WHERE company_id = ? AND duty_kind = 'work.assessment_review'
                         AND state = 'due'
                       ORDER BY created_at_ns, rowid LIMIT 1""",
                    (args.company_id,),
                ).fetchone()
                if row is None:
                    break
                item_id, agent_id, payload_raw = str(row[0]), str(row[1]), str(row[2])
                run = claim_work_run(
                    db,
                    company_id=args.company_id,
                    work_item_id=item_id,
                    lease_owner="flow-10-pub",
                    lease_ttl_ns=60_000_000_000,
                    required_scope="assessment",
                    now_ns=ts,
                )
            claim = WorkRunClaim(
                company_id=args.company_id,
                founder_id=agent_id,
                duty_id=item_id,
                run_id=run.run_id,
                fencing_token=run.fencing_token,
                grant_id=f"{agent_id}-grant",
                grant_scope="assessment",
                purpose=ASSESSMENT_REVIEW,
                execution_profile=args.profile,
            )
            payload = json.loads(payload_raw)
            [project] = project_access(writer, claim, ASSESSMENT_REVIEW)
            shared_assets, receipts, _ = discover_project_references(
                writer, claim, ASSESSMENT_REVIEW, ""
            )
            _, drafts = resolve_desk(
                writer, claim, ASSESSMENT_REVIEW, include_drafts=True
            )
            if payload["asset_id"] == "author-input":
                if not drafts:
                    draft = save_draft(
                        writer,
                        claim,
                        ASSESSMENT_REVIEW,
                        name="report",
                        content="Published finding. Private appendix.",
                        expected_revision=None,
                    )
                    selection = Selection(
                        request_id="publish",
                        draft_name=draft.name,
                        draft_revision=draft.revision,
                        project_id=project.project_id,
                        project_revision=project.revision,
                        audience=("recipient",),
                        start=0,
                        end=18,
                    )
                    asset = publish_selection(
                        writer, claim, ASSESSMENT_REVIEW, selection
                    )
                    if cut_marker:
                        Path(cut_marker).write_text(
                            json.dumps(
                                {
                                    "asset": asdict(asset),
                                    "claim": asdict(claim),
                                    "request": asdict(selection),
                                }
                            ),
                            encoding="utf-8",
                        )
                        os._exit(76)
                    asset_id = asset.asset_id
                    ev_kind, ev_res, ev_rev = "private_draft", "report", draft.revision
                else:
                    [receipt] = receipts
                    assert receipt.request_id == "publish", receipt
                    assert all(
                        a.asset_id != receipt.asset_id for a in shared_assets
                    )
                    [draft] = drafts
                    assert draft.content == "Published finding. Private appendix."
                    asset_id = receipt.asset_id
                    ev_kind, ev_res, ev_rev = "private_draft", "report", draft.revision
            else:
                assert payload["asset_id"] == "recipient-input"
                [published] = [a for a in shared_assets if a.author_id == "author"]
                evidence = read_shared_asset(
                    writer, claim, ASSESSMENT_REVIEW, published.asset_id
                )
                assert evidence.content == "Published finding." and drafts == ()
                asset_id = evidence.asset_id
                ev_kind = "shared_publication"
                ev_res = asset_id
                ev_rev = sha256(evidence.content.encode("utf-8")).hexdigest()

            rationale = "Verified the original publication " + asset_id
            ts2 = time_ns()
            with closing(open_writer(store, lease=writer)) as db, write_tx(db):
                record_work_decision(
                    db,
                    company_id=args.company_id,
                    work_item_id=item_id,
                    run_id=claim.run_id,
                    fencing_token=claim.fencing_token,
                    agent_id=agent_id,
                    action_kind="hold",
                    rationale=rationale,
                    evidence=(
                        DecisionEvidence(
                            kind=ev_kind,
                            resource_id=ev_res,
                            revision=ev_rev,
                            observed_at_ns=ts2,
                            available_at_ns=ts2,
                        ),
                    ),
                    now_ns=ts2,
                )
                complete_work_run(
                    db,
                    claim.run_id,
                    claim.fencing_token,
                    outcome={"rationale": rationale},
                    now_ns=ts2 + 1,
                )
            executed.append(
                {
                    "claim": {
                        "agent_id": agent_id,
                        "duty_id": item_id,
                        "run_id": claim.run_id,
                    },
                    "decision": {"rationale": rationale},
                }
            )
        result_path.write_text(json.dumps({"reviews": executed}), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''


class ArchivedPublication(unittest.TestCase):
    def interrupt_publication(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        store, marker, result_path = (
            root / name
            for name in ("company.sqlite", "publication.json", "result.json")
        )
        profile = "fixture/publication-custody@1"
        company = cli(
            "found",
            store,
            "--setup-identity",
            "publication-custody",
            "--charter-revision",
            "work",
            "--founder-scope",
            "manage-company",
            "--execution-profile",
            profile,
        )
        company_id = company["company_id"]
        seed_assessment_reviews(store, company, profile, int(time()))
        with hold_company_writer(store, company_id) as writer:
            with (
                closing(open_writer(store, lease=writer)) as database,
                write_tx(database),
            ):
                database.execute(
                    "INSERT INTO agent VALUES ('manager',?,?)", (company_id, profile)
                )
                database.execute(
                    "INSERT INTO standing_grant VALUES ('retirement','manager',?)",
                    (TERMINATION_SCOPE,),
                )
        command = [
            sys.executable,
            "-IB",
            "-c",
            WORKER,
            str(store),
            company_id,
            profile,
            str(result_path),
        ]
        events: list[dict] = []
        supervision = supervise_worker(
            command,
            store,
            company_id,
            max_restarts=0,
            startup_seconds=10,
            max_seconds=15,
            emit=events.append,
            environment=os.environ | {"SOURDOUGH_TEST_PUBLICATION_CUT": str(marker)},
        )
        self.assertFalse(supervision.completed)
        self.assertTrue(marker.is_file(), events)
        [exit_event] = [e for e in events if e.get("event") == "worker_exited"]
        self.assertEqual(exit_event["returncode"], 76)
        witnessed = json.loads(marker.read_text(encoding="utf-8"))
        claim = WorkRunClaim(**witnessed["claim"])
        self.assertEqual(claim.founder_id, "author")
        return store, company_id, command, result_path, claim, witnessed

    def test_reopened_author_recovers_original_receipt_without_republishing(self):
        store, company_id, command, result_path, original, witnessed = (
            self.interrupt_publication()
        )
        events: list[dict] = []
        supervision = supervise_worker(
            command,
            store,
            company_id,
            max_restarts=0,
            startup_seconds=10,
            max_seconds=15,
            emit=events.append,
        )
        self.assertTrue(supervision.completed, events)
        reviews = json.loads(result_path.read_text(encoding="utf-8"))["reviews"]
        review = next(r for r in reviews if r["claim"]["agent_id"] == "author")
        original_asset = witnessed["asset"]["asset_id"]
        self.assertEqual(review["claim"]["agent_id"], original.founder_id)
        self.assertEqual(review["claim"]["duty_id"], original.duty_id)
        self.assertNotEqual(review["claim"]["run_id"], original.run_id)
        self.assertIn(original_asset, review["decision"]["rationale"])
        self.assertEqual(
            rows(
                store,
                "SELECT asset_id, author_id, content FROM shared_publication WHERE request_id <> 'seed'",
            ),
            [(original_asset, original.founder_id, "Published finding.")],
        )
        self.assertEqual(
            rows(
                store,
                "SELECT run_id, status FROM work_runs WHERE work_item_id = ? ORDER BY rowid",
                (original.duty_id,),
            ),
            [(original.run_id, "fenced"), (review["claim"]["run_id"], "completed")],
        )
        self.assertEqual(rows(store, "PRAGMA foreign_key_check"), [])

    def test_restart_preserves_publication_but_fences_the_archived_author(self):
        store, company_id, command, result_path, claim, witnessed = (
            self.interrupt_publication()
        )
        asset_id = witnessed["asset"]["asset_id"]

        def publication():
            return rows(
                store,
                """SELECT asset_id, author_id, work_item_id, content
                   FROM shared_publication WHERE request_id = 'publish'""",
            )

        expected = [(asset_id, claim.founder_id, claim.duty_id, "Published finding.")]
        self.assertEqual(publication(), expected)

        request = witnessed["request"]
        selection = Selection(**(request | {"audience": tuple(request["audience"])}))
        with hold_company_writer(store, company_id) as writer:
            revision = employment_revision(writer, "manager", "retirement", "author")
            retire_agent(
                writer,
                "manager",
                "retirement",
                Retirement("archive", "author", revision, "End the role."),
            )
            for stale in (selection, replace(selection, request_id="late")):
                with self.assertRaises((DutyRefused, RunFenced)):
                    publish_selection(writer, claim, ASSESSMENT_REVIEW, stale)

        events: list[dict] = []
        supervision = supervise_worker(
            command,
            store,
            company_id,
            max_restarts=0,
            startup_seconds=10,
            max_seconds=15,
            emit=events.append,
        )
        self.assertTrue(supervision.completed, events)
        reviews = json.loads(result_path.read_text(encoding="utf-8"))["reviews"]
        self.assertEqual([r["claim"]["agent_id"] for r in reviews], ["recipient"])
        self.assertIn(asset_id, reviews[0]["decision"]["rationale"])
        self.assertEqual(publication(), expected)
        self.assertEqual(
            rows(
                store,
                "SELECT work_item_id, state FROM work_items WHERE owner_agent_id = 'author'",
            ),
            [(claim.duty_id, "cancelled")],
        )
        self.assertEqual(
            rows(
                store,
                """SELECT wi.state, r.run_id, r.status
                   FROM work_items wi
                   JOIN work_runs r ON r.work_item_id = wi.work_item_id
                   WHERE wi.owner_agent_id = 'author'""",
            ),
            [("cancelled", claim.run_id, "fenced")],
        )
        self.assertEqual(
            rows(store, "SELECT name FROM sqlite_schema WHERE name GLOB 'paper_*'"), []
        )
