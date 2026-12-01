"""Deterministic ($0) regression tests for Hardening Phases 1-5 (B-1..B-12, locks, SSOT, observability, portability)."""

from __future__ import annotations

import datetime
import json
import os
import socket
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from time import time_ns
from typing import Any

from sourdough.agent import (
    AdapterRegistry,
    AdapterTurnOutput,
    AgentRunner,
    LocalDeskHandle,
    ScriptedAdapter,
)
from sourdough.agent.compaction import extract_open_receipts
from sourdough.agent.dreamer import DreamRunner, _StagingGatewayClient
from sourdough.agent.gateway_client import (
    UdsGatewayBridgeServer,
    _MAX_LINE_BYTES,
)
from sourdough.agent.sessions import (
    load_session,
    make_summary_checkpoint_message,
    resolve_session_route,
)
from sourdough.company import (
    CompanyGateway,
    CompanyLLMProxy,
    InMemoryCompanyVault,
    access,
    events,
    inbox,
    interactions,
    llm_proxy,
    timers,
    workplace,
)
from sourdough.company.control_plane import projections
from sourdough.company.control_plane.web_bridge import ClientWebBridge
from sourdough.errors import DomainRefused
from sourdough.foundation import desk_fs
from sourdough.foundation.contracts import (
    ActionHints,
    CallerPrincipal,
    CapabilityCatalog,
    ConnectorResult,
    DomainActionSpec,
    DomainSettlement,
    InboxItem,
    PreparedExternalCall,
    RuntimeBinding,
)
from sourdough.foundation.storage import (
    WriterLease,
    initialize_core_schema,
    open_writer,
    write_tx,
)
from sourdough.resident import ResidentCompanyService


