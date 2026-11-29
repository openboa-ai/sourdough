"""Unit tests for R1-R5: skill-read IFC precision, isolated CLI runtimes, model-tier pricing, and runtime binding command."""

from __future__ import annotations

import json
import os
import stat
import sys
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time_ns
from unittest.mock import patch

from sourdough.agent_runtime import (
    PROVIDER_ANTHROPIC,
    PROVIDER_CODEX_CLI,
    PROVIDER_GEMINI,
    PROVIDER_GEMINI_CLI,
    PROVIDER_OPENAI,
    AgentProfileBinding,
    GeminiCliAdapter,
    HostRuntimeManager,
    KEYCHAIN_HANDLES,
    OuterToolBroker,
    ShiftRequest,
    TokenUsage,
    ToolSpec,
    build_default_adapter_registry,
    compute_usage_cost_minor_units,
    hydrate_shift_context,
    resolve_model_pricing,
)
from sourdough.agent_runtime.codex_cli import _resolve_codex_home
from sourdough.agent_runtime.gemini_cli import _resolve_gemini_home
from sourdough.agent_runtime.host_config import parse_semver_tuple
from sourdough.company.founding import FoundingTerms, found
from sourdough.company.governance import (
    BOARD_CONTROL_ROLE,
    BOARD_VIEWER_ROLE,
    BoardControlForbidden,
    BoardControlRefused,
    bind_board_principal,
    execute_update_agent_runtime_binding,
)
from sourdough.runtime.shift import (
    ProvenanceIndex,
    ShiftFlowGuard,
    is_non_private_skill_read_output,
)
from sourdough.security.vault import InMemorySecretVault
from sourdough.storage.db import open_reader, read_tx
from sourdough.storage.lease import hold_company_writer
from sourdough.work.claims import DutyRefused


class SkillIfcPrecisionTests(unittest.TestCase):
    def test_non_private_skill_reads_do_not_taint_external_write_sinks(self) -> None:
        with TemporaryDirectory(prefix="sd-ifc-") as tmp:
            store = Path(tmp) / "c.sqlite"
            receipt = found(
                store,
                FoundingTerms("ifc-skill-1", "charter-v1", "manage-company", "prof-1"),
            )
            specs = [
                ToolSpec("skill_list_active", "List active skills", {}),
                ToolSpec("skill_read", "Read active skill", {}),
                ToolSpec(
                    "submit_company_paper_order",
                    "Submit paper order",
                    {},
                    flow_class="external_write_sink",
                ),
                ToolSpec("desk_read_draft", "Read private draft", {}),
            ]

            specs_by_name = {s.name: s for s in specs}

            def _make_guard(wid: str) -> ShiftFlowGuard:
                return ShiftFlowGuard(
                    agent_id=receipt.founder_id,
                    provenance=ProvenanceIndex(
                        store=store,
                        company_id=receipt.company_id,
                        agent_id=receipt.founder_id,
                        work_item_id=wid,
                    ),
                    specs_by_name=specs_by_name,
                    public_offloaded_paths=set(),
                )

            # 1. Empty skill_list_active must NOT block submit_company_paper_order
            guard_empty = _make_guard("wi-1")
            guard_empty.record_after_call(
                "skill_list_active",
                {},
                {"ok": True, "active_snapshot_id": None, "skills": []},
            )
            self.assertFalse(guard_empty.read_private_desk)
            guard_empty.check_before_call("submit_company_paper_order", {})

            # 2. Company-scoped skill_list_active and skill_read must NOT block orders
            guard_co = _make_guard("wi-2")
            guard_co.record_after_call(
                "skill_list_active",
                {},
                {
                    "ok": True,
                    "skills": [{"method_id": "m-co", "audience_scope": "company"}],
                },
            )
            guard_co.record_after_call(
                "skill_read",
                {"method_id": "m-co"},
                {"ok": True, "method_id": "m-co", "audience_scope": "company"},
            )
            self.assertFalse(guard_co.read_private_desk)
            guard_co.check_before_call("submit_company_paper_order", {})

            # 3. Private one_agent skill_list_active MUST taint and block orders fail-closed
            guard_priv = _make_guard("wi-3")
            guard_priv.record_after_call(
                "skill_list_active",
                {},
                {
                    "ok": True,
                    "skills": [{"method_id": "m-priv", "audience_scope": "one_agent"}],
                },
            )
            self.assertTrue(guard_priv.read_private_desk)
            with self.assertRaises(DutyRefused):
                guard_priv.check_before_call("submit_company_paper_order", {})

            # 4. Private one_agent skill_read MUST taint and block orders fail-closed
            guard_priv_read = _make_guard("wi-4")
            guard_priv_read.record_after_call(
                "skill_read",
                {"method_id": "m-priv"},
                {"ok": True, "method_id": "m-priv", "audience_scope": "one_agent"},
            )
            self.assertTrue(guard_priv_read.read_private_desk)
            with self.assertRaises(DutyRefused):
                guard_priv_read.check_before_call("submit_company_paper_order", {})

            self.assertFalse(is_non_private_skill_read_output("desk_read_draft", {}))


