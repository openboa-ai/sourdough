"""Connected Flow E2E test for isolated runtime providers, Settings control plane, skill-read IFC precision, and Luna-tier GL settlement."""

from __future__ import annotations

import json
import unittest
import urllib.error
import urllib.request
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time_ns
from typing import Any

from sourdough.agent_runtime import (
    KEYCHAIN_HANDLES,
    PROVIDER_OPENAI,
    AdapterManifest,
    AgentAdapterRegistry,
    AgentProfileBinding,
    AgentRuntimeAdapter,
    HostRuntimeManager,
    OuterToolBroker,
    ShiftRequest,
    ShiftResult,
    TokenUsage,
)
from sourdough.company.founding import FoundingTerms, found
from sourdough.company.governance import (
    BOARD_CONTROL_ROLE,
    BOARD_VIEWER_ROLE,
    RUNTIME_BINDING_COMMAND,
    UPDATE_AGENT_RUNTIME_BINDING,
    bind_board_principal,
)
from sourdough.ipc import ClientWebBridge, CompanyDaemon
from sourdough.runtime import (
    CompanyRuntime,
    build_production_duty_registry,
    build_store_profile_lookup,
    create_work_item,
)
from sourdough.security.vault import InMemorySecretVault
from sourdough.storage.db import open_reader, open_writer, read_tx, write_tx
from sourdough.storage.lease import hold_company_writer
from sourdough.storage.schema import enable_domain_v1
from sourdough.trading import DUTY_QUANT_PAPER_DECISION, TradingDomainPlugin
from sourdough.trading.accounts import open_company_paper_book
from sourdough.trading.quotes import MarketQuote, StaticQuoteProvider


def _http_json(
    url: str,
    token: str,
    *,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    idempotency_key: str | None = None,
) -> tuple[int, dict[str, Any]]:
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    body: bytes | None = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        body = json.dumps(payload).encode("utf-8")
    if idempotency_key is not None:
        headers["Idempotency-Key"] = idempotency_key
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        with err:
            return err.code, json.loads(err.read().decode("utf-8"))


