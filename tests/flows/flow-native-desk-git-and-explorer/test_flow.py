"""Connected flow test for PR 2: Native Desk FS -> Zone 2 scrub/cap/Git commit/FTS5 -> Desk Explorer & Git rollback."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from time import time_ns

from sourdough.agent import AdapterRegistry, ScriptedAdapter
from sourdough.agent.adapters.protocol import AdapterTurnOutput
from sourdough.company import InMemoryCompanyVault, interactions, timers
from sourdough.company.control_plane import ControlPlaneClient
from sourdough.foundation import desk_fs, git_helper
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
        secret_canary = "-".join(("vault", "canary", "token", "99112233"))
        turn_counter = [0]

        def _handler(
            item: InboxItem,
            _gateway: GatewayClient,
            desk: DeskHandle,
            _binding: RuntimeBinding,
            _caps: CapabilityCatalog,
        ) -> AdapterTurnOutput:
            turn_counter[0] += 1
            if turn_counter[0] == 1:
                # Simulate native CLI filesystem write (bypassing desk.write MCP):
                # over-cap MEMORY.md (>200 lines) + leaked secret + curated research topic!
                oversized = "\n".join(
                    [f"- Memory index entry #{i} {secret_canary}" for i in range(215)]
                )
                (desk.desk_root / "MEMORY.md").write_text(
                    oversized + "\n", encoding="utf-8"
                )
                (desk.desk_root / "memory" / "topics" / "native-alpha.md").write_text(
                    f"# Alpha Finding\nNATIVE_FTS_TOKEN_777\nLeak: {secret_canary}\n",
                    encoding="utf-8",
                )
                return AdapterTurnOutput(
                    status="completed", final_text="native-write-1"
                )
            if turn_counter[0] == 2:
                # Shift inside a members-only DM channel creates a private file natively.
                (desk.desk_root / "memory" / "topics" / "dm-secret.md").write_text(
                    "# Private DM Note\nMEMBERS_ONLY_BODY_555\n", encoding="utf-8"
                )
                (desk.desk_root / "MEMORY.md").write_text(
                    "# Drifted V2 Index\nDRIFTED_CONTENT\n", encoding="utf-8"
                )
                return AdapterTurnOutput(
                    status="completed", final_text="native-write-2"
                )
            return AdapterTurnOutput(status="completed", final_text="ok")

        with (
            tempfile.TemporaryDirectory() as td,
            tempfile.TemporaryDirectory(prefix="sd-desk-", dir="/tmp") as sd,
        ):
            root = Path(td)
            store_path = root / "company.sqlite"
            t0 = time_ns()
            founded = found_company_store(
                store_path=store_path,
                company_name="Desk Native Co",
                founder_runtime_binding={
                    "provider": "scripted",
                    "model": "scripted",
                    "adapter": "scripted",
                },
                company_id="co-desk-native",
                initial_capital_minor=500_000,
                timer_interval_seconds=3600,
                lease_dir=root / "leases",
                now_ns=t0,
            )
            cid = str(founded["company"]["principal_id"])
            founder_id = str(founded["founder"]["principal_id"])
            founder_desk = root / "desks" / founder_id
            self.assertTrue((founder_desk / ".git").is_dir())
            self.assertFalse((founder_desk / ".harness" / "versions").exists())

            reg = AdapterRegistry()
            reg.register(ScriptedAdapter(_handler))
            vault = InMemoryCompanyVault({"keychain:canary": secret_canary})
            svc = ResidentCompanyService(
                store_path=store_path,
                company_id=cid,
                adapter_registry=reg,
                vault=vault,
                socket_dir=Path(sd),
                lease_dir=root / "leases",
                start_control_plane=True,
                start_llm_proxy=False,
                tick_interval_seconds=5.0,
                max_parallel_agents=2,
            )
            info = svc.start(run_background_loop=False)
            try:
                with svc._lock, write_tx(svc.conn):  # noqa: SLF001
                    timers.cancel_agent_timers(svc.conn, cid, founder_id, now_ns=t0 + 1)
                    interactions.ensure_channel(
                        svc.conn,
                        cid,
                        channel_id="dm:private-room",
                        kind="direct",
                        name="Private Room",
                        visibility="members",
                        members=("board-owner", founder_id),
                        created_by="board-owner",
                        now_ns=t0 + 2,
                    )

                cp = ControlPlaneClient(Path(info.socket_path))

                # Turn 1: public channel message triggers native write -> scrub + cap + Git commit + FTS5!
                s1, r1 = cp.submit_command(
                    company_id=cid,
                    command_id="cmd-post-1",
                    command_type="channel.post",
                    payload={
                        "channel_id": "general",
                        "body": f"@{founder_id} record research notes",
                    },
                    principal="board-owner",
                )
                self.assertEqual(s1, 200, r1)
                self.assertEqual(r1["state"], "applied", r1)
                svc.tick_once(wait_for_shifts=True)

                mem_text = (founder_desk / "MEMORY.md").read_text(encoding="utf-8")
                self.assertNotIn(secret_canary, mem_text)
                self.assertLessEqual(desk_fs.count_lines(mem_text), 200)
                alpha_text = (
                    founder_desk / "memory" / "topics" / "native-alpha.md"
                ).read_text(encoding="utf-8")
                self.assertNotIn(secret_canary, alpha_text)
                self.assertIn("NATIVE_FTS_TOKEN_777", alpha_text)

                commits_after_1 = git_helper.list_desk_commits(founder_desk, limit=10)
                self.assertGreaterEqual(len(commits_after_1), 2)
                commit_v1 = commits_after_1[0]["sha"]
                self.assertEqual(
                    commits_after_1[0]["author_email"], f"{founder_id}@company.local"
                )

                # Verify FTS5 indexed the natively written file immediately!
                from sourdough.company.memory_index import MemoryIndexStore

                hits = MemoryIndexStore(root).search(
                    cid, founder_id, founder_desk, "NATIVE_FTS_TOKEN_777"
                )
                self.assertGreaterEqual(len(hits["matches"]), 1)

                # Turn 2: members-only channel shift natively writes dm-secret.md -> auto-tagged in scope_manifest!
                s2, r2 = cp.submit_command(
                    company_id=cid,
                    command_id="cmd-post-2",
                    command_type="channel.post",
                    payload={
                        "channel_id": "dm:private-room",
                        "body": f"@{founder_id} private dm note",
                    },
                    principal="board-owner",
                )
                self.assertEqual(s2, 200, r2)
                self.assertEqual(r2["state"], "applied", r2)
                svc.tick_once(wait_for_shifts=True)

                manifest = desk_fs.read_scope_manifest(founder_desk)
                self.assertIn("memory/topics/dm-secret.md", manifest)

                # Desk Explorer projection hides dm-secret.md & secrets while exposing files + commit diff.
                status_desk, _etag, desk_proj = cp.projection(
                    f"agent-desk/{founder_id}?commit={commit_v1}"
                )
                self.assertEqual(status_desk, 200)
                assert desk_proj is not None
                paths = [f["path"] for f in desk_proj["files"]]
                self.assertIn("MEMORY.md", paths)
                self.assertIn("memory/topics/native-alpha.md", paths)
                self.assertNotIn("memory/topics/dm-secret.md", paths)
                self.assertNotIn(secret_canary, str(desk_proj))
                self.assertIsNotNone(desk_proj["selected_commit"])
                self.assertIn(
                    "NATIVE_FTS_TOKEN_777", desk_proj["selected_commit"]["diff"]
                )

                # Board rolls back curated memory to commit_v1 via Control Plane command!
                s_rb, rb = cp.submit_command(
                    company_id=cid,
                    command_id="cmd-rb-git-v1",
                    command_type="desk.rollback_memory",
                    payload={
                        "agent_id": founder_id,
                        "version_id": commit_v1,
                        "reason": "Restore clean V1 memory from Desk Explorer",
                    },
                    principal="board-owner",
                )
                self.assertEqual(s_rb, 200, rb)
                self.assertEqual(rb["state"], "applied", rb)
                restored_mem = (founder_desk / "MEMORY.md").read_text(encoding="utf-8")
                self.assertIn("Memory index entry #0", restored_mem)
                self.assertNotIn("DRIFTED_CONTENT", restored_mem)
                self.assertTrue(
                    (founder_desk / "memory" / "topics" / "dm-secret.md").is_file()
                )
                self.assertFalse((founder_desk / ".harness" / "versions").exists())
            finally:
                svc.stop()


if __name__ == "__main__":
    unittest.main()
