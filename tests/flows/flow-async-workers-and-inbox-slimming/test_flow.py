"""Connected E2E flow: non-blocking async worker pool, wakeup bell, live telemetry, and Pause/shutdown drain."""

from __future__ import annotations

import tempfile
import threading
import time
import unittest
from pathlib import Path
from time import monotonic, time_ns

from sourdough.agent import AdapterRegistry, ScriptedAdapter
from sourdough.agent.adapters.protocol import AdapterTurnOutput
from sourdough.company import interactions, timers, workplace
from sourdough.company.control_plane import ControlPlaneClient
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
        slow_in_flight = threading.Event()
        slow_release = threading.Event()
        fast_done = threading.Event()
        ids: dict[str, str] = {}

        def _handler(
            item: InboxItem,
            gateway: GatewayClient,
            _desk: DeskHandle,
            _binding: RuntimeBinding,
            _caps: CapabilityCatalog,
        ) -> AdapterTurnOutput:
            if item.agent_id == ids["slow"]:
                r = gateway.call("company.status", {}, call_id=f"s-{item.run_id}")
                assert r.ok, r
                slow_in_flight.set()
                slow_release.wait(timeout=10.0)
                return AdapterTurnOutput(status="completed", final_text="slow-ok")
            if item.agent_id == ids["fast"]:
                r = gateway.call(
                    "channel.post",
                    {"channel_id": "board", "body": "Fast specialist finished!"},
                    call_id=f"f-{item.run_id}",
                )
                assert r.ok, r
                fast_done.set()
                return AdapterTurnOutput(status="completed", final_text="fast-ok")
            return AdapterTurnOutput(status="completed", final_text="ok")

        with (
            tempfile.TemporaryDirectory() as td,
            tempfile.TemporaryDirectory(prefix="sd-af-", dir="/tmp") as sd,
        ):
            root = Path(td)
            store_path = root / "company.sqlite"
            t0 = time_ns()
            founded = found_company_store(
                store_path=store_path,
                company_name="Async E2E Co",
                founder_runtime_binding={
                    "provider": "scripted",
                    "model": "scripted",
                    "adapter": "scripted",
                },
                company_id="co-async-e2e",
                initial_capital_minor=500_000,
                timer_interval_seconds=3600,
                lease_dir=root / "leases",
                now_ns=t0,
            )
            cid = str(founded["company"]["principal_id"])
            founder_id = str(founded["founder"]["principal_id"])
            ids["slow"] = founder_id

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
                tick_interval_seconds=10.0,
                max_parallel_agents=2,
            )
            info = svc.start(run_background_loop=False)
            try:
                with svc._lock, write_tx(svc.conn):  # noqa: SLF001
                    timers.cancel_agent_timers(svc.conn, cid, founder_id, now_ns=t0 + 1)
                    fast_emp = workplace.hire_employee(
                        svc.conn,
                        cid,
                        hired_by=founder_id,
                        display_name="Fast Specialist",
                        title="Specialist",
                        role_names=("employee",),
                        runtime_binding={
                            "provider": "scripted",
                            "model": "scripted",
                            "adapter": "scripted",
                        },
                        store_dir=root,
                        now_ns=t0 + 2,
                    )
                    ids["fast"] = str(fast_emp["principal"]["principal_id"])
                    interactions.ensure_channel(
                        svc.conn,
                        cid,
                        channel_id=f"dm:{ids['fast']}",
                        kind="direct",
                        name=f"dm:{ids['fast']}",
                        visibility="members",
                        members=("board-owner", founder_id, ids["fast"]),
                        created_by=founder_id,
                        now_ns=t0 + 3,
                    )
                svc.sync_all_agent_desks()

                svc._loop_thread = threading.Thread(  # noqa: SLF001
                    target=svc._run_loop,  # noqa: SLF001
                    name="e2e-async-loop",
                    daemon=True,
                )
                svc._loop_thread.start()  # noqa: SLF001

                client = ControlPlaneClient(Path(info.socket_path))

                # 1. Wake Slow Founder via Control Plane -> instant wakeup despite 10s tick_interval.
                st1, _ = client.submit_command(
                    company_id=cid,
                    command_id="cmd-e2e-slow",
                    command_type="channel.post",
                    payload={"channel_id": "board", "body": "Start slow shift"},
                )
                self.assertEqual(st1, 200)
                self.assertTrue(slow_in_flight.wait(timeout=2.0))

                # 2. Observe live telemetry mid-shift over UDS Control Plane.
                st_g, _, graph = client.projection("agents-graph")
                self.assertEqual(st_g, 200)
                slow_node = next(
                    n for n in graph["nodes"] if n["agent_id"] == ids["slow"]
                )
                self.assertEqual(
                    slow_node["active_run"]["last_tool_action"], "company.status"
                )

                # 3. Wake Fast Specialist while Slow Founder is still blocked -> finishes in < 2s.
                t_fast = monotonic()
                st2, _ = client.submit_command(
                    company_id=cid,
                    command_id="cmd-e2e-fast",
                    command_type="channel.post",
                    payload={
                        "channel_id": f"dm:{ids['fast']}",
                        "body": "Run fast task",
                    },
                )
                self.assertEqual(st2, 200)
                self.assertTrue(fast_done.wait(timeout=2.0))
                self.assertLess(monotonic() - t_fast, 2.0)

                # 4. Release Slow Founder and wait for pool to empty cleanly.
                slow_release.set()
                deadline = monotonic() + 3.0
                while svc.dispatcher.active_worker_count > 0 and monotonic() < deadline:
                    time.sleep(0.02)
                self.assertEqual(svc.dispatcher.active_worker_count, 0)
            finally:
                slow_release.set()
                svc.stop(join_timeout_seconds=5.0)


if __name__ == "__main__":
    unittest.main()
