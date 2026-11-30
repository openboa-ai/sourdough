"""Tests for Interactions (Channels, Artifacts, Requests), JML Workplace, and Double-Entry Ledger."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from sourdough.company import (
    CompanyGateway,
    InMemoryCompanyVault,
    access,
    interactions,
    ledger,
    queue,
    triggers,
    workplace,
)
from sourdough.errors import AuthorizationRefused, ConflictRefused, DomainRefused
from sourdough.foundation.contracts import JournalIntent
from sourdough.foundation.storage import (
    configure_writer_connection,
    connect_sqlite,
    initialize_core_schema,
    write_tx,
)


class TestInteractionsWorkplaceAndLedger(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.conn = connect_sqlite(self.root / "company.sqlite")
        configure_writer_connection(self.conn)
        initialize_core_schema(self.conn)
        self.gw = CompanyGateway(
            conn=self.conn, store_dir=self.root, vault=InMemoryCompanyVault()
        )
        with write_tx(self.conn):
            founded = workplace.found_company(
                self.conn,
                company_name="Org Co",
                store_dir=self.root,
                founder_runtime_binding={
                    "provider": "scripted",
                    "model": "gpt-6-luna",
                    "adapter": "scripted",
                    "profile_id": "default",
                },
                initial_capital_minor=10_000_000,
            )
            self.company_id = founded["company"]["principal_id"]
            self.board_id = founded["board"]["principal_id"]
            self.founder_id = founded["founder"]["principal_id"]
            h1 = workplace.hire_employee(
                self.conn,
                self.company_id,
                hired_by=self.founder_id,
                display_name="Alice",
                title="Researcher",
                runtime_binding={
                    "provider": "scripted",
                    "model": "gpt-6-luna",
                    "adapter": "scripted",
                    "profile_id": "default",
                },
                store_dir=self.root,
                principal_id="agent-alice",
            )
            h2 = workplace.hire_employee(
                self.conn,
                self.company_id,
                hired_by=self.founder_id,
                display_name="Bob",
                title="Engineer",
                runtime_binding={
                    "provider": "scripted",
                    "model": "gpt-6-luna",
                    "adapter": "scripted",
                    "profile_id": "default",
                },
                store_dir=self.root,
                principal_id="agent-bob",
            )
        self.alice_id = h1["principal"]["principal_id"]
        self.bob_id = h2["principal"]["principal_id"]

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def test_channel_wake_policies_and_peer_cycle_detection(self) -> None:
        with write_tx(self.conn):
            m_board = interactions.post_message(
                self.conn,
                self.company_id,
                channel_id="board",
                sender_id=self.board_id,
                body="Welcome!",
            )
            m_gen = interactions.post_message(
                self.conn,
                self.company_id,
                channel_id="general",
                sender_id=self.alice_id,
                body="Hello team",
            )
            self.assertEqual(m_board["wake_policy"], "default")
            self.assertEqual(m_gen["wake_policy"], "notify_only")

            # Transitive mutual-wait cycle detection: Alice -> Bob -> Founder -> Alice refused!
            interactions.create_request(
                self.conn,
                self.company_id,
                request_kind="peer_request",
                requester_id=self.alice_id,
                target_principal_id=self.bob_id,
                payload={"summary": "Need data"},
            )
            interactions.create_request(
                self.conn,
                self.company_id,
                request_kind="peer_request",
                requester_id=self.bob_id,
                target_principal_id=self.founder_id,
                payload={"summary": "Need review"},
            )
            with self.assertRaises(DomainRefused):
                interactions.create_request(
                    self.conn,
                    self.company_id,
                    request_kind="peer_request",
                    requester_id=self.founder_id,
                    target_principal_id=self.alice_id,
                    payload={"summary": "Closes cycle"},
                )

    def test_handoff_cas_without_grant_transfer_and_board_approval_strictness(
        self,
    ) -> None:
        with write_tx(self.conn):
            art = interactions.publish_artifact(
                self.conn,
                self.company_id,
                author_id=self.alice_id,
                title="Q1 Memo",
                kind="report",
                content="Summary (path /tmp/.desk/drafts/secret.md stripped)",
                artifact_dir=self.root / "artifacts",
            )
            stored_art = interactions.get_artifact(
                self.conn,
                self.company_id,
                art["artifact_id"],
                artifact_dir=self.root / "artifacts",
            )
            self.assertNotIn("/.desk/", stored_art["content"])

            bob_grants_before = len(
                access.list_active_grants(self.conn, self.company_id, self.bob_id)
            )
            req = interactions.create_request(
                self.conn,
                self.company_id,
                request_kind="handoff",
                requester_id=self.alice_id,
                target_principal_id=self.bob_id,
                artifact_id=art["artifact_id"],
            )
            decided = interactions.decide_request(
                self.conn,
                self.company_id,
                request_id=req["request_id"],
                expected_revision=1,
                decider_id=self.bob_id,
                decision="accept",
            )
            self.assertEqual(decided["status"], "accepted")
            art_after = interactions.get_artifact(
                self.conn, self.company_id, art["artifact_id"]
            )
            self.assertEqual(art_after["custodian_id"], self.bob_id)
            self.assertEqual(art_after["owner_epoch"], 2)
            # Zero grants transferred by handoff!
            self.assertEqual(
                len(access.list_active_grants(self.conn, self.company_id, self.bob_id)),
                bob_grants_before,
            )

            # board_approval refuses non-board deciders & enforces revision CAS.
            breq = interactions.create_request(
                self.conn,
                self.company_id,
                request_kind="board_approval",
                requester_id=self.founder_id,
                payload={"summary": "Approve budget"},
            )
            with self.assertRaises(AuthorizationRefused):
                interactions.decide_request(
                    self.conn,
                    self.company_id,
                    request_id=breq["request_id"],
                    expected_revision=1,
                    decider_id=self.founder_id,
                    decision="accept",
                )
            with self.assertRaises(ConflictRefused):
                interactions.decide_request(
                    self.conn,
                    self.company_id,
                    request_id=breq["request_id"],
                    expected_revision=99,
                    decider_id=self.board_id,
                    decision="accept",
                )
            ok_board = interactions.decide_request(
                self.conn,
                self.company_id,
                request_id=breq["request_id"],
                expected_revision=1,
                decider_id=self.board_id,
                decision="accept",
            )
            self.assertEqual(ok_board["status"], "accepted")

    def test_mover_and_leaver_jml_custody_preservation(self) -> None:
        with write_tx(self.conn):
            access.create_role(
                self.conn,
                self.company_id,
                name="senior_researcher",
                action_patterns=("channel.read", "artifact.publish"),
                created_by=self.board_id,
            )
            moved = workplace.change_employee_role(
                self.conn,
                self.company_id,
                changed_by=self.founder_id,
                principal_id=self.alice_id,
                new_role_names=("senior_researcher",),
            )
            self.assertEqual(moved["revoked_role_grants"], 1)
            self.assertEqual(moved["active_roles"], ["senior_researcher"])

            art = interactions.publish_artifact(
                self.conn,
                self.company_id,
                author_id=self.alice_id,
                title="Persistent Research",
                kind="document",
                content="Survives employee retirement",
            )
            retired = workplace.retire_employee(
                self.conn,
                self.company_id,
                retired_by=self.founder_id,
                principal_id=self.alice_id,
            )
            self.assertEqual(retired["principal"]["status"], "retired")
            self.assertEqual(
                access.list_active_grants(self.conn, self.company_id, self.alice_id), []
            )
            self.assertEqual(
                triggers.list_trigger_rules(
                    self.conn,
                    self.company_id,
                    target_agent_id=self.alice_id,
                    enabled_only=True,
                ),
                [],
            )
            self.assertEqual(
                queue.list_agent_queue(
                    self.conn,
                    self.company_id,
                    agent_id=self.alice_id,
                    states=("queued", "running"),
                ),
                [],
            )
            # Company artifact outlives retired author on transferred custodian_id!
            art_after = interactions.get_artifact(
                self.conn, self.company_id, art["artifact_id"]
            )
            self.assertEqual(art_after["custodian_id"], self.founder_id)

    def test_double_entry_journal_invariants_and_idempotency(self) -> None:
        with write_tx(self.conn):
            with self.assertRaises(DomainRefused):
                ledger.post_balanced_journal(
                    self.conn,
                    self.company_id,
                    idempotency_key="bad-unbalanced",
                    legs=(
                        JournalIntent("adjustment", "cash", "USD", 500),
                        JournalIntent("adjustment", "expense:misc", "USD", -400),
                    ),
                )
            first = ledger.post_balanced_journal(
                self.conn,
                self.company_id,
                idempotency_key="tx-ok-1",
                legs=(
                    JournalIntent(
                        "provider_cost", "expense:inference_compute", "USD", 25
                    ),
                    JournalIntent("provider_cost", "cash", "USD", -25),
                ),
            )
            self.assertFalse(first["replayed"])
            replay = ledger.post_balanced_journal(
                self.conn,
                self.company_id,
                idempotency_key="tx-ok-1",
                legs=(
                    JournalIntent(
                        "provider_cost", "expense:inference_compute", "USD", 25
                    ),
                    JournalIntent("provider_cost", "cash", "USD", -25),
                ),
            )
            self.assertTrue(replay["replayed"])
            self.assertEqual(replay["tx_id"], first["tx_id"])

            with self.assertRaises(ConflictRefused):
                ledger.post_balanced_journal(
                    self.conn,
                    self.company_id,
                    idempotency_key="tx-ok-1",
                    legs=(
                        JournalIntent(
                            "provider_cost", "expense:inference_compute", "USD", 99
                        ),
                        JournalIntent("provider_cost", "cash", "USD", -99),
                    ),
                )

    def test_autonomous_company_charter_ceo_cadence_and_domain_installed_event(
        self,
    ) -> None:
        """Founding publishes a domain-agnostic Company Charter, projects it to Desk, arms CEO cadence timer, and wakes Founder on new Domain installation."""
        from time import time_ns

        from sourdough.agent import project_desk_files
        from sourdough.company import CompanyGateway, InMemoryCompanyVault, triggers
        from sourdough.external import TradingDomain

        charter = interactions.read_company_charter(
            self.conn, self.company_id, artifact_dir=self.root / "artifacts"
        )
        self.assertIn("autonomous company", charter)

        rules = triggers.list_trigger_rules(
            self.conn, self.company_id, target_agent_id="agent-founder"
        )
        by_label = {r["label"]: r for r in rules}
        self.assertIn("operating_cadence", by_label)
        cadence = by_label["operating_cadence"]
        self.assertEqual(cadence["trigger_kind"], "timer")
        self.assertEqual(
            cadence["interval_ns"],
            workplace.DEFAULT_OPERATING_CADENCE_SECONDS * 1_000_000_000,
        )
        self.assertEqual(cadence["misfire_policy"], "coalesce_single")
        self.assertEqual(cadence["overlap_policy"], "buffer_one")
        self.assertIn("domain_plugins_installed", by_label)
        self.assertEqual(
            by_label["domain_plugins_installed"]["topic_pattern"], "domain:installed"
        )

        spec = workplace.build_desk_projection_spec(
            self.conn,
            self.company_id,
            "agent-founder",
            installed_domains=["trading"],
        )
        self.assertEqual(spec["company_charter"], charter)
        desk_root = project_desk_files(
            spec["desk_root"],
            company_name=spec["company_name"],
            agent_id=spec["agent_id"],
            display_name=spec["display_name"],
            title=spec["title"],
            role_names=spec["role_names"],
            installed_domains=spec["installed_domains"],
            company_charter=spec["company_charter"],
        )
        agents_md = (desk_root / "AGENTS.md").read_text(encoding="utf-8")
        self.assertIn("## Company Charter", agents_md)
        self.assertIn("autonomous company", agents_md)

        # Registering a new domain post-founding emits domain:installed -> triggers Founder wake.
        now = time_ns()
        gw = CompanyGateway(
            conn=self.conn,
            store_dir=self.root,
            vault=InMemoryCompanyVault(),
        )
        gw.register_domain(
            TradingDomain(store_path=self.root / "company.sqlite"),
            company_id=self.company_id,
            now_ns=now + 5_000_000_000,
        )
        router = triggers.TriggerRouter()
        with write_tx(self.conn):
            enqueued = router.tick(
                self.conn,
                self.company_id,
                enqueue_fn=queue.enqueue_envelope,
                now_ns=now + 6_000_000_000,
            )
        self.assertEqual(enqueued, 1)
        q = queue.list_agent_queue(self.conn, self.company_id, agent_id="agent-founder")
        self.assertTrue(
            any(
                item["source_kind"] == "domain_event"
                and item["resource_ref"] == "domain:trading"
                for item in q
            )
        )

        # Any hired employee can use the exact same standard timer trigger seed interface.
        with write_tx(self.conn):
            hired = workplace.hire_employee(
                self.conn,
                self.company_id,
                hired_by="agent-founder",
                display_name="Ops Specialist",
                title="Operations Specialist",
                runtime_binding={
                    "provider": "scripted",
                    "model": "gpt-6.2-sol",
                    "adapter": "scripted",
                },
                store_dir=self.root,
                operating_cadence_seconds=300,
                now_ns=now + 7_000_000_000,
            )
        emp_rules = {
            r["label"]: r
            for r in triggers.list_trigger_rules(
                self.conn,
                self.company_id,
                target_agent_id=hired["principal"]["principal_id"],
            )
        }
        self.assertEqual(emp_rules["operating_cadence"]["trigger_kind"], "timer")
        self.assertEqual(
            emp_rules["operating_cadence"]["interval_ns"], 300 * 1_000_000_000
        )


if __name__ == "__main__":
    unittest.main()
