"""Deterministic ($0) unit tests for PR 1: non-blocking async worker pool, wakeup bell, live telemetry, and schema slimming."""

from __future__ import annotations

import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from time import monotonic, time_ns
from unittest import mock

from sourdough.agent import AdapterRegistry, ScriptedAdapter
from sourdough.agent.adapters.cli_process import (
    DEFAULT_SHIFT_TIMEOUT_SECONDS,
    MAX_SHIFT_TIMEOUT_SECONDS,
    MIN_SHIFT_TIMEOUT_SECONDS,
    SHIFT_TIMEOUT_ENV_VAR,
    resolve_shift_timeout_seconds,
)
from sourdough.agent.adapters.codex_cli import CodexCliAdapter
from sourdough.agent.adapters.gemini_cli import GeminiCliAdapter
from sourdough.agent.adapters.protocol import AdapterTurnOutput
from sourdough.company import (
    CompanyDispatcher,
    events,
    inbox,
    timers,
    workplace,
)
from sourdough.company.control_plane import ControlPlaneClient
from sourdough.foundation.contracts import (
    CapabilityCatalog,
    DeskHandle,
    GatewayClient,
    InboxItem,
    RuntimeBinding,
)
from sourdough.foundation.storage import initialize_core_schema, open_writer, write_tx
from sourdough.resident import ResidentCompanyService, found_company_store


def _wait_until(predicate, *, timeout: float = 5.0, interval: float = 0.02) -> bool:
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


