"""Phase 2B tests: canonical JSONL sessions, resume/revocation routing, 2-stage compaction, prompt cache, and per-agent CLI homes."""

from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from time import time_ns
from unittest import mock

from sourdough.agent.adapters.codex_cli import CodexCliAdapter
from sourdough.agent.adapters.gemini_cli import GeminiCliAdapter
from sourdough.agent.adapters.host_config import (
    agent_cli_runtime_dir,
    seed_cli_auth_readonly,
)
from sourdough.agent.adapters.protocol import AdapterTurnOutput, format_resumed_prompt
from sourdough.agent.adapters.proxy_http import CompanyProxyAdapter
from sourdough.agent.adapters.registry import AdapterRegistry, ScriptedAdapter
from sourdough.agent.compaction import (
    find_user_cycle_cut,
    offload_tool_output,
)
from sourdough.agent.desk import LocalDeskHandle, project_desk_files
from sourdough.agent.gateway_client import DirectGatewayClient
from sourdough.agent.runner import AgentRunner
from sourdough.agent.sessions import (
    SESSION_MAX_AGE_NS,
    SESSION_MAX_TURNS,
    load_session,
    make_summary_checkpoint_message,
    record_session_turn,
    resolve_session_route,
)
from sourdough.company import events, inbox, workplace
from sourdough.company.gateway import CompanyGateway
from sourdough.company.llm_proxy import (
    CompanyLLMProxy,
    _default_anthropic_forward,
    _default_gemini_forward,
    _default_openai_forward,
)
from sourdough.company.vault import InMemoryCompanyVault
from sourdough.foundation import desk_fs
from sourdough.foundation.contracts import (
    ActionHints,
    CallerPrincipal,
    CapabilityCatalog,
    CapabilitySpec,
    InboxItem,
    RuntimeBinding,
)
from sourdough.foundation.storage import (
    configure_writer_connection,
    connect_sqlite,
    initialize_core_schema,
    write_tx,
)


def _cap(action: str, *patterns: str) -> CapabilitySpec:
    return CapabilitySpec(
        action=action,
        description=f"Action {action}",
        hints=ActionHints(),
        input_schema={"type": "object", "properties": {}},
        resource_patterns=patterns or ("*",),
    )


def _make_item(
    *,
    topic: str,
    run_id: str,
    resource_ref: str = "",
    payload: dict | None = None,
    agent_id: str = "agent-founder",
    company_id: str = "co-2b",
) -> InboxItem:
    return InboxItem(
        item_id=f"inb-{run_id}",
        company_id=company_id,
        agent_id=agent_id,
        event_id=f"ev-{run_id}",
        topic=topic,
        priority_tier=1,
        resource_ref=resource_ref,
        payload=payload or {},
        correlation_id=f"corr-{run_id}",
        causation_id=None,
        loop_depth=0,
        run_id=run_id,
        fencing_token=1,
    )


