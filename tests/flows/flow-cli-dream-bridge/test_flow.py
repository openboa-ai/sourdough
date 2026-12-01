"""Connected end-to-end flow for CLI Adapter Unification in Tier 4 Dreaming (flow-cli-dream-bridge).

Verifies at $0 cost that an OAuth-only codex_cli employee with ZERO Vault API keys completes
idle-time Tier 4 Dream consolidation end-to-end through ResidentCompanyService, UdsGatewayBridgeServer
(stage.* MCP tools only), atomic staging commit, and ledger settlement.
"""

from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from time import time_ns

from sourdough.agent import AdapterRegistry, CodexCliAdapter
from sourdough.company import InMemoryCompanyVault, dreaming
from sourdough.foundation import desk_fs
from sourdough.foundation.storage import write_tx
from sourdough.resident import ResidentCompanyService, found_company_store


def _make_e2e_cli(path: Path) -> Path:
    script = f"""#!{sys.executable}
import json, socket, sys

args = sys.argv[1:]
sock_path = None
manifest_path = None
model = None
i = 0
while i < len(args):
    if args[i] == "--gateway-socket":
        sock_path = args[i + 1]
        i += 2
    elif args[i] == "--gateway-manifest":
        manifest_path = args[i + 1]
        i += 2
    elif args[i] == "--model":
        model = args[i + 1]
        i += 2
    else:
        i += 1
_ = sys.stdin.read()

manifest = json.loads(open(manifest_path, encoding="utf-8").read())
names = sorted(t["name"] for t in manifest)
assert names == ["stage__delete", "stage__list", "stage__read", "stage__write"], names

def call(tool, arguments, cid):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.connect(sock_path)
        s.sendall((json.dumps({{"tool": tool, "arguments": arguments, "call_id": cid}}) + "\\n").encode("utf-8"))
        buf = bytearray()
        while not buf.endswith(b"\\n"):
            chunk = s.recv(4096)
            if not chunk:
                break
            buf.extend(chunk)
    return json.loads(buf.decode("utf-8"))

res = call(
    "stage__write",
    {{
        "path": "MEMORY.md",
        "content": "# Resident CLI Dream Index\\n- Updated via OAuth CLI bridge on " + str(model) + ".\\n",
    }},
    "c-e2e-mem",
)
assert res["ok"] and res["result"]["ok"], res
print(json.dumps({{
    "status": "completed",
    "final_text": "Resident CLI Dream completed",
    "usage": {{"input_tokens": 250, "cached_input_tokens": 50, "output_tokens": 60}},
}}))
"""
    path.write_text(script, encoding="utf-8")
    os.chmod(path, stat.S_IRWXU)
    return path


class ConnectedFlow(unittest.TestCase):
    def test_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store_path = root / "company.sqlite"
            founded = found_company_store(
                store_path=store_path,
                company_name="CLI Dream Resident Co",
                founder_runtime_binding={
                    "provider": "openai_codex",
                    "model": "gpt-6-luna",
                    "adapter": "codex_cli",
                    "profile_id": "default",
                },
                initial_capital_minor=5_000_000,
                timer_interval_seconds=3600,
                lease_dir=root / "leases",
            )
            cid = str(founded["company"]["principal_id"])
            founder_id = str(founded["founder"]["principal_id"])
            founder_desk = desk_fs.resolve_desk_root(
                root, str(founded["founder"]["desk_path"]), principal_id=founder_id
            )
            desk_fs.write_private_file(
                founder_desk, "MEMORY.md", "# Initial Index\n- Before CLI Dream.\n"
            )
            for _ in range(dreaming.DREAM_MIN_SHIFTS):
                desk_fs.increment_completed_shifts_since_dream(founder_desk)

            cli_bin = _make_e2e_cli(root / "e2e_codex_cli.py")
            reg = AdapterRegistry()
            reg.register(
                CodexCliAdapter(
                    executable=str(cli_bin),
                    codex_home=root / "codex_home",
                    protocol_mode="json_stdio",
                    socket_dir=root / "uds",
                ),
                name="codex_cli",
            )
            # Empty vault: ZERO API keys configured!
            svc = ResidentCompanyService(
                store_path=store_path,
                company_id=cid,
                vault=InMemoryCompanyVault({}),
                adapter_registry=reg,
                lease_dir=root / "leases",
                socket_dir=root / "cp_uds",
                start_control_plane=False,
                start_llm_proxy=False,
            )
            svc.start(run_background_loop=False)
            try:
                t0 = time_ns()
                with svc._lock, write_tx(svc.conn):  # noqa: SLF001
                    # Defer bootstrap timer so company is genuinely idle.
                    svc.conn.execute(
                        "UPDATE timer SET due_at_ns = ? WHERE company_id = ?",
                        (t0 + 3_600_000_000_000, cid),
                    )
                tick = svc.tick_once(now_ns=t0)
                self.assertEqual(tick["enqueued"], 1)
                self.assertEqual(tick["executed"], 1)

                snap = svc.health_snapshot()
                self.assertIsNone(snap["last_dream_skip_reason"])

                live_mem = (founder_desk / "MEMORY.md").read_text(encoding="utf-8")
                self.assertIn("Updated via OAuth CLI bridge on gpt-6-luna", live_mem)

                state = desk_fs.read_dream_state(founder_desk)
                self.assertEqual(int(state["completed_shifts_since_dream"]), 0)
                self.assertTrue(state.get("last_version_id"))

                jrow = svc.conn.execute(
                    """SELECT metadata_json FROM journal
                        WHERE company_id = ? AND account = 'expense:inference_compute'
                        ORDER BY posted_at_ns DESC LIMIT 1""",
                    (cid,),
                ).fetchone()
                assert jrow is not None
                meta = json.loads(str(jrow["metadata_json"]))
                self.assertEqual(meta["model"], "gpt-6-luna")
                self.assertEqual(meta["provider"], "openai")
            finally:
                svc.stop()


if __name__ == "__main__":
    unittest.main()
