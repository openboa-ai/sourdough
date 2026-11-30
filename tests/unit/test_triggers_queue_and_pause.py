"""Tests for TriggerRouter, agent_queue lifecycle, and unconditional company:all Pause."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from time import time_ns

from sourdough.company import (
    CompanyGateway,
    InMemoryCompanyVault,
    queue,
    triggers,
    workplace,
)
from sourdough.errors import ConflictRefused
from sourdough.foundation.contracts import CallerPrincipal, RunOutcome
from sourdough.foundation.storage import (
    configure_writer_connection,
    connect_sqlite,
    initialize_core_schema,
    write_tx,
)


class TestTriggersQueueAndPause(unittest.TestCase):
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
                company_name="Trigger Co",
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
        self.router = triggers.TriggerRouter()

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def test_topic_glob_anti_self_wake_and_loop_depth_breaker(self) -> None:
        self.assertTrue(
            triggers.match_topic_pattern(
                "interaction:request_*", "interaction:request_opened"
            )
        )
        self.assertTrue(
            triggers.match_topic_pattern(
                "interaction:request_*", "interaction:request_decided"
            )
        )
        self.assertFalse(
            triggers.match_topic_pattern("interaction:request_*", "board:message")
        )

        with write_tx(self.conn):
            # Clear Day-1 onboarding row so we count strictly event-routed envelopes.
            self.conn.execute("UPDATE agent_queue SET state = 'done'")
            # Event produced by Founder itself -> anti-self-wake skips it.
            triggers.publish_event(
                self.conn,
                self.company_id,
                topic="board:message",
                producer_domain="core",
                producer_actor_id=self.founder_id,
                occurred_at_ns=self.t0 + 1,
            )
            # Event at loop_depth=6 -> cascade loop breaker drops it.
            triggers.publish_event(
                self.conn,
                self.company_id,
                topic="board:message",
                producer_domain="core",
                producer_actor_id=self.board_id,
                loop_depth=6,
                occurred_at_ns=self.t0 + 2,
            )
            # Valid event from Board at loop_depth=0 -> routed!
            triggers.publish_event(
                self.conn,
                self.company_id,
                topic="board:message",
                producer_domain="core",
                producer_actor_id=self.board_id,
                loop_depth=0,
                occurred_at_ns=self.t0 + 3,
            )
            count = self.router.tick(
                self.conn,
                self.company_id,
                enqueue_fn=queue.enqueue_envelope,
                now_ns=self.t0 + 10,
            )
        self.assertEqual(count, 1)
        queued = queue.list_agent_queue(self.conn, self.company_id, states=("queued",))
        self.assertEqual(len(queued), 1)
        self.assertEqual(queued[0]["source_kind"], "board_message")
        self.assertEqual(queued[0]["priority_tier"], 0)

    def test_timer_coalesce_single_and_overlap_buffer_one(self) -> None:
        interval = 60 * 10**9
        with write_tx(self.conn):
            self.conn.execute("UPDATE agent_queue SET state = 'done'")
            trig = triggers.upsert_trigger_rule(
                self.conn,
                self.company_id,
                target_agent_id=self.founder_id,
                trigger_kind="timer",
                label="periodic_check",
                interval_ns=interval,
                misfire_policy="coalesce_single",
                overlap_policy="buffer_one",
                created_by=self.founder_id,
                now_ns=self.t0,
            )
            # Simulate 10 intervals of downtime -> coalesce_single emits AT MOST 1 envelope.
            emitted = self.router.tick(
                self.conn,
                self.company_id,
                enqueue_fn=queue.enqueue_envelope,
                now_ns=self.t0 + 10 * interval,
            )
        self.assertEqual(emitted, 1)

        # Claim it (now running), then tick 3 more intervals -> buffer_one caps queued backlog to 1!
        with write_tx(self.conn):
            claimed = queue.claim_next_envelope(
                self.conn, self.company_id, now_ns=self.t0 + 10 * interval
            )
            self.assertIsNotNone(claimed)
            e1 = self.router.tick(
                self.conn,
                self.company_id,
                enqueue_fn=queue.enqueue_envelope,
                now_ns=self.t0 + 11 * interval,
            )
            e2 = self.router.tick(
                self.conn,
                self.company_id,
                enqueue_fn=queue.enqueue_envelope,
                now_ns=self.t0 + 12 * interval,
            )
            e3 = self.router.tick(
                self.conn,
                self.company_id,
                enqueue_fn=queue.enqueue_envelope,
                now_ns=self.t0 + 13 * interval,
            )
        self.assertEqual((e1, e2, e3), (1, 0, 0))
        queued = queue.list_agent_queue(self.conn, self.company_id, states=("queued",))
        self.assertEqual(len(queued), 1)
        self.assertEqual(queued[0]["trigger_id"], trig["trigger_id"])

    def test_waiting_yield_releases_running_lock_and_poison_pill_dead_letter(
        self,
    ) -> None:
        with write_tx(self.conn):
            claimed = queue.claim_next_envelope(
                self.conn, self.company_id, now_ns=self.t0
            )
            assert claimed is not None
            env1, _ = claimed
            # Yield waiting -> clears run_id/fencing_token/lease so another shift can run!
            queue.complete_envelope(
                self.conn,
                self.company_id,
                envelope_id=env1.envelope_id,
                run_id=env1.run_id,
                outcome=RunOutcome("waiting", 10, 0, 5, 1),
                now_ns=self.t0 + 1,
            )
            env2_row = queue.enqueue_envelope(
                self.conn,
                self.company_id,
                agent_id=self.founder_id,
                source_kind="board_message",
                priority_tier=0,
                now_ns=self.t0 + 2,
            )
            assert env2_row is not None
            claimed2 = queue.claim_next_envelope(
                self.conn, self.company_id, now_ns=self.t0 + 3
            )
            self.assertIsNotNone(claimed2)
            env2, _ = claimed2
            # Transient error reaching max_attempts=1 transitions directly to dead_letter.
            done = queue.complete_envelope(
                self.conn,
                self.company_id,
                envelope_id=env2.envelope_id,
                run_id=env2.run_id,
                outcome=RunOutcome("transient_error", 0, 0, 0, 0, error_code="boom"),
                max_attempts=1,
                now_ns=self.t0 + 4,
            )
            self.assertEqual(done["state"], "dead_letter")

    def test_unconditional_company_all_pause_stacked_causes_and_emergency_shutdown(
        self,
    ) -> None:
        with write_tx(self.conn):
            claimed = queue.claim_next_envelope(
                self.conn, self.company_id, now_ns=self.t0
            )
        assert claimed is not None
        env, _ = claimed
        founder_actor = CallerPrincipal(
            self.company_id,
            self.founder_id,
            "agent",
            run_id=env.run_id,
            fencing_token=env.fencing_token,
        )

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
            "SELECT state, run_id FROM agent_queue WHERE envelope_id = ?",
            (env.envelope_id,),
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

        # While paused, even read-only Agent calls return FORBID (code='paused' or run_fenced if interrupted).
        # Re-simulate a fresh running row directly to verify Stage 2 blocks ALL Agent reads unconditionally.
        with write_tx(self.conn):
            self.conn.execute(
                """UPDATE agent_queue
                      SET state = 'running', run_id = 'run-test', fencing_token = 1,
                          lease_expires_at_ns = ?
                    WHERE envelope_id = ?""",
                (time_ns() + 60 * 10**9, env.envelope_id),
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

        # Release P1 with wrong revision -> ConflictRefused -> invalid_args.
        bad_rel = self.gw.call(
            self.board,
            "pause.release",
            {"pause_id": "P1", "expected_revision": 99},
            call_id="c-rel-bad",
        )
        self.assertFalse(bad_rel.ok)

        # Release P1 with correct revision -> P2 still keeps company paused!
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
            "SELECT state FROM agent_queue WHERE envelope_id = ?",
            (env.envelope_id,),
        ).fetchone()
        self.assertEqual(row_after_es["state"], "cancelled")
        _ = (founder_actor, ConflictRefused)


if __name__ == "__main__":
    unittest.main()