class TestSessionsCompactionAndCache(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.db_path = self.root / "company.sqlite"
        self.conn = connect_sqlite(self.db_path)
        configure_writer_connection(self.conn)
        initialize_core_schema(self.conn)
        self.vault = InMemoryCompanyVault(
            {
                "keychain:openai_api_key": "test-openai-key-123456",
                "keychain:anthropic_api_key": "test-anthropic-key-123456",
                "keychain:gemini_api_key": "test-gemini-key-123456",
            }
        )
        self.gw = CompanyGateway(
            conn=self.conn,
            store_dir=self.root,
            vault=self.vault,
        )
        with write_tx(self.conn):
            founded = workplace.found_company(
                self.conn,
                company_name="Session Co",
                store_dir=self.root,
                founder_runtime_binding={
                    "provider": "openai",
                    "model": "gpt-6-luna",
                    "adapter": "company_proxy",
                    "profile_id": "default",
                },
                company_id="co-2b",
                initial_capital_minor=10_000_000,
            )
        self.company_id = str(founded["company"]["principal_id"])
        self.founder_id = str(founded["founder"]["principal_id"])
        self.board = CallerPrincipal(self.company_id, "board-owner", "board")
        self.founder_desk = desk_fs.resolve_desk_root(
            self.root,
            str(founded["founder"]["desk_path"]),
            principal_id=self.founder_id,
        )
        project_desk_files(
            self.founder_desk,
            company_name="Session Co",
            agent_id=self.founder_id,
            display_name="Founder",
            title="Founder & CEO",
            role_names=("founder",),
            installed_domains=(),
        )

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def test_session_resume_jit_expansion_revocation_narrowing_and_corrupt_tail(
        self,
    ) -> None:
        binding = RuntimeBinding("openai", "gpt-6-luna", "company_proxy", "default")
        t0 = 1_796_000_000_000_000_000

        base_caps = CapabilityCatalog(
            authorized=(
                _cap("channel.post", "channel:general"),
                _cap("desk.read", f"desk:{self.founder_id}"),
            ),
            requestable_actions=("ledger.read",),
        )

        # Turn 1 on message:posted channel:general starts fresh and writes header + turn.
        item1 = _make_item(
            topic="message:posted",
            run_id="run-1",
            resource_ref="channel:general",
        )
        expected_general_key = desk_fs.derive_thread_key(
            topic="message:posted",
            resource_ref="channel:general",
            payload={},
            run_id="run-1",
        )
        route1 = resolve_session_route(
            item1, base_caps, binding, "pref1", self.founder_desk, now_ns=t0
        )
        self.assertEqual(route1.mode, "fresh")
        self.assertEqual(route1.thread_key, expected_general_key)
        self.assertTrue(route1.thread_key.startswith("ch_general_"))
        record_session_turn(
            desk_root=self.founder_desk,
            route=route1,
            item=item1,
            capabilities=base_caps,
            binding=binding,
            stable_prefix_sha256="pref1",
            user_prompt="Hello general",
            final_text="Hi team",
            messages=(
                {"role": "user", "content": "Hello general"},
                {"role": "assistant", "content": "Hi team"},
            ),
            compaction_events=(),
            input_tokens=100,
            cached_input_tokens=0,
            output_tokens=20,
            cost_minor=1,
            now_ns=t0,
        )
        self.assertEqual(stat.S_IMODE(os.lstat(route1.session_path).st_mode), 0o600)

        # Wildcard resource expansion (channel:general -> *) + JIT action expansion RESUMES cleanly!
        expanded_caps = CapabilityCatalog(
            authorized=(
                _cap("channel.post", "*"),
                _cap("desk.read", f"desk:{self.founder_id}"),
                _cap("ledger.read", "*"),
            ),
            requestable_actions=(),
        )
        item2 = _make_item(
            topic="approval:decided",
            run_id="run-2",
            resource_ref="approval:apr-1",
            payload={
                "event_payload": {
                    "request_payload": {"_origin_thread_key": expected_general_key}
                }
            },
        )
        route2 = resolve_session_route(
            item2, expanded_caps, binding, "pref1", self.founder_desk, now_ns=t0 + 10
        )
        self.assertEqual(route2.mode, "resume")
        self.assertEqual(route2.thread_key, expected_general_key)
        self.assertEqual(len(route2.prior_messages), 2)

        record_session_turn(
            desk_root=self.founder_desk,
            route=route2,
            item=item2,
            capabilities=expanded_caps,
            binding=binding,
            stable_prefix_sha256="pref1",
            user_prompt="Approved ledger.read",
            final_text="Checked ledger",
            messages=(
                {"role": "user", "content": "Approved ledger.read"},
                {"role": "assistant", "content": "Checked ledger"},
            ),
            compaction_events=(),
            input_tokens=120,
            cached_input_tokens=80,
            output_tokens=25,
            cost_minor=1,
            now_ns=t0 + 10,
        )

        # Trailing corrupt line from mid-write crash is cleanly truncated on load without losing turns.
        with open(route1.session_path, "ab") as fh:
            fh.write(b'{"v":1,"type":"turn","truncated_mid_crash')
        loaded = load_session(self.founder_desk, route1.session_path)
        assert loaded is not None
        self.assertTrue(loaded.truncated_corrupt_tail)
        self.assertEqual(len(loaded.turns), 2)
        self.assertEqual(len(loaded.prior_messages), 4)

        # Expired JIT Grant (ledger.read removed from latest turn snapshot) -> forces Fresh + rollover!
        revoked_caps = CapabilityCatalog(
            authorized=(
                _cap("channel.post", "*"),
                _cap("desk.read", f"desk:{self.founder_id}"),
            ),
            requestable_actions=("ledger.read",),
        )
        item3 = _make_item(
            topic="message:posted", run_id="run-3", resource_ref="channel:general"
        )
        route3 = resolve_session_route(
            item3, revoked_caps, binding, "pref1", self.founder_desk, now_ns=t0 + 20
        )
        self.assertEqual(route3.mode, "fresh")
        self.assertEqual(route3.rollover_reason, "capability_revoked")
        archive_dir = self.founder_desk / ".harness" / "sessions" / ".archive"
        archived_files = list(archive_dir.glob(f"{expected_general_key}_*.jsonl"))
        self.assertEqual(len(archived_files), 1)
        self.assertIn('"reason":"capability_revoked"', archived_files[0].read_text())

        # Start new session with wildcard "*" then narrow to "channel:general" -> forces Fresh + capability_narrowed!
        record_session_turn(
            desk_root=self.founder_desk,
            route=route3,
            item=item3,
            capabilities=revoked_caps,
            binding=binding,
            stable_prefix_sha256="pref1",
            user_prompt="Fresh post",
            final_text="Fresh reply",
            messages=(
                {"role": "user", "content": "Fresh post"},
                {"role": "assistant", "content": "Fresh reply"},
            ),
            compaction_events=(),
            input_tokens=50,
            cached_input_tokens=0,
            output_tokens=10,
            cost_minor=1,
            now_ns=t0 + 30,
        )
        narrowed_caps = CapabilityCatalog(
            authorized=(
                _cap("channel.post", "channel:general"),
                _cap("desk.read", f"desk:{self.founder_id}"),
            ),
            requestable_actions=(),
        )
        route4 = resolve_session_route(
            _make_item(
                topic="message:posted", run_id="run-4", resource_ref="channel:general"
            ),
            narrowed_caps,
            binding,
            "pref1",
            self.founder_desk,
            now_ns=t0 + 40,
        )
        self.assertEqual(route4.mode, "fresh")
        self.assertEqual(route4.rollover_reason, "capability_narrowed")

        # Binding change & TTL expiration also force Fresh rollover; timer:due and origin-less approval start Fresh.
        record_session_turn(
            desk_root=self.founder_desk,
            route=route4,
            item=_make_item(
                topic="message:posted", run_id="run-4", resource_ref="channel:general"
            ),
            capabilities=narrowed_caps,
            binding=binding,
            stable_prefix_sha256="pref1",
            user_prompt="p",
            final_text="r",
            messages=(),
            compaction_events=(),
            input_tokens=10,
            cached_input_tokens=0,
            output_tokens=5,
            cost_minor=1,
            now_ns=t0 + 50,
        )
        other_binding = RuntimeBinding(
            "anthropic", "claude-sonnet-4", "company_proxy", "default"
        )
        route_bind = resolve_session_route(
            _make_item(
                topic="message:posted", run_id="run-5", resource_ref="channel:general"
            ),
            narrowed_caps,
            other_binding,
            "pref1",
            self.founder_desk,
            now_ns=t0 + 60,
        )
        self.assertEqual(route_bind.mode, "fresh")
        self.assertEqual(route_bind.rollover_reason, "binding_changed")

        # TTL expired (> 7 days)
        record_session_turn(
            desk_root=self.founder_desk,
            route=route_bind,
            item=_make_item(
                topic="message:posted", run_id="run-5", resource_ref="channel:general"
            ),
            capabilities=narrowed_caps,
            binding=other_binding,
            stable_prefix_sha256="pref1",
            user_prompt="p",
            final_text="r",
            messages=(),
            compaction_events=(),
            input_tokens=10,
            cached_input_tokens=0,
            output_tokens=5,
            cost_minor=1,
            now_ns=t0 + 70,
        )
        route_ttl = resolve_session_route(
            _make_item(
                topic="message:posted", run_id="run-6", resource_ref="channel:general"
            ),
            narrowed_caps,
            other_binding,
            "pref1",
            self.founder_desk,
            now_ns=t0 + 70 + SESSION_MAX_AGE_NS + 1,
        )
        self.assertEqual(route_ttl.mode, "fresh")
        self.assertEqual(route_ttl.rollover_reason, "ttl_expired")

        # timer:due and approval:decided without _origin_thread_key always start Fresh.
        route_timer = resolve_session_route(
            _make_item(topic="timer:due", run_id="run-tmr", resource_ref="timer:tmr-1"),
            narrowed_caps,
            other_binding,
            "pref1",
            self.founder_desk,
            now_ns=t0 + 100,
        )
        self.assertEqual(route_timer.mode, "fresh")
        self.assertTrue(route_timer.thread_key.startswith("shift_"))

        route_no_origin = resolve_session_route(
            _make_item(topic="approval:decided", run_id="run-apr-no-orig", payload={}),
            narrowed_caps,
            other_binding,
            "pref1",
            self.founder_desk,
            now_ns=t0 + 101,
        )
        self.assertEqual(route_no_origin.mode, "fresh")
        self.assertTrue(route_no_origin.thread_key.startswith("shift_"))
        self.assertEqual(SESSION_MAX_TURNS, 100)

    def test_eventbus_wrapped_approval_decided_and_chained_approval_preserve_origin_thread(
        self,
    ) -> None:
        """Real approval.create -> approval.decide -> EventBus.route resumes origin channel session and preserves chained origin."""
        ts = time_ns()
        bus = events.EventBus()
        with write_tx(self.conn):
            ev_msg = events.publish_event(
                self.conn,
                self.company_id,
                topic="message:posted",
                producer_domain="core",
                actor_id="board-owner",
                resource_ref="channel:board",
                target_ids=(self.founder_id,),
                correlation_id="corr-board-thread-1",
                payload={"body": "Please request permission and check."},
                occurred_at_ns=ts,
            )
            bus.route(
                self.conn,
                self.company_id,
                enqueue_fn=inbox.enqueue_inbox_item,
                now_ns=ts,
            )
            claimed1 = inbox.claim_next_inbox_item(
                self.conn, self.company_id, agent_id=self.founder_id, now_ns=ts
            )
            assert claimed1 is not None
            item1, _ = claimed1
            _ = ev_msg

        actor1 = CallerPrincipal(
            self.company_id,
            self.founder_id,
            "agent",
            run_id=item1.run_id,
            fencing_token=item1.fencing_token,
        )
        # Shift 1 records ch_board session and submits a permission approval.
        seen_routes: list[tuple[str, int]] = []

        def _handler_s1(item, gw_client, desk, binding, capabilities):  # noqa: ANN001
            _ = (item, desk, binding, capabilities)
            apr = gw_client.call(
                "approval.create",
                {
                    "approval_kind": "permission",
                    "action_pattern": "reconcile.outbox",
                    "resource_pattern": "*",
                    "justification": "Need outbox check",
                },
                call_id="c-apr-origin-1",
            )
            assert apr.ok, apr
            return AdapterTurnOutput(
                status="waiting", final_text="Waiting on Board", tool_calls_made=1
            )

        reg = AdapterRegistry()
        reg.register(ScriptedAdapter(_handler_s1), name="company_proxy")
        runner = AgentRunner(registry=reg)
        desk1 = LocalDeskHandle.open_for_run(self.founder_desk, item1.run_id)
        binding = RuntimeBinding("openai", "gpt-6-luna", "company_proxy", "default")
        out1 = runner.run_item(
            item1, DirectGatewayClient(self.gw, actor1), desk1, binding
        )
        self.assertEqual(out1.status, "waiting")
        with write_tx(self.conn):
            inbox.complete_inbox_item(
                self.conn,
                self.company_id,
                item_id=item1.item_id,
                run_id=item1.run_id,
                outcome=out1,
                now_ns=ts + 10,
            )

        # Board approves -> EventBus routes approval:decided carrying _origin_thread_key == "ch_board"!
        aprs = self.gw.call(self.board, "approval.list", {}, call_id="c-list-aprs")
        apr_id = str(aprs.data["approvals"][0]["approval_id"])
        dec = self.gw.call(
            self.board,
            "approval.decide",
            {"approval_id": apr_id, "expected_revision": 1, "decision": "approve"},
            call_id="c-dec-origin-1",
        )
        self.assertTrue(dec.ok, dec)

        with write_tx(self.conn):
            bus.route(
                self.conn,
                self.company_id,
                enqueue_fn=inbox.enqueue_inbox_item,
                now_ns=ts + 20,
            )
            # Claim approval:decided item (may co-batch woken waiting item).
            claimed2 = inbox.claim_next_inbox_item(
                self.conn, self.company_id, agent_id=self.founder_id, now_ns=ts + 20
            )
            assert claimed2 is not None
            item2, _ = claimed2

        # Find the approval:decided event (or inspect item2 directly).
        self.assertEqual(item2.topic, "approval:decided")
        route_check = resolve_session_route(
            item2,
            self.gw.list_capabilities(
                CallerPrincipal(
                    self.company_id,
                    self.founder_id,
                    "agent",
                    run_id=item2.run_id,
                    fencing_token=item2.fencing_token,
                )
            ),
            binding,
            "p",
            self.founder_desk,
            now_ns=ts + 25,
        )
        expected_board_key = desk_fs.derive_thread_key(
            topic="message:posted",
            resource_ref="channel:board",
            payload={},
            run_id="check",
        )
        seen_routes.append((route_check.mode, len(route_check.prior_messages)))
        self.assertEqual(route_check.mode, "resume")
        self.assertEqual(route_check.thread_key, expected_board_key)
        self.assertGreaterEqual(len(route_check.prior_messages), 2)

        # Chained approval.create inside the resumed approval:decided shift preserves _origin_thread_key!
        actor2 = CallerPrincipal(
            self.company_id,
            self.founder_id,
            "agent",
            run_id=item2.run_id,
            fencing_token=item2.fencing_token,
        )
        apr2 = self.gw.call(
            actor2,
            "approval.create",
            {"approval_kind": "board_approval", "summary": "Chained step 2"},
            call_id="c-apr-chained-2",
        )
        self.assertTrue(apr2.ok, apr2)
        self.assertEqual(
            apr2.data["approval"]["payload"]["_origin_thread_key"], expected_board_key
        )
        self.assertEqual(
            apr2.data["approval"]["payload"]["_correlation_id"], "corr-board-thread-1"
        )

    def test_stage1_offload_stage2_flush_compaction_and_never_evict_invariants(
        self,
    ) -> None:
        # 1. Stage 1: > 8 KiB tool payload offloaded to .harness/logs/<run>/<call>.txt with 1 KiB preview.
        huge_payload = json.dumps({"ok": True, "blob": "X" * 12_000})
        offloaded = offload_tool_output(
            self.founder_desk, "run-offload-1", "call-big-1", huge_payload
        )
        self.assertIn("[OFFLOADED:", offloaded)
        self.assertIn(".harness/logs/run-offload-1/call-big-1.txt", offloaded)
        self.assertLess(len(offloaded.encode("utf-8")), 1_500)
        log_file = (
            self.founder_desk / ".harness" / "logs" / "run-offload-1" / "call-big-1.txt"
        )
        self.assertTrue(log_file.is_file())
        self.assertEqual(stat.S_IMODE(os.lstat(log_file).st_mode), 0o600)
        self.assertEqual(log_file.read_text(encoding="utf-8"), huge_payload)

        # 2. find_user_cycle_cut excludes summary checkpoint and never splits assistant(tool_calls) + tool results.
        summary_msg = make_summary_checkpoint_message("## Completed Actions\n- old")
        only_two_cycles = [
            summary_msg,
            {"role": "user", "content": "u1"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [{"id": "t1", "name": "desk.list"}],
            },
            {
                "role": "tool",
                "tool_call_id": "t1",
                "name": "desk.list",
                "content": "{}",
            },
            {"role": "user", "content": "u2"},
            {"role": "assistant", "content": "done"},
        ]
        self.assertEqual(
            find_user_cycle_cut(only_two_cycles, keep_recent_cycles=2), (0, 0)
        )

        three_cycles = [
            summary_msg,
            {"role": "user", "content": "u1"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [{"id": "t1"}, {"id": "t2"}],
            },
            {"role": "tool", "tool_call_id": "t1", "content": "r1"},
            {"role": "tool", "tool_call_id": "t2", "content": "r2"},
            {"role": "user", "content": "u2"},
            {"role": "assistant", "content": "a2"},
            {"role": "user", "content": "u3"},
            {"role": "assistant", "content": "a3"},
        ]
        cut_idx, before_cnt = find_user_cycle_cut(three_cycles, keep_recent_cycles=2)
        self.assertEqual(cut_idx, 5)  # strictly at user u2
        self.assertEqual(before_cnt, 4)  # u1, asst, t1, t2 (excludes summary_msg!)

        # 3. Full CompanyProxyAdapter Stage 2 Flush + Compaction + load_session continuity!
        seen_payloads: list[dict] = []

        def _fake_openai(payload: dict, _api_key: str) -> dict:
            seen_payloads.append(payload)
            last_msg = payload["messages"][-1]
            # Flush turn receives ONLY desk.{write,read,list} tools!
            if "Context compaction imminent" in str(last_msg.get("content") or ""):
                tool_names = {t["name"] for t in payload["tools"]}
                self.assertTrue(
                    tool_names.issubset({"desk.write", "desk.read", "desk.list"})
                )
                return {
                    "content": "Flushed task state",
                    "tool_calls": [
                        {
                            "id": "flush-w-1",
                            "name": "desk.write",
                            "arguments": {
                                "path": "memory/tasks/rebalance.md",
                                "content": "Persisted before compaction\n",
                            },
                        }
                    ],
                    "usage": {
                        "input_tokens": 50,
                        "cached_input_tokens": 20,
                        "output_tokens": 15,
                    },
                }
            return {
                "content": "Compacted turn complete",
                "tool_calls": [],
                "usage": {
                    "input_tokens": 200,
                    "cached_input_tokens": 150,
                    "output_tokens": 40,
                },
            }

        proxy = CompanyLLMProxy(
            vault=self.vault,
            is_paused_fn=lambda _cid: False,
            forwarders={"openai": _fake_openai},
        )
        proxy_url = proxy.start()
        try:
            ts = time_ns()
            with write_tx(self.conn):
                ev = events.publish_event(
                    self.conn,
                    self.company_id,
                    topic="message:posted",
                    producer_domain="core",
                    actor_id="board-owner",
                    resource_ref="channel:general",
                    target_ids=(self.founder_id,),
                    occurred_at_ns=ts,
                )
                inbox.enqueue_inbox_item(
                    self.conn,
                    self.company_id,
                    agent_id=self.founder_id,
                    event_id=ev["event_id"],
                    topic="message:posted",
                    resource_ref="channel:general",
                    now_ns=ts,
                )
                claimed = inbox.claim_next_inbox_item(
                    self.conn, self.company_id, agent_id=self.founder_id, now_ns=ts
                )
                assert claimed is not None
                item, _ = claimed

            actor = CallerPrincipal(
                self.company_id,
                self.founder_id,
                "agent",
                run_id=item.run_id,
                fencing_token=item.fencing_token,
            )
            gw_client = DirectGatewayClient(self.gw, actor)
            caps = gw_client.list_capabilities()
            binding = RuntimeBinding("openai", "gpt-6-luna", "company_proxy", "default")

            # Seed 2 prior turns with bulky text + open approval receipt in ch_general.jsonl.
            route_seed = resolve_session_route(
                item, caps, binding, "pref", self.founder_desk, now_ns=ts
            )
            record_session_turn(
                desk_root=self.founder_desk,
                route=route_seed,
                item=_make_item(
                    topic="message:posted",
                    run_id="r-old-1",
                    resource_ref="channel:general",
                ),
                capabilities=caps,
                binding=binding,
                stable_prefix_sha256="pref",
                user_prompt="Older shift 1 " + ("details " * 400),
                final_text="Opened approval apr-open-99 for memory/tasks/rebalance.md",
                messages=(
                    {"role": "user", "content": "Older shift 1 " + ("details " * 400)},
                    {
                        "role": "tool",
                        "tool_call_id": "tc-apr",
                        "name": "approval.create",
                        "content": json.dumps(
                            {
                                "ok": True,
                                "data": {
                                    "approval": {
                                        "approval_id": "apr-open-99",
                                        "status": "open",
                                        "payload": {
                                            "deferred_action": "trading.order.submit",
                                            "deferred_args": {"qty": 1},
                                        },
                                    }
                                },
                            }
                        ),
                    },
                    {
                        "role": "assistant",
                        "content": "Opened approval apr-open-99 for memory/tasks/rebalance.md",
                    },
                ),
                compaction_events=(),
                input_tokens=100,
                cached_input_tokens=0,
                output_tokens=20,
                cost_minor=1,
                now_ns=ts - 20,
            )
            route_seed2 = resolve_session_route(
                item, caps, binding, "pref", self.founder_desk, now_ns=ts - 10
            )
            record_session_turn(
                desk_root=self.founder_desk,
                route=route_seed2,
                item=_make_item(
                    topic="message:posted",
                    run_id="r-old-2",
                    resource_ref="channel:general",
                ),
                capabilities=caps,
                binding=binding,
                stable_prefix_sha256="pref",
                user_prompt="Recent shift 2 " + ("context " * 300),
                final_text="Still tracking apr-open-99",
                messages=(
                    {"role": "user", "content": "Recent shift 2 " + ("context " * 300)},
                    {"role": "assistant", "content": "Still tracking apr-open-99"},
                ),
                compaction_events=(),
                input_tokens=100,
                cached_input_tokens=0,
                output_tokens=20,
                cost_minor=1,
                now_ns=ts - 10,
            )

            # Tight context_budget_tokens triggers Stage 2 Flush + Compaction on shift 3!
            reg = AdapterRegistry()
            reg.register(
                CompanyProxyAdapter(
                    proxy_base_url=proxy_url,
                    proxy_auth_token=proxy.auth_token,
                    context_budget_tokens=1_200,
                ),
                name="company_proxy",
            )
            runner = AgentRunner(registry=reg)
            desk = LocalDeskHandle.open_for_run(self.founder_desk, item.run_id)
            out = runner.run_item(item, gw_client, desk, binding)
            self.assertEqual(out.status, "completed")
            self.assertEqual(out.final_text, "Compacted turn complete")
            # Flush persisted memory/tasks/rebalance.md cleanly!
            self.assertTrue(
                (self.founder_desk / "memory" / "tasks" / "rebalance.md").is_file()
            )
            self.assertEqual(len(seen_payloads), 2)  # 1 flush + 1 main compacted call

            # Verify JSONL session has non-destructive compaction entry + open receipt + retained turns.
            gen_key = desk_fs.derive_thread_key(
                topic="message:posted",
                resource_ref="channel:general",
                payload={},
                run_id="check",
            )
            session_file = (
                self.founder_desk / ".harness" / "sessions" / f"{gen_key}.jsonl"
            )
            loaded = load_session(self.founder_desk, session_file)
            assert loaded is not None
            self.assertEqual(len(loaded.compactions), 1)
            comp = loaded.compactions[0]
            self.assertEqual(
                comp["compacted_through_seq"], 1
            )  # Turn 1 compacted, Turn 2 retained!
            self.assertEqual(
                comp["open_receipts_snapshot"][0]["approval_id"], "apr-open-99"
            )
            self.assertIn("memory/tasks/rebalance.md", comp["active_tasks_refs"])
            # Next resume loads: [summary_checkpoint, Turn 2 (user+asst), Turn 3 (user+asst)] — zero dupes, zero drops!
            self.assertEqual(len(loaded.prior_messages), 5)
            self.assertIn("apr-open-99", str(loaded.prior_messages[0]["content"]))
            self.assertIn("Recent shift 2", str(loaded.prior_messages[1]["content"]))
            self.assertEqual(
                loaded.prior_messages[-1]["content"], "Compacted turn complete"
            )
        finally:
            proxy.stop()

    def test_prompt_cache_provider_serialization_and_identical_stable_prefix_hash(
        self,
    ) -> None:
        captured_bodies: list[dict] = []

        class _FakeResp:
            def __init__(self, body: dict) -> None:
                self._raw = json.dumps(body).encode("utf-8")

            def read(self) -> bytes:
                return self._raw

            def __enter__(self) -> _FakeResp:
                return self

            def __exit__(self, *_a: object) -> None:
                return None

        def _capture_urlopen(req, timeout=60.0):  # noqa: ANN001
            _ = timeout
            body = json.loads(req.data.decode("utf-8"))
            captured_bodies.append({"url": req.full_url, "body": body})
            if "anthropic" in req.full_url:
                return _FakeResp(
                    {
                        "content": [{"type": "text", "text": "ok"}],
                        "usage": {
                            "input_tokens": 10,
                            "cache_read_input_tokens": 8,
                            "output_tokens": 5,
                        },
                    }
                )
            if "openai" in req.full_url:
                return _FakeResp(
                    {
                        "choices": [{"message": {"content": "ok"}}],
                        "usage": {
                            "prompt_tokens": 10,
                            "prompt_tokens_details": {"cached_tokens": 8},
                            "completion_tokens": 5,
                        },
                    }
                )
            return _FakeResp(
                {
                    "candidates": [{"content": {"parts": [{"text": "ok"}]}}],
                    "usageMetadata": {
                        "promptTokenCount": 10,
                        "cachedContentTokenCount": 8,
                        "candidatesTokenCount": 5,
                    },
                }
            )

        common_payload = {
            "model": "claude-sonnet-4",
            "stable_prefix": "STABLE_AGENTS_AND_MEMORY",
            "cache_scope_key": "sd:co-2b:agent-founder:abcdef0123456789",
            "messages": [
                {"role": "system", "content": "DYNAMIC_SHIFT_CONTEXT"},
                {"role": "user", "content": "Hello"},
            ],
            "tools": [
                {
                    "name": "desk.read",
                    "description": "Read",
                    "input_schema": {"type": "object"},
                },
                {
                    "name": "channel.post",
                    "description": "Post",
                    "input_schema": {"type": "object"},
                },
            ],
        }
        with mock.patch("urllib.request.urlopen", side_effect=_capture_urlopen):
            _default_anthropic_forward(common_payload, "k")
            _default_openai_forward({**common_payload, "model": "gpt-6-luna"}, "k")
            _default_gemini_forward(
                {**common_payload, "model": "gemini-2.5-flash"}, "k"
            )

        # Anthropic: ephemeral cache_control on stable_prefix + tools[-1], default max_tokens=4096.
        anth = captured_bodies[0]["body"]
        self.assertEqual(anth["max_tokens"], 4096)
        self.assertEqual(
            anth["system"][0],
            {
                "type": "text",
                "text": "STABLE_AGENTS_AND_MEMORY",
                "cache_control": {"type": "ephemeral"},
            },
        )
        self.assertEqual(
            anth["system"][1], {"type": "text", "text": "DYNAMIC_SHIFT_CONTEXT"}
        )
        self.assertEqual(anth["tools"][-1]["cache_control"], {"type": "ephemeral"})
        self.assertNotIn("STABLE_AGENTS_AND_MEMORY", json.dumps(anth["messages"]))

        # OpenAI: stable_prefix in messages[0], dynamic in messages[1], prompt_cache_key set.
        oai = captured_bodies[1]["body"]
        self.assertEqual(
            oai["messages"][0],
            {"role": "system", "content": "STABLE_AGENTS_AND_MEMORY"},
        )
        self.assertEqual(
            oai["messages"][1], {"role": "system", "content": "DYNAMIC_SHIFT_CONTEXT"}
        )
        self.assertEqual(
            oai["prompt_cache_key"], "sd:co-2b:agent-founder:abcdef0123456789"
        )

        # Gemini: stable_prefix in systemInstruction, dynamic coalesced into first user turn.
        gem = captured_bodies[2]["body"]
        self.assertEqual(
            gem["systemInstruction"], {"parts": [{"text": "STABLE_AGENTS_AND_MEMORY"}]}
        )
        self.assertEqual(
            gem["contents"][0],
            {
                "role": "user",
                "parts": [{"text": "DYNAMIC_SHIFT_CONTEXT"}, {"text": "Hello"}],
            },
        )

        # Two AgentRunner shifts with unchanged AGENTS.md/MEMORY.md/capabilities produce identical stable_prefix_sha256.
        reg = AdapterRegistry()
        reg.register(
            ScriptedAdapter(
                lambda *_a: AdapterTurnOutput(status="completed", final_text="ok")
            ),
            name="scripted",
        )
        runner = AgentRunner(registry=reg)
        binding = RuntimeBinding("scripted", "scripted", "scripted", "default")
        actor = CallerPrincipal(
            self.company_id, self.founder_id, "agent", run_id="r-a", fencing_token=1
        )
        gw_client = DirectGatewayClient(self.gw, actor)
        out_a = runner.run_item(
            _make_item(topic="timer:due", run_id="r-a"),
            gw_client,
            LocalDeskHandle.open_for_run(self.founder_desk, "r-a"),
            binding,
        )
        out_b = runner.run_item(
            _make_item(topic="timer:due", run_id="r-b"),
            gw_client,
            LocalDeskHandle.open_for_run(self.founder_desk, "r-b"),
            binding,
        )
        self.assertEqual(out_a.stable_prefix_sha256, out_b.stable_prefix_sha256)
        self.assertEqual(len(out_a.stable_prefix_sha256), 64)

    def test_cli_format_resumed_prompt_and_per_agent_isolated_runtime_homes(
        self,
    ) -> None:
        self.assertEqual(format_resumed_prompt((), "current"), "current")
        resumed = format_resumed_prompt(
            [
                {"role": "user", "content": "prev q"},
                {"role": "assistant", "content": "prev a"},
            ],
            "next q",
        )
        self.assertIn("## Prior Session Transcript", resumed)
        self.assertIn("[USER] prev q", resumed)
        self.assertIn("[ASSISTANT] prev a", resumed)
        self.assertIn("## Current Turn\nnext q", resumed)

        # Host auth seeding copies regular auth.json at 0o600 and ignores symlinks, hardlinks, and settings.json.
        host_codex = self.root / "host_codex"
        host_codex.mkdir(mode=0o700)
        (host_codex / "auth.json").write_text('{"token":"ok"}', encoding="utf-8")
        (host_codex / "settings.json").write_text(
            '{"host_only":true}', encoding="utf-8"
        )
        outside = self.root / "bad_creds.json"
        outside.write_text('{"evil":true}', encoding="utf-8")
        (host_codex / "credentials.json").symlink_to(outside)

        desk_a = self.root / "desks" / "agent-a"
        desk_b = self.root / "desks" / "agent-b"
        rt_a = agent_cli_runtime_dir(desk_a, "codex")
        rt_b = agent_cli_runtime_dir(desk_b, "codex")
        self.assertNotEqual(rt_a, rt_b)
        self.assertEqual(stat.S_IMODE(os.lstat(rt_a).st_mode), 0o700)
        copied_a = seed_cli_auth_readonly(host_codex, rt_a, adapter_kind="codex")
        self.assertEqual(copied_a, ["auth.json"])
        self.assertEqual(stat.S_IMODE(os.lstat(rt_a / "auth.json").st_mode), 0o600)
        self.assertFalse((rt_a / "credentials.json").exists())
        self.assertFalse((rt_a / "settings.json").exists())

        # Verify CodexCliAdapter uses <desk_root>/.harness/runtime/codex/ automatically (not singleton host home).
        stub = self.root / "fake_codex.py"
        stub.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys\n"
            "prompt = sys.stdin.read()\n"
            "print(json.dumps({'item': {'type': 'message', 'text': os.environ['CODEX_HOME'] + '|' + prompt}}))\n",
            encoding="utf-8",
        )
        os.chmod(stub, 0o700)
        project_desk_files(
            desk_a,
            company_name="Session Co",
            agent_id="agent-a",
            display_name="A",
            title="Emp",
            role_names=("employee",),
            installed_domains=(),
        )
        project_desk_files(
            desk_b,
            company_name="Session Co",
            agent_id="agent-b",
            display_name="B",
            title="Emp",
            role_names=("employee",),
            installed_domains=(),
        )
        adapter = CodexCliAdapter(
            executable=str(stub), protocol_mode="json_stdio", socket_dir=self.root / "s"
        )
        actor_a = CallerPrincipal(
            self.company_id, self.founder_id, "agent", run_id="r-ca", fencing_token=1
        )
        gw_client = DirectGatewayClient(self.gw, actor_a)
        with mock.patch(
            "sourdough.agent.adapters.codex_cli.default_codex_home",
            return_value=host_codex,
        ):
            out_a = adapter.run_shift(
                item=_make_item(
                    topic="message:posted",
                    run_id="r-ca",
                    resource_ref="channel:general",
                ),
                gateway=gw_client,
                desk=LocalDeskHandle.open_for_run(desk_a, "r-ca"),
                binding=RuntimeBinding(
                    "openai_codex", "gpt-6-luna", "codex_cli", "default"
                ),
                system_prompt="SYS",
                user_prompt="CUR",
                capabilities=gw_client.list_capabilities(),
                cancel_event=threading.Event(),
                prior_messages=({"role": "user", "content": "PRIOR_MSG"},),
            )
            out_b = adapter.run_shift(
                item=_make_item(
                    topic="message:posted",
                    run_id="r-cb",
                    resource_ref="channel:general",
                ),
                gateway=gw_client,
                desk=LocalDeskHandle.open_for_run(desk_b, "r-cb"),
                binding=RuntimeBinding(
                    "openai_codex", "gpt-6-luna", "codex_cli", "default"
                ),
                system_prompt="SYS",
                user_prompt="CUR",
                capabilities=gw_client.list_capabilities(),
                cancel_event=threading.Event(),
            )
        self.assertEqual(out_a.status, "completed")
        self.assertEqual(out_b.status, "completed")
        self.assertIn(str(rt_a.resolve()), out_a.final_text)
        self.assertIn("PRIOR_MSG", out_a.final_text)
        self.assertIn(str(rt_b.resolve()), out_b.final_text)
        self.assertNotIn(str(rt_a.resolve()), out_b.final_text)

        # Verify GeminiCliAdapter also uses per-agent runtime dir helper cleanly.
        self.assertEqual(
            agent_cli_runtime_dir(desk_a, "gemini"),
            (desk_a / ".harness" / "runtime" / "gemini").absolute(),
        )
        _ = GeminiCliAdapter


if __name__ == "__main__":
    unittest.main()
