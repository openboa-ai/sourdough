"""Connected end-to-end flow proving Timers (follow_up & schedule), Event Bus, Batched Actor Inbox, Deferred Approvals, and Pause."""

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
    inbox,
    interactions,
    ledger,
    timers,
)
from sourdough.external import SandboxVenueConnector, TradingDomain
from sourdough.foundation.contracts import (
    CallerPrincipal,
    CapabilityCatalog,
    DeskHandle,
    GatewayClient,
    InboxItem,
    RuntimeBinding,
)
from sourdough.resident import ResidentCompanyService, found_company_store


class ConnectedFlow(unittest.TestCase):
    def test_end_to_end(self) -> None:
        """Prove pure Event-first Timer -> Event Bus -> batched Actor Inbox across all 3 zones."""
        t0 = time_ns()
        observed_wakes: list[tuple[str, str, int]] = []
        founder_initialized = [False]
        followup_seen: list[str] = []
        board_batch_sizes: list[int] = []
        analyst_id_holder: list[str] = []
        book_id = "book-alpha"
        permission_apr_id_holder: list[str] = []
        transferred_art_id_holder: list[str] = []
        followup_timer_id_holder: list[str] = []

        def scripted_shift(
            item: InboxItem,
            gateway: GatewayClient,
            desk: DeskHandle,
            binding: RuntimeBinding,
            capabilities: CapabilityCatalog,
        ) -> AdapterTurnOutput:
            _ = (binding, capabilities)
            observed_wakes.append((item.agent_id, item.topic, item.priority_tier))
            prefix, _digest = desk.materialize_prefix()
            assert "Workplace Operating Rules" in prefix
            assert "## Company Charter" in prefix

            # Handle batched events gracefully if multiple events arrived in one shift.
            bundled_topics = [str(ev.get("topic")) for ev in item.bundled_events] or [
                item.topic
            ]

            # TRACE 1: Founder wakes autonomously via its initial schedule Timer (topic='timer:due').
            if (
                item.agent_id == "agent-founder"
                and item.topic == "timer:due"
                and not founder_initialized[0]
            ):
                founder_initialized[0] = True
                skill = desk.read_skill("work-and-wakeups")
                assert "Timer" in skill and "Inbox" in skill

                proj = gateway.call(
                    "domain.projection.read",
                    {
                        "domain_name": "trading",
                        "projection_id": "book_summary",
                        "params": {},
                    },
                    call_id=f"c-proj-{item.run_id}",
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
                    call_id=f"c-book-{item.run_id}",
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
                    call_id=f"c-hire-{item.run_id}",
                )
                assert hired.ok
                analyst_id_holder.append(hired.data["principal"]["principal_id"])  # type: ignore[index]

                # Kick off Analyst via pure DM Message -> wakes Analyst directly in her Inbox!
                kickoff = gateway.call(
                    "channel.post",
                    {
                        "channel_id": "dm:agent-analyst",
                        "body": "Welcome! Subscribe to fills, request trading permission, and publish Market Brief.",
                    },
                    call_id=f"c-kickoff-{item.run_id}",
                )
                assert kickoff.ok

                # Set a one-shot follow_up Timer with a note to verify onboarding progress!
                fu = gateway.call(
                    "timer.create",
                    {
                        "timer_kind": "follow_up",
                        "label": "verify_analyst_progress",
                        "delay_seconds": 3,
                        "note": "Check Analyst onboarding and permission progress",
                    },
                    call_id=f"c-fu-{item.run_id}",
                )
                assert fu.ok, fu
                followup_timer_id_holder.append(fu.data["timer"]["timer_id"])  # type: ignore[index]

                # Tune Founder's recurring operating schedule Timer to 60s so Pause coalesce test runs cleanly.
                tuned = gateway.call(
                    "timer.create",
                    {
                        "timer_kind": "schedule",
                        "label": "operating",
                        "interval_ns": 60 * 10**9,
                    },
                    call_id=f"c-sched-{item.run_id}",
                )
                assert tuned.ok, tuned

                posted = gateway.call(
                    "channel.post",
                    {
                        "channel_id": "board",
                        "body": "Autonomous founding check-in complete: book opened, Analyst hired via DM.",
                    },
                    call_id=f"c-checkin-{item.run_id}",
                )
                assert posted.ok
                return AdapterTurnOutput(
                    status="completed",
                    final_text="Founder initial timer done",
                    input_tokens=800,
                    cached_input_tokens=200,
                    output_tokens=150,
                    cost_minor=2,
                )

            # TRACE 2: Analyst wakes on Founder's DM (topic='message:posted', priority tier 1)
            if item.agent_id == "agent-analyst" and item.topic == "message:posted":
                # Subscribe to trading:order_filled broadcast via Event Bus Subscription!
                sub = gateway.call(
                    "subscription.upsert",
                    {
                        "label": "watch_fills",
                        "topic_pattern": "trading:order_filled",
                    },
                    call_id=f"c-sub-{item.run_id}",
                )
                assert sub.ok, sub

                desired_order_args = {
                    "book_id": book_id,
                    "instrument_id": "BTC-USDT",
                    "side": "buy",
                    "quantity": 1,
                    "limit_price_minor": 100_000,
                    "idempotency_key": "e2e-order-1",
                }
                # Unauthorized order submit -> policy_denied with requestable=True
                denied = gateway.call(
                    "trading.order.submit",
                    desired_order_args,
                    call_id=f"c-denied-ord-{item.run_id}",
                )
                assert (
                    not denied.ok
                    and denied.code == "policy_denied"
                    and denied.requestable
                )

                # Request JIT permission via governance-only Approval with deferred_action + deferred_args!
                apr = gateway.call(
                    "approval.create",
                    {
                        "approval_kind": "permission",
                        "action_pattern": "trading.order.submit",
                        "resource_pattern": "*",
                        "ttl_seconds": 3600,
                        "justification": "Execute initial sandbox rebalance",
                        "deferred_action": "trading.order.submit",
                        "deferred_args": desired_order_args,
                    },
                    call_id=f"c-perm-apr-{item.run_id}",
                )
                assert apr.ok, apr
                permission_apr_id_holder.append(apr.data["approval"]["approval_id"])  # type: ignore[index]

                # Publish shared Artifact and transfer custody directly to Founder via owner_epoch CAS!
                art = gateway.call(
                    "artifact.publish",
                    {
                        "title": "Market Brief",
                        "kind": "report",
                        "content": "BTC-USDT liquidity normal.",
                    },
                    call_id=f"c-art-{item.run_id}",
                )
                assert art.ok
                art_id = art.data["artifact"]["artifact_id"]  # type: ignore[index]
                transferred_art_id_holder.append(art_id)
                xfer = gateway.call(
                    "artifact.transfer",
                    {
                        "artifact_id": art_id,
                        "new_custodian_id": "agent-founder",
                        "expected_owner_epoch": 1,
                    },
                    call_id=f"c-xfer-{item.run_id}",
                )
                assert xfer.ok, xfer
                return AdapterTurnOutput(
                    status="completed",
                    input_tokens=500,
                    output_tokens=100,
                    cost_minor=1,
                )

            # TRACE 3: Founder wakes on Board message(s) in #board (priority tier 0, batched!)
            if (
                item.agent_id == "agent-founder"
                and item.topic == "message:posted"
                and item.resource_ref == "channel:board"
            ):
                board_batch_sizes.append(len(item.bundled_events))
                reply = gateway.call(
                    "channel.post",
                    {
                        "channel_id": "board",
                        "body": f"Acknowledged {len(item.bundled_events)} Board directive(s) with priority tier 0.",
                    },
                    call_id=f"c-board-reply-{item.run_id}",
                )
                assert reply.ok
                return AdapterTurnOutput(
                    status="completed",
                    input_tokens=300,
                    output_tokens=60,
                    cost_minor=1,
                )

            # TRACE 4: Founder wakes on approval:opened (possibly batched with follow_up timer:due!)
            if item.agent_id == "agent-founder" and (
                item.topic == "approval:opened" or "approval:opened" in bundled_topics
            ):
                events_to_check = item.bundled_events or (
                    {"topic": item.topic, "payload": item.payload},
                )
                for ev in events_to_check:
                    ev_payload = (ev.get("payload") or {}).get("event_payload") or {}
                    if ev.get("topic") == "approval:opened":
                        apr_id = ev_payload.get("approval_id")
                        if apr_id:
                            dec = gateway.call(
                                "approval.decide",
                                {
                                    "approval_id": apr_id,
                                    "expected_revision": 1,
                                    "decision": "approve",
                                    "ttl_seconds": 3600,
                                },
                                call_id=f"c-dec-{item.run_id}-{apr_id}",
                            )
                            assert dec.ok, dec
                    elif (
                        ev.get("topic") == "timer:due"
                        and ev_payload.get("timer_kind") == "follow_up"
                    ):
                        followup_seen.append(str(ev_payload.get("note") or ""))
                return AdapterTurnOutput(
                    status="completed",
                    input_tokens=200,
                    output_tokens=40,
                    cost_minor=1,
                )

            # TRACE 4b: Founder wakes on standalone one-shot follow_up timer:due!
            if item.agent_id == "agent-founder" and item.topic == "timer:due":
                ev_payload = item.payload.get("event_payload") or {}
                if ev_payload.get("timer_kind") == "follow_up":
                    followup_seen.append(str(ev_payload.get("note") or ""))
                    return AdapterTurnOutput(
                        status="completed",
                        input_tokens=150,
                        output_tokens=30,
                        cost_minor=1,
                    )

            # TRACE 5: Analyst wakes on approval:decided -> reads deferred_action/deferred_args from request_payload!
            if item.agent_id == "agent-analyst" and item.topic == "approval:decided":
                ev_payload = item.payload.get("event_payload") or {}
                req_payload = ev_payload.get("request_payload") or {}
                deferred_action = req_payload.get("deferred_action")
                deferred_args = req_payload.get("deferred_args") or {}
                if (
                    ev_payload.get("approval_kind") == "permission"
                    and deferred_action == "trading.order.submit"
                ):
                    ord_res = gateway.call(
                        deferred_action,
                        deferred_args,
                        call_id=f"c-order-ok-{item.run_id}",
                        idempotency_key=str(
                            deferred_args.get("idempotency_key") or "e2e-order-1"
                        ),
                    )
                    assert ord_res.ok, ord_res
                return AdapterTurnOutput(
                    status="completed",
                    input_tokens=400,
                    output_tokens=80,
                    cost_minor=1,
                )

            # Schedule timer / Broadcast subscription wakes (e.g. trading:order_filled): read live projection!
            proj = gateway.call(
                "domain.projection.read",
                {
                    "domain_name": "trading",
                    "projection_id": "book_summary",
                    "params": {},
                },
                call_id=f"c-live-read-{item.run_id}",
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

                # 1. Run Founder autonomous schedule Timer -> DM kickoff -> follow_up Timer -> Deferred Approval -> Order fill!
                now = max(t0, time_ns()) + 10**9
                for _ in range(10):
                    now = max(now, time_ns()) + 2 * 10**9
                    service.tick_once(now_ns=now)

                self.assertEqual(analyst_id_holder, ["agent-analyst"])
                self.assertEqual(len(permission_apr_id_holder), 1)
                self.assertEqual(len(transferred_art_id_holder), 1)
                self.assertEqual(
                    followup_seen,
                    ["Check Analyst onboarding and permission progress"],
                )

                # Verify one-shot follow_up Timer transitioned to status='done' with fire_count=1!
                fu_row = timers.get_timer(
                    service.conn, cid, followup_timer_id_holder[0]
                )
                self.assertEqual(fu_row["status"], "done")
                self.assertEqual(fu_row["fire_count"], 1)

                # Verify artifact.transfer moved custody cleanly to Founder with owner_epoch=2.
                art_after = interactions.get_artifact(
                    service.conn, cid, transferred_art_id_holder[0]
                )
                self.assertEqual(art_after["custodian_id"], "agent-founder")
                self.assertEqual(art_after["owner_epoch"], 2)

                # Verify Analyst's deferred order filled & balanced journal posted (notional + fee + provider costs).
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

                # 2. Board posts TWO rapid messages to #board -> Inbox batches both into ONE Founder shift!
                status_post1, post_res1 = client.submit_command(
                    company_id=cid,
                    command_id="cmd-board-msg-1",
                    command_type="channel.post",
                    payload={
                        "channel_id": "board",
                        "body": "Focus on risk discipline this week.",
                    },
                )
                status_post2, post_res2 = client.submit_command(
                    company_id=cid,
                    command_id="cmd-board-msg-2",
                    command_type="channel.post",
                    payload={
                        "channel_id": "board",
                        "body": "Also monitor ETH liquidity.",
                    },
                )
                self.assertEqual((status_post1, status_post2), (200, 200))
                self.assertEqual(
                    (post_res1["state"], post_res2["state"]), ("applied", "applied")
                )
                now = max(now, time_ns()) + 10**9
                service.tick_once(now_ns=now)
                self.assertEqual(board_batch_sizes, [2])
                msgs = interactions.list_messages(service.conn, cid, channel_id="board")
                self.assertTrue(
                    any(
                        "2 Board directive(s) with priority tier 0" in m["body"]
                        for m in msgs
                    ),
                    f"Missing Founder batched tier-0 reply in #board: {msgs}",
                )

                # 3. External Outbox outcome_unknown reconcile -> emits trading:order_filled -> wakes Analyst subscriber!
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

                now = max(now, time_ns()) + 10**9
                service.tick_once(now_ns=now)
                now = max(now, time_ns()) + 10**9
                service.tick_once(now_ns=now)
                self.assertTrue(
                    any(
                        aid == "agent-analyst" and topic == "trading:order_filled"
                        for aid, topic, _tier in observed_wakes
                    ),
                    f"Analyst did not wake on trading:order_filled: {observed_wakes}",
                )

                # 4. Whole-Company Pause (stacked P1 + P2) & schedule Timer automatic coalesce recovery!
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

                # Advance time by 10 schedule Timer intervals while paused -> 0 wakes occur!
                wakes_before_pause = len(observed_wakes)
                now = max(now, time_ns()) + 600 * 10**9
                t_paused = service.tick_once(now_ns=now)
                self.assertEqual(t_paused["timers_fired"], 0)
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

                # Release P2 -> live again! Schedule Timer coalesces 10 missed intervals to AT MOST 1 timer:due wake!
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
                self.assertEqual(t_resumed["timers_fired"], 1)
                self.assertEqual(t_resumed["enqueued"], 1)
                self.assertEqual(t_resumed["executed"], 1)
                self.assertEqual(len(observed_wakes), wakes_before_pause + 1)
                self.assertEqual(observed_wakes[-1], ("agent-founder", "timer:due", 1))

                # Confirm General Ledger has settled provider costs & venue fees.
                balances = ledger.read_account_balances(service.conn, cid)
                accounts = {b["account"]: b["balance_minor"] for b in balances}
                self.assertGreater(accounts.get("expense:inference_compute", 0), 0)
                self.assertGreater(accounts.get("expense:trading_fees", 0), 0)
                _ = (access, inbox)
            finally:
                service.stop()


if __name__ == "__main__":
    unittest.main()