class Phase1HardeningTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.store_path = self.root / "company.sqlite"
        self.conn = open_writer(self.store_path)
        initialize_core_schema(self.conn)
        self.vault = InMemoryCompanyVault()
        self.interrupted_callbacks: list[tuple[str, list[str], str]] = []
        self.gateway = CompanyGateway(
            conn=self.conn,
            store_dir=self.root,
            vault=self.vault,
            on_pause_interrupt=lambda cid,
            runs,
            cause: self.interrupted_callbacks.append((cid, list(runs), cause)),
        )
        with write_tx(self.conn):
            boot = workplace.found_company(
                self.conn,
                company_name="Hardening Co",
                store_dir=self.root,
                initial_capital_minor=1_000_000,
                founder_runtime_binding={
                    "provider": "openai",
                    "model": "gpt-6.2-sol",
                    "adapter": "openai_api",
                    "profile_id": "default",
                },
            )
            emp = workplace.hire_employee(
                self.conn,
                boot["company"]["principal_id"],
                hired_by=boot["founder"]["principal_id"],
                display_name="Analyst",
                title="Analyst",
                role_names=("employee",),
                runtime_binding={
                    "provider": "scripted",
                    "model": "scripted",
                    "adapter": "scripted",
                    "profile_id": "default",
                },
                store_dir=self.root,
            )
        self.cid = str(boot["company"]["principal_id"])
        self.board_id = str(boot["board"]["principal_id"])
        self.founder_id = str(boot["founder"]["principal_id"])
        self.analyst_id = str(emp["principal"]["principal_id"])
        self.founder_desk = Path(str(boot["founder"]["desk_path"])).absolute()
        self.analyst_desk = Path(str(emp["principal"]["desk_path"])).absolute()
        self.board = CallerPrincipal(
            company_id=self.cid, principal_id=self.board_id, kind="board"
        )

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def test_b1_stage_list_returns_memory_and_session_entries(self) -> None:
        stage = self.root / "stage_b1"
        desk_fs.write_private_file(stage, "MEMORY.md", "# Index\n- fact\n")
        desk_fs.write_private_file(stage, "memory/topics/alpha.md", "# Alpha\n")
        sess_dir = desk_fs.ensure_private_dir(
            stage / ".harness" / "sessions", root_boundary=stage
        )
        desk_fs.write_text_atomic(stage, sess_dir / "ch_general.jsonl", "{}\n")

        gw = _StagingGatewayClient(stage)
        resp = gw.call("stage.list", {}, call_id="sl-1")
        self.assertTrue(resp.ok, resp.error_message)
        paths = [e["path"] for e in resp.data["entries"]]
        self.assertIn("MEMORY.md", paths)
        self.assertIn("memory/topics/alpha.md", paths)
        self.assertIn(".harness/sessions/ch_general.jsonl", paths)
        self.assertEqual(resp.data["entries"], resp.data["files"])
        self.assertEqual(resp.data["total_files"], 3)
        for entry in resp.data["entries"]:
            self.assertIn("modified_at_ns", entry)

    def test_b2_anthropic_and_gemini_coalesce_adjacent_same_role_and_drop_empty_assistant(
        self,
    ) -> None:
        msgs = [
            {"role": "system", "content": "DYN_CTX"},
            {"role": "user", "content": "first user"},
            {"role": "assistant", "content": ""},
            {"role": "user", "content": "second user"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "tc1",
                        "name": "desk.read",
                        "arguments": {"path": "MEMORY.md"},
                    }
                ],
            },
            {
                "role": "tool",
                "tool_call_id": "tc1",
                "name": "desk.read",
                "content": '{"ok":true}',
            },
            {"role": "user", "content": "followup after tool"},
        ]
        orig_to_wire = {"desk.read": "desk__read"}
        sys_txt, anth_msgs = llm_proxy._serialize_anthropic_messages(  # noqa: SLF001
            msgs, orig_to_wire
        )
        self.assertEqual(sys_txt, "DYN_CTX")
        # Adjacent user+user (after empty assistant dropped) and tool_result+user MUST coalesce!
        for idx in range(1, len(anth_msgs)):
            self.assertNotEqual(anth_msgs[idx - 1]["role"], anth_msgs[idx]["role"])
        self.assertEqual(anth_msgs[0]["role"], "user")
        self.assertEqual(len(anth_msgs[0]["content"]), 2)
        self.assertEqual(anth_msgs[-1]["role"], "user")
        self.assertEqual(len(anth_msgs[-1]["content"]), 2)

        gem_sys, gem_contents = llm_proxy._serialize_gemini_contents(  # noqa: SLF001
            msgs, orig_to_wire
        )
        self.assertEqual(gem_sys, "DYN_CTX")
        for idx in range(1, len(gem_contents)):
            self.assertNotEqual(
                gem_contents[idx - 1]["role"], gem_contents[idx]["role"]
            )

    def test_b3_compacted_through_seq_monotonic_and_corrupt_session_archived(
        self,
    ) -> None:
        sess_dir = desk_fs.ensure_private_dir(
            self.founder_desk / ".harness" / "sessions",
            root_boundary=self.founder_desk,
        )
        sess_file = sess_dir / "ch_general.jsonl"
        # Headerless corrupt file MUST be archived cleanly before returning fresh route.
        sess_file.write_text('{"type":"turn","seq":1}\n', encoding="utf-8")
        item = InboxItem(
            item_id="i1",
            company_id=self.cid,
            agent_id=self.founder_id,
            event_id="e1",
            topic="message:posted",
            priority_tier=1,
            resource_ref="channel:general",
            payload={},
            correlation_id="c1",
            causation_id=None,
            loop_depth=0,
            run_id="run-1",
            fencing_token=1,
        )
        route = resolve_session_route(
            item,
            CapabilityCatalog(authorized=(), requestable_actions=()),
            RuntimeBinding("scripted", "scripted", "scripted", "default"),
            "abc",
            self.founder_desk,
        )
        self.assertEqual(route.mode, "fresh")
        self.assertEqual(route.rollover_reason, "corrupt_session_archived")
        archived = list((sess_dir / ".archive").glob("ch_general_corrupt_*.jsonl"))
        self.assertEqual(len(archived), 1)

        # Monotonic compacted_through_seq even if a later compaction entry has 0.
        lines = [
            json.dumps(
                {
                    "v": 1,
                    "type": "session_header",
                    "session_id": "s1",
                    "thread_key": "ch_general",
                    "created_at_ns": 10,
                    "capability_digest": "d",
                    "authorized_actions": [],
                    "authorized_resources": {},
                    "runtime_binding": {
                        "provider": "scripted",
                        "model": "scripted",
                        "adapter": "scripted",
                    },
                }
            ),
            json.dumps(
                {
                    "v": 1,
                    "type": "compaction",
                    "timestamp_ns": 20,
                    "compacted_through_seq": 5,
                    "summary_markdown": "first summary",
                }
            ),
            json.dumps(
                {
                    "v": 1,
                    "type": "compaction",
                    "timestamp_ns": 30,
                    "compacted_through_seq": 0,
                    "summary_markdown": "second summary",
                }
            ),
        ]
        sess_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
        loaded = load_session(self.founder_desk, sess_file)
        assert loaded is not None
        self.assertEqual(loaded.compacted_through_seq, 5)
        chk = make_summary_checkpoint_message("sum", compacted_through_seq=5)
        self.assertEqual(chk["_sourdough_compacted_through_seq"], 5)

    def test_b4_c1_agent_pause_isolates_interrupts_and_blocks_gateway_and_proxy(
        self,
    ) -> None:
        now = time_ns()
        # Claim active shift ONLY for founder; analyst has NO active shift.
        with write_tx(self.conn):
            ev = events.publish_event(
                self.conn,
                self.cid,
                topic="message:posted",
                producer_domain="core",
                actor_id=self.board_id,
                resource_ref="channel:general",
                target_ids=(self.founder_id,),
                correlation_id="c-p",
                payload={},
                occurred_at_ns=now,
            )
            inbox.enqueue_inbox_item(
                self.conn,
                self.cid,
                agent_id=self.founder_id,
                event_id=ev["event_id"],
                topic="message:posted",
                priority_tier=1,
                resource_ref="channel:general",
                payload={},
                correlation_id="c-p",
                now_ns=now,
            )
            claimed_pair = inbox.claim_next_inbox_item(
                self.conn, self.cid, agent_id=self.founder_id, now_ns=now
            )
        assert claimed_pair is not None
        founder_item, _row = claimed_pair

        # Pausing idle analyst MUST NOT fire on_pause_interrupt([]) (which would kill founder!).
        r_pause_analyst = self.gateway.call(
            self.board,
            "pause.activate",
            {"scope_ref": f"agent:{self.analyst_id}", "reason": "pause idle analyst"},
            call_id="pause-analyst-1",
        )
        self.assertTrue(r_pause_analyst.ok, r_pause_analyst.error_message)
        self.assertEqual(self.interrupted_callbacks, [])

        # Founder can still call Gateway while analyst is paused!
        founder_caller = CallerPrincipal(
            company_id=self.cid,
            principal_id=self.founder_id,
            kind="agent",
            run_id=founder_item.run_id,
            fencing_token=founder_item.fencing_token,
        )
        r_ok = self.gateway.call(founder_caller, "company.status", {}, call_id="st-1")
        self.assertTrue(r_ok.ok, r_ok.error_message)

        # Pausing founder interrupts ONLY founder's run_id and blocks founder's Gateway calls.
        r_pause_founder = self.gateway.call(
            self.board,
            "pause.activate",
            {"scope_ref": f"agent:{self.founder_id}", "reason": "pause founder"},
            call_id="pause-founder-1",
        )
        self.assertTrue(r_pause_founder.ok)
        self.assertEqual(len(self.interrupted_callbacks), 1)
        self.assertEqual(self.interrupted_callbacks[0][1], [founder_item.run_id])

        # Verify CompanyLLMProxy rejects paused agent with 423.
        proxy = CompanyLLMProxy(
            vault=self.vault,
            is_paused_fn=lambda _c: False,
            is_agent_paused_fn=lambda _c, aid: aid == self.founder_id,
            verify_run_fn=lambda *_a: {
                "provider": "openai",
                "model": "gpt-6.2-sol",
                "adapter": "openai_api",
            },
            forwarders={"openai": lambda _p, _k: {"content": "ok", "tool_calls": []}},
        )
        base_url = proxy.start()
        try:
            body = json.dumps(
                {
                    "company_id": self.cid,
                    "agent_id": self.founder_id,
                    "run_id": "r1",
                    "fencing_token": 1,
                    "provider": "openai",
                    "model": "gpt-6.2-sol",
                    "messages": [{"role": "user", "content": "hi"}],
                }
            ).encode("utf-8")
            req = urllib.request.Request(
                f"{base_url}/v1/inference",
                data=body,
                headers={
                    "Authorization": f"Bearer {proxy.auth_token}",
                    "Content-Type": "application/json",
                },
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req, timeout=5.0)
            self.assertEqual(ctx.exception.code, 423)
            ctx.exception.close()
        finally:
            proxy.stop()

    def test_b7_proxy_accepts_openai_api_alias_and_pins_tier4_strictly_to_dream_model(
        self,
    ) -> None:
        old_key = os.environ.get("OPENAI_API_KEY")
        os.environ["OPENAI_API_KEY"] = "test-b7-mock-token"
        seen: list[str] = []
        mode = ["normal"]

        def _verify(_c: str, _a: str, _r: str, _f: int) -> dict[str, Any]:
            base = {
                "provider": "openai",
                "model": "gpt-6.2-sol",
                "adapter": "openai_api",
            }
            if mode[0] == "dream":
                base["dream_adapter"] = "company_proxy"
                base["dream_model"] = "gpt-6-luna"
            return base

        proxy = CompanyLLMProxy(
            vault=self.vault,
            is_paused_fn=lambda _c: False,
            verify_run_fn=_verify,
            forwarders={
                "openai": lambda p, _k: (
                    seen.append(str(p["model"])) or {"content": "ok", "tool_calls": []}
                )
            },
        )
        base_url = proxy.start()
        try:

            def _post(model_name: str) -> int:
                req = urllib.request.Request(
                    f"{base_url}/v1/inference",
                    data=json.dumps(
                        {
                            "company_id": self.cid,
                            "agent_id": self.founder_id,
                            "run_id": "r-b7",
                            "fencing_token": 1,
                            "provider": "openai",
                            "model": model_name,
                            "messages": [{"role": "user", "content": "hi"}],
                        }
                    ).encode("utf-8"),
                    headers={
                        "Authorization": f"Bearer {proxy.auth_token}",
                        "Content-Type": "application/json",
                    },
                    method="POST",
                )
                try:
                    with urllib.request.urlopen(req, timeout=5.0) as resp:
                        return int(resp.status)
                except urllib.error.HTTPError as exc:
                    code = int(exc.code)
                    exc.close()
                    return code

            # Normal Tier 0-3 run with pinned adapter="openai_api" MUST succeed (200 OK).
            self.assertEqual(_post("gpt-6.2-sol"), 200)
            # Active Tier 4 Dream run MUST allow dream_model ("gpt-6-luna") and REJECT flagship ("gpt-6.2-sol")!
            mode[0] = "dream"
            self.assertEqual(_post("gpt-6.2-sol"), 403)
            self.assertEqual(_post("gpt-6-luna"), 200)
            self.assertEqual(seen, ["gpt-6.2-sol", "gpt-6-luna"])
        finally:
            proxy.stop()
            if old_key is None:
                os.environ.pop("OPENAI_API_KEY", None)
            else:
                os.environ["OPENAI_API_KEY"] = old_key

    def test_b5_c5_projections_surface_active_inbox_and_open_approvals_behind_history(
        self,
    ) -> None:
        base_ts = 1_796_000_000_000_000_000
        with write_tx(self.conn):
            # Create 1 old open approval + 220 newer approved rows.
            old_open = interactions.create_approval(
                self.conn,
                self.cid,
                approval_kind="board_approval",
                requester_id=self.founder_id,
                payload={"summary": "Old open approval"},
                now_ns=base_ts,
            )
            for i in range(220):
                apr = interactions.create_approval(
                    self.conn,
                    self.cid,
                    approval_kind="board_approval",
                    requester_id=self.founder_id,
                    payload={"summary": f"Closed #{i}"},
                    now_ns=base_ts + i + 1,
                )
                interactions.decide_approval(
                    self.conn,
                    self.cid,
                    approval_id=apr["approval_id"],
                    decider_id=self.board_id,
                    expected_revision=1,
                    decision="approve",
                    now_ns=base_ts + i + 1,
                )
            # Create 1 old waiting inbox item + 320 newer done inbox items.
            ev0 = events.publish_event(
                self.conn,
                self.cid,
                topic="message:posted",
                producer_domain="core",
                actor_id=self.board_id,
                resource_ref="channel:general",
                target_ids=(self.founder_id,),
                correlation_id="c-old",
                payload={},
                occurred_at_ns=base_ts,
            )
            w_item = inbox.enqueue_inbox_item(
                self.conn,
                self.cid,
                agent_id=self.founder_id,
                event_id=ev0["event_id"],
                topic="message:posted",
                priority_tier=1,
                resource_ref="channel:general",
                payload={},
                correlation_id="c-old",
                now_ns=base_ts,
            )
            self.conn.execute(
                "UPDATE inbox SET state = 'waiting' WHERE company_id = ? AND item_id = ?",
                (self.cid, w_item["item_id"]),
            )
            for i in range(320):
                ev_id = f"ev-done-{i}"
                self.conn.execute(
                    """INSERT INTO event (
                           event_id, company_id, topic, producer_domain, actor_id,
                           resource_ref, target_ids_json, correlation_id, causation_id,
                           loop_depth, payload_json, occurred_at_ns
                       ) VALUES (?, ?, 'timer:due', 'core', ?, 'timer:x', '[]', 'c', NULL, 0, '{}', ?)""",
                    (ev_id, self.cid, self.board_id, base_ts + i + 10),
                )
                self.conn.execute(
                    """INSERT INTO inbox (
                           item_id, company_id, agent_id, event_id, topic, priority_tier,
                           resource_ref, payload_json, correlation_id, causation_id, loop_depth,
                           state, attempt_count, next_attempt_at_ns, created_at_ns, updated_at_ns
                       ) VALUES (?, ?, ?, ?, 'timer:due', 1, 'timer:x', '{}', 'c', NULL, 0, 'done', 1, ?, ?, ?)""",
                    (
                        f"done-{i}",
                        self.cid,
                        self.founder_id,
                        ev_id,
                        base_ts + i + 10,
                        base_ts + i + 10,
                        base_ts + i + 10,
                    ),
                )
            # Pause analyst individually.
            access.activate_pause(
                self.conn,
                self.cid,
                triggered_by=self.board_id,
                reason="individual pause",
                scope_ref=f"agent:{self.analyst_id}",
                now_ns=base_ts + 500,
            )

        apr_proj = projections.build_approvals_projection(self.conn, self.cid)
        open_ids = {p["approval_id"] for p in apr_proj["pending"]}
        self.assertIn(old_open["approval_id"], open_ids)

        graph = projections.build_agents_graph_projection(self.conn, self.cid)
        by_id = {n["agent_id"]: n for n in graph["nodes"]}
        self.assertEqual(by_id[self.founder_id]["live_status"], "waiting")
        self.assertEqual(by_id[self.analyst_id]["live_status"], "paused")

        detail = projections.build_agent_detail_projection(
            self.conn, self.cid, self.founder_id
        )
        self.assertEqual(detail["profile"]["live_status"], "waiting")

    def test_b6_b10_c2_and_boundary_hygiene(self) -> None:
        # B-6: WriterLease.verify_for handles non-canonical symlinked path.
        link_dir = self.root / "sym_dir"
        target_dir = self.root / "real_dir"
        target_dir.mkdir(parents=True, exist_ok=True)
        link_dir.symlink_to(target_dir)
        store_real = target_dir / "c.sqlite"
        store_real.write_text("", encoding="utf-8")
        lease = WriterLease(
            store_real, self.cid, lease_directory=self.root / "leases_b6"
        ).acquire()
        try:
            lease.verify_for(link_dir / "c.sqlite", self.cid)
        finally:
            lease.release()

        # C-2: _desk_opener exception MUST settle inbox item cleanly (never strand 'running').
        now = time_ns()
        with write_tx(self.conn):
            ev = events.publish_event(
                self.conn,
                self.cid,
                topic="message:posted",
                producer_domain="core",
                actor_id=self.board_id,
                resource_ref="channel:general",
                target_ids=(self.analyst_id,),
                correlation_id="c-c2",
                payload={},
                occurred_at_ns=now,
            )
            inbox.enqueue_inbox_item(
                self.conn,
                self.cid,
                agent_id=self.analyst_id,
                event_id=ev["event_id"],
                topic="message:posted",
                priority_tier=1,
                resource_ref="channel:general",
                payload={},
                correlation_id="c-c2",
                now_ns=now,
            )

        def _failing_opener(_p: Path, _rid: str) -> Any:
            raise OSError("disk offline")

        reg = AdapterRegistry()
        reg.register(
            ScriptedAdapter(lambda *_a: AdapterTurnOutput(status="completed")),
            name="scripted",
        )
        disp = inbox.CompanyDispatcher(
            conn=self.conn,
            company_id=self.cid,
            gateway=self.gateway,
            runner=AgentRunner(registry=reg),
            desk_opener=_failing_opener,
            vault=self.vault,
            store_dir=self.root,
        )
        stepped = disp.step(now_ns=now)
        assert stepped is not None
        _item, out = stepped
        self.assertEqual(out.status, "transient_error")
        running_n = self.conn.execute(
            "SELECT COUNT(*) AS n FROM inbox WHERE company_id = ? AND state = 'running'",
            (self.cid,),
        ).fetchone()["n"]
        self.assertEqual(int(running_n), 0)

        # B-10: Missing Vault key in two-phase Outbox settles 'failed' (never strands 'dispatch_started').
        class _DummyConn:
            plugin_name = "dummy_ext"

            def execute(self, *_a: Any) -> ConnectorResult:
                return ConnectorResult(status="settled", external_ref="ext-1")

            def reconcile(self, *_a: Any) -> ConnectorResult:
                return ConnectorResult(status="failed", external_ref=None)

        class _DummyDomain:
            domain_name = "dummy"
            version = "1.0.0"

            def schema_pack(self) -> tuple[str, ...]:
                return ()

            def skills(self) -> dict[str, str]:
                return {}

            def event_topics(self) -> tuple[str, ...]:
                return ()

            def projections(self) -> tuple[Any, ...]:
                return ()

            def actions(self) -> tuple[DomainActionSpec, ...]:
                return (
                    DomainActionSpec(
                        action="dummy.send",
                        description="Send dummy request",
                        hints=ActionHints(),
                        is_external_write_sink=True,
                        input_schema={"type": "object"},
                        connector_plugin="dummy_ext",
                        connector_operation="send",
                        prepare=lambda _ctx, _actor, _args: PreparedExternalCall(
                            resource_ref="connector:sandbox:dummy_ext",
                            idempotency_key="idem-1",
                            connector_payload={},
                        ),
                        settle=lambda _ctx, res: DomainSettlement(
                            output={"settled": res.status},
                        ),
                    ),
                )

        self.gateway.register_connector(
            _DummyConn(),
            company_id=self.cid,
            environment="sandbox",
            vault_key_ref="envref:NONEXISTENT_MISSING_KEY_XYZ",
        )
        self.gateway.register_domain(_DummyDomain(), company_id=self.cid)
        resp_ext = self.gateway.call(
            self.board,
            "dummy.send",
            {"environment": "sandbox"},
            call_id="ext-missing-key-1",
        )
        self.assertFalse(resp_ext.ok)
        row_gc = self.conn.execute(
            "SELECT effect_state FROM gateway_call WHERE company_id = ? AND call_id = ?",
            (self.cid, "ext-missing-key-1"),
        ).fetchone()
        self.assertEqual(str(row_gc["effect_state"]), "failed")
        self.assertNotIn("ext-missing-key-1", self.gateway._in_flight_external_calls)  # noqa: SLF001

        # P1.9: artifact.publish(kind="skill") rejected cleanly.
        r_sk = self.gateway.call(
            self.board,
            "artifact.publish",
            {"title": "Rogue", "kind": "skill", "content": "x"},
            call_id="art-skill-deny",
        )
        self.assertFalse(r_sk.ok)
        self.assertEqual(r_sk.code, "invalid_args")

        # P1.9: desk_fs rejects invalid UTF-8 with DomainRefused (never raw UnicodeDecodeError).
        bad_file = self.founder_desk / "MEMORY.md"
        bad_file.parent.mkdir(parents=True, exist_ok=True)
        bad_file.write_bytes(b"\xff\xfe\xfa")
        with self.assertRaises(DomainRefused):
            desk_fs.read_private_file(self.founder_desk, "MEMORY.md")

        # P1.9: extract_open_receipts closes only the structured decided approval_id.
        receipts = extract_open_receipts(
            [
                {
                    "role": "tool",
                    "content": json.dumps(
                        {
                            "ok": True,
                            "data": {
                                "approval": {
                                    "approval_id": "apr-1111",
                                    "status": "open",
                                    "payload": {"action_pattern": "a"},
                                }
                            },
                        }
                    ),
                },
                {
                    "role": "tool",
                    "content": json.dumps(
                        {
                            "ok": True,
                            "data": {
                                "approval": {
                                    "approval_id": "apr-2222",
                                    "status": "open",
                                    "payload": {"action_pattern": "b"},
                                }
                            },
                        }
                    ),
                },
                {
                    "role": "user",
                    "content": (
                        "Inbox Event: `approval:decided`\n"
                        "- Resource: `approval:apr-1111`\n"
                        '- Payload: {"approval_id":"apr-1111","note":"still waiting on apr-2222"}'
                    ),
                },
            ]
        )
        self.assertEqual([r["approval_id"] for r in receipts], ["apr-2222"])

    def test_b9_web_bridge_handles_malformed_json_and_head_static(self) -> None:
        svc = ResidentCompanyService(
            store_path=self.store_path,
            company_id=self.cid,
            vault=self.vault,
            socket_dir=self.root / "wb_sock",
            lease_dir=self.root / "wb_lease",
            start_control_plane=True,
            start_llm_proxy=False,
        )
        self.conn.close()
        try:
            info = svc.start(run_background_loop=False)
            bridge = ClientWebBridge(
                Path(info.socket_path),
                port=0,
                static_dir=self.root / "no_dist",
                principal=self.board_id,
                vault=self.vault,
                pending_dir=self.root / "wb_pending",
                preferences_dir=self.root / "wb_prefs",
            )
            b_info = bridge.start()
            try:
                # HEAD on static route MUST succeed with 200 (not 405!).
                req_head = urllib.request.Request(f"{b_info.url}/", method="HEAD")
                with urllib.request.urlopen(req_head, timeout=5.0) as resp:
                    self.assertEqual(resp.status, 200)

                # Malformed non-dict JSON on /api/local/pending MUST return 400 (not 500!).
                req_bad = urllib.request.Request(
                    f"{b_info.url}/api/local/pending",
                    data=b'["not-an-object"]',
                    headers={
                        "Authorization": f"Bearer {b_info.session_token}",
                        "Content-Type": "application/json",
                    },
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(req_bad, timeout=5.0)
                self.assertEqual(ctx.exception.code, 400)
                ctx.exception.close()

                # Malformed non-dict JSON on /api/host-runtime/providers/api-key MUST return 400!
                req_bad2 = urllib.request.Request(
                    f"{b_info.url}/api/host-runtime/providers/api-key",
                    data=b"123",
                    headers={
                        "Authorization": f"Bearer {b_info.session_token}",
                        "Content-Type": "application/json",
                    },
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx2:
                    urllib.request.urlopen(req_bad2, timeout=5.0)
                self.assertEqual(ctx2.exception.code, 400)
                ctx2.exception.close()
            finally:
                bridge.stop()
        finally:
            svc.stop()
            self.conn = open_writer(self.store_path)

    def test_p2_b8_300_daily_logs_never_brick_desk_write_or_dream_commit(self) -> None:
        # B-8 (D-6): Populate 300 append-only daily logs (> MEMORY_MAX_FILES=256).
        start_day = datetime.date(2025, 1, 1)
        mem_dir = self.founder_desk / "memory"
        mem_dir.mkdir(parents=True, exist_ok=True)
        for offset in range(300):
            day = start_day + datetime.timedelta(days=offset)
            (mem_dir / f"{day.isoformat()}.md").write_text(
                f"## [12:00:00Z] shift {offset}\n- Outcome: ok\n",
                encoding="utf-8",
            )
        desk_fs.write_private_file(
            self.founder_desk,
            "MEMORY.md",
            "# Index\n- Long-term operational notes kept concise and stable.\n",
        )
        # Curated write MUST succeed despite 300 daily logs.
        written = desk_fs.write_private_file(
            self.founder_desk,
            "memory/topics/ops-post-day-300.md",
            "# Ops\nOperational note written well after day 256.\n",
        )
        self.assertEqual(written["path"], "memory/topics/ops-post-day-300.md")

        # DreamRunner MUST validate and commit cleanly AND exclude daily logs from .harness/versions/.
        def _dream_script(
            _item: Any,
            gw: Any,
            _desk: Any,
            _binding: Any,
            _caps: Any,
        ) -> AdapterTurnOutput:
            r = gw.call(
                "stage.write",
                {
                    "path": "memory/topics/ops-post-day-300.md",
                    "content": "# Ops\nConsolidated operational note after day 300.\n",
                },
                call_id="dream-b8-write",
            )
            assert r.ok, r
            return AdapterTurnOutput(status="completed", final_text="Consolidated")

        reg = AdapterRegistry()
        reg.register(ScriptedAdapter(_dream_script), name="scripted")
        desk_handle = LocalDeskHandle.open_for_run(self.founder_desk, "run-dream-b8")
        item = InboxItem(
            item_id="itm-b8",
            company_id=self.cid,
            agent_id=self.founder_id,
            event_id="ev-b8",
            topic="system:dream_due",
            priority_tier=4,
            resource_ref=f"desk:{self.founder_id}",
            payload={},
            correlation_id="corr-b8",
            causation_id=None,
            loop_depth=0,
            run_id="run-dream-b8",
            fencing_token=1,
        )
        outcome = DreamRunner().run_dream_shift(
            item=item,
            desk=desk_handle,
            binding=RuntimeBinding(
                provider="scripted",
                model="scripted",
                adapter="scripted",
                profile_id="scripted",
            ),
            adapter_registry=reg,
            cancel_event=threading.Event(),
            now_ns=time_ns(),
        )
        self.assertEqual(outcome.status, "completed", outcome.error_code)

        # Verify version snapshot contains curated memory ONLY and zero daily logs.
        versions_root = self.founder_desk / ".harness" / "versions"
        snap_dirs = [d for d in versions_root.iterdir() if d.is_dir()]
        self.assertEqual(len(snap_dirs), 1)
        snap_mem = snap_dirs[0] / "memory"
        copied_daily = [
            p.name
            for p in snap_mem.iterdir()
            if p.is_file() and desk_fs.DAILY_LOG_RE.fullmatch(p.name)
        ]
        self.assertEqual(copied_daily, [])
        self.assertTrue((snap_mem / "topics" / "ops-post-day-300.md").is_file())

    def test_p2_prune_harness_artifacts_preserves_channel_sessions(self) -> None:
        sessions_dir = desk_fs.ensure_private_dir(
            self.founder_desk / ".harness" / "sessions"
        )
        archive_dir = desk_fs.ensure_private_dir(sessions_dir / ".archive")
        logs_dir = desk_fs.ensure_private_dir(self.founder_desk / ".harness" / "logs")

        persistent_ch = sessions_dir / "ch_general.jsonl"
        persistent_ch.write_text('{"seq":0}\n', encoding="utf-8")
        base_mtime = 1_700_000_000
        for i in range(65):
            sf = sessions_dir / f"shift_run_{i:03d}.jsonl"
            sf.write_text('{"seq":0}\n', encoding="utf-8")
            os.utime(sf, (base_mtime + i, base_mtime + i))

            af = archive_dir / f"archived_{i:03d}.jsonl"
            af.write_text('{"seq":0}\n', encoding="utf-8")
            os.utime(af, (base_mtime + i, base_mtime + i))

            ld = logs_dir / f"run_{i:03d}"
            ld.mkdir(parents=True, exist_ok=True)
            (ld / "call_1.txt").write_text("log\n", encoding="utf-8")
            os.utime(ld, (base_mtime + i, base_mtime + i))

        pruned = desk_fs.prune_harness_artifacts(self.founder_desk, keep=50)
        self.assertEqual(pruned, 45)
        self.assertTrue(persistent_ch.is_file())
        self.assertEqual(len(list(sessions_dir.glob("shift_*.jsonl"))), 50)
        self.assertEqual(len(list(archive_dir.glob("*.jsonl"))), 50)
        self.assertEqual(len([d for d in logs_dir.iterdir() if d.is_dir()]), 50)

    def test_p2_concurrent_desk_search_and_board_pause_no_deadlock(self) -> None:
        desk_fs.write_private_file(
            self.founder_desk,
            "memory/topics/concurrency-check.md",
            "# Concurrency\nVerify L1/L2/L3 lock hierarchy avoids deadlocks.\n",
        )
        now = time_ns()
        with write_tx(self.conn):
            ev = events.publish_event(
                self.conn,
                self.cid,
                topic="message:posted",
                producer_domain="core",
                actor_id=self.board_id,
                resource_ref="channel:general",
                target_ids=(self.founder_id,),
                correlation_id="c-lock",
                payload={},
                occurred_at_ns=now,
            )
            item_row = inbox.enqueue_inbox_item(
                self.conn,
                self.cid,
                agent_id=self.founder_id,
                event_id=ev["event_id"],
                topic="message:posted",
                priority_tier=1,
                resource_ref="channel:general",
                payload={},
                correlation_id="c-lock",
                now_ns=now,
            )
            self.conn.execute(
                """UPDATE inbox
                      SET state = 'running', run_id = 'run-lock-1',
                          fencing_token = 1, lease_expires_at_ns = ?
                    WHERE company_id = ? AND item_id = ?""",
                (now + 60_000_000_000, self.cid, item_row["item_id"]),
            )
        founder_actor = CallerPrincipal(
            company_id=self.cid,
            principal_id=self.founder_id,
            kind="agent",
            run_id="run-lock-1",
            fencing_token=1,
        )
        errors: list[BaseException] = []

        def _search_worker() -> None:
            try:
                for i in range(15):
                    r = self.gateway.call(
                        founder_actor,
                        "desk.search",
                        {"query": "hierarchy"},
                        call_id=f"c-search-{i}",
                    )
                    if not r.ok and r.code not in ("paused", "run_fenced"):
                        raise AssertionError(f"Unexpected desk.search error: {r}")
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        def _pause_worker() -> None:
            try:
                for i in range(8):
                    p = self.gateway.call(
                        self.board,
                        "pause.activate",
                        {"scope_ref": f"agent:{self.analyst_id}", "reason": f"p-{i}"},
                        call_id=f"c-p-act-{i}",
                    )
                    assert p.ok, p
                    pause_obj = p.data["pause"]
                    rel = self.gateway.call(
                        self.board,
                        "pause.release",
                        {
                            "pause_id": pause_obj["pause_id"],
                            "expected_revision": pause_obj["revision"],
                        },
                        call_id=f"c-p-rel-{i}",
                    )
                    assert rel.ok, rel
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        t1 = threading.Thread(target=_search_worker)
        t2 = threading.Thread(target=_pause_worker)
        t1.start()
        t2.start()
        t1.join(timeout=15.0)
        t2.join(timeout=15.0)
        self.assertFalse(t1.is_alive())
        self.assertFalse(t2.is_alive())
        self.assertEqual(errors, [])

    def test_p2_uds_bridge_parallel_dispatch_and_oversize_frame_rejection(self) -> None:
        barrier = threading.Barrier(2, timeout=5.0)

        class _ParallelGateway:
            def list_capabilities(self) -> CapabilityCatalog:
                return CapabilityCatalog(authorized=(), requestable_actions=())

            def call(
                self,
                action: str,
                args: Any,
                *,
                call_id: str,
                idempotency_key: str | None = None,
            ) -> Any:
                _ = (args, idempotency_key)
                if action == "slow.op":
                    barrier.wait()
                from sourdough.foundation.contracts import GatewayResponse

                return GatewayResponse(
                    ok=True, call_id=call_id, code="ok", data={"action": action}
                )

        desk_handle = LocalDeskHandle.open_for_run(self.founder_desk, "run-uds-p2")
        with UdsGatewayBridgeServer(_ParallelGateway(), desk_handle) as bridge:

            def _send(payload_bytes: bytes) -> dict[str, Any]:
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                    s.settimeout(5.0)
                    s.connect(str(bridge.socket_path))
                    s.sendall(payload_bytes)
                    data = b""
                    while not data.endswith(b"\n"):
                        chunk = s.recv(4096)
                        if not chunk:
                            break
                        data += chunk
                    return json.loads(data.decode("utf-8"))

            # Two concurrent slow.op calls MUST reach the barrier simultaneously (no HoL blocking).
            results: list[dict[str, Any]] = []
            errs: list[BaseException] = []

            def _call_slow(idx: int) -> None:
                try:
                    msg = (
                        json.dumps(
                            {"tool": "slow__op", "call_id": f"c-{idx}", "arguments": {}}
                        )
                        + "\n"
                    )
                    results.append(_send(msg.encode("utf-8")))
                except BaseException as exc:  # noqa: BLE001
                    errs.append(exc)

            ta = threading.Thread(target=_call_slow, args=(1,))
            tb = threading.Thread(target=_call_slow, args=(2,))
            ta.start()
            tb.start()
            ta.join(timeout=5.0)
            tb.join(timeout=5.0)
            self.assertEqual(errs, [])
            self.assertEqual(len(results), 2)
            self.assertTrue(all(r.get("ok") for r in results))

            # Oversized frame (> _MAX_LINE_BYTES) MUST be rejected explicitly.
            oversized = (
                b'{"tool":"a","arguments":{"x":"'
                + (b"z" * (_MAX_LINE_BYTES + 1024))
                + b'"}}\n'
            )
            bad_reply = _send(oversized)
            self.assertFalse(bad_reply.get("ok"))
            self.assertEqual(bad_reply.get("error_type"), "ValueError")

    def test_p2_paused_agent_schedule_timer_coalesces_without_inbox_flood(self) -> None:
        base_ns = time_ns()
        interval_ns = 60 * 1_000_000_000
        with write_tx(self.conn):
            timers.cancel_agent_timers(
                self.conn, self.cid, self.founder_id, now_ns=base_ns
            )
            sched = timers.create_timer(
                self.conn,
                self.cid,
                owner_id=self.analyst_id,
                created_by=self.board_id,
                timer_kind="schedule",
                label="hourly-check",
                due_at_ns=base_ns + interval_ns,
                interval_ns=interval_ns,
                now_ns=base_ns,
            )
            fup = timers.create_timer(
                self.conn,
                self.cid,
                owner_id=self.analyst_id,
                created_by=self.board_id,
                timer_kind="follow_up",
                label="one-shot-check",
                due_at_ns=base_ns + interval_ns,
                now_ns=base_ns,
            )
            access.activate_pause(
                self.conn,
                self.cid,
                triggered_by=self.board_id,
                reason="pause analyst during maintenance",
                scope_ref=f"agent:{self.analyst_id}",
                now_ns=base_ns,
            )

        scheduler = timers.TimerScheduler()
        # Tick 10 intervals into the future while analyst is paused: zero timer:due events emitted,
        # schedule due_at_ns advances cleanly past tick_ns, and follow_up remains active/deferred.
        tick_ns = base_ns + 10 * interval_ns
        with write_tx(self.conn):
            fired = scheduler.tick(self.conn, self.cid, now_ns=tick_ns)
        self.assertEqual(fired, 0)

        ev_count = self.conn.execute(
            "SELECT COUNT(*) AS n FROM event WHERE company_id = ? AND topic = 'timer:due'",
            (self.cid,),
        ).fetchone()["n"]
        self.assertEqual(int(ev_count), 0)

        sched_row = self.conn.execute(
            "SELECT due_at_ns, fire_count, status FROM timer WHERE timer_id = ?",
            (sched["timer_id"],),
        ).fetchone()
        self.assertEqual(str(sched_row["status"]), "active")
        self.assertEqual(int(sched_row["fire_count"]), 0)
        self.assertGreater(int(sched_row["due_at_ns"]), tick_ns)

        fup_row = self.conn.execute(
            "SELECT status FROM timer WHERE timer_id = ?",
            (fup["timer_id"],),
        ).fetchone()
        self.assertEqual(str(fup_row["status"]), "active")

    def test_p3_dream_ledger_records_actual_model_and_ssot_invariants(self) -> None:
        from sourdough.foundation import patterns, scrubbing
        from sourdough.foundation.storage.ownership import audit_table_write_ownership

        # 1. SSOT scrubbing redacts both URL query and URL fragment secrets identically in desk_fs & Vault.
        url = "https://example.test/cb?api_key=test-query-secret-val#access_token=test-frag-secret-val"
        cleaned_std, count_std = scrubbing.scrub_secret_patterns_with_count(url)
        cleaned_vault, count_vault = self.vault.scrub_text_with_count(url)
        self.assertEqual(cleaned_std, cleaned_vault)
        self.assertEqual(count_std, 2)
        self.assertEqual(count_vault, 2)
        self.assertNotIn("test-query-secret-val", cleaned_std)
        self.assertNotIn("test-frag-secret-val", cleaned_std)

        # 2. SSOT provider/adapter normalization matches across patterns, llm_proxy, and dreamer.
        self.assertEqual(
            patterns.normalize_provider_name("openai_codex_cli"),
            llm_proxy.normalize_proxy_provider("openai_codex_cli"),
        )
        self.assertEqual(
            patterns.resolve_dream_model("openai_codex"),
            llm_proxy.resolve_dream_model("openai_codex"),
        )
        self.assertEqual(patterns.resolve_dream_model("openai_codex"), "gpt-6-luna")

        # 3. Tier 4 Dreaming settles journal provider_cost with actual_model='gpt-6-luna' (not pinned flagship).
        desk_fs.write_private_file(
            self.founder_desk,
            "MEMORY.md",
            "# Index\n- Stable operational baseline.\n",
        )
        with write_tx(self.conn):
            access.update_runtime_binding(
                self.conn,
                self.cid,
                self.founder_id,
                {
                    "provider": "openai",
                    "model": "gpt-6.2-sol",
                    "adapter": "company_proxy",
                    "profile_id": "flagship",
                },
            )
            now = time_ns()
            ev = events.publish_event(
                self.conn,
                self.cid,
                topic="system:dream_due",
                producer_domain="core",
                actor_id=self.cid,
                resource_ref=f"desk:{self.founder_id}",
                target_ids=(self.founder_id,),
                correlation_id="corr-dream-model-p3",
                payload={"agent_id": self.founder_id},
                occurred_at_ns=now,
            )
            inbox.enqueue_inbox_item(
                self.conn,
                self.cid,
                agent_id=self.founder_id,
                event_id=ev["event_id"],
                topic="system:dream_due",
                priority_tier=4,
                resource_ref=f"desk:{self.founder_id}",
                payload={"agent_id": self.founder_id},
                correlation_id="corr-dream-model-p3",
                now_ns=now,
            )

        observed_models: list[str] = []

        def _fake_proxy_dream(
            _item: Any,
            _gw: Any,
            _desk: Any,
            binding: RuntimeBinding,
            _caps: Any,
        ) -> AdapterTurnOutput:
            observed_models.append(binding.model)
            return AdapterTurnOutput(
                status="completed",
                final_text="Consolidated dream",
                input_tokens=100,
                output_tokens=50,
                cost_minor=1,
            )

        reg = AdapterRegistry()
        reg.register(ScriptedAdapter(_fake_proxy_dream), name="company_proxy")
        disp = inbox.CompanyDispatcher(
            conn=self.conn,
            company_id=self.cid,
            gateway=self.gateway,
            runner=AgentRunner(registry=reg),
            desk_opener=LocalDeskHandle.open_for_run,
            vault=self.vault,
            store_dir=self.root,
        )
        stepped = disp.step(now_ns=now)
        assert stepped is not None
        _item, outcome = stepped
        self.assertEqual(outcome.status, "completed")
        self.assertEqual(outcome.actual_model, "gpt-6-luna")
        self.assertEqual(outcome.actual_provider, "openai")
        self.assertEqual(observed_models, ["gpt-6-luna"])

        jrow = self.conn.execute(
            """SELECT metadata_json
                 FROM journal
                WHERE company_id = ? AND account = 'expense:inference_compute'
                ORDER BY posted_at_ns DESC LIMIT 1""",
            (self.cid,),
        ).fetchone()
        assert jrow is not None
        meta = json.loads(str(jrow["metadata_json"]))
        self.assertEqual(meta["model"], "gpt-6-luna")

        # 4. Extended ownership.py DDL & sidecar table write auditing catches rogue DDL & memory_fts writes.
        rogue_src = self.root / "rogue_src"
        (rogue_src / "company").mkdir(parents=True, exist_ok=True)
        (rogue_src / "company" / "bad_mod.py").write_text(
            'Q1 = "DROP " "TABLE principal"\n'
            'Q2 = "ALTER " "TABLE principal ADD COLUMN x INT"\n'
            'Q3 = "CREATE VIRTUAL " "TABLE rogue_fts USING fts5(a)"\n'
            'Q4 = "INSERT INTO memory_fts(content) VALUES (?)"\n',
            encoding="utf-8",
        )
        # Note: joined string literals above don't match concatenated AST constants unless single strings,
        # so write explicit single string literals into the temporary fixture file:
        (rogue_src / "company" / "bad_mod.py").write_text(
            "\n".join(
                [
                    'Q1 = "' + "DROP" + " TABLE principal" + '"',
                    'Q2 = "' + "ALTER" + " TABLE principal ADD COLUMN x INT" + '"',
                    'Q3 = "'
                    + "CREATE"
                    + " VIRTUAL TABLE rogue_fts USING fts5(a)"
                    + '"',
                    'Q4 = "' + "INSERT INTO memory_fts(content) VALUES (?)" + '"',
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        violations = audit_table_write_ownership(rogue_src)
        self.assertGreaterEqual(len(violations), 4, violations)

    def test_p4_scrubbed_logging_finalizer_isolation_and_health_diagnostics(
        self,
    ) -> None:
        import logging
        from unittest.mock import patch

        from sourdough.company.memory_index import MemoryIndexStore
        from sourdough.foundation.logging_utils import get_logger, log_scrubbed

        # 1. Scrubbed logger masks Bearer tokens, URL query/fragment secrets, and sensitive keys.
        test_logger = get_logger("test.p4")
        with self.assertLogs("sourdough.test.p4", level="WARNING") as cm:
            log_scrubbed(
                test_logger,
                logging.WARNING,
                "Bearer test-bearer-token-9999 failed",
                detail="https://api.test/v1?api_key=test-query-secret-8888#token=test-frag-secret-7777",
                api_key="raw-secret-value",
            )
        joined_logs = "\n".join(cm.output)
        self.assertNotIn("test-bearer-token-9999", joined_logs)
        self.assertNotIn("test-query-secret-8888", joined_logs)
        self.assertNotIn("test-frag-secret-7777", joined_logs)
        self.assertNotIn("raw-secret-value", joined_logs)
        self.assertIn("[REDACTED]", joined_logs)

        # 2. FTS5 sync failure during shift finalization MUST still append daily log, increment
        #    completed_shifts_since_dream, bump memory_finalizer_error_count, and emit scrubbed warning.
        now = time_ns()
        with write_tx(self.conn):
            ev = events.publish_event(
                self.conn,
                self.cid,
                topic="message:posted",
                producer_domain="core",
                actor_id=self.board_id,
                resource_ref="channel:general",
                target_ids=(self.founder_id,),
                correlation_id="corr-p4-iso",
                payload={"body": "check"},
                occurred_at_ns=now,
            )
            inbox.enqueue_inbox_item(
                self.conn,
                self.cid,
                agent_id=self.founder_id,
                event_id=ev["event_id"],
                topic="message:posted",
                priority_tier=1,
                resource_ref="channel:general",
                payload={"body": "check"},
                correlation_id="corr-p4-iso",
                now_ns=now,
            )

        reg = AdapterRegistry()
        scripted = ScriptedAdapter(
            lambda *_a: AdapterTurnOutput(status="completed", final_text="Done")
        )
        reg.register(scripted, name="scripted")
        reg.register(scripted, name="openai_api")
        reg.register(scripted, name="company_proxy")
        disp = inbox.CompanyDispatcher(
            conn=self.conn,
            company_id=self.cid,
            gateway=self.gateway,
            runner=AgentRunner(registry=reg),
            desk_opener=LocalDeskHandle.open_for_run,
            vault=self.vault,
            store_dir=self.root,
        )
        before_shifts = int(
            desk_fs.read_dream_state(self.founder_desk).get(
                "completed_shifts_since_dream"
            )
            or 0
        )
        with (
            patch.object(
                MemoryIndexStore,
                "sync_file",
                side_effect=RuntimeError("Bearer test-fts-leak-5555 disk error"),
            ),
            self.assertLogs("sourdough.company.inbox", level="WARNING") as fts_logs,
        ):
            stepped = disp.step(now_ns=now)
        assert stepped is not None
        _item, outcome = stepped
        self.assertEqual(outcome.status, "completed")
        self.assertEqual(disp.memory_finalizer_error_count, 1)
        after_shifts = int(
            desk_fs.read_dream_state(self.founder_desk).get(
                "completed_shifts_since_dream"
            )
            or 0
        )
        self.assertEqual(after_shifts, before_shifts + 1)
        fts_log_text = "\n".join(fts_logs.output)
        self.assertIn("shift_episode_fts_sync_failed", fts_log_text)
        self.assertNotIn("test-fts-leak-5555", fts_log_text)

        # 3. Corrupt trailing JSONL line truncation emits scrubbed warning.
        sess_dir = desk_fs.ensure_private_dir(
            self.founder_desk / ".harness" / "sessions"
        )
        sess_file = sess_dir / "ch_p4_trunc.jsonl"
        sess_file.write_text(
            json.dumps(
                {
                    "v": 1,
                    "type": "session_header",
                    "thread_key": "ch_p4_trunc",
                    "created_at_ns": now,
                    "binding": {
                        "provider": "scripted",
                        "model": "scripted",
                        "adapter": "scripted",
                        "profile_id": "default",
                    },
                    "capability_digest": "d1",
                    "authorized_actions": [],
                    "authorized_resources": {},
                }
            )
            + "\n{corrupt trailing partial json",
            encoding="utf-8",
        )
        with self.assertLogs("sourdough.agent.sessions", level="WARNING") as sess_logs:
            loaded = load_session(self.founder_desk, sess_file)
        assert loaded is not None
        self.assertTrue(loaded.truncated_corrupt_tail)
        self.assertIn(
            "session_jsonl_corrupt_tail_truncated", "\n".join(sess_logs.output)
        )

        # 4. ResidentCompanyService.health_snapshot() exposes diagnostic fields.
        self.conn.close()
        svc = ResidentCompanyService(
            store_path=self.store_path,
            company_id=self.cid,
            vault=self.vault,
            socket_dir=self.root / "p4_sock",
            lease_dir=self.root / "p4_lease",
            start_control_plane=False,
            start_llm_proxy=False,
        )
        try:
            svc.start(run_background_loop=False)
            with write_tx(svc.conn):
                timers.cancel_agent_timers(
                    svc.conn, self.cid, self.founder_id, now_ns=now
                )
            svc.tick_once(now_ns=now + 1_000_000_000)
            snap = svc.health_snapshot()
            self.assertIn("last_dream_skip_reason", snap)
            self.assertIn("memory_finalizer_error_count", snap)
            self.assertEqual(snap["memory_finalizer_error_count"], 0)
            self.assertEqual(
                snap["last_dream_skip_reason"], "insufficient_completed_shifts"
            )
        finally:
            svc.stop()
            self.conn = open_writer(self.store_path)


if __name__ == "__main__":
    unittest.main()
