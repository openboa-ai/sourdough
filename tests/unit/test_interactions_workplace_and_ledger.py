"""Tests for Messages (DM/@mention), Artifacts (CAS transfer), Approvals, JML Workplace, and Ledger."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from time import time_ns

from sourdough.agent import project_desk_files
from sourdough.company import (
    CompanyGateway,
    InMemoryCompanyVault,
    access,
    events,
    inbox,
    interactions,
    ledger,
    timers,
    workplace,
)
from sourdough.errors import AuthorizationRefused, ConflictRefused, DomainRefused
from sourdough.external import TradingDomain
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
        self.t0 = time_ns()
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
                now_ns=self.t0,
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
                now_ns=self.t0 + 1,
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
                now_ns=self.t0 + 2,
            )
        self.alice_id = h1["principal"]["principal_id"]
        self.bob_id = h2["principal"]["principal_id"]

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def test_single_message_path_dm_and_mention_routing(self) -> None:
        """Channel messages without @mention stay quiet; DMs and @mentions route directly to target Inbox."""
        bus = events.EventBus()
        with write_tx(self.conn):
            # Unmentioned #general message -> target_ids = [] -> 0 Inbox deliveries!
            interactions.post_message(
                self.conn,
                self.company_id,
                channel_id="general",
                sender_id=self.alice_id,
                body="Quiet status update for #general.",
                now_ns=self.t0 + 10,
            )
            r0 = bus.route(
                self.conn,
                self.company_id,
                enqueue_fn=inbox.enqueue_inbox_item,
                now_ns=self.t0 + 11,
            )
            self.assertEqual(r0, 0)

            # @mention in #general -> target_ids = ["agent-bob"] -> wakes Bob directly!
            interactions.post_message(
                self.conn,
                self.company_id,
                channel_id="general",
                sender_id=self.alice_id,
                body="Hey @agent-bob please review the benchmark results.",
                now_ns=self.t0 + 12,
            )
            # DM to Alice's dm channel from Founder -> wakes Alice directly!
            interactions.post_message(
                self.conn,
                self.company_id,
                channel_id="dm:agent-alice",
                sender_id=self.founder_id,
                body="Please draft the Q1 research summary.",
                now_ns=self.t0 + 13,
            )
            r1 = bus.route(
                self.conn,
                self.company_id,
                enqueue_fn=inbox.enqueue_inbox_item,
                now_ns=self.t0 + 14,
            )
        self.assertEqual(r1, 2)
        bob_inbox = inbox.list_inbox(self.conn, self.company_id, agent_id=self.bob_id)
        alice_inbox = inbox.list_inbox(
            self.conn, self.company_id, agent_id=self.alice_id
        )
        self.assertEqual(len(bob_inbox), 1)
        self.assertEqual(bob_inbox[0]["topic"], "message:posted")
        self.assertEqual(bob_inbox[0]["priority_tier"], 1)
        self.assertEqual(len(alice_inbox), 1)
        self.assertEqual(alice_inbox[0]["topic"], "message:posted")
        self.assertEqual(alice_inbox[0]["resource_ref"], "channel:dm:agent-alice")

    def test_artifact_transfer_cas_and_governance_only_approvals(self) -> None:
        with write_tx(self.conn):
            art = interactions.publish_artifact(
                self.conn,
                self.company_id,
                author_id=self.alice_id,
                title="Q1 Memo",
                kind="report",
                content=(
                    "Summary (path /tmp/my desk dir/desks/agent-alice/memory/topics/a.md "
                    "and /tmp/.harness/sessions/s.jsonl stripped)."
                ),
                artifact_dir=self.root / "artifacts",
            )
            stored_art = interactions.get_artifact(
                self.conn,
                self.company_id,
                art["artifact_id"],
                artifact_dir=self.root / "artifacts",
            )
            self.assertNotIn("/desks/", stored_art["content"])
            self.assertNotIn("/.harness/", stored_art["content"])
            self.assertTrue(stored_art["content"].endswith("stripped)."))

            bob_grants_before = len(
                access.list_active_grants(self.conn, self.company_id, self.bob_id)
            )
            # Wrong owner_epoch CAS rejected!
            with self.assertRaises(ConflictRefused):
                interactions.transfer_artifact(
                    self.conn,
                    self.company_id,
                    artifact_id=art["artifact_id"],
                    actor_id=self.alice_id,
                    new_custodian_id=self.bob_id,
                    expected_owner_epoch=99,
                )
            # Valid transfer updates custodian_id and bumps owner_epoch without transferring Grants.
            transferred = interactions.transfer_artifact(
                self.conn,
                self.company_id,
                artifact_id=art["artifact_id"],
                actor_id=self.alice_id,
                new_custodian_id=self.bob_id,
                expected_owner_epoch=1,
            )
            self.assertEqual(transferred["custodian_id"], self.bob_id)
            self.assertEqual(transferred["owner_epoch"], 2)
            self.assertEqual(
                len(access.list_active_grants(self.conn, self.company_id, self.bob_id)),
                bob_grants_before,
            )

            # board_approval refuses non-board deciders, enforces revision CAS, and echoes request_payload on decision.
            bapr = interactions.create_approval(
                self.conn,
                self.company_id,
                approval_kind="board_approval",
                requester_id=self.founder_id,
                payload={
                    "summary": "Approve budget",
                    "deferred_action": "trading.book.open",
                    "deferred_args": {"book_id": "b-new"},
                },
            )
            with self.assertRaises(AuthorizationRefused):
                interactions.decide_approval(
                    self.conn,
                    self.company_id,
                    approval_id=bapr["approval_id"],
                    expected_revision=1,
                    decider_id=self.founder_id,
                    decision="approve",
                )
            with self.assertRaises(ConflictRefused):
                interactions.decide_approval(
                    self.conn,
                    self.company_id,
                    approval_id=bapr["approval_id"],
                    expected_revision=99,
                    decider_id=self.board_id,
                    decision="approve",
                )
            ok_board = interactions.decide_approval(
                self.conn,
                self.company_id,
                approval_id=bapr["approval_id"],
                expected_revision=1,
                decider_id=self.board_id,
                decision="approve",
            )
            self.assertEqual(ok_board["status"], "approved")
            decided_events = [
                e
                for e in events.list_events_after(
                    self.conn, self.company_id, after_seq=0
                )
                if e["topic"] == "approval:decided"
                and e["resource_ref"] == f"approval:{bapr['approval_id']}"
            ]
            self.assertEqual(len(decided_events), 1)
            self.assertEqual(
                decided_events[0]["payload"]["request_payload"]["deferred_action"],
                "trading.book.open",
            )
            self.assertEqual(
                decided_events[0]["payload"]["request_payload"]["deferred_args"],
                {"book_id": "b-new"},
            )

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

            timers.upsert_schedule_timer(
                self.conn,
                self.company_id,
                owner_id=self.alice_id,
                label="alice_check",
                interval_ns=60 * 10**9,
                created_by=self.alice_id,
            )
            events.upsert_subscription(
                self.conn,
                self.company_id,
                agent_id=self.alice_id,
                label="alice_sub",
                topic_pattern="domain:installed",
                created_by=self.alice_id,
            )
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
                timers.list_timers(
                    self.conn,
                    self.company_id,
                    owner_id=self.alice_id,
                    active_only=True,
                ),
                [],
            )
            self.assertEqual(
                events.list_subscriptions(
                    self.conn,
                    self.company_id,
                    agent_id=self.alice_id,
                    enabled_only=True,
                ),
                [],
            )
            self.assertEqual(
                inbox.list_inbox(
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

    def test_autonomous_company_charter_timer_and_domain_installed_event(
        self,
    ) -> None:
        """Founding seeds Company Charter, Founder's immediate schedule Timer, broadcast Subscriptions, and zero-flood hiring."""
        charter = interactions.read_company_charter(
            self.conn, self.company_id, artifact_dir=self.root / "artifacts"
        )
        self.assertIn("autonomous company", charter)

        founder_timers = timers.list_timers(
            self.conn, self.company_id, owner_id="agent-founder"
        )
        self.assertEqual(len(founder_timers), 1)
        self.assertEqual(founder_timers[0]["timer_kind"], "schedule")
        self.assertEqual(founder_timers[0]["label"], "operating")
        self.assertEqual(
            founder_timers[0]["interval_ns"],
            workplace.DEFAULT_TIMER_INTERVAL_SECONDS * 1_000_000_000,
        )

        subs = {
            s["label"]: s
            for s in events.list_subscriptions(
                self.conn, self.company_id, agent_id="agent-founder"
            )
        }
        self.assertIn("board_channel", subs)
        self.assertIn("domains", subs)
        self.assertEqual(subs["domains"]["topic_pattern"], "domain:installed")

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

        # Registering a new domain emits domain:installed -> EventBus routes to Founder's Inbox!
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
        with write_tx(self.conn):
            enqueued = events.EventBus().route(
                self.conn,
                self.company_id,
                enqueue_fn=inbox.enqueue_inbox_item,
                now_ns=now + 6_000_000_000,
            )
        self.assertEqual(enqueued, 1)
        items = inbox.list_inbox(self.conn, self.company_id, agent_id="agent-founder")
        self.assertTrue(
            any(
                item["topic"] == "domain:installed"
                and item["resource_ref"] == "domain:trading"
                for item in items
            )
        )

        # Hired employee starts at latest_event_seq (zero historical replay!) and supports optional schedule Timer.
        latest_seq = events.latest_event_seq(self.conn, self.company_id)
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
                timer_interval_seconds=300,
                now_ns=now + 7_000_000_000,
            )
        self.assertEqual(hired["principal"]["last_event_seq"], latest_seq)
        emp_timers = timers.list_timers(
            self.conn,
            self.company_id,
            owner_id=hired["principal"]["principal_id"],
        )
        self.assertEqual(len(emp_timers), 1)
        self.assertEqual(emp_timers[0]["timer_kind"], "schedule")
        self.assertEqual(emp_timers[0]["interval_ns"], 300 * 1_000_000_000)


if __name__ == "__main__":
    unittest.main()
