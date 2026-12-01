"""Connected E2E flow: ResidentCompanyService bounded parallel multi-agent shifts on a single tick."""

from __future__ import annotations

import tempfile
import threading
import unittest
from pathlib import Path
from time import time_ns

from sourdough.agent import AdapterRegistry, ScriptedAdapter
from sourdough.agent.adapters.protocol import AdapterTurnOutput
from sourdough.company import interactions, timers, workplace
from sourdough.company.control_plane import ControlPlaneClient
from sourdough.company.memory_index import MemoryIndexStore
from sourdough.foundation.contracts import (
    CallerPrincipal,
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
        barrier = threading.Barrier(2, timeout=5.0)
        worker_threads: dict[str, int] = {}
        lock = threading.Lock()

        def _parallel_handler(
            item: InboxItem,
            gateway: GatewayClient,
            _desk: DeskHandle,
            _binding: RuntimeBinding,
            _caps: CapabilityCatalog,
        ) -> AdapterTurnOutput:
            with lock:
                worker_threads[item.agent_id] = threading.get_ident()
            barrier.wait()
            w = gateway.call(
                "desk.write",
                {
                    "path": "MEMORY.md",
                    "content": f"# Shift\nCONCURRENT_E2E_{item.agent_id}\n",
                    "mode": "replace",
                },
                call_id=f"e2e-write-{item.agent_id}",
            )
            assert w.ok, w
            p = gateway.call(
                "channel.post",
                {
                    "channel_id": "general",
                    "body": f"Parallel E2E ack from {item.agent_id}",
                },
                call_id=f"e2e-post-{item.agent_id}",
            )
            assert p.ok, p
            return AdapterTurnOutput(
                status="completed",
                final_text=f"completed:{item.agent_id}",
                tool_calls_made=2,
            )

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            store_path = root / "company.sqlite"
            t0 = time_ns()

            founded = found_company_store(
                store_path=store_path,
                company_name="Parallel E2E Co",
                founder_runtime_binding={
                    "provider": "scripted",
                    "model": "scripted",
                    "adapter": "scripted",
                    "profile_id": "default",
                },
                company_id="co-par-e2e",
                lease_dir=root / "leases",
                now_ns=t0,
            )
            cid = str(founded["company"]["principal_id"])
            board_id = str(founded["board"]["principal_id"])
            founder_id = str(founded["founder"]["principal_id"])
            board = CallerPrincipal(company_id=cid, principal_id=board_id, kind="board")

            reg = AdapterRegistry()
            reg.register(ScriptedAdapter(_parallel_handler))
            sock_dir = root / "sockets"
            sock_dir.mkdir(mode=0o700, parents=True, exist_ok=True)

            svc = ResidentCompanyService(
                store_path=store_path,
                company_id=cid,
                adapter_registry=reg,
                socket_dir=sock_dir,
                lease_dir=root / "leases",
                start_control_plane=True,
                start_llm_proxy=False,
                max_parallel_agents=2,
            )
            info = svc.start(run_background_loop=False)
            try:
                with svc._lock, write_tx(svc.conn):  # noqa: SLF001
                    timers.cancel_agent_timers(svc.conn, cid, founder_id, now_ns=t0 + 1)
                    workplace.hire_employee(
                        svc.conn,
                        cid,
                        hired_by=board_id,
                        manager_id=founder_id,
                        principal_id="agent-specialist",
                        display_name="Specialist",
                        title="Researcher",
                        runtime_binding={
                            "provider": "scripted",
                            "model": "scripted",
                            "adapter": "scripted",
                            "profile_id": "default",
                        },
                        store_dir=root,
                        role_names=("employee",),
                        now_ns=t0 + 2,
                    )
                svc.sync_all_agent_desks()

                # Post a message mentioning BOTH employees so both get queued and execute in ONE tick!
                post_res = svc.gateway.call(
                    board,
                    "channel.post",
                    {
                        "channel_id": "general",
                        "body": f"@{founder_id} @agent-specialist please coordinate in parallel.",
                    },
                    call_id="cmd-par-e2e-post",
                )
                self.assertTrue(post_res.ok, post_res)

                tick = svc.tick_once(now_ns=t0 + 1_000_000_000)
                self.assertEqual(tick["executed"], 2)
                self.assertEqual(len(set(worker_threads.values())), 2)

                client = ControlPlaneClient(Path(info.socket_path))
                meta = client.meta()
                self.assertEqual(meta["resident_health"]["max_parallel_agents"], 2)
                self.assertEqual(meta["resident_health"]["runs_executed"], 2)

                msgs = interactions.list_messages(
                    svc.conn, cid, channel_id="general", limit=10
                )
                bodies = [str(m["body"]) for m in msgs]
                self.assertTrue(
                    any(
                        "agent-founder" in b and "Parallel E2E ack" in b for b in bodies
                    )
                )
                self.assertTrue(
                    any(
                        "agent-specialist" in b and "Parallel E2E ack" in b
                        for b in bodies
                    )
                )

                mem_store = MemoryIndexStore(root)
                for aid in ("agent-founder", "agent-specialist"):
                    hits = mem_store.search(
                        cid, aid, root / "desks" / aid, f"CONCURRENT_E2E_{aid}"
                    )
                    self.assertGreaterEqual(len(hits["matches"]), 1)
            finally:
                svc.stop()


if __name__ == "__main__":
    unittest.main()
