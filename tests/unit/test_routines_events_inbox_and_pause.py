"""Tests for Routine (Cron), Event Bus (Fan-out + single offset), Actor Inbox, and Pause."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from time import time_ns

from sourdough.company import (
    CompanyGateway,
    InMemoryCompanyVault,
    access,
    events,
    inbox,
    routines,
    workplace,
)
from sourdough.foundation.contracts import CallerPrincipal, RunOutcome
from sourdough.foundation.storage import (
    configure_writer_connection,
    connect_sqlite,
    initialize_core_schema,
    write_tx,
)


class TestRoutinesEventsInboxAndPause(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.conn = connect_sqlite(self.root / "company.sqlite")
        configure_writer_connection(self.conn)
        initialize_core_schema(self.conn)
        self.gw = CompanyGateway(
            conn=self.conn, store_dir=self.root, vault=InMemoryCompanyVault()
        )
        self.t0 = 1_700_000_000_000_000_000
        with write_tx(self.conn):
            founded = workplace.found_company(
                self.conn,
                company_name="Event Bus Co",
                store_dir=self.root,
                founder_runtime_binding={
                    "provider": "scripted",
                    "model": "gpt-6-luna",
                    "adapter": "scripted",
                    "profile_id": "default",
                },
                now_ns=self.t0,
            )
        self.company_id = founded["company"]["principal_id"]
        self.board_id = founded["board"]["principal_id"]
        self.founder_id = founded["founder"]["principal_id"]
        self.board = CallerPrincipal(self.company_id, self.board_id, "board")
        self.scheduler = routines.RoutineScheduler()
        self.bus = events.EventBus()

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def test_topic_glob_anti_self_wake_and_loop_depth_breaker(self) -> None:
        self.assertTrue(events.match_topic_pattern("approval:*", "approval:opened"))
        self.assertTrue(events.match_topic_pattern("approval:*", "approval:decided"))
        self.assertFalse(events.match_topic_pattern("approval:*", "message:posted"))

        with write_tx(self.conn):
            # Event produced by Founder itself in #board -> anti-self-wake skips it.
            events.publish_event(
                self.conn,
                self.company_id,
                topic="message:posted",
                producer_domain="core",
                actor_id=self.founder_id,
                resource_ref="channel:board",
                occurred_at_ns=self.t0 + 1,
            )
            # Event at loop_depth=6 -> cascade loop breaker drops it.
            events.publish_event(
                self.conn,
                self.company_id,
                topic="message:posted",
                producer_domain="core",
                actor_id=self.board_id,
                resource_ref="channel:board",
                loop_depth=6,
                occurred_at_ns=self.t0 + 2,
            )
            # Valid Board event in #board at loop_depth=0 -> routed at priority_tier=0!
            ev_ok = events.publish_event(
                self.conn,
                self.company_id,
                topic="message:posted",
                producer_domain="core",
                actor_id=self.board_id,
                resource_ref="channel:board",
                loop_depth=0,
                occurred_at_ns=self.t0 + 3,
            )
            count = self.bus.route(
                self.conn,
                self.company_id,
                enqueue_fn=inbox.enqueue_inbox_item,
                now_ns=self.t0 + 10,
            )
        self.assertEqual(count, 1)
        queued = inbox.list_inbox(self.conn, self.company_id, states=("queued",))
        self.assertEqual(len(queued), 1)
        self.assertEqual(queued[0]["event_id"], ev_ok["event_id"])
        self.assertEqual(queued[0]["topic"], "message:posted")
        self.assertEqual(queued[0]["priority_tier"], 0)

    def test_event_bus_fanout_single_offset_and_single_inbox_dedup(self) -> None:
        """One Event fans out to multiple subscribers independently and enters any agent's Inbox at most once."""
        with write_tx(self.conn):
            hired = workplace.hire_employee(
                self.conn,
                self.company_id,
                hired_by=self.founder_id,
                display_name="Alice",
                title="Analyst",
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
            alice_id = hired["principal"]["principal_id"]

            # Founder adds TWO overlapping broadcast subscriptions AND gets directly addressed in target_ids.
            events.upsert_subscription(
                self.conn,
                self.company_id,
                agent_id=self.founder_id,
                label="trading_all",
                topic_pattern="trading:*",
                created_by=self.founder_id,
                now_ns=self.t0 + 2,
            )
            events.upsert_subscription(
                self.conn,
                self.company_id,
                agent_id=self.founder_id,
                label="trading_fills",
                topic_pattern="trading:order_filled",
                created_by=self.founder_id,
                now_ns=self.t0 + 2,
            )
            # Alice subscribes independently to trading:order_filled.
            events.upsert_subscription(
                self.conn,
                self.company_id,
                agent_id=alice_id,
                label="alice_fills",
                topic_pattern="trading:order_filled",
                created_by=alice_id,
                now_ns=self.t0 + 2,
            )

            ev = events.publish_event(
                self.conn,
                self.company_id,
                topic="trading:order_filled",
                producer_domain="trading",
                actor_id=self.company_id,
                resource_ref="trading:order:o-1",
                target_ids=(self.founder_id,),
                occurred_at_ns=self.t0 + 5,
            )
            routed = self.bus.route(
                self.conn,
                self.company_id,
                enqueue_fn=inbox.enqueue_inbox_item,
                now_ns=self.t0 + 6,
            )

        # Exactly 2 Inbox items total: 1 for Founder (deduped despite target_ids + 2 subs!) & 1 for Alice!
        self.assertEqual(routed, 2)
        founder_items = inbox.list_inbox(
            self.conn, self.company_id, agent_id=self.founder_id
        )
        alice_items = inbox.list_inbox(self.conn, self.company_id, agent_id=alice_id)
        self.assertEqual(len(founder_items), 1)
        self.assertEqual(founder_items[0]["event_id"], ev["event_id"])
        self.assertEqual(founder_items[0]["priority_tier"], 1)  # direct target wins P1
        self.assertEqual(len(alice_items), 1)
        self.assertEqual(alice_items[0]["event_id"], ev["event_id"])
        self.assertEqual(alice_items[0]["priority_tier"], 2)  # broadcast sub -> P2

        # Both principals advanced their single consumer offset to ev["seq"].
        self.assertEqual(
            access.get_principal(self.conn, self.company_id, self.founder_id)[
                "last_event_seq"
            ],
            ev["seq"],
        )
        self.assertEqual(
            access.get_principal(self.conn, self.company_id, alice_id)[
                "last_event_seq"
            ],
            ev["seq"],
        )

    def test_cron_routine_pause_coalesce_single_catchup(self) -> None:
        interval = 60 * 10**9
        with write_tx(self.conn):
            # Disable default operating routine so we isolate this custom routine cleanly.
            for r in routines.list_routines(self.conn, self.company_id):
                routines.disable_routine(
                    self.conn, self.company_id, r["routine_id"], now_ns=self.t0
                )
            rtn = routines.upsert_routine(
                self.conn,
                self.company_id,
                owner_id=self.founder_id,
                label="periodic_check",
                interval_ns=interval,
                created_by=self.founder_id,
                next_fire_at_ns=self.t0 + interval,
                now_ns=self.t0,
            )
            # Simulate 10 intervals of downtime -> emits AT MOST 1 catch-up routine:due Event!
            fired = self.scheduler.tick(
                self.conn,
                self.company_id,
                now_ns=self.t0 + 10 * interval,
            )
            routed = self.bus.route(
                self.conn,
                self.company_id,
                enqueue_fn=inbox.enqueue_inbox_item,
                now_ns=self.t0 + 10 * interval,
            )
        self.assertEqual(fired, 1)
        self.assertEqual(routed, 1)
        queued = inbox.list_inbox(self.conn, self.company_id, states=("queued",))
        self.assertEqual(len(queued), 1)
        self.assertEqual(queued[0]["topic"], "routine:due")
        self.assertEqual(queued[0]["resource_ref"], f"routine:{rtn['routine_id']}")

        # Next tick at same timestamp fires 0 (next_fire_at_ns jumped cleanly ahead to t0 + 11*interval).
        with write_tx(self.conn):
            fired_again = self.scheduler.tick(
                self.conn, self.company_id, now_ns=self.t0 + 10 * interval + 1
            )
        self.assertEqual(fired_again, 0)

    def test_waiting_yield_releases_running_lock_and_poison_pill_dead_letter(
        self,
    ) -> None:
        with write_tx(self.conn):
            self.scheduler.tick(self.conn, self.company_id, now_ns=self.t0)
            self.bus.route(
                self.conn,
                self.company_id,
                enqueue_fn=inbox.enqueue_inbox_item,
                now_ns=self.t0,
            )
            claimed = inbox.claim_next_inbox_item(
                self.conn, self.company_id, now_ns=self.t0
            )
            assert claimed is not None
            item1, _ = claimed
            # Yield waiting -> clears run_id/fencing_token/lease so another shift can run!
            inbox.complete_inbox_item(
                self.conn,
                self.company_id,
                item_id=item1.item_id,
                run_id=item1.run_id,
                outcome=RunOutcome("waiting", 10, 0, 5, 1),
                now_ns=self.t0 + 1,
            )
            ev2 = events.publish_event(
                self.conn,
                self.company_id,
                topic="message:posted",
                producer_domain="core",
                actor_id=self.board_id,
                resource_ref="channel:board",
                occurred_at_ns=self.t0 + 2,
            )
            self.bus.route(
                self.conn,
                self.company_id,
                enqueue_fn=inbox.enqueue_inbox_item,
                now_ns=self.t0 + 2,
            )
            claimed2 = inbox.claim_next_inbox_item(
                self.conn, self.company_id, now_ns=self.t0 + 3
            )
            self.assertIsNotNone(claimed2)
            item2, _ = claimed2
            self.assertEqual(item2.event_id, ev2["event_id"])
            # Transient error reaching max_attempts=1 transitions directly to dead_letter.
            done = inbox.complete_inbox_item(
                self.conn,
                self.company_id,
                item_id=item2.item_id,
                run_id=item2.run_id,
                outcome=RunOutcome("transient_error", 0, 0, 0, 0, error_code="boom"),
                max_attempts=1,
                now_ns=self.t0 + 4,
            )
            self.assertEqual(done["state"], "dead_letter")

    def test_unconditional_company_all_pause_stacked_causes_and_emergency_shutdown(
        self,
    ) -> None:
        with write_tx(self.conn):
            self.scheduler.tick(self.conn, self.company_id, now_ns=self.t0)
            self.bus.route(
                self.conn,
                self.company_id,
                enqueue_fn=inbox.enqueue_inbox_item,
                now_ns=self.t0,
            )
            claimed = inbox.claim_next_inbox_item(
                self.conn, self.company_id, now_ns=self.t0
            )
        assert claimed is not None
        item, _ = claimed

        # Activate P1 (board_pause): active running shift transitions running -> queued.
        r1 = self.gw.call(
            self.board,
            "pause.activate",
            {
                "pause_id": "P1",
                "cause_category": "board_pause",
                "reason": "board review",
            },
            call_id="c-p1",
        )
        self.assertTrue(r1.ok)
        row_after_p1 = self.conn.execute(
            "SELECT state, run_id FROM inbox WHERE item_id = ?",
            (item.item_id,),
        ).fetchone()
        self.assertEqual(row_after_p1["state"], "queued")
        self.assertIsNone(row_after_p1["run_id"])

        # Stack P2 (safety_hold).
        r2 = self.gw.call(
            self.board,
            "pause.activate",
            {
                "pause_id": "P2",
                "cause_category": "safety_hold",
                "reason": "drift check",
            },
            call_id="c-p2",
        )
        self.assertTrue(r2.ok)

        # While paused, even read-only Agent calls return FORBID (code='paused').
        with write_tx(self.conn):
            self.conn.execute(
                """UPDATE inbox
                      SET state = 'running', run_id = 'run-test', fencing_token = 1,
                          lease_expires_at_ns = ?
                    WHERE item_id = ?""",
                (time_ns() + 60 * 10**9, item.item_id),
            )
        paused_agent = CallerPrincipal(
            self.company_id,
            self.founder_id,
            "agent",
            run_id="run-test",
            fencing_token=1,
        )
        read_attempt = self.gw.call(
            paused_agent, "company.status", {}, call_id="c-read-paused"
        )
        self.assertFalse(read_attempt.ok)
        self.assertEqual(read_attempt.code, "paused")

        # Release P1 with wrong revision -> rejected.
        bad_rel = self.gw.call(
            self.board,
            "pause.release",
            {"pause_id": "P1", "expected_revision": 99},
            call_id="c-rel-bad",
        )
        self.assertFalse(bad_rel.ok)

        # Release P1 -> P2 still keeps company paused!
        rel1 = self.gw.call(
            self.board,
            "pause.release",
            {"pause_id": "P1", "expected_revision": 1},
            call_id="c-rel-p1",
        )
        self.assertTrue(rel1.ok)
        self.assertTrue(self.gw.is_paused(self.company_id, "company:all"))

        # Release P2 -> company resumes live!
        rel2 = self.gw.call(
            self.board,
            "pause.release",
            {"pause_id": "P2", "expected_revision": 1},
            call_id="c-rel-p2",
        )
        self.assertTrue(rel2.ok)
        self.assertFalse(self.gw.is_paused(self.company_id, "company:all"))

        # Emergency shutdown transitions active running shift -> cancelled!
        es = self.gw.call(
            self.board,
            "pause.activate",
            {
                "pause_id": "P3",
                "cause_category": "emergency_shutdown",
                "reason": "stop all",
            },
            call_id="c-p3",
        )
        self.assertTrue(es.ok)
        row_after_es = self.conn.execute(
            "SELECT state FROM inbox WHERE item_id = ?",
            (item.item_id,),
        ).fetchone()
        self.assertEqual(row_after_es["state"], "cancelled")


if __name__ == "__main__":
    unittest.main()
