"""Deterministic ($0) unit tests ensuring Control Plane projections emit only valid Yogurt GazeState values."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from time import time_ns

from sourdough.company import access, events, inbox, workplace
from sourdough.company.control_plane import projections
from sourdough.foundation.contracts import RunOutcome
from sourdough.foundation.storage import initialize_core_schema, open_writer, write_tx


class ProjectionAvatarStatesTests(unittest.TestCase):
    def test_agent_live_status_emits_only_valid_avatar_states(self) -> None:
        cases = [
            ({"status": "active"}, False, False, None, None, ("ready", "ready")),
            (
                {"status": "active"},
                False,
                False,
                {"state": "running"},
                None,
                ("working", "working"),
            ),
            (
                {"status": "active"},
                False,
                False,
                None,
                {"state": "waiting"},
                ("waiting", "waiting"),
            ),
            ({"status": "active"}, True, False, None, None, ("paused", "blocked")),
            ({"status": "active"}, False, True, None, None, ("paused", "blocked")),
            ({"status": "retired"}, False, False, None, None, ("archived", "done")),
        ]
        for agent, co_paused, ag_paused, run_row, wait_row, expected in cases:
            got = projections._agent_live_status(  # noqa: SLF001
                agent,
                company_paused=co_paused,
                agent_paused=ag_paused,
                running_row=run_row,
                waiting_row=wait_row,
            )
            self.assertEqual(got, expected)
            self.assertIn(got[1], projections.VALID_AVATAR_STATES)

    def test_messages_agents_graph_and_detail_projections_track_live_ceo_state(
        self,
    ) -> None:
        t0 = time_ns()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            conn = open_writer(root / "company.sqlite")
            try:
                initialize_core_schema(conn)
                with write_tx(conn):
                    founded = workplace.found_company(
                        conn,
                        company_name="Avatar Co",
                        store_dir=root,
                        founder_runtime_binding={
                            "provider": "scripted",
                            "model": "scripted",
                            "adapter": "scripted",
                            "profile_id": "default",
                        },
                        company_id="co-avatar",
                        initial_capital_minor=500_000,
                        now_ns=t0,
                    )
                    cid = str(founded["company"]["principal_id"])
                    founder_id = str(founded["founder"]["principal_id"])

                # 1. Idle/ready -> avatar_state MUST be "ready" (never "idle")
                msg_proj = projections.build_messages_projection(conn, cid)
                self.assertEqual(msg_proj["ceo_thread"]["ceo_live_status"], "ready")
                self.assertEqual(msg_proj["ceo_thread"]["ceo_avatar_state"], "ready")
                self.assertIn(
                    msg_proj["ceo_thread"]["ceo_avatar_state"],
                    projections.VALID_AVATAR_STATES,
                )

                graph_proj = projections.build_agents_graph_projection(conn, cid)
                self.assertEqual(graph_proj["nodes"][0]["avatar_state"], "ready")

                detail_proj = projections.build_agent_detail_projection(
                    conn, cid, founder_id, store_dir=root
                )
                self.assertEqual(detail_proj["profile"]["avatar_state"], "ready")

                # 2. Active running shift -> "working"
                with write_tx(conn):
                    ev = events.publish_event(
                        conn,
                        cid,
                        topic="message:posted",
                        producer_domain="core",
                        resource_ref="channel:board",
                        payload={"body": "Wake founder"},
                        occurred_at_ns=t0 + 1,
                    )
                    inbox.enqueue_inbox_item(
                        conn,
                        cid,
                        agent_id=founder_id,
                        event_id=str(ev["event_id"]),
                        topic="message:posted",
                        priority_tier=0,
                        resource_ref="channel:board",
                        payload={"body": "Wake founder"},
                        now_ns=t0 + 1,
                    )
                    claimed = inbox.claim_next_inbox_item(
                        conn, cid, agent_id=founder_id, now_ns=t0 + 2
                    )
                    self.assertIsNotNone(claimed)

                msg_running = projections.build_messages_projection(conn, cid)
                self.assertEqual(
                    msg_running["ceo_thread"]["ceo_live_status"], "working"
                )
                self.assertEqual(
                    msg_running["ceo_thread"]["ceo_avatar_state"], "working"
                )

                # 3. Company pause -> "blocked" (never "sleeping")
                with write_tx(conn):
                    access.activate_pause(
                        conn,
                        cid,
                        triggered_by="board-owner",
                        reason="Hold",
                        scope_ref="company:all",
                        cause_category="board_pause",
                        now_ns=t0 + 3,
                    )
                msg_paused = projections.build_messages_projection(conn, cid)
                self.assertEqual(msg_paused["ceo_thread"]["ceo_live_status"], "paused")
                self.assertEqual(
                    msg_paused["ceo_thread"]["ceo_avatar_state"], "blocked"
                )
                self.assertIn(
                    msg_paused["ceo_thread"]["ceo_avatar_state"],
                    projections.VALID_AVATAR_STATES,
                )
            finally:
                conn.close()

    def test_messages_projection_ignores_historical_done_inbox_rows_before_limiting(
        self,
    ) -> None:
        t0 = time_ns()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            conn = open_writer(root / "company.sqlite")
            try:
                initialize_core_schema(conn)
                with write_tx(conn):
                    founded = workplace.found_company(
                        conn,
                        company_name="Active Filter Co",
                        store_dir=root,
                        founder_runtime_binding={
                            "provider": "scripted",
                            "model": "scripted",
                            "adapter": "scripted",
                            "profile_id": "default",
                        },
                        company_id="co-active-filter",
                        initial_capital_minor=500_000,
                        now_ns=t0,
                    )
                    cid = str(founded["company"]["principal_id"])
                    founder_id = str(founded["founder"]["principal_id"])

                    # Seed 55 completed priority-0 items that would fill an unfiltered LIMIT 50.
                    for i in range(55):
                        ts = t0 + i + 1
                        ev = events.publish_event(
                            conn,
                            cid,
                            topic="message:posted",
                            producer_domain="core",
                            resource_ref="channel:board",
                            payload={"body": f"Done {i}"},
                            occurred_at_ns=ts,
                        )
                        inbox.enqueue_inbox_item(
                            conn,
                            cid,
                            agent_id=founder_id,
                            event_id=str(ev["event_id"]),
                            topic="message:posted",
                            priority_tier=0,
                            resource_ref="channel:board",
                            payload={"body": f"Done {i}"},
                            now_ns=ts,
                        )
                        claimed = inbox.claim_next_inbox_item(
                            conn, cid, agent_id=founder_id, now_ns=ts
                        )
                        assert claimed is not None
                        claimed_item, _ = claimed
                        inbox.complete_inbox_item(
                            conn,
                            cid,
                            item_id=claimed_item.item_id,
                            run_id=claimed_item.run_id,
                            outcome=RunOutcome(
                                status="completed",
                                input_tokens=0,
                                cached_input_tokens=0,
                                output_tokens=0,
                                cost_minor=0,
                            ),
                            now_ns=ts,
                        )

                    # Enqueue and claim a lower-priority (tier 1) running item.
                    run_ts = t0 + 100
                    ev_run = events.publish_event(
                        conn,
                        cid,
                        topic="timer:fired",
                        producer_domain="core",
                        resource_ref=f"agent:{founder_id}",
                        payload={"reason": "heartbeat"},
                        occurred_at_ns=run_ts,
                    )
                    inbox.enqueue_inbox_item(
                        conn,
                        cid,
                        agent_id=founder_id,
                        event_id=str(ev_run["event_id"]),
                        topic="timer:fired",
                        priority_tier=1,
                        resource_ref=f"agent:{founder_id}",
                        payload={"reason": "heartbeat"},
                        now_ns=run_ts,
                    )
                    active_claim = inbox.claim_next_inbox_item(
                        conn, cid, agent_id=founder_id, now_ns=run_ts
                    )
                    assert active_claim is not None
                    active_item, _ = active_claim

                msg_running = projections.build_messages_projection(conn, cid)
                graph_running = projections.build_agents_graph_projection(conn, cid)
                self.assertEqual(
                    msg_running["ceo_thread"]["ceo_live_status"], "working"
                )
                self.assertEqual(
                    msg_running["ceo_thread"]["ceo_avatar_state"], "working"
                )
                self.assertEqual(
                    graph_running["nodes"][0]["avatar_state"],
                    msg_running["ceo_thread"]["ceo_avatar_state"],
                )

                # Transition the active run to waiting and verify parity with agents-graph.
                with write_tx(conn):
                    inbox.complete_inbox_item(
                        conn,
                        cid,
                        item_id=active_item.item_id,
                        run_id=active_item.run_id,
                        outcome=RunOutcome(
                            status="waiting",
                            input_tokens=0,
                            cached_input_tokens=0,
                            output_tokens=0,
                            cost_minor=0,
                        ),
                        now_ns=run_ts + 1,
                    )

                msg_waiting = projections.build_messages_projection(conn, cid)
                graph_waiting = projections.build_agents_graph_projection(conn, cid)
                self.assertEqual(
                    msg_waiting["ceo_thread"]["ceo_live_status"], "waiting"
                )
                self.assertEqual(
                    msg_waiting["ceo_thread"]["ceo_avatar_state"], "waiting"
                )
                self.assertEqual(
                    graph_waiting["nodes"][0]["avatar_state"],
                    msg_waiting["ceo_thread"]["ceo_avatar_state"],
                )
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()
