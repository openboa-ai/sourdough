"""Connected E2E flow verifying Wave 3A: canonical checkpoint, paper-window worker, and peer parity."""

from __future__ import annotations

import json
import subprocess
import sys
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time_ns

from sourdough.company.founding import FoundingTerms, found
from sourdough.collaboration.assets import assign_project
from sourdough.work import (
    WorkKernelRefused,
    claim_work_run,
    create_work_item,
    mark_peer_request_resumed,
    open_peer_request,
    record_peer_request_read,
    resolve_peer_request,
    sync_project_peer_responsibilities,
    wake_waiting_runs,
)
from sourdough.storage.checkpoint import checkpoint_company, inspect_company_checkpoint
from sourdough.storage.db import open_reader, open_writer, read_tx, write_tx
from sourdough.trading.accounts import register_company_paper_tier
from sourdough.trading.engine import VERSION
from sourdough.trading.market_worker import SpotInstrumentTerms
from sourdough.trading.nautilus_paper import SandboxPlan
from sourdough.trading.nautilus_runtime import VALUATION_SOURCE_REVISION, paper_venue
from sourdough.trading.valuation import BEST_BID_POLICY
from sourdough.trading.window import WindowPlan, register_window
from sourdough.trading.window_run import RECONCILE_DUTY_KIND
from sourdough.storage.lease import hold_company_writer