class ModelTierCostAccountingTests(unittest.TestCase):
    def test_luna_cached_and_flagship_pricing(self) -> None:
        luna = resolve_model_pricing(PROVIDER_CODEX_CLI, model="gpt-6-luna")
        self.assertEqual(luna.input_micro_per_1k, 100)
        self.assertEqual(luna.effective_cached_input_micro_per_1k, 10)
        self.assertEqual(luna.output_micro_per_1k, 500)

        # Real Run-1 token counts: 54,232 input (44,544 cached) + 237 output -> $0.01 (1 minor unit)
        usage = TokenUsage(
            input_tokens=54_232, output_tokens=237, cached_input_tokens=44_544
        )
        self.assertEqual(compute_usage_cost_minor_units(usage, luna), 1)

        sol = resolve_model_pricing(PROVIDER_CODEX_CLI, model="gpt-6.2-sol")
        self.assertEqual(sol.input_micro_per_1k, 2_000)
        self.assertEqual(sol.effective_cached_input_micro_per_1k, 200)
        self.assertEqual(compute_usage_cost_minor_units(usage, sol), 4)

        g_flash = resolve_model_pricing(PROVIDER_GEMINI_CLI, model="gemini-2.5-flash")
        self.assertEqual(g_flash.input_micro_per_1k, 150)

        sonnet = resolve_model_pricing(PROVIDER_ANTHROPIC, model="claude-4-5-sonnet")
        self.assertEqual(sonnet.input_micro_per_1k, 3_000)

        # Unknown model name falls back cleanly to provider default
        fallback = resolve_model_pricing(PROVIDER_OPENAI, model="custom-eval-model")
        self.assertEqual(fallback.input_micro_per_1k, 2_500)


