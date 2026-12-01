"""Unit tests for CLI Adapter Unification in Tier 4 Dreaming (flow-cli-dream-bridge)."""

from __future__ import annotations

import os
import stat
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from time import time_ns
from unittest import mock

from sourdough.agent import (
    AdapterRegistry,
    AdapterTurnOutput,
    AgentRunner,
    CodexCliAdapter,
    GeminiCliAdapter,
    LocalDeskHandle,
    ScriptedAdapter,
)
from sourdough.agent.dreamer import _resolve_dream_binding
from sourdough.company import (
    CompanyGateway,
    InMemoryCompanyVault,
    access,
    dreaming,
    events,
    inbox,
    interactions,
    workplace,
)
from sourdough.foundation import desk_fs
from sourdough.foundation.contracts import RuntimeBinding
from sourdough.foundation.storage import initialize_core_schema, open_writer, write_tx


def _write_fake_codex_dream_cli(path: Path) -> Path:
    """Create a deterministic fake CLI executable speaking UdsGatewayBridgeServer JSONL over UDS."""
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

prompt = sys.stdin.read()

def call_bridge(tool, arguments, call_id):
    req = {{"tool": tool, "arguments": arguments, "call_id": call_id}}
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.connect(sock_path)
        s.sendall((json.dumps(req) + "\\n").encode("utf-8"))
        buf = bytearray()
        while not buf.endswith(b"\\n"):
            chunk = s.recv(4096)
            if not chunk:
                break
            buf.extend(chunk)
    return json.loads(buf.decode("utf-8"))

manifest = json.loads(open(manifest_path, encoding="utf-8").read())
tool_names = sorted(t["name"] for t in manifest)
assert tool_names == ["stage__delete", "stage__list", "stage__read", "stage__write"], tool_names

# Verify unauthorized live Desk/Channel tools are denied over the staging bridge!
denied = call_bridge("desk__write", {{"path": "MEMORY.md", "content": "escape"}}, "c-deny-1")
assert denied["ok"] and denied["result"]["ok"] is False and denied["result"]["code"] == "policy_denied", denied

listed = call_bridge("stage__list", {{}}, "c-list-1")
assert listed["ok"] and listed["result"]["ok"], listed
staged_paths = [e["path"] for e in listed["result"]["data"]["entries"]]
assert "memory/topics/priv-only.md" not in staged_paths, staged_paths

read_mem = call_bridge("stage__read", {{"path": "MEMORY.md"}}, "c-read-1")
assert read_mem["ok"] and read_mem["result"]["ok"], read_mem

w_proc = call_bridge(
    "stage__write",
    {{
        "path": "memory/procedures/cli-dream-check.md",
        "content": (
            "# CLI Dream Check\\n\\n"
            "## When to Use\\nWhenever running OAuth CLI Dreaming.\\n\\n"
            "## When NOT to Use\\nNever bypass staging validation.\\n\\n"
            "## Procedure\\n1. Consolidate staged episodes via stage.* MCP tools.\\n"
        ),
    }},
    "c-write-proc",
)
assert w_proc["ok"] and w_proc["result"]["ok"], w_proc

w_mem = call_bridge(
    "stage__write",
    {{
        "path": "MEMORY.md",
        "content": "# Curated Index\\n- Consolidated by codex_cli on " + str(model) + " (2026-12-01).\\n- See [cli-dream-check](memory/procedures/cli-dream-check.md).\\n",
    }},
    "c-write-mem",
)
assert w_mem["ok"] and w_mem["result"]["ok"], w_mem

