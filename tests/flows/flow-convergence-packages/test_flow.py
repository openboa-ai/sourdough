"""Connected end-to-end flow verifying Wave 4 6-layer packages and sealed Core/Workload boundaries."""

from __future__ import annotations

import os
import unittest
from contextlib import closing
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time_ns
from unittest.mock import patch

from sourdough.collaboration.assets import Selection, assign_project, publish_selection
from sourdough.collaboration.conversations import Post, append_message
from sourdough.company.founding import FoundingTerms, found
from sourdough.company.governance import (
    BOARD_CONTROL_ROLE,
    apply_company_restriction,
    bind_board_principal,
    clear_company_restriction,
    post_ceo_message,
)
from sourdough.desk.paths import desk_directory, write_desk_harness_files
from sourdough.desk.workspace import clone_desk_snapshot, save_draft
from sourdough.finance.close import CloseRequest, close_period
from sourdough.finance.ledger import JournalEntry, JournalLine, post_journal
from sourdough.ipc.projections.system import read_system_evals_projection
from sourdough.ipc.projections.work_timeline import read_local_board_timeline_with_seq
from sourdough.resident import ResidentCompanyService
from sourdough.runtime.engine import build_default_registry
from sourdough.runtime.hybrid import (
    CodePlaneExecutor,
    CodeRuleDecision,
    DeterministicControlPlaneGate,
    FeaturePoint,
    FeatureSnapshot,
)
from sourdough.storage.db import open_writer, write_tx
from sourdough.storage.lease import hold_company_writer
from sourdough.storage.schema import enable_domain_v1, is_domain_installed
from sourdough.trading.accounts import open_company_paper_book
from sourdough.trading.plugin import TradingDomainPlugin
from sourdough.trials.registry import TrialEvaluatorReader
from sourdough.work import (
    DecisionEvidence,
    claim_work_run,
    complete_work_run,
    create_work_item,
    work_item_evidence_revision,
)
from sourdough.work.claims import WorkRunClaim


