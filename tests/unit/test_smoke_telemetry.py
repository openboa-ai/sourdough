"""Deterministic ($0) unit tests for sourdough.smoke telemetry, adapter selection, and fail-closed checks."""

from __future__ import annotations

import io
import json
import unittest
from contextlib import redirect_stdout
from typing import Any

from sourdough import smoke
from sourdough.agent import AdapterRegistry, CodexCliAdapter, ScriptedAdapter
from sourdough.agent.adapters.protocol import AdapterTurnOutput
from sourdough.company import InMemoryCompanyVault
from sourdough.foundation.contracts import (
    CapabilityCatalog,
    DeskHandle,
    GatewayClient,
    InboxItem,
    RuntimeBinding,
)


def _make_fake_smoke_adapter(
    *,
    adapter_name: str,
    write_memory: bool = True,
    commit_dream: bool = True,
) -> tuple[ScriptedAdapter, list[str]]:
    seen_models: list[str] = []
    shift_counter = {"n": 0}

    def _handler(
        item: InboxItem,
        gateway: GatewayClient,
        _desk: DeskHandle,
        binding: RuntimeBinding,
        _caps: CapabilityCatalog,
    ) -> AdapterTurnOutput:
        seen_models.append(binding.model)
        shift_counter["n"] += 1
        if item.topic == "system:dream_due":
            if not commit_dream:
                return AdapterTurnOutput(
                    status="fatal_error",
                    error_code="simulated_dream_failure",
                )
            r = gateway.call(
                "stage.write",
                {
                    "path": "memory/topics/smoke-summary.md",
                    "content": "# Smoke Summary\nConsolidated SMOKE_ALPHA note.\n",
                    "mode": "replace",
                },
                call_id=f"dream-write-{item.run_id}",
            )
            assert r.ok, r
            return AdapterTurnOutput(
                status="completed",
                final_text="Dream consolidated SMOKE_ALPHA",
                input_tokens=400,
                cached_input_tokens=200,
                output_tokens=100,
                cost_minor=2,
                tool_calls_made=1,
            )

        if shift_counter["n"] == 1:
            if write_memory:
                w = gateway.call(
                    "desk.write",
                    {
                        "path": "MEMORY.md",
                        "content": "# Smoke\nSMOKE_ALPHA verified.\n",
                        "mode": "replace",
                    },
                    call_id=f"w-{item.run_id}",
                )
                assert w.ok, w
                s = gateway.call(
                    "desk.search",
                    {"query": "SMOKE_ALPHA"},
                    call_id=f"s-{item.run_id}",
                )
                assert s.ok, s
            return AdapterTurnOutput(
                status="completed",
                final_text="Wrote SMOKE_ALPHA",
                input_tokens=1000,
                cached_input_tokens=0,
                output_tokens=150,
                cost_minor=1,
                tool_calls_made=2 if write_memory else 0,
            )

        return AdapterTurnOutput(
            status="completed",
            final_text="Confirmed SMOKE_ALPHA from prior turn.",
            input_tokens=1000,
            cached_input_tokens=800,
            output_tokens=80,
            cost_minor=1,
            tool_calls_made=0,
        )

    adapter = ScriptedAdapter(_handler)
    adapter.adapter_name = adapter_name
    return adapter, seen_models


