"""Connected E2E flow: Control Plane messages/agents projections maintain valid avatar states across channel.post and pause."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from time import time_ns

from sourdough.agent import AdapterRegistry, ScriptedAdapter
from sourdough.agent.adapters.protocol import AdapterTurnOutput
from sourdough.company import timers
from sourdough.company.control_plane import ControlPlaneClient, projections
from sourdough.foundation.contracts import (
    CapabilityCatalog,
    DeskHandle,
    GatewayClient,
    InboxItem,
    RuntimeBinding,
)
from sourdough.foundation.storage import write_tx
from sourdough.resident import ResidentCompanyService, found_company_store


class ConnectedFlow(unittest.TestCase):
    def test_end_to_end(self) -> None:
        def _handler(
            item: InboxItem,
            gateway: GatewayClient,
            _desk: DeskHandle,
            _binding: RuntimeBinding,
            _caps: CapabilityCatalog,
        ) -> AdapterTurnOutput:
            if item.topic == "message:posted":
                r = gateway.call(
                    "channel.post",
                    {"channel_id": "board", "body": "Confirmed board directive."},
                    call_id=f"reply-{item.run_id}",
                )
                assert r.ok, r
            return AdapterTurnOutput(status="completed", final_text="ok")

        with (
            tempfile.TemporaryDirectory() as td,
            tempfile.TemporaryDirectory(prefix="sd-av-", dir="/tmp") as sd,
        ):
            root = Path(td)
            store_path = root / "company.sqlite"
            t0 = time_ns()
            founded = found_company_store(
                store_path=store_path,
                company_name="Avatar Flow Co",
                founder_runtime_binding={
                    "provider": "scripted",
                    "model": "scripted",
                    "adapter": "scripted",
                    "profile_id": "default",
                },
                company_id="co-avatar-e2e",
                initial_capital_minor=500_000,
                timer_interval_seconds=3600,
                lease_dir=root / "leases",
                now_ns=t0,
            )
            cid = str(founded["company"]["principal_id"])
            founder_id = str(founded["founder"]["principal_id"])

            reg = AdapterRegistry()
            reg.register(ScriptedAdapter(_handler))
            svc = ResidentCompanyService(
                store_path=store_path,
                company_id=cid,
                adapter_registry=reg,
                socket_dir=Path(sd),
                lease_dir=root / "leases",
                start_control_plane=True,
                start_llm_proxy=False,
            )
            info = svc.start(run_background_loop=False)
            try:
                with svc._lock, write_tx(svc.conn):  # noqa: SLF001
                    timers.cancel_agent_timers(svc.conn, cid, founder_id, now_ns=t0 + 1)

                client = ControlPlaneClient(Path(info.socket_path))
                st, _etag, msgs_before = client.projection("messages")
                self.assertEqual(st, 200)
                self.assertEqual(msgs_before["ceo_thread"]["ceo_avatar_state"], "ready")
                self.assertIn(
                    msgs_before["ceo_thread"]["ceo_avatar_state"],
                    projections.VALID_AVATAR_STATES,
                )

                # Submit channel.post via Control Plane just like MessagesView does.
                cmd_st, receipt = client.submit_command(
                    company_id=cid,
                    command_id="cmd-board-msg-1",
                    command_type="channel.post",
                    payload={
                        "channel_id": "board",
                        "body": "Run sandbox check.",
                    },
                )
                self.assertEqual(cmd_st, 200)
                self.assertEqual(receipt["state"], "applied")

                tick = svc.tick_once()
                self.assertEqual(tick["executed"], 1)

                st2, _etag2, msgs_after = client.projection("messages")
                self.assertEqual(st2, 200)
                self.assertEqual(len(msgs_after["ceo_thread"]["messages"]), 2)
                self.assertEqual(msgs_after["ceo_thread"]["ceo_avatar_state"], "ready")

                st3, _etag3, graph = client.projection("agents-graph")
                self.assertEqual(st3, 200)
                for node in graph["nodes"]:
                    self.assertIn(node["avatar_state"], projections.VALID_AVATAR_STATES)

                st4, _etag4, detail = client.projection(
                    "agent-detail",
                    query={"agent_id": founder_id},
                )
                self.assertEqual(st4, 200)
                self.assertIn(
                    detail["profile"]["avatar_state"], projections.VALID_AVATAR_STATES
                )

                # Pause company -> ceo_avatar_state transitions to "blocked" (still valid).
                pause_st, pause_receipt = client.submit_command(
                    company_id=cid,
                    command_id="cmd-pause-1",
                    command_type="company.pause",
                    payload={"reason": "Verification pause"},
                )
                self.assertEqual(pause_st, 200)
                self.assertEqual(pause_receipt["state"], "applied")

                st5, _etag5, msgs_paused = client.projection("messages")
                self.assertEqual(st5, 200)
                self.assertEqual(
                    msgs_paused["ceo_thread"]["ceo_avatar_state"], "blocked"
                )
                self.assertIn(
                    msgs_paused["ceo_thread"]["ceo_avatar_state"],
                    projections.VALID_AVATAR_STATES,
                )
            finally:
                svc.stop()


if __name__ == "__main__":
    unittest.main()