class ConnectedFlow(unittest.TestCase):
    def test_end_to_end(self) -> None:
        with TemporaryDirectory(prefix="sd-w4-pkg-") as tmp:
            root = Path(tmp)
            os.chmod(root, 0o700)
            store = root / "company.sqlite"
            leases = root / "leases"
            leases.mkdir(mode=0o700)
            sock = root / "daemon.sock"

            # 1. L3 Founding + Governance (split company/governance/*)
            receipt = found(
                store,
                FoundingTerms("wave4-co", "charter-v1", "manage-company", "profile-v1"),
            )
            with hold_company_writer(
                store, receipt.company_id, lease_directory=leases
            ) as w:
                bind_board_principal(
                    w, principal_id="owner-1", role_name=BOARD_CONTROL_ROLE
                )
                msg_out = post_ceo_message(
                    w,
                    command_id="w4-msg-1",
                    charter_revision="charter-v1",
                    target_agent_id=receipt.founder_id,
                    body="Confirm 6-layer convergence health.",
                    principal_hint="owner-1",
                )
                self.assertEqual(msg_out.state, "applied")

                pause_out = apply_company_restriction(
                    w,
                    command_id="w4-pause-1",
                    restriction_id="rest-w4-1",
                    charter_revision="charter-v1",
                    expected_restriction_revision=0,
                    cause_category="board_pause",
                    scope_ref="company:all",
                    reason="Planned verification pause",
                    principal_hint="owner-1",
                )
                self.assertEqual(pause_out.state, "applied")

                clear_out = clear_company_restriction(
                    w,
                    command_id="w4-resume-1",
                    restriction_id="rest-w4-1",
                    charter_revision="charter-v1",
                    expected_restriction_revision=1,
                    reason="Verification complete",
                    principal_hint="owner-1",
                )
                self.assertEqual(clear_out.state, "applied")

                # 2. L2 Finance (general ledger + period close)
                now = time_ns()
                post_journal(
                    w,
                    JournalEntry(
                        company_id=receipt.company_id,
                        source="manual",
                        source_event="seed-capital",
                        evidence_revision="ev-w4-1",
                        effective_date=date(2026, 11, 29),
                        currency="USD",
                        mapping_revision="map-v1",
                        lines=(
                            JournalLine("asset:cash", 10_000),
                            JournalLine("equity:capital", -10_000),
                        ),
                    ),
                )
                closed = close_period(
                    w,
                    CloseRequest(
                        request_id="close-w4-1",
                        company_id=receipt.company_id,
                        from_date=date(2026, 11, 1),
                        through_date=date(2026, 11, 30),
                        cash_account="asset:cash",
                        currency="USD",
                        mapping_revision="map-v1",
                        statement_revision="stmt-w4-1",
                        opening_cash_minor=0,
                        statement_cash_minor=10_000,
                        expense_accounts=("expense:ops",),
                        expected_costs=(),
                        owner=receipt.founder_id,
                        recheck_at_ns=now + 3_600_000_000_000,
                    ),
                )
                self.assertTrue(closed.complete)
                self.assertEqual(closed.book_cash_minor, 10_000)

                # 3. L2 Work kernel + Private Desk + L3 Collaboration
                with closing(open_writer(store)) as db, write_tx(db):
                    item, _ = create_work_item(
                        db,
                        company_id=receipt.company_id,
                        owner_agent_id=receipt.founder_id,
                        duty_kind="work.assessment_review",
                        source_kind="flow-test",
                        source_id="w4-item-1",
                        now_ns=now,
                    )
                    run = claim_work_run(
                        db,
                        company_id=receipt.company_id,
                        work_item_id=item.work_item_id,
                        lease_owner="w4-worker",
                        lease_ttl_ns=60_000_000_000,
                        now_ns=now,
                    )
                    item_rev = work_item_evidence_revision(
                        item.work_item_id,
                        company_id=receipt.company_id,
                        owner_agent_id=receipt.founder_id,
                        duty_kind=item.duty_kind,
                        source_kind=item.source_kind,
                        source_id=item.source_id,
                        payload_json=item.payload_json,
                        created_at_ns=item.created_at_ns,
                    )
                claim = WorkRunClaim(
                    company_id=receipt.company_id,
                    founder_id=receipt.founder_id,
                    duty_id=item.work_item_id,
                    run_id=run.run_id,
                    grant_id=receipt.grant_id,
                    grant_scope="manage-company",
                    purpose="wave4-verification",
                    fencing_token=run.fencing_token,
                )
                draft = save_draft(
                    w,
                    claim,
                    claim.purpose,
                    name="w4-note",
                    content="Verified 6-layer DAG.",
                    expected_revision=None,
                )
                self.assertEqual(draft.name, "w4-note")

                write_desk_harness_files(
                    store,
                    receipt.founder_id,
                    agents_md="# Agent Desk\n",
                    skills={
                        "boundary-check": {
                            "SKILL.md": b"# Boundary Check\n",
                            "scripts/check.py": b"print('ok')\n",
                        }
                    },
                )
                arm_store = root / "arm" / "company.sqlite"
                arm_store.parent.mkdir(mode=0o700)
                cloned = clone_desk_snapshot(
                    store, receipt.company_id, (receipt.founder_id,), arm_store
                )
                self.assertIn(receipt.founder_id, cloned)
                self.assertTrue(
                    (
                        desk_directory(arm_store, receipt.founder_id)
                        / "skills"
                        / "boundary-check"
                        / "SKILL.md"
                    ).is_file()
                )
                self.assertEqual(
                    (
                        desk_directory(arm_store, receipt.founder_id)
                        / "skills"
                        / "boundary-check"
                        / "scripts"
                        / "check.py"
                    ).read_text(encoding="utf-8"),
                    "print('ok')\n",
                )

                project_rev = assign_project(
                    w,
                    receipt.grant_id,
                    "proj-w4",
                    (receipt.founder_id,),
                    publishers=(receipt.founder_id,),
                )
                asset = publish_selection(
                    w,
                    claim,
                    claim.purpose,
                    Selection(
                        request_id="pub-w4-1",
                        draft_name=draft.name,
                        draft_revision=draft.revision,
                        project_id="proj-w4",
                        project_revision=project_rev,
                        audience=(receipt.founder_id,),
                        start=0,
                        end=len(draft.content),
                    ),
                )
                self.assertEqual(asset.content, "Verified 6-layer DAG.")
                append_message(
                    w,
                    claim,
                    claim.purpose,
                    Post(
                        project_id="proj-w4",
                        project_revision=project_rev,
                        request_id="pmsg-w4-1",
                        body="All boundaries verified.",
                        asset_id=asset.asset_id,
                    ),
                )

                # 4. L4 Hybrid Execution split package (code plane + unified control gate)
                executor = CodePlaneExecutor(
                    rule_id="w4-code-rule",
                    code_revision="v1",
                    rule_fn=lambda snap, params: CodeRuleDecision(
                        action_kind="hold",
                        rationale="Deterministic L4 hybrid gate check",
                        parameters={"signal": 1.0},
                    ),
                )
                snapshot = FeatureSnapshot(
                    snapshot_id="snap-w4-1",
                    schema_version="v1",
                    decision_at_ns=now + 10,
                    features=(
                        FeaturePoint(
                            name="health",
                            value=1.0,
                            observed_at_ns=now,
                            available_at_ns=now + 5,
                        ),
                    ),
                )
                proposal = executor.evaluate(
                    snapshot,
                    proposal_id="w4-hybrid-hold-1",
                    extra_evidence=(
                        DecisionEvidence(
                            kind="work_item",
                            resource_id=item.work_item_id,
                            revision=item_rev,
                            observed_at_ns=now,
                            available_at_ns=now,
                        ),
                    ),
                )
                gate = DeterministicControlPlaneGate()
                outcome = gate.commit(
                    w,
                    claim,
                    proposal,
                    now_ns=now + 10,
                )
                self.assertEqual(outcome.decision.action_kind, "hold")

                with closing(open_writer(store)) as db, write_tx(db):
                    complete_work_run(
                        db,
                        run_id=run.run_id,
                        fencing_token=run.fencing_token,
                        outcome={"status": "ok"},
                        now_ns=now + 20,
                    )

            # 5. L5 IPC Projections (sealed OfflineEvaluatorReader + Core work timeline) + Resident
            evals_payload, _ = read_system_evals_projection(
                store,
                receipt.company_id,
                evaluator_reader=TrialEvaluatorReader(),
            )
            self.assertFalse(evals_payload["offline_evaluator"]["connected"])

            with patch(
                "sourdough.ipc.projections.system._resolve_offline_evaluator_reader",
                return_value=None,
            ):
                degraded_payload, _ = read_system_evals_projection(
                    store, receipt.company_id, evaluator_store=root / "missing.sqlite"
                )
            self.assertFalse(degraded_payload["offline_evaluator"]["connected"])

            timeline, _ = read_local_board_timeline_with_seq(
                store, receipt.company_id, domain_plugins=()
            )
            self.assertEqual(timeline["domains"], {})

            with ResidentCompanyService(
                store,
                receipt.company_id,
                socket_path=sock,
                lease_directory=leases,
                duty_registry=build_default_registry(),
                domain_plugins=(),
                tick_interval_seconds=0.05,
            ) as svc:
                health = svc.health
                self.assertTrue(health.running)

            # 6. Opt-in Workload (Trading schema pack externalized under trading/schema/v1/)
            with closing(open_writer(store)) as db, write_tx(db):
                enable_domain_v1(
                    db, "trading", company_id=receipt.company_id, actor_id="owner-1"
                )
                self.assertTrue(is_domain_installed(db, "trading"))

            with hold_company_writer(
                store, receipt.company_id, lease_directory=leases
            ) as w:
                book = open_company_paper_book(
                    w,
                    binding_id="paper-w4",
                    book_name="Wave 4 Paper Book",
                    account_id="acct-paper-w4",
                    currency="USD",
                    starting_minor_units=50_000,
                    exposure_limit_minor_units=20_000,
                )
                self.assertEqual(book.binding_id, "paper-w4")

            enriched, _ = read_local_board_timeline_with_seq(
                store, receipt.company_id, domain_plugins=(TradingDomainPlugin(),)
            )
            self.assertIn("trading", enriched["domains"])


if __name__ == "__main__":
    unittest.main()