class SmokeTelemetryTests(unittest.TestCase):
    def test_dry_run_works_offline_across_adapters_and_pins_luna(self) -> None:
        empty_vault = InMemoryCompanyVault({})
        res_auto = smoke.run_smoke(
            dry_run=True,
            vault=empty_vault,
            cli_ready_fn=lambda: False,
        )
        self.assertTrue(res_auto["ok"])
        self.assertTrue(res_auto["dry_run"])
        self.assertEqual(res_auto["model"], "gpt-6-luna")
        self.assertEqual(res_auto["adapter"], "company_proxy")
        self.assertEqual(res_auto["cost_minor"], 0)
        self.assertEqual(res_auto["cache_hit_ratio"], 0.0)

        res_codex = smoke.run_smoke(
            adapter="codex_cli",
            dry_run=True,
            vault=empty_vault,
            cli_ready_fn=lambda: False,
        )
        self.assertTrue(res_codex["ok"])
        self.assertEqual(res_codex["adapter"], "codex_cli")
        self.assertEqual(res_codex["provider"], "openai_codex")
        self.assertEqual(res_codex["model"], "gpt-6-luna")
        self.assertIsNone(res_codex["max_turns_enforced"])
        self.assertEqual(res_auto["max_turns_enforced"], smoke.DEFAULT_SMOKE_MAX_TURNS)

    def test_max_turns_rejected_when_codex_cli_selected_or_auto_resolved(self) -> None:
        empty_vault = InMemoryCompanyVault({})
        # Explicit codex_cli with max_turns fails closed.
        r_explicit = smoke.run_smoke(
            adapter="codex_cli",
            max_turns=3,
            dry_run=True,
            vault=empty_vault,
            cli_ready_fn=lambda: True,
        )
        self.assertFalse(r_explicit["ok"])
        self.assertEqual(r_explicit["adapter"], "codex_cli")
        self.assertIn("--max-turns", str(r_explicit["error"]))

        # Auto fallback to codex_cli with max_turns also fails closed rather than silently ignoring it.
        r_auto_cli = smoke.run_smoke(
            adapter="auto",
            max_turns=2,
            dry_run=False,
            vault=empty_vault,
            cli_ready_fn=lambda: True,
        )
        self.assertFalse(r_auto_cli["ok"])
        self.assertEqual(r_auto_cli["adapter"], "codex_cli")
        self.assertIn("--max-turns", str(r_auto_cli["error"]))

        # Explicit company_proxy honors custom max_turns cleanly.
        r_proxy = smoke.run_smoke(
            adapter="company_proxy",
            max_turns=4,
            dry_run=True,
            vault=empty_vault,
            cli_ready_fn=lambda: False,
        )
        self.assertTrue(r_proxy["ok"])
        self.assertEqual(r_proxy["max_turns_enforced"], 4)

    def test_missing_credentials_fail_closed_for_each_adapter_mode(self) -> None:
        empty_vault = InMemoryCompanyVault({})

        r_proxy = smoke.run_smoke(
            adapter="company_proxy",
            provider="openai",
            vault=empty_vault,
            cli_ready_fn=lambda: True,
        )
        self.assertFalse(r_proxy["ok"])
        self.assertEqual(r_proxy["adapter"], "company_proxy")

        r_cli = smoke.run_smoke(
            adapter="codex_cli",
            vault=InMemoryCompanyVault(
                {"keychain:openai_api_key": "test-placeholder-token"}
            ),
            cli_ready_fn=lambda: False,
        )
        self.assertFalse(r_cli["ok"])
        self.assertEqual(r_cli["adapter"], "codex_cli")

        r_auto = smoke.run_smoke(
            adapter="auto",
            vault=empty_vault,
            cli_ready_fn=lambda: False,
        )
        self.assertFalse(r_auto["ok"])

    def test_invalid_bounds_rejected_cleanly(self) -> None:
        for bad_kwargs in (
            {"adapter": "unknown_adapter"},
            {"model": "   "},
            {"max_turns": 0},
            {"max_turns": smoke.MAX_SMOKE_TURNS_CAP + 1},
            {"max_turns": True},
            {"capital_minor": 0},
            {"capital_minor": smoke.MAX_SMOKE_CAPITAL_MINOR_CAP + 1},
        ):
            res = smoke.run_smoke(
                dry_run=True,
                vault=InMemoryCompanyVault({}),
                cli_ready_fn=lambda: False,
                **bad_kwargs,  # type: ignore[arg-type]
            )
            self.assertFalse(res["ok"], f"Expected failure for {bad_kwargs}")
            self.assertIn("error", res)

    def test_codex_cli_and_proxy_full_telemetry_and_fail_closed_verification(
        self,
    ) -> None:
        # 1) Codex CLI OAuth path (zero Vault API key) via auto selection
        cli_adapter, seen_models = _make_fake_smoke_adapter(adapter_name="codex_cli")
        reg = AdapterRegistry()
        reg.register(cli_adapter, name="codex_cli")

        res = smoke.run_smoke(
            adapter="auto",
            model="gpt-6-luna",
            vault=InMemoryCompanyVault({}),
            adapter_registry=reg,
            cli_ready_fn=lambda: True,
        )
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["adapter"], "codex_cli")
        self.assertEqual(res["provider"], "openai_codex")
        self.assertEqual(res["model"], "gpt-6-luna")
        self.assertEqual(seen_models, ["gpt-6-luna", "gpt-6-luna", "gpt-6-luna"])
        self.assertEqual(res["ledger_entries"], 3)
        self.assertEqual(res["input_tokens"], 2400)
        self.assertEqual(res["cached_input_tokens"], 1000)
        self.assertEqual(res["output_tokens"], 330)
        self.assertAlmostEqual(res["cache_hit_ratio"], round(1000 / 2400, 4))
        self.assertEqual(res["cost_minor"], 4)
        self.assertAlmostEqual(res["cost_usd"], 0.04)
        self.assertGreaterEqual(res["memory_fts_matches"], 1)
        self.assertTrue(res["session_exists"])
        self.assertEqual(res["session_turns"], 2)
        self.assertTrue(bool(res["dream_last_version_id"]))
        self.assertTrue(all(res["checks"].values()))

        # 2) Partial state transition failure (agent skipped desk.write) MUST fail closed!
        broken_adapter, _ = _make_fake_smoke_adapter(
            adapter_name="company_proxy", write_memory=False
        )
        reg_broken = AdapterRegistry()
        reg_broken.register(broken_adapter, name="company_proxy")
        res_broken = smoke.run_smoke(
            adapter="company_proxy",
            provider="openai",
            model="gpt-6-luna",
            vault=InMemoryCompanyVault(
                {"keychain:openai_api_key": "test-placeholder-token"}
            ),
            adapter_registry=reg_broken,
            cli_ready_fn=lambda: False,
        )
        self.assertFalse(res_broken["ok"])
        self.assertFalse(res_broken["memory_md_indexed"])
        self.assertFalse(res_broken["checks"]["memory_fts_ok"])
        self.assertTrue(res_broken["checks"]["session_resumed"])
        self.assertTrue(res_broken["checks"]["dream_committed"])

    def test_codex_cli_ndjson_extracts_nested_turn_failed_error(self) -> None:
        lines = [
            json.dumps({"type": "thread.started", "thread_id": "t1"}),
            json.dumps(
                {
                    "type": "turn.failed",
                    "error": {
                        "message": json.dumps(
                            {
                                "type": "error",
                                "status": 400,
                                "error": {
                                    "code": "model_not_found",
                                    "message": "Requested model is not available in this catalog.",
                                },
                            }
                        )
                    },
                }
            ),
        ]
        _in, _cached, _out, _text, _status, ndjson_err = CodexCliAdapter._parse_ndjson(  # noqa: SLF001
            lines
        )
        self.assertEqual(
            ndjson_err,
            "model_not_found: Requested model is not available in this catalog.",
        )

    def test_cli_main_dry_run_emits_valid_json_and_zero_exit(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = smoke.main(
                ["--adapter", "codex_cli", "--model", "gpt-6-luna", "--dry-run"]
            )
        self.assertEqual(rc, 0)
        payload: dict[str, Any] = json.loads(buf.getvalue())
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["adapter"], "codex_cli")
        self.assertEqual(payload["model"], "gpt-6-luna")


if __name__ == "__main__":
    unittest.main()