class ConnectedFlow(unittest.TestCase):
    """End-to-end verification of Settings host runtime control plane, agent rebinding, and skill_list_active -> paper order."""

    def test_end_to_end(self) -> None:
        with TemporaryDirectory(prefix="sd-rp-") as tmp:
            root = Path(tmp)
            store = root / "c.sqlite"
            leases = root / "l"
            sock_dir = root / "s"
            static_dir = root / "d"
            leases.mkdir(mode=0o700)
            sock_dir.mkdir(mode=0o700)
            static_dir.mkdir()
            (static_dir / "index.html").write_text(
                "<!doctype html><html><body>Sourdough</body></html>",
                encoding="utf-8",
            )

            receipt = found(
                store,
                FoundingTerms("flow-rp-1", "charter-v1", "manage-company", "prof-0"),
            )
            cid = receipt.company_id
            fid = receipt.founder_id
            now = time_ns()
            with hold_company_writer(store, cid, lease_directory=leases) as writer:
                bind_board_principal(
                    writer, principal_id="board-owner", role_name=BOARD_CONTROL_ROLE
                )
                bind_board_principal(
                    writer, principal_id="board-viewer", role_name=BOARD_VIEWER_ROLE
                )
                with closing(open_writer(store, lease=writer)) as db, write_tx(db):
                    enable_domain_v1(
                        db, "trading", company_id=cid, actor_id="board-owner"
                    )
                paper_book = open_company_paper_book(
                    writer,
                    account_id="paper-flow-rp",
                    book_name="Main Paper Book",
                    starting_minor_units=10_000_000,
                    exposure_limit_minor_units=5_000_000,
                    now_ns=now,
                )

            vault = InMemorySecretVault()
            runtime_mgr = HostRuntimeManager(
                config_dir=root / "runtime",
                codex_home=root / "Codex",
                gemini_home=root / "Gemini",
                secret_vault=vault,
            )

            # 1. Exercise ClientWebBridge /api/host-runtime/providers & update_agent_runtime_binding
            with CompanyDaemon(
                store, cid, socket_dir=sock_dir, lease_directory=leases
            ) as daemon:
                # Viewer bridge must fail closed on host runtime mutations
                with ClientWebBridge(
                    daemon.socket_path,
                    static_dir=static_dir,
                    pending_dir=root / "pend-v",
                    runtime_manager=runtime_mgr,
                    principal="board-viewer",
                ) as viewer_bridge:
                    st_v, _ = _http_json(
                        f"{viewer_bridge.info.url}api/host-runtime/providers/openai",
                        viewer_bridge.info.session_token,
                        method="PUT",
                        payload={"api_key": "sk-viewer-should-fail"},
                    )
                    self.assertEqual(st_v, 403)

                with ClientWebBridge(
                    daemon.socket_path,
                    static_dir=static_dir,
                    pending_dir=root / "pend-o",
                    runtime_manager=runtime_mgr,
                    principal="board-owner",
                ) as owner_bridge:
                    base = owner_bridge.info.url
                    tok = owner_bridge.info.session_token

                    st_get, snap = _http_json(f"{base}api/host-runtime/providers", tok)
                    self.assertEqual(st_get, 200)
                    self.assertEqual(
                        snap["isolation_policy"], "sourdough_only_fresh_auth"
                    )
                    self.assertEqual(len(snap["providers"]), 5)

                    raw_key = "sk-live-flow-secret-9988"
                    st_put, snap2 = _http_json(
                        f"{base}api/host-runtime/providers/openai",
                        tok,
                        method="PUT",
                        payload={"api_key": raw_key, "default_model": "gpt-6-luna"},
                    )
                    self.assertEqual(st_put, 200)
                    self.assertNotIn(raw_key, json.dumps(snap2))
                    self.assertTrue(vault.has_secret(KEYCHAIN_HANDLES[PROVIDER_OPENAI]))

                    # Rebind Founder agent via update_agent_runtime_binding Board command
                    st_cmd, cmd_res = _http_json(
                        f"{base}api/v1/commands",
                        tok,
                        method="POST",
                        payload={
                            "company_id": cid,
                            "command_type": UPDATE_AGENT_RUNTIME_BINDING,
                            "contract_version": RUNTIME_BINDING_COMMAND,
                            "preconditions": {
                                "charter_revision": "charter-v1",
                                "agent_id": fid,
                            },
                            "payload": {
                                "provider": PROVIDER_OPENAI,
                                "model": "gpt-6-luna",
                                "revision": "2026-11",
                                "sandbox_backend": "https-broker",
                                "credential_handle_ref": KEYCHAIN_HANDLES[
                                    PROVIDER_OPENAI
                                ],
                            },
                        },
                        idempotency_key="flow-rebind-founder-1",
                    )
                    self.assertEqual(st_cmd, 200)
                    self.assertEqual(cmd_res["state"], "applied")

                    st_ag, ag_graph = _http_json(
                        f"{base}api/v1/projections/agents-graph", tok
                    )
                    self.assertEqual(st_ag, 200)
                    founder_node = next(
                        n for n in ag_graph["nodes"] if n["agent_id"] == fid
                    )
                    self.assertEqual(
                        founder_node["runtime_binding"],
                        {"provider": PROVIDER_OPENAI, "model": "gpt-6-luna"},
                    )

            # 2. Prove skill_list_active (empty) -> read_market_quote -> submit_company_paper_order succeeds
            #    and settles accurate Luna-tier cached compute cost (1 minor unit) to General Ledger!
            class _SkillThenPaperOrderAdapter(AgentRuntimeAdapter):
                @property
                def manifest(self) -> AdapterManifest:
                    return AdapterManifest(
                        PROVIDER_OPENAI, "v1", "https_json", True, True, False
                    )

                def run_shift(
                    self,
                    profile: AgentProfileBinding,
                    request: ShiftRequest,
                    broker: OuterToolBroker,
                ) -> ShiftResult:
                    # Verify vault resolves stored API key cleanly
                    assert profile.credential_handle_ref is not None
                    secret = vault.resolve_secret(profile.credential_handle_ref)
                    assert secret.value == "sk-live-flow-secret-9988"

                    skills = broker.invoke("c1", "skill_list_active", {})
                    assert skills.get("ok") is True and skills.get("skills") == []
                    quote = broker.invoke(
                        "c2", "read_market_quote", {"instrument_id": "ETH-USDT"}
                    )
                    assert quote["price_minor_units"] == 165_000
                    order = broker.invoke(
                        "c3",
                        "submit_company_paper_order",
                        {
                            "binding_id": paper_book.binding_id,
                            "action_id": "flow-eth-buy-1",
                            "instrument_id": "ETH-USDT",
                            "side": "buy",
                            "quantity": 2,
                            "limit_minor_units": 170_000,
                            "fill_mode": "immediate",
                        },
                    )
                    assert order.get("status") == "filled", f"Order failed: {order}"
                    usage = TokenUsage(
                        input_tokens=54_232,
                        output_tokens=237,
                        cached_input_tokens=44_544,
                    )
                    broker.record_usage(usage)
                    return ShiftResult(
                        provider=PROVIDER_OPENAI,
                        model=profile.model,
                        run_id=request.run_id,
                        turn_id=request.turn_id,
                        output_text="Filled 2 ETH-USDT after checking active skills.",
                        usage=usage,
                        tool_calls_executed=broker.call_count,
                        events=(),
                    )

            with hold_company_writer(store, cid, lease_directory=leases) as writer:
                with closing(open_writer(store, lease=writer)) as db, write_tx(db):
                    trade_item, _ = create_work_item(
                        db,
                        company_id=cid,
                        owner_agent_id=fid,
                        duty_kind=DUTY_QUANT_PAPER_DECISION,
                        source_kind="board_directive",
                        source_id="flow-paper-1",
                        now_ns=now + 100,
                    )

            areg = AgentAdapterRegistry()
            areg.register(_SkillThenPaperOrderAdapter())
            trading_plugin = TradingDomainPlugin(
                quote_provider=StaticQuoteProvider(
                    {"ETH-USDT": MarketQuote("ETH-USDT", 165_000, now + 500, "static")}
                ),
                paper_only=True,
            )
            dreg = build_production_duty_registry(
                adapter_registry=areg,
                profile_bindings=build_store_profile_lookup(store, cid),
                domain_plugins=(trading_plugin,),
            )
            rt = CompanyRuntime(
                store,
                cid,
                dreg,
                lease_directory=leases,
                clock=lambda: now + 600,
            )
            rt.step(
                max_dispatches=1,
                now_ns=now + 600,
                target_work_item_id=trade_item.work_item_id,
            )

            with closing(open_reader(store)) as ro, read_tx(ro):
                ord_row = ro.execute(
                    "SELECT instrument_id, side, filled_quantity, status FROM trading_book_order"
                ).fetchone()
                pos_row = ro.execute(
                    "SELECT instrument_id, quantity FROM trading_book_position"
                ).fetchone()
                gl_cost = ro.execute(
                    "SELECT amount_minor FROM journal_line WHERE account = 'expense:agent_llm_compute'"
                ).fetchone()

            self.assertEqual(ord_row, ("ETH-USDT", "buy", 2, "filled"))
            self.assertEqual(pos_row, ("ETH-USDT", 2))
            # Luna tier with 44,544 cached tokens settles to 1 minor unit ($0.01) instead of $0.14!
            self.assertEqual(gl_cost, (1,))


if __name__ == "__main__":
    unittest.main()