class IsolatedRuntimeAndHostManagerTests(unittest.TestCase):
    def test_cli_homes_never_fallback_to_host_personal_dotfiles(self) -> None:
        with TemporaryDirectory(prefix="sd-iso-") as tmp:
            app_sup = Path(tmp) / "AppSupport"
            clean_env = {
                k: v
                for k, v in os.environ.items()
                if k
                not in ("CODEX_HOME", "SOURDOUGH_CODEX_HOME", "SOURDOUGH_GEMINI_HOME")
            }
            clean_env["SOURDOUGH_APP_SUPPORT"] = str(app_sup)
            with patch.dict(os.environ, clean_env, clear=True):
                codex_dir = _resolve_codex_home(None)
                gemini_dir = _resolve_gemini_home(None)
            self.assertEqual(codex_dir, app_sup / "Codex")
            self.assertEqual(gemini_dir, app_sup / "Gemini")
            self.assertNotEqual(codex_dir, Path.home() / ".codex")
            self.assertNotEqual(gemini_dir, Path.home() / ".gemini")

    def test_gemini_cli_adapter_shim_isolation_and_registry(self) -> None:
        reg = build_default_adapter_registry()
        self.assertIn(PROVIDER_GEMINI_CLI, reg.registered_providers())

        with TemporaryDirectory(prefix="sd-gcli-t-") as tmp:
            root = Path(tmp)
            iso_home = root / "isolated-gemini"
            shim = root / "fake_gemini.py"
            shim.write_text(
                "import json, os, sys\n"
                "req = json.loads(sys.stdin.read())\n"
                "assert os.environ['HOME'] == os.environ['GEMINI_CLI_HOME']\n"
                "print(json.dumps({'type': 'message', 'role': 'assistant', 'content': 'Gemini isolated ok'}))\n"
                "print(json.dumps({'type': 'result', 'usage': {'input_tokens': 1000, 'cached_input_tokens': 800, 'output_tokens': 50}}))\n",
                encoding="utf-8",
            )
            adapter = GeminiCliAdapter(
                executable=(sys.executable, str(shim)),
                protocol_mode="shim",
                gemini_home=iso_home,
            )
            profile = AgentProfileBinding(
                provider=PROVIDER_GEMINI_CLI,
                model="gemini-2.5-flash",
                revision="2026-11",
                sandbox_backend="gemini-isolated-home",
            )
            ctx = hydrate_shift_context(
                company_id="co-1",
                agent_id="ag-1",
                run_id="run-1",
                fencing_token=1,
                grant_scope="assessment",
                mandate_summary="Test isolated Gemini CLI",
            )
            req = ShiftRequest(
                company_id="co-1",
                agent_id="ag-1",
                run_id="run-1",
                turn_id="turn-1",
                fencing_token=1,
                instruction="Reply briefly.",
                context=ctx,
                tools=(),
                budget_ceiling_minor_units=100,
            )
            broker = OuterToolBroker(
                company_id="co-1",
                agent_id="ag-1",
                run_id="run-1",
                fencing_token=1,
                handlers={},
            )
            res = adapter.run_shift(profile, req, broker)
            self.assertEqual(res.provider, PROVIDER_GEMINI_CLI)
            self.assertEqual(res.output_text, "Gemini isolated ok")
            self.assertEqual(res.usage.input_tokens, 1000)
            self.assertEqual(res.usage.cached_input_tokens, 800)
            self.assertEqual(res.usage.output_tokens, 50)

    def test_host_runtime_manager_secret_vault_and_fresh_cli_login_logout(self) -> None:
        with TemporaryDirectory(prefix="sd-hrm-") as tmp:
            root = Path(tmp)
            cfg_dir = root / "runtime"
            codex_home = root / "Codex"
            gemini_home = root / "Gemini"
            vault = InMemorySecretVault()

            fake_codex = root / "fake-codex"
            fake_codex.write_text(
                f"#!{sys.executable}\n"
                "import json, os, sys\n"
                "from pathlib import Path\n"
                "args = sys.argv[1:]\n"
                "if '--version' in args:\n"
                "    print('codex-cli 0.171.0')\n"
                "    raise SystemExit(0)\n"
                "home = Path(os.environ['CODEX_HOME'])\n"
                "if 'login' in args:\n"
                "    print('Open https://auth.openai.com/codex/device and enter code ABCD-1234', flush=True)\n"
                "    (home / 'auth.json').write_text(json.dumps({'auth_mode': 'chatgpt', 'tokens': {'access_token': 'tok'}}), encoding='utf-8')\n"
                "    raise SystemExit(0)\n"
                "if 'logout' in args:\n"
                "    p = home / 'auth.json'\n"
                "    if p.exists(): p.unlink()\n"
                "    raise SystemExit(0)\n",
                encoding="utf-8",
            )
            fake_codex.chmod(stat.S_IRWXU)

            mgr = HostRuntimeManager(
                config_dir=cfg_dir,
                codex_home=codex_home,
                gemini_home=gemini_home,
                secret_vault=vault,
            )
            try:
                snap0 = mgr.update_provider(
                    PROVIDER_CODEX_CLI,
                    executable_path=str(fake_codex),
                    default_model="gpt-6-luna",
                )
                c0 = next(
                    p for p in snap0["providers"] if p["provider"] == PROVIDER_CODEX_CLI
                )
                self.assertEqual(c0["auth_state"], "signed_out")
                self.assertEqual(c0["detected_version"], "codex-cli 0.171.0")
                self.assertEqual(c0["isolated_home"], str(codex_home))

                # Fresh login writes auth.json ONLY inside isolated codex_home
                snap_in = mgr.start_cli_login(PROVIDER_CODEX_CLI)
                c_in = next(
                    p
                    for p in snap_in["providers"]
                    if p["provider"] == PROVIDER_CODEX_CLI
                )
                self.assertEqual(c_in["auth_state"], "signed_in")
                self.assertTrue((codex_home / "auth.json").is_file())

                # Logout clears isolated auth.json
                snap_out = mgr.logout_cli(PROVIDER_CODEX_CLI)
                c_out = next(
                    p
                    for p in snap_out["providers"]
                    if p["provider"] == PROVIDER_CODEX_CLI
                )
                self.assertEqual(c_out["auth_state"], "signed_out")
                self.assertFalse((codex_home / "auth.json").exists())

                # API key stored strictly in vault, never in providers.json or GET response
                raw_secret = "sk-test-secret-value-9876543210"
                snap_key = mgr.update_provider(
                    PROVIDER_OPENAI,
                    api_key=raw_secret,
                    default_model="gpt-6-luna",
                )
                self.assertNotIn(raw_secret, json.dumps(snap_key))
                disk_text = (cfg_dir / "providers.json").read_text(encoding="utf-8")
                self.assertNotIn(raw_secret, disk_text)
                self.assertTrue(vault.has_secret(KEYCHAIN_HANDLES[PROVIDER_OPENAI]))
                o_item = next(
                    p for p in snap_key["providers"] if p["provider"] == PROVIDER_OPENAI
                )
                self.assertEqual(o_item["auth_state"], "configured")
                self.assertEqual(o_item["key_hint"], "••••3210")

                snap_del = mgr.delete_provider_secret(PROVIDER_OPENAI)
                self.assertFalse(vault.has_secret(KEYCHAIN_HANDLES[PROVIDER_OPENAI]))
                o_del = next(
                    p for p in snap_del["providers"] if p["provider"] == PROVIDER_OPENAI
                )
                self.assertEqual(o_del["auth_state"], "unconfigured")
            finally:
                mgr.close()

        self.assertGreater(
            parse_semver_tuple("codex-cli 0.171.0-alpha.13.2"),
            parse_semver_tuple("codex-cli 0.144.5"),
        )


