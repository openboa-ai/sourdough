"""Connected E2E flow: offline ($0) gpt-6-luna smoke & telemetry pipeline verification."""

from __future__ import annotations

import unittest

from sourdough import smoke
from sourdough.agent import AdapterRegistry, ScriptedAdapter
from sourdough.agent.adapters.protocol import AdapterTurnOutput
from sourdough.company import InMemoryCompanyVault
from sourdough.foundation.contracts import (
    CapabilityCatalog,
    DeskHandle,
    GatewayClient,
    InboxItem,
    RuntimeBinding,
)


class ConnectedFlow(unittest.TestCase):
    def test_end_to_end(self) -> None:
        shift_topics: list[str] = []
        observed_models: list[str] = []

        def _handler(
            item: InboxItem,
            gateway: GatewayClient,
            _desk: DeskHandle,
            binding: RuntimeBinding,
            _caps: CapabilityCatalog,
        ) -> AdapterTurnOutput:
            shift_topics.append(item.topic)
            observed_models.append(binding.model)
            if item.topic == "system:dream_due":
                wr = gateway.call(
                    "stage.write",
                    {
                        "path": "memory/topics/e2e-smoke.md",
                        "content": "# E2E Dream\nSMOKE_ALPHA consolidated cleanly.\n",
                        "mode": "replace",
                    },
                    call_id=f"e2e-dream-{item.run_id}",
                )
                assert wr.ok, wr
                return AdapterTurnOutput(
                    status="completed",
                    final_text="Consolidated SMOKE_ALPHA in Tier 4 Dream",
                    input_tokens=500,
                    cached_input_tokens=250,
                    output_tokens=120,
                    cost_minor=2,
                    tool_calls_made=1,
                )

            if len(shift_topics) == 1:
                w = gateway.call(
                    "desk.write",
                    {
                        "path": "MEMORY.md",
                        "content": "# Smoke Note\nSMOKE_ALPHA persisted in shift 1.\n",
                        "mode": "replace",
                    },
                    call_id=f"e2e-write-{item.run_id}",
                )
                assert w.ok, w
                s = gateway.call(
                    "desk.search",
                    {"query": "SMOKE_ALPHA"},
                    call_id=f"e2e-search-{item.run_id}",
                )
                assert s.ok, s
                assert len(s.data.get("matches", [])) >= 1, s.data
                return AdapterTurnOutput(
                    status="completed",
                    final_text="Stored and verified SMOKE_ALPHA",
                    input_tokens=1200,
                    cached_input_tokens=0,
                    output_tokens=200,
                    cost_minor=1,
                    tool_calls_made=2,
                )

            return AdapterTurnOutput(
                status="completed",
                final_text="Confirmed SMOKE_ALPHA on resumed channel thread",
                input_tokens=1200,
                cached_input_tokens=900,
                output_tokens=100,
                cost_minor=1,
                tool_calls_made=0,
            )

        adapter = ScriptedAdapter(_handler)
        adapter.adapter_name = "codex_cli"
        reg = AdapterRegistry()
        reg.register(adapter, name="codex_cli")

        result = smoke.run_smoke(
            adapter="codex_cli",
            model="gpt-6-luna",
            vault=InMemoryCompanyVault({}),
            adapter_registry=reg,
            cli_ready_fn=lambda: True,
        )

        self.assertTrue(result["ok"], result)
        self.assertEqual(result["adapter"], "codex_cli")
        self.assertEqual(result["provider"], "openai_codex")
        self.assertEqual(result["model"], "gpt-6-luna")
        self.assertEqual(
            shift_topics, ["message:posted", "message:posted", "system:dream_due"]
        )
        self.assertEqual(observed_models, ["gpt-6-luna", "gpt-6-luna", "gpt-6-luna"])
        self.assertEqual(result["ledger_entries"], 3)
        self.assertEqual(result["input_tokens"], 2900)
        self.assertEqual(result["cached_input_tokens"], 1150)
        self.assertEqual(result["output_tokens"], 420)
        self.assertAlmostEqual(result["cache_hit_ratio"], round(1150 / 2900, 4))
        self.assertEqual(result["cost_minor"], 4)
        self.assertAlmostEqual(result["cost_usd"], 0.04)
        self.assertEqual(result["session_turns"], 2)
        self.assertGreaterEqual(result["memory_fts_matches"], 1)
        self.assertTrue(bool(result["dream_last_version_id"]))
        self.assertTrue(all(result["checks"].values()))


if __name__ == "__main__":
    unittest.main()