print(json.dumps({{
    "status": "completed",
    "final_text": f"CLI Dream consolidated via {{model}}",
    "usage": {{"input_tokens": 320, "cached_input_tokens": 80, "output_tokens": 90}},
}}))
"""
    path.write_text(script, encoding="utf-8")
    os.chmod(path, stat.S_IRWXU)
    return path


class CliDreamBridgeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.store_path = self.root / "company.sqlite"
        self.conn = open_writer(self.store_path)
        initialize_core_schema(self.conn)
        self.vault = InMemoryCompanyVault({})  # ZERO API keys!
        self.gateway = CompanyGateway(
            conn=self.conn, store_dir=self.root, vault=self.vault
        )
        with write_tx(self.conn):
            boot = workplace.found_company(
                self.conn,
                company_name="CLI Dream Co",
                store_dir=self.root,
                initial_capital_minor=1_000_000,
                founder_runtime_binding={
                    "provider": "openai_codex",
                    "model": "gpt-6-luna",
                    "adapter": "codex_cli",
                    "profile_id": "default",
                },
            )
        self.cid = str(boot["company"]["principal_id"])
        self.board_id = str(boot["board"]["principal_id"])
        self.founder_id = str(boot["founder"]["principal_id"])
        self.founder_desk = desk_fs.resolve_desk_root(
            self.root, str(boot["founder"]["desk_path"]), principal_id=self.founder_id
        )

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def test_oauth_only_codex_cli_dreams_via_uds_stage_bridge_with_zero_vault_keys(
        self,
    ) -> None:
        """OAuth-only codex_cli employee passes eligibility and runs Dreaming via UdsGatewayBridgeServer stage.* tools."""
        fake_cli = _write_fake_codex_dream_cli(self.root / "fake_codex_dream.py")
        codex_home = self.root / "codex_home"
        codex_home.mkdir(parents=True, exist_ok=True)
        desk_fs.write_private_file(
            self.founder_desk, "MEMORY.md", "# Index\n- Initial baseline.\n"
        )
        # Seed a members-only private note to prove CLI Dream staging excludes it and preserves it on live Desk.
        with write_tx(self.conn):
            priv_ch = interactions.ensure_channel(
                self.conn,
                self.cid,
                kind="project",
                name="priv-cli-dream",
                visibility="members",
                members=(self.board_id, self.founder_id),
                created_by=self.board_id,
            )
        priv_tk = desk_fs.derive_thread_key(
            topic="message:posted",
            resource_ref=f"channel:{priv_ch['channel_id']}",
            payload={},
            run_id="r",
        )
        desk_fs.write_private_file(
            self.founder_desk, "memory/topics/priv-only.md", "# Secret\nTOP_SECRET\n"
        )
        desk_fs.record_file_scope(
            self.founder_desk, "memory/topics/priv-only.md", priv_tk
        )
        for _ in range(dreaming.DREAM_MIN_SHIFTS):
            desk_fs.increment_completed_shifts_since_dream(self.founder_desk)

        # Eligibility with ZERO Vault keys succeeds when codex_cli runtime is ready!
        t0 = time_ns()
        with write_tx(self.conn):
            self.conn.execute(
                "UPDATE timer SET due_at_ns = ? WHERE company_id = ?",
                (t0 + 60_000_000_000, self.cid),
            )
        adapter = CodexCliAdapter(
            executable=str(fake_cli),
            codex_home=codex_home,
            protocol_mode="json_stdio",
            socket_dir=self.root / "uds",
        )
        self.assertTrue(adapter.is_runtime_available(self.founder_desk))

        ok, reason = dreaming.evaluate_dream_eligibility(
            self.conn,
            self.cid,
            self.founder_id,
            self.founder_desk,
            now_ns=t0,
            has_vault_key_fn=lambda _p: False,
            cli_adapter_ready_fn=lambda name, root: name == "codex_cli"
            and adapter.is_runtime_available(root),
        )
        self.assertTrue(ok, reason)

        with write_tx(self.conn):
            enq = dreaming.maybe_enqueue_dream(
                self.conn,
                self.cid,
                store_dir=self.root,
                now_ns=t0,
                has_vault_key_fn=lambda _p: False,
                cli_adapter_ready_fn=lambda name, root: name == "codex_cli"
                and adapter.is_runtime_available(root),
            )
        self.assertEqual(enq, self.founder_id)

        reg = AdapterRegistry()
        reg.register(adapter, name="codex_cli")
        disp = inbox.CompanyDispatcher(
            conn=self.conn,
            company_id=self.cid,
            gateway=self.gateway,
            runner=AgentRunner(registry=reg),
            desk_opener=LocalDeskHandle.open_for_run,
            vault=self.vault,
            store_dir=self.root,
        )
        stepped = disp.step(agent_id=self.founder_id, now_ns=t0 + 1)
        assert stepped is not None
        item, outcome = stepped
        self.assertEqual(item.topic, dreaming.DREAM_TOPIC)
        self.assertEqual(outcome.status, "completed", outcome)
        self.assertEqual(outcome.actual_model, "gpt-6-luna")
        self.assertEqual(outcome.actual_provider, "openai")
        self.assertGreaterEqual(outcome.tool_calls_made, 4)

        # Live Desk reflects consolidated MEMORY.md + procedure AND preserved untouched private note.
        live_mem = (self.founder_desk / "MEMORY.md").read_text(encoding="utf-8")
        self.assertIn("Consolidated by codex_cli on gpt-6-luna", live_mem)
        self.assertTrue(
            (
                self.founder_desk / "memory" / "procedures" / "cli-dream-check.md"
            ).is_file()
        )
        self.assertEqual(
            (self.founder_desk / "memory" / "topics" / "priv-only.md").read_text(
                encoding="utf-8"
            ),
            "# Secret\nTOP_SECRET\n",
        )

    def test_codex_cli_auth_gate_fallback_and_gemini_cli_readiness(self) -> None:
        """Missing OAuth auth or CLI binary skips cleanly or falls back to company_proxy when Vault key exists."""
        for _ in range(dreaming.DREAM_MIN_SHIFTS):
            desk_fs.increment_completed_shifts_since_dream(self.founder_desk)
        t0 = time_ns()
        with write_tx(self.conn):
            self.conn.execute(
                "UPDATE timer SET due_at_ns = ? WHERE company_id = ?",
                (t0 + 60_000_000_000, self.cid),
            )

        # 1. Production codex_cli binary present WITHOUT auth.json -> is_runtime_available() is False!
        empty_home = self.root / "empty_codex_home"
        empty_home.mkdir(parents=True, exist_ok=True)
        prod_adapter = CodexCliAdapter(codex_home=empty_home, protocol_mode="codex_mcp")
        with mock.patch(
            "sourdough.agent.adapters.codex_cli.find_cli_executable",
            return_value="/usr/local/bin/codex",
        ):
            self.assertFalse(prod_adapter.is_runtime_available(self.founder_desk))
            (empty_home / "auth.json").write_text('{"token":"ok"}', encoding="utf-8")
            self.assertTrue(prod_adapter.is_runtime_available(self.founder_desk))

        # 2. Unavailable CLI + zero Vault keys -> cli_runtime_unavailable (zero failed items).
        ok, reason = dreaming.evaluate_dream_eligibility(
            self.conn,
            self.cid,
            self.founder_id,
            self.founder_desk,
            now_ns=t0,
            has_vault_key_fn=lambda _p: False,
            cli_adapter_ready_fn=lambda _name, _root: False,
        )
        self.assertFalse(ok)
        self.assertEqual(reason, "cli_runtime_unavailable")

        # 3. Unavailable CLI + Vault openai key present -> eligible via company_proxy fallback!
        ok_fb, reason_fb = dreaming.evaluate_dream_eligibility(
            self.conn,
            self.cid,
            self.founder_id,
            self.founder_desk,
            now_ns=t0,
            has_vault_key_fn=lambda p: p == "openai",
            cli_adapter_ready_fn=lambda _name, _root: False,
        )
        self.assertTrue(ok_fb, reason_fb)

        # _resolve_dream_binding falls back to company_proxy when CLI adapter is unavailable.
        reg = AdapterRegistry()
        reg.register(
            CodexCliAdapter(
                codex_home=self.root / "no_auth_home", protocol_mode="codex_mcp"
            ),
            name="codex_cli",
        )
        reg.register(
            ScriptedAdapter(
                lambda *_a: AdapterTurnOutput(status="completed", final_text="ok")
            ),
            name="company_proxy",
        )
        binding = RuntimeBinding("openai_codex", "gpt-6-luna", "codex_cli", "default")
        with mock.patch(
            "sourdough.agent.adapters.codex_cli.find_cli_executable",
            return_value=None,
        ):
            resolved_fb = _resolve_dream_binding(
                binding, adapter_registry=reg, desk_root=self.founder_desk
            )
        self.assertEqual(resolved_fb.adapter, "company_proxy")
        self.assertEqual(resolved_fb.model, "gpt-6-luna")

        # 4. Gemini CLI keeps gemini_cli adapter when executable + proxy config are ready, and still requires Vault gemini key!
        g_ready = GeminiCliAdapter(
            executable="/usr/local/bin/gemini",
            proxy_base_url="http://127.0.0.1:45678",
            proxy_auth_token="ephemeral-tok",
        )
        self.assertTrue(g_ready.is_runtime_available(self.founder_desk))
        g_no_proxy = GeminiCliAdapter(executable="/usr/local/bin/gemini")
        self.assertFalse(g_no_proxy.is_runtime_available(self.founder_desk))

        g_reg = AdapterRegistry()
        g_reg.register(g_ready, name="gemini_cli")
        g_resolved = _resolve_dream_binding(
            RuntimeBinding(
                "google_gemini_cli", "gemini-2.5-flash", "gemini_cli", "default"
            ),
            adapter_registry=g_reg,
            desk_root=self.founder_desk,
        )
        self.assertEqual(g_resolved.adapter, "gemini_cli")
        self.assertEqual(g_resolved.model, "gemini-2.5-flash")

        with write_tx(self.conn):
            access.update_runtime_binding(
                self.conn,
                self.cid,
                self.founder_id,
                {
                    "provider": "google_gemini_cli",
                    "model": "gemini-2.5-flash",
                    "adapter": "gemini_cli",
                    "profile_id": "default",
                },
            )
        g_ok_nokey, g_reason_nokey = dreaming.evaluate_dream_eligibility(
            self.conn,
            self.cid,
            self.founder_id,
            self.founder_desk,
            now_ns=t0,
            has_vault_key_fn=lambda _p: False,
            cli_adapter_ready_fn=lambda _name, _root: True,
        )
        self.assertFalse(g_ok_nokey)
        self.assertEqual(g_reason_nokey, "missing_vault_provider_key")

    def test_cli_dream_preempted_when_tier0_work_arrives(self) -> None:
        """Tier 0 work arriving during an active CLI Dream subprocess preempts and discards staging."""
        slow_cli = self.root / "slow_codex_dream.py"
        slow_cli.write_text(
            f"#!{sys.executable}\n"
            "import json, time\n"
            "time.sleep(5.0)\n"
            'print(json.dumps({"status": "completed", "final_text": "too late"}))\n',
            encoding="utf-8",
        )
        os.chmod(slow_cli, stat.S_IRWXU)
        desk_fs.write_private_file(
            self.founder_desk, "MEMORY.md", "# Untouched Baseline\n"
        )
        t0 = time_ns()

        adapter = CodexCliAdapter(
            executable=str(slow_cli),
            codex_home=self.root / "c_home",
            protocol_mode="json_stdio",
            socket_dir=self.root / "uds2",
        )
        reg = AdapterRegistry()
        reg.register(adapter, name="codex_cli")
        disp = inbox.CompanyDispatcher(
            conn=self.conn,
            company_id=self.cid,
            gateway=self.gateway,
            runner=AgentRunner(registry=reg),
            desk_opener=LocalDeskHandle.open_for_run,
            vault=self.vault,
            store_dir=self.root,
        )
        with write_tx(self.conn):
            ev_d = events.publish_event(
                self.conn,
                self.cid,
                topic=dreaming.DREAM_TOPIC,
                producer_domain="core",
                actor_id=self.cid,
                resource_ref=f"desk:{self.founder_id}",
                target_ids=(self.founder_id,),
                correlation_id="c-cli-preempt",
                payload={"agent_id": self.founder_id},
                occurred_at_ns=t0,
            )
            inbox.enqueue_inbox_item(
                self.conn,
                self.cid,
                agent_id=self.founder_id,
                event_id=ev_d["event_id"],
                topic=dreaming.DREAM_TOPIC,
                priority_tier=4,
                resource_ref=f"desk:{self.founder_id}",
                payload={"agent_id": self.founder_id},
                correlation_id="c-cli-preempt",
                now_ns=t0,
            )

        def _inject_tier0() -> None:
            threading.Event().wait(0.25)
            with disp._db_lock, write_tx(self.conn):  # noqa: SLF001
                ev_u = events.publish_event(
                    self.conn,
                    self.cid,
                    topic="message:posted",
                    producer_domain="core",
                    actor_id=self.board_id,
                    resource_ref="company:urgent",
                    target_ids=(self.founder_id,),
                    correlation_id="c-urgent-cli",
                    payload={"body": "stop dream now"},
                    occurred_at_ns=t0 + 100,
                )
                inbox.enqueue_inbox_item(
                    self.conn,
                    self.cid,
                    agent_id=self.founder_id,
                    event_id=ev_u["event_id"],
                    topic="message:posted",
                    priority_tier=0,
                    resource_ref="company:urgent",
                    payload={"body": "stop dream now"},
                    correlation_id="c-urgent-cli",
                    now_ns=t0 + 100,
                )

        injector = threading.Thread(target=_inject_tier0, daemon=True)
        injector.start()
        stepped = disp.step(agent_id=self.founder_id, now_ns=t0 + 1)
        injector.join(timeout=2.0)

        assert stepped is not None
        _item, outcome = stepped
        self.assertEqual(outcome.status, "interrupted")
        self.assertEqual(outcome.error_code, "dream_preempted")
        self.assertEqual(
            (self.founder_desk / "MEMORY.md").read_text(encoding="utf-8"),
            "# Untouched Baseline\n",
        )
        # No lingering staging directories remain after preemption.
        staging_root = self.founder_desk / ".harness" / "dream_staging"
        if staging_root.exists():
            self.assertEqual(list(staging_root.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