class UpdateAgentRuntimeBindingCommandTests(unittest.TestCase):
    def test_rebind_command_enforces_rbac_opaque_handles_and_atomicity(self) -> None:
        with TemporaryDirectory(prefix="sd-rebind-") as tmp:
            root = Path(tmp)
            store = root / "c.sqlite"
            leases = root / "leases"
            leases.mkdir(mode=0o700)
            receipt = found(
                store,
                FoundingTerms("rebind-1", "charter-v1", "manage-company", "prof-init"),
            )
            with hold_company_writer(
                store, receipt.company_id, lease_directory=leases
            ) as writer:
                bind_board_principal(
                    writer, principal_id="board-owner", role_name=BOARD_CONTROL_ROLE
                )
                bind_board_principal(
                    writer, principal_id="board-view", role_name=BOARD_VIEWER_ROLE
                )
                auth = None

                # board_viewer fails closed
                with self.assertRaises(BoardControlForbidden):
                    execute_update_agent_runtime_binding(
                        writer,
                        command_id="cmd-viewer-1",
                        charter_revision="charter-v1",
                        agent_id=receipt.founder_id,
                        provider=PROVIDER_CODEX_CLI,
                        model="gpt-6-luna",
                        authorize=auth,
                        principal_hint="board-view",
                    )

                # Raw API key refused fail-closed
                with self.assertRaises(BoardControlRefused):
                    execute_update_agent_runtime_binding(
                        writer,
                        command_id="cmd-raw-secret",
                        charter_revision="charter-v1",
                        agent_id=receipt.founder_id,
                        provider=PROVIDER_OPENAI,
                        model="gpt-6-luna",
                        credential_handle_ref="sk-raw-not-allowed",
                        authorize=auth,
                        principal_hint="board-owner",
                    )

                # Valid opaque handle rebinds agent + agent_runtime_binding atomically
                out = execute_update_agent_runtime_binding(
                    writer,
                    command_id="cmd-rebind-ok",
                    charter_revision="charter-v1",
                    agent_id=receipt.founder_id,
                    provider=PROVIDER_GEMINI,
                    model="gemini-2.5-flash",
                    credential_handle_ref=KEYCHAIN_HANDLES[PROVIDER_GEMINI],
                    authorize=auth,
                    principal_hint="board-owner",
                    now_ns=time_ns(),
                )
                self.assertEqual(out.state, "applied")
                new_profile_id = out.result["profile_id"]

                # Replay is idempotent
                replay = execute_update_agent_runtime_binding(
                    writer,
                    command_id="cmd-rebind-ok",
                    charter_revision="charter-v1",
                    agent_id=receipt.founder_id,
                    provider=PROVIDER_GEMINI,
                    model="gemini-2.5-flash",
                    credential_handle_ref=KEYCHAIN_HANDLES[PROVIDER_GEMINI],
                    authorize=auth,
                    principal_hint="board-owner",
                )
                self.assertEqual(replay.result["profile_id"], new_profile_id)

            with closing(open_reader(store)) as db, read_tx(db):
                ag_prof = db.execute(
                    "SELECT execution_profile FROM agent WHERE id = ?",
                    (receipt.founder_id,),
                ).fetchone()[0]
                bind_row = db.execute(
                    "SELECT provider, model, credential_handle_ref, profile_id FROM agent_runtime_binding WHERE agent_id = ?",
                    (receipt.founder_id,),
                ).fetchone()
            self.assertEqual(ag_prof, new_profile_id)
            self.assertEqual(
                bind_row,
                (
                    PROVIDER_GEMINI,
                    "gemini-2.5-flash",
                    KEYCHAIN_HANDLES[PROVIDER_GEMINI],
                    new_profile_id,
                ),
            )


if __name__ == "__main__":
    unittest.main()