class ConnectedFlow(unittest.TestCase):
    def test_end_to_end(self) -> None:
        with TemporaryDirectory(prefix="sd-flow-3a-") as tmp:
            root = Path(tmp)
            store = root / "company.sqlite"
            engine = root / "engine"
            engine.mkdir()
            leases = root / "leases"

            founding = found(
                store,
                FoundingTerms(
                    "flow-3a-co", "charter-v1", "manage-company", "profile-1"
                ),
            )
            company_id = founding.company_id
            founder_id = founding.founder_id

            # 1. Canonical storage.checkpoint CLI + API roundtrip
            archive = root / "company.tar"
            manifest = checkpoint_company(store, company_id, archive)
            self.assertEqual(inspect_company_checkpoint(archive, company_id), manifest)

            # 2. Seed managed paper venue + sealed window + due ops.reconcile work item,
            #    then invoke canonical `_paper-window-worker` via `python -I -m sourdough.cli`
            terms = SpotInstrumentTerms(
                "BTCUSDT", "BTC", "USDT", "0.01", "0.00001", "0.00001", "5"
            )
            venue = paper_venue(store, engine)
            venue.journal.parent.mkdir(parents=True, exist_ok=True)
            venue.provision(SandboxPlan(company_id, "paper", terms, 100_000_000_000, 0))
            venue.prove_account(
                "original", "BINANCE-001", "USDT", venue.start_generation()
            )
            account = venue.observe_account("paper")
            market_journal = engine / f"nautilus-{VERSION}" / "market.sqlite"
            market_journal.write_bytes(b"")

            with hold_company_writer(
                store, company_id, lease_directory=leases
            ) as writer:
                binding = register_company_paper_tier(
                    writer,
                    account_id="paper",
                    destination_id=account.destination_id,
                    connector_revision=account.connector_revision,
                    instrument_rules_digest=account.instrument_rules_digest,
                    currency=account.currency,
                    starting_minor_units=account.starting_minor_units,
                    exposure_limit_minor_units=10_000_000_000,
                    fee_bps=0,
                    slippage_bps=0,
                    binding_revision="binding-flow3a",
                )
                now = time_ns()
                opens = now + 50_000_000  # 50ms from now
                closes = opens + 1_200_000_000  # 1.2s window
                plan = WindowPlan(
                    window_id="win-flow3a",
                    binding_revision=binding.binding_revision,
                    operating_revision="op-1",
                    evaluation_mandate_revision="eval-1",
                    source_revision=VALUATION_SOURCE_REVISION,
                    valuation_revision=BEST_BID_POLICY,
                    cost_inventory_revision="cost-1",
                    execution_assumptions_revision="exec-1",
                    cash_reference_revision="cash-1",
                    contingency_revision="cont-1",
                    opens_ns=opens,
                    closes_ns=closes,
                    cadence_ns=500_000_000,
                    minimum_observations=2,
                    max_exposure_minor=10_000_000_000,
                    max_spend_minor=100_000,
                    max_drawdown_bps=500,
                    hurdle_bps=10,
                    agent_turn_limit=1,
                )
                register_window(writer, plan)
                with closing(open_writer(store, lease=writer)) as conn, write_tx(conn):
                    create_work_item(
                        conn,
                        company_id=company_id,
                        owner_agent_id=founder_id,
                        duty_kind=RECONCILE_DUTY_KIND,
                        source_kind="manual",
                        source_id="flow3a-reconcile",
                        now_ns=now,
                    )

            proc = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-m",
                    "sourdough.cli",
                    "_paper-window-worker",
                    str(store),
                    "--company-id",
                    company_id,
                    "--directory",
                    str(engine),
                    "--observe-window",
                    "win-flow3a",
                    "--observe-through-ns",
                    str(closes),
                    "--start-work-before-ns",
                    str(closes),
                    "--budget-from",
                    "0",
                    "--turn-budget",
                    "2",
                    "--idle-seconds",
                    "1",
                    "--lease-dir",
                    str(leases),
                ],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"_paper-window-worker failed: stdout={proc.stdout!r} stderr={proc.stderr!r}",
            )
            seg_out = json.loads(proc.stdout)
            self.assertEqual(len(seg_out["executed_runs"]), 1)
            self.assertEqual(seg_out["runs_at_end"], 1)

            # 3. Canonical peer-request parity (P1-1..P1-6) on the same company store
            with hold_company_writer(
                store, company_id, lease_directory=leases
            ) as writer:
                with closing(open_writer(store, lease=writer)) as conn, write_tx(conn):
                    for aid, gid in (("peer-b", "grant-b"), ("peer-c", "grant-c")):
                        conn.execute(
                            "INSERT INTO agent (id, company_id, execution_profile) VALUES (?, ?, ?)",
                            (aid, company_id, "profile-1"),
                        )
                        conn.execute(
                            "INSERT INTO standing_grant (id, agent_id, scope) VALUES (?, ?, ?)",
                            (gid, aid, "assessment"),
                        )
                    for aid in (founder_id, "peer-b", "peer-c"):
                        conn.execute(
                            "INSERT INTO private_desk (agent_id, manifest_revision) VALUES (?, ?) ON CONFLICT(agent_id) DO NOTHING",
                            (aid, f"desk-{aid}"),
                        )
                assign_project(
                    writer,
                    founding.grant_id,
                    "proj-flow3a",
                    (founder_id, "peer-b", "peer-c"),
                    publishers=(founder_id, "peer-b", "peer-c"),
                )
                with closing(open_writer(store, lease=writer)) as conn, write_tx(conn):
                    sync_project_peer_responsibilities(
                        conn,
                        company_id=company_id,
                        project_id="proj-flow3a",
                        members=(founder_id, "peer-b", "peer-c"),
                        active_responders=(founder_id, "peer-b", "peer-c"),
                        now_ns=1_000,
                    )
                    # Multi-hop A -> B -> C with automatic read-proof carryover + strict replay
                    item_a, _ = create_work_item(
                        conn,
                        company_id=company_id,
                        owner_agent_id=founder_id,
                        duty_kind="work.assessment_review",
                        source_kind="manual",
                        source_id="mh-root",
                        now_ns=20_000,
                    )
                    run_a = claim_work_run(
                        conn,
                        company_id=company_id,
                        work_item_id=item_a.work_item_id,
                        lease_owner="w-a",
                        lease_ttl_ns=60_000_000_000,
                        now_ns=20_000,
                    )
                    req_ab, _ = open_peer_request(
                        conn,
                        company_id=company_id,
                        request_id="flow3a-ab",
                        requester_work_item_id=item_a.work_item_id,
                        requester_run_id=run_a.run_id,
                        fencing_token=run_a.fencing_token,
                        recipient_agent_id="peer-b",
                        question="Approve?",
                        expected_decision="yes/no",
                        evidence_refs=[],
                        deadline_ns=90_000,
                        project_id="proj-flow3a",
                        now_ns=20_100,
                    )
                    # P1-2: second peer request while waiting refuses with WorkKernelRefused
                    with self.assertRaises(WorkKernelRefused):
                        open_peer_request(
                            conn,
                            company_id=company_id,
                            request_id="flow3a-dup",
                            requester_work_item_id=item_a.work_item_id,
                            requester_run_id=run_a.run_id,
                            fencing_token=run_a.fencing_token,
                            recipient_agent_id="peer-c",
                            question="Dup?",
                            expected_decision="yes/no",
                            evidence_refs=[],
                            deadline_ns=90_000,
                            project_id="proj-flow3a",
                            now_ns=20_200,
                        )
                    run_b1 = claim_work_run(
                        conn,
                        company_id=company_id,
                        work_item_id=req_ab.response_work_item_id,
                        lease_owner="w-b",
                        lease_ttl_ns=60_000_000_000,
                        now_ns=21_000,
                    )
                    record_peer_request_read(
                        conn,
                        company_id=company_id,
                        request_id=req_ab.request_id,
                        actor_id="peer-b",
                        response_run_id=run_b1.run_id,
                        response_fencing_token=run_b1.fencing_token,
                        now_ns=21_100,
                    )
                    req_bc, _ = open_peer_request(
                        conn,
                        company_id=company_id,
                        request_id="flow3a-bc",
                        requester_work_item_id=req_ab.response_work_item_id,
                        requester_run_id=run_b1.run_id,
                        fencing_token=run_b1.fencing_token,
                        recipient_agent_id="peer-c",
                        question="Timeout check?",
                        expected_decision="yes/no",
                        evidence_refs=[],
                        deadline_ns=25_000,
                        project_id="proj-flow3a",
                        now_ns=21_200,
                    )
                    # P1-5: timer wake expires req_bc and writes work.peer_request_expired audit event
                    wake_waiting_runs(conn, company_id, now_ns=26_000)
                    run_b2 = claim_work_run(
                        conn,
                        company_id=company_id,
                        work_item_id=req_ab.response_work_item_id,
                        lease_owner="w-b",
                        lease_ttl_ns=60_000_000_000,
                        now_ns=27_000,
                    )
                    mark_peer_request_resumed(
                        conn,
                        company_id=company_id,
                        request_id=req_bc.request_id,
                        resumed_run_id=run_b2.run_id,
                    )
                    res_ab, applied = resolve_peer_request(
                        conn,
                        company_id=company_id,
                        request_id=req_ab.request_id,
                        actor_id="peer-b",
                        resolution_state="answered",
                        response_payload={"answer": "handled-after-timeout"},
                        response_run_id=run_b2.run_id,
                        response_fencing_token=run_b2.fencing_token,
                        strict_replay=True,
                        now_ns=28_000,
                    )
                    self.assertTrue(applied)
                    self.assertEqual(res_ab.state, "answered")
            with closing(open_reader(store)) as ro, read_tx(ro):
                expired_events = ro.execute(
                    """SELECT COUNT(*) FROM audit_event
                       WHERE company_id = ? AND event_type = 'work.peer_request_expired'""",
                    (company_id,),
                ).fetchone()[0]
                self.assertEqual(expired_events, 1)


if __name__ == "__main__":
    unittest.main()