class TestAsyncWorkerPoolAndSlimming(unittest.TestCase):
    def test_slimmed_schema_and_configurable_shift_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            conn = open_writer(Path(td) / "company.sqlite")
            try:
                initialize_core_schema(conn)
                inbox_cols = {
                    str(r["name"])
                    for r in conn.execute("PRAGMA table_info(inbox)").fetchall()
                }
                for removed in (
                    "topic",
                    "resource_ref",
                    "payload_json",
                    "correlation_id",
                    "causation_id",
                    "loop_depth",
                ):
                    self.assertNotIn(removed, inbox_cols)

                principal_cols = {
                    str(r["name"])
                    for r in conn.execute("PRAGMA table_info(principal)").fetchall()
                }
                self.assertNotIn("metadata_json", principal_cols)

                connector_cols = {
                    str(r["name"])
                    for r in conn.execute("PRAGMA table_info(connector)").fetchall()
                }
                self.assertNotIn("rate_limit_json", connector_cols)
            finally:
                conn.close()

        # RuntimeBinding has strictly 3 fields (no profile_id).
        rb = RuntimeBinding(provider="scripted", model="scripted", adapter="scripted")
        self.assertEqual(
            tuple(rb.__dataclass_fields__.keys()), ("provider", "model", "adapter")
        )

        # Configurable CLI shift timeout resolution & clamping.
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(SHIFT_TIMEOUT_ENV_VAR, None)
            self.assertEqual(
                resolve_shift_timeout_seconds(), DEFAULT_SHIFT_TIMEOUT_SECONDS
            )
            self.assertEqual(
                CodexCliAdapter()._timeout_seconds, DEFAULT_SHIFT_TIMEOUT_SECONDS
            )
            self.assertEqual(
                GeminiCliAdapter()._timeout_seconds, DEFAULT_SHIFT_TIMEOUT_SECONDS
            )

        with mock.patch.dict(os.environ, {SHIFT_TIMEOUT_ENV_VAR: "450"}, clear=False):
            self.assertEqual(resolve_shift_timeout_seconds(), 450.0)
        with mock.patch.dict(os.environ, {SHIFT_TIMEOUT_ENV_VAR: "2"}, clear=False):
            self.assertEqual(resolve_shift_timeout_seconds(), MIN_SHIFT_TIMEOUT_SECONDS)
        with mock.patch.dict(os.environ, {SHIFT_TIMEOUT_ENV_VAR: "5000"}, clear=False):
            self.assertEqual(resolve_shift_timeout_seconds(), MAX_SHIFT_TIMEOUT_SECONDS)
        with mock.patch.dict(os.environ, {SHIFT_TIMEOUT_ENV_VAR: "NaN"}, clear=False):
            self.assertEqual(
                resolve_shift_timeout_seconds(), DEFAULT_SHIFT_TIMEOUT_SECONDS
            )
        # Explicit timeout_seconds bypasses env clamp for fast deterministic tests.
        self.assertEqual(resolve_shift_timeout_seconds(0.5), 0.5)

    def test_slow_agent_never_blocks_fast_teammate_or_control_plane_wakeup(
        self,
    ) -> None:
        slow_started = threading.Event()
        slow_release = threading.Event()
        agent_c_done = threading.Event()
        agent_b_done = threading.Event()

        ids: dict[str, str] = {}

        def _handler(
            item: InboxItem,
            gateway: GatewayClient,
            _desk: DeskHandle,
            _binding: RuntimeBinding,
            _caps: CapabilityCatalog,
        ) -> AdapterTurnOutput:
            if item.agent_id == ids["a"]:
                r = gateway.call("company.status", {}, call_id=f"st-{item.run_id}")
                assert r.ok, r
                slow_started.set()
                slow_release.wait(timeout=10.0)
                return AdapterTurnOutput(status="completed", final_text="slow-a-done")
            if item.agent_id == ids["b"]:
                r = gateway.call(
                    "channel.post",
                    {
                        "channel_id": "general",
                        "body": f"Relay work to @{ids['c']}",
                    },
                    call_id=f"msg-c-{item.run_id}",
                )
                assert r.ok, r
                agent_b_done.set()
                return AdapterTurnOutput(status="completed", final_text="fast-b-done")
            if item.agent_id == ids["c"]:
                r = gateway.call("company.status", {}, call_id=f"st-c-{item.run_id}")
                assert r.ok, r
                agent_c_done.set()
                return AdapterTurnOutput(status="completed", final_text="fast-c-done")
            return AdapterTurnOutput(status="completed", final_text="ok")

        with (
            tempfile.TemporaryDirectory() as td,
            tempfile.TemporaryDirectory(prefix="sd-async-", dir="/tmp") as sd,
        ):
            root = Path(td)
            store_path = root / "company.sqlite"
            t0 = time_ns()
            founded = found_company_store(
                store_path=store_path,
                company_name="Async Pool Co",
                founder_runtime_binding={
                    "provider": "scripted",
                    "model": "scripted",
                    "adapter": "scripted",
                },
                company_id="co-async-pool",
                initial_capital_minor=500_000,
                timer_interval_seconds=3600,
                lease_dir=root / "leases",
                now_ns=t0,
            )
            cid = str(founded["company"]["principal_id"])
            founder_id = str(founded["founder"]["principal_id"])
            ids["a"] = founder_id

            reg = AdapterRegistry()
            reg.register(ScriptedAdapter(_handler))
            # Deliberately long tick_interval (10s) to prove the Wakeup Bell drives <1s latency!
            svc = ResidentCompanyService(
                store_path=store_path,
                company_id=cid,
                adapter_registry=reg,
                socket_dir=Path(sd),
                lease_dir=root / "leases",
                start_control_plane=True,
                start_llm_proxy=False,
                tick_interval_seconds=10.0,
                max_parallel_agents=3,
            )
            info = svc.start(run_background_loop=False)
            try:
                with svc._lock, write_tx(svc.conn):  # noqa: SLF001
                    timers.cancel_agent_timers(svc.conn, cid, founder_id, now_ns=t0 + 1)
                    emp_b = workplace.hire_employee(
                        svc.conn,
                        cid,
                        hired_by=founder_id,
                        display_name="Engineer B",
                        title="Engineer",
                        role_names=("employee",),
                        runtime_binding={
                            "provider": "scripted",
                            "model": "scripted",
                            "adapter": "scripted",
                        },
                        store_dir=root,
                        now_ns=t0 + 2,
                    )
                    emp_c = workplace.hire_employee(
                        svc.conn,
                        cid,
                        hired_by=founder_id,
                        display_name="Reviewer C",
                        title="Reviewer",
                        role_names=("employee",),
                        runtime_binding={
                            "provider": "scripted",
                            "model": "scripted",
                            "adapter": "scripted",
                        },
                        store_dir=root,
                        now_ns=t0 + 3,
                    )
                    ids["b"] = str(emp_b["principal"]["principal_id"])
                    ids["c"] = str(emp_c["principal"]["principal_id"])
                    # Ensure Engineer B can post to Reviewer C's DM channel.
                    from sourdough.company import interactions

                    interactions.ensure_channel(
                        svc.conn,
                        cid,
                        channel_id=f"dm:{ids['c']}",
                        kind="direct",
                        name=f"dm:{ids['c']}",
                        visibility="members",
                        members=(founder_id, ids["b"], ids["c"]),
                        created_by=founder_id,
                        now_ns=t0 + 4,
                    )
                    interactions.ensure_channel(
                        svc.conn,
                        cid,
                        channel_id=f"dm:{ids['b']}",
                        kind="direct",
                        name=f"dm:{ids['b']}",
                        visibility="members",
                        members=("board-owner", founder_id, ids["b"]),
                        created_by=founder_id,
                        now_ns=t0 + 4,
                    )
                svc.sync_all_agent_desks()

                # Start resident non-blocking background loop now.
                svc._loop_thread = threading.Thread(  # noqa: SLF001
                    target=svc._run_loop,  # noqa: SLF001
                    name="test-resident-loop",
                    daemon=True,
                )
                svc._loop_thread.start()  # noqa: SLF001

                client = ControlPlaneClient(Path(info.socket_path))

                # 1. Trigger Slow Agent A via #board message -> Control Plane rings Wakeup Bell!
                st, receipt = client.submit_command(
                    company_id=cid,
                    command_id="cmd-wake-a",
                    command_type="channel.post",
                    payload={"channel_id": "board", "body": "Start long analysis"},
                )
                self.assertEqual(st, 200, receipt)
                self.assertTrue(
                    slow_started.wait(timeout=2.0),
                    "Slow Agent A should start promptly via Control Plane wakeup bell",
                )

                # 2. Verify live ActiveShiftState telemetry via Control Plane projections while A is running!
                st_g, _etag, graph = client.projection("agents-graph")
                self.assertEqual(st_g, 200)
                node_a = next(n for n in graph["nodes"] if n["agent_id"] == ids["a"])
                self.assertEqual(node_a["live_status"], "working")
                self.assertIsNotNone(node_a["active_run"])
                self.assertEqual(
                    node_a["active_run"]["last_tool_action"], "company.status"
                )
                self.assertGreaterEqual(node_a["active_run"]["tool_calls_count"], 1)
                self.assertIn(
                    node_a["active_run"]["current_phase"], ("thinking", "tool_call")
                )
                self.assertGreater(node_a["active_run"]["started_at_ns"], 0)

                st_d, _etag_d, detail = client.projection(
                    "agent-detail", query={"agent_id": ids["a"]}
                )
                self.assertEqual(st_d, 200)
                self.assertEqual(
                    detail["profile"]["active_run"]["last_tool_action"],
                    "company.status",
                )

                # 3. WHILE Agent A is STILL blocked, send a message to Agent B -> B posts DM to C -> C completes!
                t_start = monotonic()
                st_b, receipt_b = client.submit_command(
                    company_id=cid,
                    command_id="cmd-wake-b",
                    command_type="channel.post",
                    payload={
                        "channel_id": f"dm:{ids['b']}",
                        "body": "Run quick handoff to C",
                    },
                )
                self.assertEqual(st_b, 200, receipt_b)
                self.assertTrue(
                    agent_b_done.wait(timeout=2.0),
                    "Fast Agent B must finish without waiting for slow Agent A",
                )
                self.assertTrue(
                    agent_c_done.wait(timeout=2.0),
                    "Fast Agent C must wake via worker-done bell and finish while slow Agent A still runs",
                )
                elapsed = monotonic() - t_start
                self.assertLess(
                    elapsed,
                    2.0,
                    f"B->C non-blocking chain took {elapsed:.2f}s (should be << 10s tick_interval)",
                )
                # Confirm Agent A is STILL running right now!
                self.assertFalse(slow_release.is_set())
                self.assertGreaterEqual(svc.dispatcher.active_worker_count, 1)

                # 4. Release Agent A and verify clean completion.
                slow_release.set()
                self.assertTrue(
                    _wait_until(
                        lambda: svc.dispatcher.active_worker_count == 0, timeout=3.0
                    )
                )
            finally:
                slow_release.set()
                svc.stop(join_timeout_seconds=5.0)

    def test_tier4_dreaming_exclusion_and_shutdown_drain_under_async_pool(self) -> None:
        a_started = threading.Event()
        a_release = threading.Event()
        ran_topics: list[str] = []

        def _handler(
            item: InboxItem,
            _gateway: GatewayClient,
            _desk: DeskHandle,
            _binding: RuntimeBinding,
            _caps: CapabilityCatalog,
        ) -> AdapterTurnOutput:
            ran_topics.append(item.topic)
            if item.topic == "message:posted":
                a_started.set()
                a_release.wait(timeout=5.0)
            return AdapterTurnOutput(status="completed", final_text="ok")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            conn = open_writer(root / "company.sqlite")
            try:
                initialize_core_schema(conn)
                t0 = time_ns()
                with write_tx(conn):
                    founded = workplace.found_company(
                        conn,
                        company_name="Dream Exclude Co",
                        store_dir=root,
                        founder_runtime_binding={
                            "provider": "scripted",
                            "model": "scripted",
                            "adapter": "scripted",
                        },
                        company_id="co-dream-ex",
                        initial_capital_minor=500_000,
                        now_ns=t0,
                    )
                    cid = str(founded["company"]["principal_id"])
                    founder_id = str(founded["founder"]["principal_id"])
                    emp2 = workplace.hire_employee(
                        conn,
                        cid,
                        hired_by=founder_id,
                        display_name="Analyst",
                        title="Analyst",
                        role_names=("employee",),
                        runtime_binding={
                            "provider": "scripted",
                            "model": "scripted",
                            "adapter": "scripted",
                        },
                        store_dir=root,
                        now_ns=t0 + 1,
                    )
                    emp2_id = str(emp2["principal"]["principal_id"])
                    ev1 = events.publish_event(
                        conn,
                        cid,
                        topic="message:posted",
                        producer_domain="core",
                        resource_ref="channel:board",
                        payload={"body": "fg"},
                        occurred_at_ns=t0 + 2,
                    )
                    inbox.enqueue_inbox_item(
                        conn,
                        cid,
                        agent_id=founder_id,
                        event_id=str(ev1["event_id"]),
                        priority_tier=1,
                        now_ns=t0 + 2,
                    )
                    ev_dream = events.publish_event(
                        conn,
                        cid,
                        topic="system:dream_due",
                        producer_domain="core",
                        resource_ref=f"desk:{emp2_id}",
                        payload={"agent_id": emp2_id},
                        occurred_at_ns=t0 + 3,
                    )
                    inbox.enqueue_inbox_item(
                        conn,
                        cid,
                        agent_id=emp2_id,
                        event_id=str(ev_dream["event_id"]),
                        priority_tier=4,
                        now_ns=t0 + 3,
                    )

                from sourdough.agent import AgentRunner, LocalDeskHandle
                from sourdough.company import CompanyGateway, InMemoryCompanyVault

                gw = CompanyGateway(
                    conn=conn, store_dir=root, vault=InMemoryCompanyVault()
                )
                reg = AdapterRegistry()
                reg.register(ScriptedAdapter(_handler))
                disp = CompanyDispatcher(
                    conn=conn,
                    company_id=cid,
                    gateway=gw,
                    runner=AgentRunner(registry=reg),
                    desk_opener=LocalDeskHandle.open_for_run,
                    max_parallel_agents=2,
                    store_dir=root,
                )
                try:
                    # Dispatch async: MUST launch only Founder (Tier 1) and NOT co-schedule emp2's Tier 4 Dream!
                    _done, launched = disp.dispatch_async(now_ns=t0 + 4)
                    self.assertEqual(launched, 1)
                    self.assertTrue(a_started.wait(timeout=2.0))
                    # Second dispatch_async while Founder is still running MUST still launch 0 (Tier 4 excluded).
                    _done2, launched2 = disp.dispatch_async(now_ns=t0 + 5)
                    self.assertEqual(launched2, 0)
                    self.assertEqual(ran_topics, ["message:posted"])

                    # Release Founder -> after completion, Tier 4 Dream can run alone.
                    a_release.set()
                    finished = disp.wait_for_active(timeout_seconds=3.0)
                    self.assertEqual(len(finished), 1)
                    _done3, launched3 = disp.dispatch_async(now_ns=t0 + 6)
                    self.assertEqual(launched3, 1)
                    finished_dream = disp.wait_for_active(timeout_seconds=3.0)
                    self.assertEqual(len(finished_dream), 1)
                    self.assertEqual(finished_dream[0][0].topic, "system:dream_due")
                finally:
                    a_release.set()
                    disp.shutdown(interrupt_active=True, timeout_seconds=3.0)
            finally:
                conn.close()

    def test_pause_resume_excludes_still_unwinding_agent_from_overlap(self) -> None:
        """P1 regression: pause+resume while a worker is still unwinding must never start a second shift for the same agent."""
        started = threading.Event()
        release = threading.Event()
        concurrent_count = 0
        max_concurrent = 0
        count_lock = threading.Lock()

        def _handler(
            item: InboxItem,
            _gateway: GatewayClient,
            _desk: DeskHandle,
            _binding: RuntimeBinding,
            _caps: CapabilityCatalog,
        ) -> AdapterTurnOutput:
            nonlocal concurrent_count, max_concurrent
            with count_lock:
                concurrent_count += 1
                max_concurrent = max(max_concurrent, concurrent_count)
            try:
                if not started.is_set():
                    started.set()
                    release.wait(timeout=5.0)
                return AdapterTurnOutput(status="completed", final_text="ok")
            finally:
                with count_lock:
                    concurrent_count -= 1

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            conn = open_writer(root / "company.sqlite")
            try:
                initialize_core_schema(conn)
                t0 = time_ns()
                with write_tx(conn):
                    founded = workplace.found_company(
                        conn,
                        company_name="No Overlap Co",
                        store_dir=root,
                        founder_runtime_binding={
                            "provider": "scripted",
                            "model": "scripted",
                            "adapter": "scripted",
                        },
                        company_id="co-no-overlap",
                        initial_capital_minor=500_000,
                        now_ns=t0,
                    )
                    cid = str(founded["company"]["principal_id"])
                    founder_id = str(founded["founder"]["principal_id"])
                    board_id = str(founded["board"]["principal_id"])
                    ev = events.publish_event(
                        conn,
                        cid,
                        topic="message:posted",
                        producer_domain="core",
                        resource_ref="channel:board",
                        payload={"body": "work"},
                        occurred_at_ns=t0 + 1,
                    )
                    inbox.enqueue_inbox_item(
                        conn,
                        cid,
                        agent_id=founder_id,
                        event_id=str(ev["event_id"]),
                        priority_tier=0,
                        now_ns=t0 + 1,
                    )

                from sourdough.agent import AgentRunner, LocalDeskHandle
                from sourdough.company import (
                    CompanyGateway,
                    InMemoryCompanyVault,
                    access,
                )

                gw = CompanyGateway(
                    conn=conn, store_dir=root, vault=InMemoryCompanyVault()
                )
                reg = AdapterRegistry()
                reg.register(ScriptedAdapter(_handler))
                disp = CompanyDispatcher(
                    conn=conn,
                    company_id=cid,
                    gateway=gw,
                    runner=AgentRunner(registry=reg),
                    desk_opener=LocalDeskHandle.open_for_run,
                    max_parallel_agents=2,
                    store_dir=root,
                )
                try:
                    _done, launched = disp.dispatch_async(now_ns=t0 + 2)
                    self.assertEqual(launched, 1)
                    self.assertTrue(started.wait(timeout=2.0))

                    # Pause interrupts DB row back to 'queued', then immediately resume while worker 1 is still unwinding!
                    with write_tx(conn):
                        p = access.activate_pause(
                            conn,
                            cid,
                            triggered_by=board_id,
                            reason="brief pause",
                            scope_ref="company:all",
                            cause_category="board_pause",
                            now_ns=t0 + 3,
                        )
                        inbox.interrupt_running_items(
                            conn,
                            cid,
                            cause_category="board_pause",
                            now_ns=t0 + 3,
                        )
                        access.release_pause(
                            conn,
                            cid,
                            pause_id=str(p["pause_id"]),
                            expected_revision=int(p["revision"]),
                            released_by=board_id,
                            now_ns=t0 + 4,
                        )

                    # Even though DB row is 'queued' and a pool slot is free, founder is still in _active_workers -> MUST NOT launch overlap!
                    _done2, launched2 = disp.dispatch_async(now_ns=t0 + 5)
                    self.assertEqual(launched2, 0)
                    self.assertEqual(max_concurrent, 1)

                    # Release unwinding worker -> after it finishes completely, next dispatch runs cleanly.
                    release.set()
                    disp.wait_for_active(timeout_seconds=3.0)
                    _done3, launched3 = disp.dispatch_async(now_ns=t0 + 6)
                    self.assertEqual(launched3, 1)
                    disp.wait_for_active(timeout_seconds=3.0)
                    self.assertEqual(max_concurrent, 1)
                finally:
                    release.set()
                    disp.shutdown(interrupt_active=True, timeout_seconds=3.0)
            finally:
                conn.close()

    def test_incompatible_legacy_schema_rejected_and_fk_errors_not_swallowed(
        self,
    ) -> None:
        """P1 regression: pre-slimming stores fail closed in initialize_core_schema, and enqueue never swallows non-unique IntegrityError."""
        import sqlite3
        from sourdough.errors import FatalSystemError

        with tempfile.TemporaryDirectory() as td:
            conn = open_writer(Path(td) / "legacy.sqlite")
            try:
                initialize_core_schema(conn)
                # Mutate inbox to add back legacy NOT NULL topic column (simulating parent revision store).
                conn.execute(
                    "ALTER TABLE inbox ADD COLUMN topic TEXT NOT NULL DEFAULT ''"
                )
                with self.assertRaises(FatalSystemError) as ctx:
                    initialize_core_schema(conn)
                self.assertIn(
                    "Incompatible Core schema for table 'inbox'", str(ctx.exception)
                )
            finally:
                conn.close()

            # On a valid slimmed store, duplicate (company, agent, event) returns None,
            # while an invalid event_id FK violation MUST raise sqlite3.IntegrityError.
            conn2 = open_writer(Path(td) / "valid.sqlite")
            try:
                initialize_core_schema(conn2)
                t0 = time_ns()
                with write_tx(conn2):
                    founded = workplace.found_company(
                        conn2,
                        company_name="FK Check Co",
                        store_dir=Path(td),
                        founder_runtime_binding={
                            "provider": "scripted",
                            "model": "scripted",
                            "adapter": "scripted",
                        },
                        company_id="co-fk-check",
                        initial_capital_minor=100_000,
                        now_ns=t0,
                    )
                    cid = str(founded["company"]["principal_id"])
                    fid = str(founded["founder"]["principal_id"])
                    ev = events.publish_event(
                        conn2,
                        cid,
                        topic="message:posted",
                        producer_domain="core",
                        resource_ref="channel:board",
                        payload={"body": "hi"},
                        occurred_at_ns=t0 + 1,
                    )
                    first = inbox.enqueue_inbox_item(
                        conn2,
                        cid,
                        agent_id=fid,
                        event_id=str(ev["event_id"]),
                        now_ns=t0 + 1,
                    )
                    self.assertIsNotNone(first)
                    dup = inbox.enqueue_inbox_item(
                        conn2,
                        cid,
                        agent_id=fid,
                        event_id=str(ev["event_id"]),
                        now_ns=t0 + 1,
                    )
                    self.assertIsNone(dup)
                    with self.assertRaises(sqlite3.IntegrityError):
                        inbox.enqueue_inbox_item(
                            conn2,
                            cid,
                            agent_id=fid,
                            event_id="ev-does-not-exist",
                            now_ns=t0 + 2,
                        )
            finally:
                conn2.close()

    def test_concurrent_shutdown_unblocks_when_single_sync_step_completes(self) -> None:
        """P2 regression: shutdown()/wait_for_active() during single-item step() unblocks cleanly when step finishes."""
        entered = threading.Event()
        release = threading.Event()

        def _handler(
            _item: InboxItem,
            _gateway: GatewayClient,
            _desk: DeskHandle,
            _binding: RuntimeBinding,
            _caps: CapabilityCatalog,
        ) -> AdapterTurnOutput:
            entered.set()
            release.wait(timeout=5.0)
            return AdapterTurnOutput(status="completed", final_text="ok")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            conn = open_writer(root / "company.sqlite")
            try:
                initialize_core_schema(conn)
                t0 = time_ns()
                with write_tx(conn):
                    founded = workplace.found_company(
                        conn,
                        company_name="Sync Placeholder Co",
                        store_dir=root,
                        founder_runtime_binding={
                            "provider": "scripted",
                            "model": "scripted",
                            "adapter": "scripted",
                        },
                        company_id="co-sync-ph",
                        initial_capital_minor=500_000,
                        now_ns=t0,
                    )
                    cid = str(founded["company"]["principal_id"])
                    fid = str(founded["founder"]["principal_id"])
                    ev = events.publish_event(
                        conn,
                        cid,
                        topic="message:posted",
                        producer_domain="core",
                        resource_ref="channel:board",
                        payload={"body": "sync"},
                        occurred_at_ns=t0 + 1,
                    )
                    inbox.enqueue_inbox_item(
                        conn,
                        cid,
                        agent_id=fid,
                        event_id=str(ev["event_id"]),
                        now_ns=t0 + 1,
                    )

                from sourdough.agent import AgentRunner, LocalDeskHandle
                from sourdough.company import CompanyGateway, InMemoryCompanyVault

                gw = CompanyGateway(
                    conn=conn, store_dir=root, vault=InMemoryCompanyVault()
                )
                reg = AdapterRegistry()
                reg.register(ScriptedAdapter(_handler))
                disp = CompanyDispatcher(
                    conn=conn,
                    company_id=cid,
                    gateway=gw,
                    runner=AgentRunner(registry=reg),
                    desk_opener=LocalDeskHandle.open_for_run,
                    max_parallel_agents=2,
                    store_dir=root,
                )
                step_done = threading.Event()
                shutdown_done = threading.Event()

                def _run_step() -> None:
                    disp.step(agent_id=fid, now_ns=t0 + 2)
                    step_done.set()

                def _run_shutdown() -> None:
                    disp.shutdown(interrupt_active=False)
                    shutdown_done.set()

                t_step = threading.Thread(target=_run_step, daemon=True)
                t_step.start()
                self.assertTrue(entered.wait(timeout=2.0))

                t_shut = threading.Thread(target=_run_shutdown, daemon=True)
                t_shut.start()
                time.sleep(0.05)
                release.set()

                self.assertTrue(step_done.wait(timeout=2.0))
                self.assertTrue(
                    shutdown_done.wait(timeout=2.0),
                    "shutdown() must unblock promptly once single-item step() finishes",
                )
            finally:
                release.set()
                conn.close()

    def test_concurrent_reconcile_outbox_never_fails_live_prepared_external_call(
        self,
    ) -> None:
        """PR #220 R2 P1: live external call in 'prepared' state must be protected from concurrent reconcile_outbox()."""
        from contextlib import contextmanager

        from sourdough.company import CompanyGateway, InMemoryCompanyVault
        from sourdough.external import SandboxVenueConnector, TradingDomain
        from sourdough.foundation.contracts import CallerPrincipal

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            store = root / "company.sqlite"
            t0 = time_ns()
            conn = open_writer(store)
            try:
                initialize_core_schema(conn)
                with write_tx(conn):
                    founded = workplace.found_company(
                        conn,
                        company_name="Outbox Race Co",
                        store_dir=root,
                        founder_runtime_binding={
                            "provider": "scripted",
                            "model": "scripted",
                            "adapter": "scripted",
                        },
                        company_id="co-outbox-race",
                        initial_capital_minor=500_000,
                        now_ns=t0,
                    )
                cid = str(founded["company"]["principal_id"])
                board = CallerPrincipal(
                    company_id=cid,
                    principal_id=str(founded["board"]["principal_id"]),
                    kind="board",
                )
                gw = CompanyGateway(
                    conn=conn, store_dir=root, vault=InMemoryCompanyVault()
                )
                venue = SandboxVenueConnector(receipts_path=root / "receipts.json")
                gw.register_connector(venue, company_id=cid, environment="sandbox")
                gw.register_domain(TradingDomain(store_path=store), company_id=cid)
                open_resp = gw.call(
                    board,
                    "trading.book.open",
                    {
                        "book_id": "b-race",
                        "name": "Race Book",
                        "initial_cash_minor": 100_000,
                    },
                    call_id="c-race-open",
                )
                self.assertTrue(open_resp.ok, open_resp)

                after_boundary_a = threading.Event()
                release_boundary_b = threading.Event()
                worker_tid: list[int] = []
                worker_tx_count = 0
                orig_write_tx = gw._write_tx  # noqa: SLF001

                @contextmanager
                def _paused_write_tx():
                    nonlocal worker_tx_count
                    is_worker = (
                        bool(worker_tid) and threading.get_ident() == worker_tid[0]
                    )
                    if is_worker:
                        worker_tx_count += 1
                    tx_num = worker_tx_count if is_worker else -1
                    with orig_write_tx():
                        yield
                    # Pause strictly after Boundary A committed the 'prepared' row (before Boundary B).
                    if is_worker and tx_num == 1:
                        after_boundary_a.set()
                        release_boundary_b.wait(timeout=5.0)

                gw._write_tx = _paused_write_tx  # type: ignore[method-assign]  # noqa: SLF001
                outcome_box: list[object] = []

                def _submit_order() -> None:
                    worker_tid.append(threading.get_ident())
                    outcome_box.append(
                        gw.call(
                            board,
                            "trading.order.submit",
                            {
                                "book_id": "b-race",
                                "instrument_id": "BTC-USDT",
                                "side": "buy",
                                "quantity": 1,
                                "limit_price_minor": 100,
                            },
                            call_id="c-race-order-1",
                            idempotency_key="race-order-1",
                        )
                    )

                t = threading.Thread(target=_submit_order, daemon=True)
                t.start()
                self.assertTrue(
                    after_boundary_a.wait(timeout=3.0),
                    "Worker should have committed Boundary A prepared row",
                )
                # Confirm the prepared row is durably visible in SQLite while Boundary B is paused.
                row_mid = conn.execute(
                    "SELECT effect_state, dispatch_count FROM gateway_call WHERE company_id = ? AND call_id = ?",
                    (cid, "c-race-order-1"),
                ).fetchone()
                self.assertIsNotNone(row_mid)
                self.assertEqual(str(row_mid["effect_state"]), "prepared")
                self.assertEqual(int(row_mid["dispatch_count"]), 0)

                # Concurrent resident tick reconciliation MUST skip this live prepared call!
                reconciled = gw.reconcile_outbox(cid)
                self.assertEqual(
                    reconciled,
                    [],
                    f"reconcile_outbox must not touch live prepared call: {reconciled}",
                )

                release_boundary_b.set()
                t.join(timeout=5.0)
                self.assertEqual(len(outcome_box), 1)
                resp = outcome_box[0]
                self.assertTrue(resp.ok, resp)
                self.assertEqual(resp.data["status"], "filled")
                self.assertEqual(gw._in_flight_external_calls, set())  # noqa: SLF001

                row_after = conn.execute(
                    "SELECT effect_state, dispatch_count, error_code FROM gateway_call WHERE company_id = ? AND call_id = ?",
                    (cid, "c-race-order-1"),
                ).fetchone()
                self.assertEqual(str(row_after["effect_state"]), "settled")
                self.assertEqual(int(row_after["dispatch_count"]), 1)
                self.assertIsNone(row_after["error_code"])
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()
