"""Deterministic ($0) unit tests for bounded parallel multi-agent shift dispatching."""

from __future__ import annotations

import tempfile
import threading
import unittest
from pathlib import Path
from time import time_ns

from collections.abc import Callable

from sourdough.agent import (
    AdapterRegistry,
    AgentRunner,
    LocalDeskHandle,
    project_desk_files,
)
from sourdough.agent.adapters.protocol import AdapterTurnOutput, ShiftRequest
from sourdough.company import (
    CompanyGateway,
    InMemoryCompanyVault,
    access,
    events,
    inbox,
    interactions,
    ledger,
    workplace,
)
from sourdough.company.memory_index import MemoryIndexStore
from sourdough.errors import DomainRefused
from sourdough.foundation.contracts import (
    CallerPrincipal,
    CapabilityCatalog,
    DeskHandle,
    GatewayClient,
    InboxItem,
    RuntimeBinding,
)
from sourdough.foundation.storage import initialize_core_schema, open_writer, write_tx


class _CallbackAdapter:
    """Zero-cost test adapter that passes the full ShiftRequest (including cancel_event)."""

    adapter_name = "scripted"

    def __init__(self, handler: Callable[[ShiftRequest], AdapterTurnOutput]) -> None:
        self._handler = handler

    def run_shift(
        self,
        *,
        item: InboxItem,
        gateway: GatewayClient,
        desk: DeskHandle,
        binding: RuntimeBinding,
        system_prompt: str,
        user_prompt: str,
        capabilities: CapabilityCatalog,
        cancel_event: threading.Event,
    ) -> AdapterTurnOutput:
        return self._handler(
            ShiftRequest(
                item=item,
                gateway=gateway,
                desk=desk,
                binding=binding,
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                capabilities=capabilities,
                cancel_event=cancel_event,
            )
        )


