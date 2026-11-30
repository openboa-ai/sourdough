"""Connected end-to-end flow proving all 6 Core Workflow Traces from spec.md §3."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from time import time_ns

from sourdough.agent import AdapterRegistry, AdapterTurnOutput, ScriptedAdapter
from sourdough.company import (
    ControlPlaneClient,
    InMemoryCompanyVault,
    access,
    interactions,
    ledger,
    queue,
)
from sourdough.external import SandboxVenueConnector, TradingDomain
from sourdough.foundation.contracts import (
    CallerPrincipal,
    CapabilityCatalog,
    DeskHandle,
    GatewayClient,
    RuntimeBinding,
    WakeEnvelope,
)
from sourdough.resident import ResidentCompanyService, found_company_store


class ConnectedFlow(unittest.TestCase):
    def test_end_to_end(self) -> None:
        """Prove Traces 1..6 end-to-end across Agent, Company, and External zones."""
        t0 = time_ns()
        observed_wakes: list[tuple[str, str, int]] = []
        analyst_id_holder: list[str] = []
        book_id = "book-alpha"
        permission_req_id_holder: list[str] = []
        handoff_art_id_holder: list[str] = []
        handoff_req_id_holder: list[str] = []

        def scripted_shift(
            envelope: WakeEnvelope,
            gateway: GatewayClient,
            desk: DeskHandle,
            binding: RuntimeBinding,
            capabilities: CapabilityCatalog,
        ) -> AdapterTurnOutput:
            _ = (binding, capabilities)
            observed_wakes.append(
                (envelope.agent_id, envelope.source_kind, envelope.priority_tier)
            )
            prefix, _digest = desk.materialize_prefix()
            assert "Workplace Operating Rules" in prefix

            # TRACE 1: Founder Day-1 Onboarding
            if (
                envelope.agent_id == "agent-founder"
                and envelope.source_kind == "onboarding"
            ):
                skill = desk.read_skill("work-and-wakeups")
                assert "Wake" in skill
                proj = gateway.call(
                    "domain.projection.read",
                    {
                        "domain_name": "trading",
                        "projection_id": "book_summary",
                        "params": {},
                    },
                    call_id=f"c-proj-{envelope.run_id}",
                )
                assert proj.ok
                opened = gateway.call(
                    "trading.book.open",
                    {
                        "book_id": book_id,
                        "name": "Alpha Sandbox",
                        "environment": "sandbox",
                        "initial_cash_minor": 10_000_000,
                    },
                    call_id=f"c-book-{envelope.run_id}",
                )
                assert opened.ok
                hired = gateway.call(
                    "principal.hire",
                    {
                        "principal_id": "agent-analyst",
                        "display_name": "Nora Analyst",
                        "title": "Quantitative Analyst",
                        "role_names": ["employee"],
                        "runtime_binding": {
                            "provider": "scripted",
                            "model": "gpt-6-luna",
                            "adapter": "scripted",
                            "profile_id": "default",
                        },
                    },
                    call_id=f"c-hire-{envelope.run_id}",
                )
                assert hired.ok
                analyst_id_holder.append(hired.data["principal"]["principal_id"])  # type: ignore[index]

                # TRACE 4: Arm self-scheduled timer (coalesce_single + buffer_one).
                armed = gateway.call(
                    "trigger.upsert",
                    {
                        "trigger_kind": "timer",
                        "label": "founder_book_check",
                        "interval_ns": 60 * 10**9,
                        "misfire_policy": "coalesce_single",
                        "overlap_policy": "buffer_one",
                    },
                    call_id=f"c-timer-{envelope.run_id}",
                )
                assert armed.ok

                posted = gateway.call(
                    "channel.post",
                    {
                        "channel_id": "board",
                        "body": "Day-1 onboarding complete: book opened, Analyst hired, timer armed.",
                    },
                    call_id=f"c-checkin-{envelope.run_id}",
                )
                assert posted.ok
                return AdapterTurnOutput(
                    status="completed",
                    final_text="Day-1 done",
                    input_tokens=800,
                    cached_input_tokens=200,
                    output_tokens=150,
                    cost_minor=2,
                )

            # Analyst Day-1 Onboarding: subscribe to trading:order_filled & try unauthorized order (Trace 3A)
            if (
                envelope.agent_id == "agent-analyst"
                and envelope.source_kind == "onboarding"
            ):
                sub = gateway.call(
                    "trigger.upsert",
                    {
                        "trigger_kind": "event",
                        "label": "watch_fills",
                        "topic_pattern": "trading:order_filled",
                    },
                    call_id=f"c-sub-{envelope.run_id}",
                )
                assert sub.ok

                # Unauthorized order submit -> policy_denied with requestable=True
                denied = gateway.call(
                    "trading.order.submit",
                    {
                        "book_id": book_id,
                        "instrument_id": "BTC-USDT",
                        "side": "buy",
                        "quantity": 1,
                        "limit_price_minor": 100_000,
                    },
                    call_id=f"c-denied-ord-{envelope.run_id}",
                )
                assert (
                    not denied.ok
                    and denied.code == "policy_denied"
                    and denied.requestable
                )

                # Request JIT permission from Founder (manager holds trading.*)
                perm = gateway.call(
                    "request.create",
                    {
                        "request_kind": "permission",
                        "action_pattern": "trading.order.submit",
                        "resource_pattern": "*",
                        "ttl_seconds": 3600,
                        "justification": "Execute initial sandbox rebalance",
                    },
                    call_id=f"c-perm-req-{envelope.run_id}",
                )
                assert perm.ok
                permission_req_id_holder.append(perm.data["request"]["request_id"])  # type: ignore[index]

                # Publish an artifact and propose a formal handoff to Founder (Trace 3B)
                art = gateway.call(
                    "artifact.publish",
                    {
                        "title": "Market Brief",
                        "kind": "report",
                        "content": "BTC-USDT liquidity normal.",
                    },
                    call_id=f"c-art-{envelope.run_id}",
                )
                assert art.ok
                art_id = art.data["artifact"]["artifact_id"]  # type: ignore[index]
                handoff_art_id_holder.append(art_id)
                ho = gateway.call(
                    "request.create",
                    {
                        "request_kind": "handoff",
                        "target_principal_id": "agent-founder",
                        "artifact_id": art_id,
                        "payload": {"summary": "Transfer Market Brief custody"},
                    },
                    call_id=f"c-ho-req-{envelope.run_id}",
                )
                assert ho.ok
                handoff_req_id_holder.append(ho.data["request"]["request_id"])  # type: ignore[index]
                return AdapterTurnOutput(
                    status="completed",
                    input_tokens=500,
                    output_tokens=100,
                    cost_minor=1,
                )

            # Founder wakes on Board message (Trace 2: tier-0 steering!)
            if (
                envelope.agent_id == "agent-founder"
                and envelope.source_kind == "board_message"
            ):
                reply = gateway.call(
                    "channel.post",
                    {
                        "channel_id": "board",
                        "body": "Acknowledged Board directive with priority tier 0.",
                    },
                    call_id=f"c-board-reply-{envelope.run_id}",
                )
                assert reply.ok
                return AdapterTurnOutput(
                    status="completed",
                    input_tokens=300,
                    output_tokens=60,
                    cost_minor=1,
                )

            # Founder approves Analyst's permission request (Trace 3A) or accepts handoff (Trace 3B)
            if envelope.agent_id == "agent-founder" and envelope.source_kind in (
                "request",
                "handoff",
            ):
                ev_payload = envelope.payload.get("event_payload") or {}
                req_id = ev_payload.get("request_id")
                if req_id:
                    dec = gateway.call(
                        "request.decide",
                        {
                            "request_id": req_id,
                            "expected_revision": 1,
                            "decision": "accept",
                            "ttl_seconds": 3600,
                        },
                        call_id=f"c-dec-{envelope.run_id}",
                    )
                    assert dec.ok
                return AdapterTurnOutput(
                    status="completed",
                    input_tokens=200,
                    output_tokens=40,
                    cost_minor=1,
                )

            # Analyst wakes on interaction:request_decided -> retries trading.order.submit (Trace 3A + Trace 5)
            if (
                envelope.agent_id == "agent-analyst"
                and envelope.source_kind == "request"
            ):
                ev_payload = envelope.payload.get("event_payload") or {}
                if ev_payload.get("request_kind") == "permission":
                    ord_res = gateway.call(
                        "trading.order.submit",
                        {
                            "book_id": book_id,
                            "instrument_id": "BTC-USDT",
                            "side": "buy",
                            "quantity": 1,
                            "limit_price_minor": 100_000,
                            "idempotency_key": "e2e-order-1",
                        },
                        call_id=f"c-order-ok-{envelope.run_id}",
                        idempotency_key="e2e-order-1",
                    )
                    assert ord_res.ok, ord_res
                return AdapterTurnOutput(
                    status="completed",
                    input_tokens=400,
                    output_tokens=80,
                    cost_minor=1,
                )

            # Timer / domain_event wakes: read live projection cleanly (Trace 4 & Trace 5)
            proj = gateway.call(
                "domain.projection.read",
                {
                    "domain_name": "trading",
                    "projection_id": "book_summary",
                    "params": {},
                },
                call_id=f"c-live-read-{envelope.run_id}",
            )
            assert proj.ok
            return AdapterTurnOutput(
                status="completed",
                input_tokens=200,
                output_tokens=50,
                cost_minor=1,
            )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = root / "company.sqlite"
            sock_dir = root / "s"
            lease_dir = root / "l"
            founded = found_company_store(
                store_path=store,
                company_name="Sourdough E2E Co",
                founder_runtime_binding={
                    "provider": "scripted",
                    "model": "gpt-6-luna",
                    "adapter": "scripted",
                    "profile_id": "default",
                },
                initial_capital_minor=50_000_000,
                enable_trading_domain=True,
                grant_founder_trading=True,
                lease_dir=lease_dir,
                now_ns=t0,
            )
            cid = founded["company"]["principal_id"]

            registry = AdapterRegistry()
            registry.register(ScriptedAdapter(scripted_shift), name="scripted")
            venue = SandboxVenueConnector(simulate_unknown_keys={"e2e-outbox-2"})
            vault = InMemoryCompanyVault({"keychain:venue_ref": "fixture"})

            service = ResidentCompanyService(
                store_path=store,
                company_id=cid,
                vault=vault,
                adapter_registry=registry,
                connectors=((venue, "sandbox", (), "keychain:venue_ref"),),
                domains=(TradingDomain(store_path=store),),
                socket_dir=sock_dir,
                lease_dir=lease_dir,
                web_port=0,
                start_llm_proxy=False,
            )
            info = service.start(run_background_loop=False)
            try:
                client = ControlPlaneClient(Path(info.socket_path))

                # 1. Run Founder Day-1 onboarding + Analyst Day-1 onboarding + Request approvals + Order execution.
                # Anchor monotonic test clock >= wall clock so gateway time_ns() stamps stay eligible even on slow CI disks.
                now = max(t0, time_ns()) + 10**9
                for _ in range(10):
                    now = max(now, time_ns()) + 10**9
                    service.tick_once(now_ns=now)

                self.assertEqual(analyst_id_holder, ["agent-analyst"])
                self.assertEqual(len(permission_req_id_holder), 1)
                self.assertEqual(len(handoff_art_id_holder), 1)

                # Verify handoff transferred artifact custody to Founder with owner_epoch=2.
                art_after = interactions.get_artifact(
                    service.conn, cid, handoff_art_id_holder[0]
                )
                self.assertEqual(art_after["custodian_id"], "agent-founder")
                self.assertEqual(art_after["owner_epoch"], 2)

                # Verify Analyst's order filled & balanced journal posted (notional + fee + provider costs).
                fills = service.conn.execute(
                    "SELECT * FROM trading_fill WHERE company_id = ?", (cid,)
                ).fetchall()
                self.assertEqual(len(fills), 1)

                # Verify every journal tx_id balances to 0!
                unbalanced = service.conn.execute(
                    """SELECT tx_id, SUM(amount_minor) AS net
                         FROM journal
                        WHERE company_id = ?
                        GROUP BY tx_id
                       HAVING net != 0""",
                    (cid,),
                ).fetchall()
                self.assertEqual(unbalanced, [])

                # 2. TRACE 2: Board posts to #board via Control Plane -> tier-0 wake -> Founder replies.
                status_post, post_res = client.submit_command(
                    company_id=cid,
                    command_id="cmd-board-msg-1",
                    command_type="board.message",
                    payload={"body": "Focus on risk discipline this week."},
                )
                self.assertEqual(status_post, 200)
                self.assertEqual(post_res["state"], "applied")
                now = max(now, time_ns()) + 10**9
                service.tick_once(now_ns=now)
                msgs = interactions.list_messages(service.conn, cid, channel_id="board")
                self.assertTrue(
                    any("priority tier 0" in m["body"] for m in msgs),
                    f"Missing Founder tier-0 reply in #board: {msgs}",
                )

                # 3. TRACE 5 (External event subscriber + Outbox outcome_unknown reconcile):
                # Founder executes a second order that hits simulated outcome_unknown, then outbox reconcile settles it,
                # emitting trading:order_filled which wakes Analyst (subscribed to trading:order_filled)!
                board_actor = CallerPrincipal(cid, "board-owner", "board")
                unk = service.gateway.call(
                    board_actor,
                    "trading.order.submit",
                    {
                        "book_id": book_id,
                        "instrument_id": "ETH-USDT",
                        "side": "buy",
                        "quantity": 1,
                        "limit_price_minor": 200_000,
                        "idempotency_key": "e2e-outbox-2",
                    },
                    call_id="c-e2e-outbox-2",
                    idempotency_key="e2e-outbox-2",
                )
                self.assertFalse(unk.ok)
                self.assertEqual(unk.data["effect_state"], "outcome_unknown")  # type: ignore[index]

                # Next tick reconciles outbox -> settles order -> emits trading:order_filled -> wakes Analyst!
                now = max(now, time_ns()) + 10**9
                service.tick_once(now_ns=now)
                now = max(now, time_ns()) + 10**9
                service.tick_once(now_ns=now)
                self.assertTrue(
                    any(
                        aid == "agent-analyst" and sk == "domain_event"
                        for aid, sk, _ in observed_wakes
                    ),
                    f"Analyst did not wake on trading:order_filled: {observed_wakes}",
                )

                # 4. TRACE 6: Whole-Company Pause (stacked P1 + P2) & coalesce_single anti-storm recovery!
                s_p1, p1 = client.submit_command(
                    company_id=cid,
                    command_id="cmd-e2e-p1",
                    command_type="company.pause",
                    payload={"pause_id": "P1", "reason": "board pause"},
                )
                s_p2, p2 = client.submit_command(
                    company_id=cid,
                    command_id="cmd-e2e-p2",
                    command_type="company.pause",
                    payload={
                        "pause_id": "P2",
                        "cause_category": "safety_hold",
                        "reason": "safety hold",
                    },
                )
                self.assertEqual((s_p1, s_p2), (200, 200))
                self.assertEqual(client.meta()["operational_status"], "paused")

                # Advance time by 10 timer intervals while paused -> 0 wakes occur!
                wakes_before_pause = len(observed_wakes)
                now = max(now, time_ns()) + 600 * 10**9
                t_paused = service.tick_once(now_ns=now)
                self.assertEqual(t_paused["enqueued"], 0)
                self.assertEqual(t_paused["executed"], 0)
                self.assertEqual(len(observed_wakes), wakes_before_pause)

                # Release P1 only -> still paused due to P2.
                client.submit_command(
                    company_id=cid,
                    command_id="cmd-e2e-rel1",
                    command_type="company.resume",
                    payload={
                        "pause_id": p1["result"]["pause"]["pause_id"],
                        "expected_revision": 1,
                    },
                )
                self.assertEqual(client.meta()["operational_status"], "paused")

                # Release P2 -> live again! Coalesce_single emits AT MOST 1 catch-up timer wake.
                client.submit_command(
                    company_id=cid,
                    command_id="cmd-e2e-rel2",
                    command_type="company.resume",
                    payload={
                        "pause_id": p2["result"]["pause"]["pause_id"],
                        "expected_revision": 1,
                    },
                )
                self.assertEqual(client.meta()["operational_status"], "live")
                t_resumed = service.tick_once(now_ns=max(now, time_ns()) + 10**9)
                self.assertEqual(t_resumed["enqueued"], 1)
                self.assertEqual(t_resumed["executed"], 1)
                self.assertEqual(len(observed_wakes), wakes_before_pause + 1)
                self.assertEqual(observed_wakes[-1], ("agent-founder", "timer", 3))

                # Confirm General Ledger has settled provider costs & venue fees.
                balances = ledger.read_account_balances(service.conn, cid)
                accounts = {b["account"]: b["balance_minor"] for b in balances}
                self.assertGreater(accounts.get("expense:inference_compute", 0), 0)
                self.assertGreater(accounts.get("expense:trading_fees", 0), 0)
                _ = (access, queue)
            finally:
                service.stop()


if __name__ == "__main__":
    unittest.main()
