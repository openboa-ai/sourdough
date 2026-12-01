"""Tests for Timers (follow_up & schedule), Event Bus (Fan-out + single offset), Batched Actor Inbox, and Pause."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from time import time_ns

from sourdough.agent.runner import build_shift_user_prompt
from sourdough.company import (
    CompanyGateway,
    InMemoryCompanyVault,
    access,
    events,
    inbox,
    timers,
    workplace,
)
from sourdough.foundation.contracts import (
    CallerPrincipal,
    CapabilityCatalog,
    RunOutcome,
)
from sourdough.foundation.storage import (
    configure_writer_connection,
    connect_sqlite,
    initialize_core_schema,
    write_tx,
)


class TestTimersEventsInboxAndPause(unittest.TestCase):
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
        self.scheduler = timers.TimerScheduler()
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

    def test_follow_up_oneshot_timer_fires_once_with_note_and_transitions_done(
        self,
    ) -> None:
        with write_tx(self.conn):
            # Cancel default schedule timer so we isolate the follow_up timer cleanly.
            for t in timers.list_timers(self.conn, self.company_id):
                timers.cancel_timer(
                    self.conn, self.company_id, t["timer_id"], now_ns=self.t0
                )
            fu = timers.create_timer(
                self.conn,
                self.company_id,
                owner_id=self.founder_id,
                timer_kind="follow_up",
                label="recheck_deployment",
                due_at_ns=self.t0 + 120 * 10**9,
                payload={"note": "Check whether settlement batch cleared"},
                created_by=self.founder_id,
                now_ns=self.t0,
            )
            self.assertEqual(fu["status"], "active")
            self.assertIsNone(fu["interval_ns"])

            # Before deadline -> fires 0.
            self.assertEqual(
                self.scheduler.tick(
                    self.conn, self.company_id, now_ns=self.t0 + 60 * 10**9
                ),
                0,
            )

            # At/past deadline -> fires once and marks status='done'!
            fired = self.scheduler.tick(
                self.conn, self.company_id, now_ns=self.t0 + 120 * 10**9
            )
            routed = self.bus.route(
                self.conn,
                self.company_id,
                enqueue_fn=inbox.enqueue_inbox_item,
                now_ns=self.t0 + 120 * 10**9,
            )
        self.assertEqual(fired, 1)
        self.assertEqual(routed, 1)

        updated = timers.get_timer(self.conn, self.company_id, fu["timer_id"])
        self.assertEqual(updated["status"], "done")
        self.assertEqual(updated["fire_count"], 1)

        queued = inbox.list_inbox(self.conn, self.company_id, states=("queued",))
        self.assertEqual(len(queued), 1)
        self.assertEqual(queued[0]["topic"], "timer:due")
        self.assertEqual(queued[0]["resource_ref"], f"timer:{fu['timer_id']}")
        ev_payload = queued[0]["payload"]["event_payload"]
        self.assertEqual(ev_payload["timer_kind"], "follow_up")
        self.assertEqual(ev_payload["note"], "Check whether settlement batch cleared")

        # Future ticks NEVER fire the completed one-shot timer again.
        with write_tx(self.conn):
            self.assertEqual(
                self.scheduler.tick(
                    self.conn, self.company_id, now_ns=self.t0 + 600 * 10**9
                ),
                0,
            )

    def test_schedule_timer_pause_coalesce_single_catchup(self) -> None:
        interval = 60 * 10**9
        with write_tx(self.conn):
            for t in timers.list_timers(self.conn, self.company_id):
                timers.cancel_timer(
                    self.conn, self.company_id, t["timer_id"], now_ns=self.t0
                )
            sched = timers.upsert_schedule_timer(
                self.conn,
                self.company_id,
                owner_id=self.founder_id,
                label="periodic_check",
                interval_ns=interval,
                created_by=self.founder_id,
                due_at_ns=self.t0 + interval,
                now_ns=self.t0,
            )
            # Simulate 10 intervals of downtime -> emits AT MOST 1 catch-up timer:due Event!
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
        self.assertEqual(queued[0]["topic"], "timer:due")
        self.assertEqual(queued[0]["resource_ref"], f"timer:{sched['timer_id']}")
        self.assertEqual(
            queued[0]["payload"]["event_payload"]["timer_kind"], "schedule"
        )

        # Next tick at same timestamp fires 0 (due_at_ns jumped cleanly ahead to t0 + 11*interval).
        with write_tx(self.conn):
            fired_again = self.scheduler.tick(
                self.conn, self.company_id, now_ns=self.t0 + 10 * interval + 1
            )
        self.assertEqual(fired_again, 0)

    def test_timer_cancel_self_allowed_and_cross_agent_denied(self) -> None:
        """Stage 3 verifies actual DB owner_id so timer.manage.self cannot cancel another agent's timer."""
        now = time_ns()
        with write_tx(self.conn):
            hired = workplace.hire_employee(
                self.conn,
                self.company_id,
                hired_by=self.founder_id,
                display_name="Bob",
                title="Analyst",
                runtime_binding={
                    "provider": "scripted",
                    "model": "gpt-6-luna",
                    "adapter": "scripted",
                    "profile_id": "default",
                },
                store_dir=self.root,
                principal_id="agent-bob",
                timer_interval_seconds=60,
                now_ns=now,
            )
            bob_id = hired["principal"]["principal_id"]
            founder_timer = timers.create_timer(
                self.conn,
                self.company_id,
                owner_id=self.founder_id,
                timer_kind="follow_up",
                label="founder_private_reminder",
                due_at_ns=now + 300 * 10**9,
                created_by=self.founder_id,
                now_ns=now,
            )
            self.scheduler.tick(self.conn, self.company_id, now_ns=now + 1)
            self.bus.route(
                self.conn,
                self.company_id,
                enqueue_fn=inbox.enqueue_inbox_item,
                now_ns=now + 1,
            )
            claimed = inbox.claim_next_inbox_item(
                self.conn, self.company_id, agent_id=bob_id, now_ns=now + 1
            )
        assert claimed is not None
        bob_item, _ = claimed
        bob = CallerPrincipal(
            self.company_id,
            bob_id,
            "agent",
            run_id=bob_item.run_id,
            fencing_token=bob_item.fencing_token,
        )

        # Bob creates his own follow_up timer via Gateway -> allowed via timer.manage.self.
        created = self.gw.call(
            bob,
            "timer.create",
            {
                "timer_kind": "follow_up",
                "label": "bob_self_check",
                "delay_seconds": 180,
                "note": "Check back later",
            },
            call_id="c-bob-tmr-create",
        )
        self.assertTrue(created.ok, created)
        bob_timer_id = created.data["timer"]["timer_id"]  # type: ignore[index]

        # Bob tries to cancel Founder's timer -> Stage 3 checks DB owner_id -> policy_denied!
        denied = self.gw.call(
            bob,
            "timer.cancel",
            {"timer_id": founder_timer["timer_id"]},
            call_id="c-bob-cancel-founder",
        )
        self.assertFalse(denied.ok)
        self.assertEqual(denied.code, "policy_denied")

        # Bob cancels his own timer -> allowed!
        ok_cancel = self.gw.call(
            bob,
            "timer.cancel",
            {"timer_id": bob_timer_id},
            call_id="c-bob-cancel-self",
        )
        self.assertTrue(ok_cancel.ok, ok_cancel)
        self.assertEqual(
            timers.get_timer(self.conn, self.company_id, bob_timer_id)["status"],
            "cancelled",
        )

    def test_inbox_batching_claims_multiple_events_in_one_shift_and_completes_atomically(
        self,
    ) -> None:
        """Multiple queued events for one agent claim into a single shift (1 running + N-1 batched) and settle atomically."""
        with write_tx(self.conn):
            # Publish 3 rapid Board messages + 1 domain:installed event for Founder before claiming.
            for idx in range(1, 4):
                events.publish_event(
                    self.conn,
                    self.company_id,
                    topic="message:posted",
                    producer_domain="core",
                    actor_id=self.board_id,
                    resource_ref="channel:board",
                    payload={"body": f"Burst directive #{idx}"},
                    occurred_at_ns=self.t0 + idx,
                )
            events.publish_event(
                self.conn,
                self.company_id,
                topic="domain:installed",
                producer_domain="core",
                actor_id=self.company_id,
                resource_ref="domain:trading",
                payload={"domain_name": "trading"},
                occurred_at_ns=self.t0 + 4,
            )
            routed = self.bus.route(
                self.conn,
                self.company_id,
                enqueue_fn=inbox.enqueue_inbox_item,
                now_ns=self.t0 + 10,
            )
            self.assertEqual(routed, 4)

            claimed = inbox.claim_next_inbox_item(
                self.conn,
                self.company_id,
                agent_id=self.founder_id,
                now_ns=self.t0 + 20,
                max_batch_size=10,
            )
            self.assertIsNotNone(claimed)
            item, _ = claimed

            # Verify 1 'running' + 3 'batched' under the exact same run_id & fencing_token!
            self.assertEqual(len(item.bundled_events), 4)
            self.assertEqual(
                item.priority_tier, 0
            )  # Highest priority Board event leads
            rows = inbox.list_inbox(
                self.conn, self.company_id, agent_id=self.founder_id
            )
            states = sorted(r["state"] for r in rows)
            self.assertEqual(states, ["batched", "batched", "batched", "running"])
            self.assertEqual({r["run_id"] for r in rows}, {item.run_id})
            self.assertEqual({r["fencing_token"] for r in rows}, {item.fencing_token})

            # Verify Runner prompt includes all 4 bundled events cleanly.
            prompt = build_shift_user_prompt(item, CapabilityCatalog((), ()))
            self.assertIn("Inbox Batch: 4 queued events", prompt)
            self.assertIn("Burst directive #1", prompt)
            self.assertIn("Burst directive #3", prompt)
            self.assertIn("domain:installed", prompt)

            # Completing the single shift marks BOTH 'running' and all 'batched' siblings 'done' atomically!
            inbox.complete_inbox_item(
                self.conn,
                self.company_id,
                item_id=item.item_id,
                run_id=item.run_id,
                outcome=RunOutcome("completed", 300, 0, 80, 1),
                now_ns=self.t0 + 30,
            )

        rows_after = inbox.list_inbox(
            self.conn, self.company_id, agent_id=self.founder_id
        )
        self.assertEqual([r["state"] for r in rows_after], ["done"] * 4)
        self.assertEqual([r["run_id"] for r in rows_after], [item.run_id] * 4)

    def test_inbox_batching_pause_interrupt_and_lease_reclaim_restore_batched_siblings(
        self,
    ) -> None:
        """Both Pause interruption and lease expiry reclamation restore 'running' AND all 'batched' siblings together."""
        with write_tx(self.conn):
            for idx in range(1, 4):
                events.publish_event(
                    self.conn,
                    self.company_id,
                    topic="message:posted",
                    producer_domain="core",
                    actor_id=self.board_id,
                    resource_ref="channel:board",
                    payload={"body": f"Msg {idx}"},
                    occurred_at_ns=self.t0 + idx,
                )
            self.bus.route(
                self.conn,
                self.company_id,
                enqueue_fn=inbox.enqueue_inbox_item,
                now_ns=self.t0 + 10,
            )
            claimed = inbox.claim_next_inbox_item(
                self.conn,
                self.company_id,
                agent_id=self.founder_id,
                now_ns=self.t0 + 20,
                lease_duration_ns=5 * 10**9,
            )
            assert claimed is not None
            item, _ = claimed
            self.assertEqual(len(item.bundled_events), 3)

            # 1. Lease expiry reclaims ALL 3 items ('running' + 2 'batched') back to 'queued'.
            reclaimed = inbox.reclaim_expired_runs(
                self.conn, self.company_id, now_ns=self.t0 + 30 * 10**9
            )
            self.assertEqual(reclaimed, 3)
            after_reclaim = inbox.list_inbox(
                self.conn, self.company_id, agent_id=self.founder_id
            )
            self.assertEqual([r["state"] for r in after_reclaim], ["queued"] * 3)

            # 2. Re-claim all 3 into one batched run, then interrupt via board_pause -> all 3 back to 'queued'.
            claimed2 = inbox.claim_next_inbox_item(
                self.conn,
                self.company_id,
                agent_id=self.founder_id,
                now_ns=self.t0 + 35 * 10**9,
            )
            assert claimed2 is not None
            self.assertEqual(len(claimed2[0].bundled_events), 3)

        r_pause = self.gw.call(
            self.board,
            "pause.activate",
            {
                "pause_id": "P-BATCH",
                "cause_category": "board_pause",
                "reason": "batch pause test",
            },
            call_id="c-p-batch",
        )
        self.assertTrue(r_pause.ok)
        after_pause = inbox.list_inbox(
            self.conn, self.company_id, agent_id=self.founder_id
        )
        self.assertEqual([r["state"] for r in after_pause], ["queued"] * 3)
        self.assertEqual([r["run_id"] for r in after_pause], [None, None, None])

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
            # Yield waiting -> preserves run_id while clearing fencing_token/lease so another shift can run!
            waited = inbox.complete_inbox_item(
                self.conn,
                self.company_id,
                item_id=item1.item_id,
                run_id=item1.run_id,
                outcome=RunOutcome("waiting", 10, 0, 5, 1),
                now_ns=self.t0 + 1,
            )
            self.assertEqual(waited["state"], "waiting")
            self.assertEqual(waited["run_id"], item1.run_id)
            self.assertIsNone(waited["fencing_token"])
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
            # Transient error reaching max_attempts=1 transitions directly to dead_letter (preserving run_id).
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
            self.assertEqual(done["run_id"], item2.run_id)

            # Waking waiting items back to 'queued' clears run_id = NULL.
            woken = inbox.wake_waiting_items(
                self.conn, self.company_id, agent_id=self.founder_id, now_ns=self.t0 + 5
            )
            self.assertEqual(woken, 1)
            row_woken = self.conn.execute(
                "SELECT state, run_id FROM inbox WHERE item_id = ?",
                (item1.item_id,),
            ).fetchone()
            self.assertEqual(row_woken["state"], "queued")
            self.assertIsNone(row_woken["run_id"])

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