class ParallelShiftDispatcherTests(unittest.TestCase):
    def _build_two_agent_env(
        self,
        root: Path,
        *,
        adapter: _CallbackAdapter,
        initial_capital_minor: int = 1_000_000,
        agent2_binding: dict[str, str] | None = None,
        max_parallel_agents: int = 2,
        max_agent_daily_minor: int
        | None = inbox.DEFAULT_AGENT_DAILY_INFERENCE_QUOTA_MINOR,
        max_company_daily_minor: int
        | None = inbox.DEFAULT_COMPANY_DAILY_INFERENCE_QUOTA_MINOR,
    ) -> dict[str, object]:
        t0 = time_ns() - 1_000_000_000
        store_path = root / "company.sqlite"
        conn = open_writer(store_path)
        initialize_core_schema(conn)
        db_lock = threading.RLock()
        vault = InMemoryCompanyVault({})
        registry = AdapterRegistry()
        registry.register(adapter)
        runner = AgentRunner(registry=registry)

        def _on_pause_interrupt(
            _cid: str, interrupted_run_ids: list[str], _cause: str
        ) -> None:
            if interrupted_run_ids:
                for rid in interrupted_run_ids:
                    runner.request_interrupt(rid)
            else:
                runner.request_interrupt(None)

        gateway = CompanyGateway(
            conn=conn,
            store_dir=root,
            vault=vault,
            db_lock=db_lock,
            on_pause_interrupt=_on_pause_interrupt,
        )
        with db_lock, write_tx(conn):
            founded = workplace.found_company(
                conn,
                company_name="Parallel Co",
                store_dir=root,
                founder_runtime_binding={
                    "provider": "scripted",
                    "model": "scripted",
                    "adapter": "scripted",
                    "profile_id": "default",
                },
                company_id="co-par",
                initial_capital_minor=initial_capital_minor,
                now_ns=t0,
            )
            cid = str(founded["company"]["principal_id"])
            board_id = str(founded["board"]["principal_id"])
            founder_id = str(founded["founder"]["principal_id"])
            hired = workplace.hire_employee(
                conn,
                cid,
                hired_by=board_id,
                manager_id=founder_id,
                principal_id="agent-worker",
                display_name="Worker",
                title="Engineer",
                runtime_binding=agent2_binding
                or {
                    "provider": "scripted",
                    "model": "scripted",
                    "adapter": "scripted",
                    "profile_id": "default",
                },
                store_dir=root,
                role_names=("employee",),
                now_ns=t0 + 1,
            )
            worker_id = str(hired["principal"]["principal_id"])
            for pid in (founder_id, worker_id):
                spec = workplace.build_desk_projection_spec(
                    conn, cid, pid, store_dir=root
                )
                project_desk_files(
                    spec["desk_root"],
                    company_name=spec["company_name"],
                    agent_id=spec["agent_id"],
                    display_name=spec["display_name"],
                    title=spec["title"],
                    role_names=spec["role_names"],
                    installed_domains=spec["installed_domains"],
                    domain_skills=spec["domain_skills"],
                    company_charter=spec["company_charter"],
                )

        dispatcher = inbox.CompanyDispatcher(
            conn=conn,
            company_id=cid,
            gateway=gateway,
            runner=runner,
            desk_opener=LocalDeskHandle.open_for_run,
            max_parallel_agents=max_parallel_agents,
            max_agent_daily_inference_minor=max_agent_daily_minor,
            max_company_daily_inference_minor=max_company_daily_minor,
            db_lock=db_lock,
            vault=vault,
            store_dir=root,
        )
        return {
            "conn": conn,
            "db_lock": db_lock,
            "cid": cid,
            "board_id": board_id,
            "board": CallerPrincipal(
                company_id=cid, principal_id=board_id, kind="board"
            ),
            "founder_id": founder_id,
            "worker_id": worker_id,
            "gateway": gateway,
            "runner": runner,
            "dispatcher": dispatcher,
            "t0": t0,
        }

    def test_two_distinct_agents_execute_concurrently_via_barrier(self) -> None:
        """Two distinct active agents meet at a threading.Barrier(2) inside a single step_parallel wave."""
        barrier = threading.Barrier(2, timeout=5.0)
        seen_threads: dict[str, int] = {}
        seen_lock = threading.Lock()

        def _handler(req: ShiftRequest) -> AdapterTurnOutput:
            with seen_lock:
                seen_threads[req.item.agent_id] = threading.get_ident()
            # Only passes if BOTH agents are genuinely executing concurrently!
            barrier.wait()
            res_write = req.gateway.call(
                "desk.write",
                {
                    "path": "MEMORY.md",
                    "content": f"# Note\nPARALLEL_{req.item.agent_id}\n",
                    "mode": "replace",
                },
                call_id=f"desk-write-{req.item.agent_id}",
            )
            assert res_write.ok, res_write
            res_post = req.gateway.call(
                "channel.post",
                {
                    "channel_id": "general",
                    "body": f"Concurrent reply from {req.item.agent_id}",
                },
                call_id=f"channel-post-{req.item.agent_id}",
            )
            assert res_post.ok, res_post
            return AdapterTurnOutput(
                status="completed",
                final_text=f"done:{req.item.agent_id}",
                tool_calls_made=2,
            )

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env = self._build_two_agent_env(root, adapter=_CallbackAdapter(_handler))
            conn = env["conn"]
            cid = str(env["cid"])
            t0 = int(env["t0"])
            try:
                with env["db_lock"], write_tx(conn):
                    for idx, aid in enumerate((env["founder_id"], env["worker_id"])):
                        ev = events.publish_event(
                            conn,
                            cid,
                            topic="message:posted",
                            producer_domain="core",
                            resource_ref="channel:general",
                            payload={"body": f"Task {idx} for {aid}"},
                            occurred_at_ns=t0 + 10 + idx,
                        )
                        inbox.enqueue_inbox_item(
                            conn,
                            cid,
                            agent_id=str(aid),
                            event_id=str(ev["event_id"]),
                            topic="message:posted",
                            priority_tier=1,
                            resource_ref="channel:general",
                            payload={"body": f"Task {idx} for {aid}"},
                            now_ns=t0 + 10 + idx,
                        )

                results = env["dispatcher"].step_parallel(max_workers=2, now_ns=t0 + 20)
                self.assertEqual(len(results), 2)
                self.assertEqual(
                    {item.agent_id for item, _ in results},
                    {"agent-founder", "agent-worker"},
                )
                self.assertTrue(all(out.status == "completed" for _, out in results))
                self.assertEqual(
                    len(set(seen_threads.values())),
                    2,
                    "Distinct agents must execute on distinct worker threads concurrently",
                )
                self.assertEqual(env["dispatcher"].memory_finalizer_error_count, 0)

                # Both Desks' FTS5 indexes have their concurrent notes indexed cleanly.
                idx_store = MemoryIndexStore(root)
                for aid in ("agent-founder", "agent-worker"):
                    hits = idx_store.search(
                        cid, aid, root / "desks" / aid, f"PARALLEL_{aid}"
                    )
                    self.assertGreaterEqual(len(hits["matches"]), 1)
            finally:
                conn.close()

    def test_same_agent_stays_serialized_and_tier4_dream_never_coschedules(
        self,
    ) -> None:
        """Per-agent single-running exclusivity holds and Tier 4 Dream never overlaps Tier 0-3 or another Dream."""
        executed_topics: list[tuple[str, str]] = []

        def _handler(req: ShiftRequest) -> AdapterTurnOutput:
            executed_topics.append((req.item.agent_id, req.item.topic))
            return AdapterTurnOutput(status="completed", final_text="ok")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env = self._build_two_agent_env(
                root, adapter=_CallbackAdapter(_handler), max_parallel_agents=4
            )
            conn = env["conn"]
            cid = str(env["cid"])
            t0 = int(env["t0"])
            try:
                # 1) Same agent with two non-batchable channel messages -> only 1 shift claimed in wave.
                with env["db_lock"], write_tx(conn):
                    ch2 = interactions.ensure_channel(
                        conn,
                        cid,
                        kind="project",
                        name="other",
                        visibility="company",
                        created_by=str(env["board_id"]),
                        now_ns=t0 + 5,
                    )
                    for idx, cref in enumerate(
                        ("channel:general", f"channel:{ch2['channel_id']}")
                    ):
                        ev = events.publish_event(
                            conn,
                            cid,
                            topic="message:posted",
                            producer_domain="core",
                            resource_ref=cref,
                            payload={"body": f"Msg {idx}"},
                            occurred_at_ns=t0 + 10 + idx,
                        )
                        inbox.enqueue_inbox_item(
                            conn,
                            cid,
                            agent_id="agent-founder",
                            event_id=str(ev["event_id"]),
                            topic="message:posted",
                            priority_tier=1,
                            resource_ref=cref,
                            payload={"body": f"Msg {idx}"},
                            now_ns=t0 + 10 + idx,
                        )
                wave1 = env["dispatcher"].step_parallel(max_workers=4, now_ns=t0 + 20)
                self.assertEqual(len(wave1), 1)
                wave2 = env["dispatcher"].step_parallel(max_workers=4, now_ns=t0 + 30)
                self.assertEqual(len(wave2), 1)

                # 2) Tier 1 for founder + Tier 4 Dream for worker -> ONLY Tier 1 claimed; Tier 4 stays queued!
                executed_topics.clear()
                with env["db_lock"], write_tx(conn):
                    ev_t1 = events.publish_event(
                        conn,
                        cid,
                        topic="message:posted",
                        producer_domain="core",
                        resource_ref="channel:general",
                        payload={"body": "Urgent tier 1"},
                        occurred_at_ns=t0 + 40,
                    )
                    inbox.enqueue_inbox_item(
                        conn,
                        cid,
                        agent_id="agent-founder",
                        event_id=str(ev_t1["event_id"]),
                        topic="message:posted",
                        priority_tier=1,
                        resource_ref="channel:general",
                        payload={"body": "Urgent tier 1"},
                        now_ns=t0 + 40,
                    )
                    for idx, aid in enumerate(("agent-founder", "agent-worker")):
                        ev_d = events.publish_event(
                            conn,
                            cid,
                            topic="system:dream_due",
                            producer_domain="core",
                            resource_ref=f"desk:{aid}",
                            payload={"reason": "idle"},
                            occurred_at_ns=t0 + 41 + idx,
                        )
                        inbox.enqueue_inbox_item(
                            conn,
                            cid,
                            agent_id=aid,
                            event_id=str(ev_d["event_id"]),
                            topic="system:dream_due",
                            priority_tier=4,
                            resource_ref=f"desk:{aid}",
                            payload={"reason": "idle"},
                            now_ns=t0 + 41 + idx,
                        )

                wave_t1 = env["dispatcher"].step_parallel(max_workers=4, now_ns=t0 + 50)
                self.assertEqual(len(wave_t1), 1)
                self.assertEqual(wave_t1[0][0].priority_tier, 1)

                # Now ONLY two Tier 4 Dreams remain queued -> claim_next_inbox_item / step_parallel runs strictly 1 at a time!
                with env["db_lock"], write_tx(conn):
                    claimed_batch = env["dispatcher"]._claim_shifts_locked(  # noqa: SLF001
                        max_workers=4, agent_id=None, ts=t0 + 60
                    )
                    self.assertEqual(
                        len(claimed_batch),
                        1,
                        "Tier 4 Dream must never co-schedule alongside another Tier 4 Dream",
                    )
                    self.assertEqual(claimed_batch[0].item.priority_tier, 4)
                    # While that Tier 4 Dream is running, claim_next_inbox_item refuses the 2nd agent's Tier 4 Dream too!
                    self.assertIsNone(
                        inbox.claim_next_inbox_item(
                            conn, cid, agent_id="agent-worker", now_ns=t0 + 61
                        )
                    )
            finally:
                conn.close()

    def test_board_pause_interrupts_all_concurrent_workers(self) -> None:
        """Whole-company Board Pause interrupts all concurrently executing agents cleanly."""
        both_started = threading.Barrier(2, timeout=5.0)
        ready_for_pause = threading.Event()
        entered = {"count": 0}
        entered_lock = threading.Lock()
        saw_cancel: dict[str, bool] = {}

        def _handler(req: ShiftRequest) -> AdapterTurnOutput:
            both_started.wait()
            with entered_lock:
                entered["count"] += 1
                if entered["count"] == 2:
                    ready_for_pause.set()
            cancelled = req.cancel_event.wait(timeout=5.0)
            with entered_lock:
                saw_cancel[req.item.agent_id] = cancelled
            return AdapterTurnOutput(
                status="interrupted" if cancelled else "completed",
                error_code="paused" if cancelled else None,
            )

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env = self._build_two_agent_env(root, adapter=_CallbackAdapter(_handler))
            conn = env["conn"]
            cid = str(env["cid"])
            t0 = int(env["t0"])
            try:
                with env["db_lock"], write_tx(conn):
                    for idx, aid in enumerate((env["founder_id"], env["worker_id"])):
                        ev = events.publish_event(
                            conn,
                            cid,
                            topic="message:posted",
                            producer_domain="core",
                            resource_ref="channel:general",
                            payload={"body": f"Work {idx}"},
                            occurred_at_ns=t0 + 10 + idx,
                        )
                        inbox.enqueue_inbox_item(
                            conn,
                            cid,
                            agent_id=str(aid),
                            event_id=str(ev["event_id"]),
                            topic="message:posted",
                            priority_tier=1,
                            resource_ref="channel:general",
                            payload={"body": f"Work {idx}"},
                            now_ns=t0 + 10 + idx,
                        )

                def _trigger_pause() -> None:
                    self.assertTrue(ready_for_pause.wait(timeout=5.0))
                    resp = env["gateway"].call(
                        env["board"],
                        "pause.activate",
                        {
                            "scope_ref": "company:all",
                            "cause_category": "board_pause",
                            "reason": "Pause concurrent wave",
                        },
                        call_id="pause-wave-1",
                    )
                    self.assertTrue(resp.ok, resp)

                pauser = threading.Thread(target=_trigger_pause, daemon=True)
                pauser.start()
                results = env["dispatcher"].step_parallel(max_workers=2)
                pauser.join(timeout=5.0)

                self.assertEqual(len(results), 2)
                self.assertEqual(
                    saw_cancel, {"agent-founder": True, "agent-worker": True}
                )
                self.assertTrue(all(out.status == "interrupted" for _, out in results))
            finally:
                conn.close()

    def test_wave_budget_coherence_and_post_shift_sibling_fencing(self) -> None:
        """Company budget violation reverts whole wave; single-agent quota isolates agent; post-shift exhaustion interrupts sibling."""
        # Part 1: Agent 1 (scripted) + Agent 2 (paid) with 0 cash -> company pause reverts Agent 1 too!
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ran: list[str] = []
            env = self._build_two_agent_env(
                root,
                adapter=_CallbackAdapter(
                    lambda req: (
                        ran.append(req.item.agent_id),
                        AdapterTurnOutput(status="completed"),
                    )[1]
                ),
                initial_capital_minor=0,
                agent2_binding={
                    "provider": "openai",
                    "model": "gpt-6-luna",
                    "adapter": "company_proxy",
                    "profile_id": "default",
                },
            )
            conn = env["conn"]
            cid = str(env["cid"])
            t0 = int(env["t0"])
            try:
                with env["db_lock"], write_tx(conn):
                    for idx, aid in enumerate((env["founder_id"], env["worker_id"])):
                        ev = events.publish_event(
                            conn,
                            cid,
                            topic="message:posted",
                            producer_domain="core",
                            resource_ref="channel:general",
                            payload={"body": f"Zero cash {idx}"},
                            occurred_at_ns=t0 + 10 + idx,
                        )
                        inbox.enqueue_inbox_item(
                            conn,
                            cid,
                            agent_id=str(aid),
                            event_id=str(ev["event_id"]),
                            topic="message:posted",
                            priority_tier=1,
                            resource_ref="channel:general",
                            payload={"body": f"Zero cash {idx}"},
                            now_ns=t0 + 10 + idx,
                        )
                res = env["dispatcher"].step_parallel(max_workers=2, now_ns=t0 + 20)
                self.assertEqual(res, [])
                self.assertEqual(ran, [])
                self.assertTrue(access.is_paused(conn, cid, "company:all"))
                queued = inbox.list_inbox(conn, cid, states=("queued",))
                self.assertEqual(len(queued), 2)
                self.assertTrue(all(int(r["attempt_count"]) == 0 for r in queued))
            finally:
                conn.close()

        # Part 2: Agent 1 exceeds per-agent daily quota while Agent 2 is under quota -> Agent 2 still executes!
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ran2: list[str] = []
            env2 = self._build_two_agent_env(
                root,
                adapter=_CallbackAdapter(
                    lambda req: (
                        ran2.append(req.item.agent_id),
                        AdapterTurnOutput(status="completed"),
                    )[1]
                ),
                initial_capital_minor=500_000,
                max_agent_daily_minor=100,
                max_company_daily_minor=10_000,
            )
            conn2 = env2["conn"]
            cid2 = str(env2["cid"])
            t0 = int(env2["t0"])
            try:
                with env2["db_lock"], write_tx(conn2):
                    ledger.settle_provider_cost(
                        conn2,
                        cid2,
                        actor_id="agent-founder",
                        run_id="run-prior-spend",
                        cost_minor=150,
                        currency="USD",
                        input_tokens=10,
                        cached_input_tokens=0,
                        output_tokens=10,
                        model="scripted",
                        provider="scripted",
                        occurred_at_ns=t0 + 5,
                    )
                    for idx, aid in enumerate(("agent-founder", "agent-worker")):
                        ev = events.publish_event(
                            conn2,
                            cid2,
                            topic="message:posted",
                            producer_domain="core",
                            resource_ref="channel:general",
                            payload={"body": f"Quota check {idx}"},
                            occurred_at_ns=t0 + 10 + idx,
                        )
                        inbox.enqueue_inbox_item(
                            conn2,
                            cid2,
                            agent_id=aid,
                            event_id=str(ev["event_id"]),
                            topic="message:posted",
                            priority_tier=1,
                            resource_ref="channel:general",
                            payload={"body": f"Quota check {idx}"},
                            now_ns=t0 + 10 + idx,
                        )
                res2 = env2["dispatcher"].step_parallel(max_workers=2, now_ns=t0 + 20)
                self.assertEqual([item.agent_id for item, _ in res2], ["agent-worker"])
                self.assertEqual(ran2, ["agent-worker"])
                self.assertTrue(access.is_paused(conn2, cid2, "agent:agent-founder"))
                self.assertFalse(access.is_paused(conn2, cid2, "company:all"))
            finally:
                conn2.close()

        # Part 3: Post-shift cost settlement on founder exhausts company daily quota -> interrupts still-running worker!
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            started_barrier = threading.Barrier(2, timeout=5.0)
            worker_cancelled = {"flag": False}

            def _post_spend_handler(req: ShiftRequest) -> AdapterTurnOutput:
                started_barrier.wait()
                if req.item.agent_id == "agent-founder":
                    return AdapterTurnOutput(
                        status="completed",
                        cost_minor=200,
                        input_tokens=50,
                        output_tokens=20,
                    )
                # Worker waits for company safety_hold interrupt triggered when founder settles!
                cancelled = req.cancel_event.wait(timeout=5.0)
                worker_cancelled["flag"] = cancelled
                return AdapterTurnOutput(
                    status="interrupted" if cancelled else "completed",
                    error_code="safety_hold" if cancelled else None,
                )

            env3 = self._build_two_agent_env(
                root,
                adapter=_CallbackAdapter(_post_spend_handler),
                initial_capital_minor=500_000,
                max_agent_daily_minor=500,
                max_company_daily_minor=150,
            )
            conn3 = env3["conn"]
            cid3 = str(env3["cid"])
            t0 = int(env3["t0"])
            try:
                with env3["db_lock"], write_tx(conn3):
                    for idx, aid in enumerate(("agent-founder", "agent-worker")):
                        ev = events.publish_event(
                            conn3,
                            cid3,
                            topic="message:posted",
                            producer_domain="core",
                            resource_ref="channel:general",
                            payload={"body": f"Post-spend {idx}"},
                            occurred_at_ns=t0 + 10 + idx,
                        )
                        inbox.enqueue_inbox_item(
                            conn3,
                            cid3,
                            agent_id=aid,
                            event_id=str(ev["event_id"]),
                            topic="message:posted",
                            priority_tier=1,
                            resource_ref="channel:general",
                            payload={"body": f"Post-spend {idx}"},
                            now_ns=t0 + 10 + idx,
                        )
                res3 = env3["dispatcher"].step_parallel(max_workers=2)
                self.assertEqual(len(res3), 2)
                self.assertTrue(worker_cancelled["flag"])
                self.assertTrue(access.is_paused(conn3, cid3, "company:all"))
            finally:
                conn3.close()

    def test_early_interrupt_before_run_item_entry_prevents_adapter_execution(
        self,
    ) -> None:
        """An interrupt signaled before AgentRunner.run_item enters must not be lost."""
        adapter_called = {"count": 0}

        def _handler(_req: ShiftRequest) -> AdapterTurnOutput:
            adapter_called["count"] += 1
            return AdapterTurnOutput(status="completed")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env = self._build_two_agent_env(root, adapter=_CallbackAdapter(_handler))
            conn = env["conn"]
            cid = str(env["cid"])
            t0 = int(env["t0"])
            try:
                with env["db_lock"], write_tx(conn):
                    ev = events.publish_event(
                        conn,
                        cid,
                        topic="message:posted",
                        producer_domain="core",
                        resource_ref="channel:general",
                        payload={"body": "Early cancel test"},
                        occurred_at_ns=t0 + 10,
                    )
                    inbox.enqueue_inbox_item(
                        conn,
                        cid,
                        agent_id="agent-founder",
                        event_id=str(ev["event_id"]),
                        topic="message:posted",
                        priority_tier=1,
                        resource_ref="channel:general",
                        payload={"body": "Early cancel test"},
                        now_ns=t0 + 10,
                    )
                    claimed = env["dispatcher"]._claim_shifts_locked(  # noqa: SLF001
                        max_workers=1, agent_id="agent-founder", ts=t0 + 20
                    )
                self.assertEqual(len(claimed), 1)
                ctx = claimed[0]
                # Signal interrupt BEFORE run_item() has even been invoked!
                env["runner"].request_interrupt(ctx.item.run_id)
                _item, outcome = env["dispatcher"]._execute_claimed_shift(  # noqa: SLF001
                    ctx, now_ns=t0 + 20
                )
                self.assertEqual(outcome.status, "interrupted")
                self.assertEqual(adapter_called["count"], 0)
            finally:
                conn.close()

    def test_invalid_max_parallel_agents_rejected(self) -> None:
        for bad in (0, -1, True, False, inbox.MAX_PARALLEL_AGENTS_CAP + 1):
            with self.assertRaises(DomainRefused):
                inbox.validate_max_parallel_agents(bad)  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()
