"""EventRouter, TimerScheduler (croniter + Pause coalescing) & Hypothesis lease/fencing suite."""

from __future__ import annotations

import pathlib

import pytest
from hypothesis import settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, rule
from tests.fakes.events import FakeEventTransport

from sourdough.company import (
    ActionGateway,
    BindPolicyInput,
    EventRouter,
    InboxCoordinator,
    OperationalPauseService,
    PolicyService,
    ScheduleTimerInput,
    SourceRateLimit,
    TimerScheduler,
)
from sourdough.company.handlers.common import ActionSpec
from sourdough.company.scheduler.inbox import ShiftSettlementRequest
from sourdough.foundation.config import RuntimeConfig
from sourdough.foundation.contracts.events import EventEnvelope
from sourdough.foundation.contracts.proxy import ActionCallRequest, ActionDescriptor
from sourdough.foundation.contracts.state_models import (
    AgentRecord,
    EventSubscriptionRecord,
    InboxItemRecord,
    PolicyStatementRecord,
    ShiftRecord,
)
from sourdough.foundation.errors import ShiftFencedError
from sourdough.foundation.storage import SqlStateStore


class _MutableClock:
    def __init__(self, start_ns: int = 1_700_000_000_000_000_000) -> None:
        self.t = start_ns

    def now_ns(self) -> int:
        return self.t


def _seed_agent(state: SqlStateStore, agent_id: str) -> None:
    with state.begin_write() as uow:
        uow.agents.insert(
            AgentRecord(
                agent_id=agent_id,
                name=agent_id.upper(),
                agent_dir=f"agents/{agent_id}",
                mission="Work",
                adapter="acp",
                provider="openai_codex",
                execution_profile_ref="default",
                fencing_token=1,
                status="active",
                created_at_ns=1,
            )
        )
        uow.commit()


def test_event_router_wildcards_anti_self_wake_loop_depth_and_rate_limit(
    tmp_path: pathlib.Path,
) -> None:
    clock = _MutableClock(1_000_000_000)
    state = SqlStateStore.from_data_dir(tmp_path / "db")
    try:
        _seed_agent(state, "ceo")
        _seed_agent(state, "finance")
        with state.begin_write() as uow:
            uow.scheduler.upsert_subscription(
                EventSubscriptionRecord(
                    subscription_id="sub-1",
                    agent_id="finance",
                    label="billing-events",
                    topic_pattern="connector.billing.>",
                    enabled=True,
                    assigned_by="board:owner",
                    created_at_ns=1,
                    updated_at_ns=1,
                )
            )
            uow.scheduler.upsert_subscription(
                EventSubscriptionRecord(
                    subscription_id="sub-2",
                    agent_id="ceo",
                    label="work-all",
                    topic_pattern="work.*",
                    enabled=True,
                    assigned_by="board:owner",
                    created_at_ns=1,
                    updated_at_ns=1,
                )
            )
            uow.commit()

        router = EventRouter(
            state=state,
            rate_limit=SourceRateLimit(max_events_per_window=2, window_ns=10_000_000_000),
            clock=clock,
        )

        # 1. Anti-self-wake: ceo emitting work.updated does NOT wake ceo; wakes target finance.
        st1 = router.route_batch(
            [
                EventEnvelope(
                    event_id="ev-self",
                    topic="work.updated",
                    source="core.collab",
                    actor_id="agent:ceo",
                    target_ids=("ceo", "finance"),
                )
            ]
        )
        assert st1.enqueued == 1

        # 2. Default max_loop_depth is 12 (ADR-38 / REQ-SYS-11): depth=6 passes, depth>=12 drops.
        st_depth6 = router.route_batch(
            [
                EventEnvelope(
                    event_id="ev-loop-ok",
                    topic="message.posted",
                    source="core.collab",
                    actor_id="agent:ceo",
                    target_ids=("finance",),
                    loop_depth=6,
                )
            ]
        )
        assert st_depth6.enqueued == 1
        assert st_depth6.dropped_loop_depth == 0

        st_loop = router.route_batch(
            [
                EventEnvelope(
                    event_id="ev-loop",
                    topic="message.posted",
                    source="core.collab",
                    actor_id="agent:ceo",
                    target_ids=("finance",),
                    loop_depth=12,
                )
            ]
        )
        assert st_loop.dropped_loop_depth == 1
        assert st_loop.enqueued == 0

        # 3. External source rate limiting caps burst to 2 per window and deduplicates retries.
        burst = [
            EventEnvelope(
                event_id=f"ev-ext-{i}",
                topic="connector.billing.invoice.paid",
                source="connector.billing",
            )
            for i in range(4)
        ]
        st_burst = router.route_batch(burst)
        assert st_burst.enqueued == 2
        assert st_burst.dropped_rate_limited == 2

        # 4. Duplicate event_id is idempotent (ON CONFLICT DO NOTHING).
        clock.t += 20_000_000_000
        st_dup = router.route_batch([burst[0]])
        assert st_dup.enqueued == 0
        assert st_dup.deduplicated == 1
    finally:
        state.close()


async def test_timer_scheduler_croniter_pause_coalescing_and_event_first_path(
    tmp_path: pathlib.Path,
) -> None:
    # Base time: 2026-01-01T00:00:00Z
    base_ns = 1_767_225_600 * 1_000_000_000
    clock = _MutableClock(base_ns)
    state = SqlStateStore.from_data_dir(tmp_path / "db")
    transport = FakeEventTransport()
    pause = OperationalPauseService(hooks=None)
    scheduler = TimerScheduler(state=state, transport=transport, pause_guard=pause, clock=clock)
    router = EventRouter(state=state, clock=clock)

    try:
        _seed_agent(state, "ceo")
        # Hourly cron timer starting at 01:00Z.
        tmr = scheduler.create_timer(
            ScheduleTimerInput(
                agent_id="ceo",
                kind="recurring",
                label="hourly-check",
                cron_expr="0 * * * *",
                timezone="UTC",
                actor_id="agent:ceo",
            )
        )
        assert tmr.due_at_ns == base_ns + 3600 * 1_000_000_000

        # Engage company Pause and jump 5 hours ahead -> MUST emit 0 while paused.
        pause.engage("company:all", reason="Maintenance", actor_id="board:owner")
        clock.t = base_ns + 5 * 3600 * 1_000_000_000 + 30 * 1_000_000_000
        assert await scheduler.tick() == []

        # Resume Pause -> all 5 missed hours coalesce into ONE single timer.due emission!
        pause.resume("company:all", actor_id="board:owner")
        emitted = await scheduler.tick()
        assert len(emitted) == 1
        assert emitted[0].topic == "timer.due"
        assert emitted[0].target_ids == ("ceo",)

        # TimerScheduler NEVER touched inbox directly; EventRouter routes it via EventTransport!
        with state.begin_read() as ro:
            assert ro.scheduler.list_due_timers(now_ns=clock.t) == []
        delivered = await transport.drain_once(
            consumer_name="router",
            topic_filter=">",
            batch_size=10,
            handler=router.handle_batch,
        )
        assert delivered == 1

        # Next tick immediately after emits nothing because next_due jumped strictly past now_ns!
        assert await scheduler.tick() == []
    finally:
        state.close()


class _InboxLeaseFencingMachine(RuleBasedStateMachine):
    """Hypothesis stateful model proving single-active-shift & monotonic fencing invariants."""

    def __init__(self) -> None:
        super().__init__()
        self.clock = _MutableClock(1_000)
        self.state = SqlStateStore("sqlite:///:memory:", run_migrations=True)
        _seed_agent(self.state, "ceo")
        self.coord = InboxCoordinator(self.state, clock=self.clock)
        self.event_counter = 0
        self.shift_counter = 0
        self.last_fencing = 1
        self.active_shift: tuple[str, int, int] | None = None  # (shift_id, fencing, lease_exp)
        self.stale_shifts: list[tuple[str, int]] = []

    @rule(priority=st.integers(min_value=0, max_value=4))
    def enqueue_event(self, priority: int) -> None:
        self.event_counter += 1
        eid = f"ev-{self.event_counter}"
        with self.state.begin_write() as uow:
            uow.scheduler.enqueue_inbox_idempotent(
                InboxItemRecord(
                    item_id=f"inb-{self.event_counter}",
                    agent_id="ceo",
                    event_id=eid,
                    topic="message.posted",
                    event_payload_json="{}",
                    priority=priority,
                    state="queued",
                    attempt_count=0,
                    next_attempt_at_ns=self.clock.now_ns(),
                    created_at_ns=self.clock.now_ns(),
                    updated_at_ns=self.clock.now_ns(),
                )
            )
            uow.commit()

    @rule(lease_dur=st.integers(min_value=10, max_value=200))
    def try_claim(self, lease_dur: int) -> None:
        self.shift_counter += 1
        sid = f"sh-{self.shift_counter}"
        claimed = self.coord.claim("ceo", shift_id=sid, lease_duration_ns=lease_dur)
        if self.active_shift is not None:
            # Single-active-shift invariant: NEVER claim a second shift while one is running!
            assert claimed is None
        elif claimed is not None:
            assert claimed.fencing_token > self.last_fencing
            self.last_fencing = claimed.fencing_token
            self.active_shift = (sid, claimed.fencing_token, self.clock.now_ns() + lease_dur)

    @rule(delta=st.integers(min_value=1, max_value=250))
    def advance_time_and_reclaim(self, delta: int) -> None:
        self.clock.t += delta
        reclaimed_pairs = list(self.coord.reclaim_expired())
        reclaimed = [sid for sid, _ in reclaimed_pairs]
        if self.active_shift is not None:
            sid, tok, exp = self.active_shift
            if exp <= self.clock.now_ns():
                assert sid in reclaimed
                self.stale_shifts.append((sid, tok))
                self.active_shift = None
                # Reclaim MUST bump fencing token strictly monotonically.
                with self.state.begin_read() as ro:
                    ag = ro.agents.get("ceo")
                    assert ag is not None and ag.fencing_token > self.last_fencing
                    self.last_fencing = ag.fencing_token
            else:
                assert reclaimed == []

    @rule(succeed=st.booleans())
    def settle_active_shift(self, succeed: bool) -> None:
        if self.active_shift is None:
            return
        sid, tok, _ = self.active_shift
        now_ns = self.clock.now_ns()
        ok, settled = self.coord.try_settle(
            ShiftSettlementRequest(
                agent_id="ceo",
                shift_id=sid,
                fencing_token=tok,
                shift_status="succeeded" if succeed else "failed",
                final_inbox_state="done" if succeed else "queued",
                finished_at_ns=now_ns,
                next_attempt_at_ns=now_ns,
            )
        )
        assert ok is True and settled >= 1
        self.active_shift = None

    @rule()
    def stale_worker_cannot_settle(self) -> None:
        if not self.stale_shifts:
            return
        sid, stale_tok = self.stale_shifts[-1]
        with pytest.raises(ShiftFencedError):
            self.coord.assert_current_fencing("ceo", stale_tok)
        now_ns = self.clock.now_ns()
        assert self.coord.try_settle(
            ShiftSettlementRequest(
                agent_id="ceo",
                shift_id=sid,
                fencing_token=stale_tok,
                shift_status="succeeded",
                final_inbox_state="done",
                finished_at_ns=now_ns,
                next_attempt_at_ns=now_ns,
            )
        ) == (False, 0)
        with self.state.begin_read() as ro:
            sh = ro.scheduler.get_shift(sid)
            assert sh is not None and sh.status == "timed_out"

    def teardown(self) -> None:
        self.state.close()


_InboxLeaseFencingMachine.TestCase.settings = settings(
    max_examples=40, stateful_step_count=25, deadline=None
)
TestInboxLeaseFencingStateMachine = _InboxLeaseFencingMachine.TestCase


def test_per_item_dead_letter_and_bounded_reclaim() -> None:
    """REQ-REF-02: Healthy co-batched items requeue while exhausted ones dead-letter."""
    clock = _MutableClock(1_000)
    state = SqlStateStore("sqlite:///:memory:", run_migrations=True)
    try:
        _seed_agent(state, "ceo")
        _seed_agent(state, "cfo")
        with state.begin_write() as uow:
            # Item A already attempted 4 times (will hit 5 on claim); Item B is brand new (hits 1).
            uow.scheduler.enqueue_inbox_idempotent(
                InboxItemRecord(
                    "inb-exhausted", "ceo", "ev-a", "message.posted", "{}", 1, "queued", 4, 0, 1, 1
                )
            )
            uow.scheduler.enqueue_inbox_idempotent(
                InboxItemRecord(
                    "inb-fresh", "ceo", "ev-b", "message.posted", "{}", 1, "queued", 0, 0, 2, 2
                )
            )
            tok, batch = uow.scheduler.claim_next_batch(
                "ceo", shift_id="sh-mix", now_ns=1_000, lease_expires_at_ns=2_000, max_batch_size=8
            )
            assert len(batch) == 2
            uow.scheduler.insert_shift(ShiftRecord("sh-mix", "ceo", tok, "{}", "running", 1_000))
            uow.commit()

        coord = InboxCoordinator(state, clock=clock)
        ok, settled = coord.try_settle(
            ShiftSettlementRequest(
                agent_id="ceo",
                shift_id="sh-mix",
                fencing_token=tok,
                shift_status="failed",
                final_inbox_state="queued",
                finished_at_ns=1_000,
                next_attempt_at_ns=1_500,
                max_attempts=5,
            )
        )
        assert ok is True and settled == 2
        with state.begin_read() as ro:
            items = {it.item_id: it for it in ro.scheduler.list_inbox_items(agent_id="ceo")}
            assert items["inb-exhausted"].state == "dead_letter"
            assert items["inb-fresh"].state == "queued"

        # Bounded reclaim (limit=1) reclaims one shift per tick and dead-letters exhausted items.
        with state.begin_write() as uow:
            uow.scheduler.enqueue_inbox_idempotent(
                InboxItemRecord(
                    "inb-cfo-max", "cfo", "ev-c", "message.posted", "{}", 1, "queued", 4, 0, 1, 1
                )
            )
            t1, _ = uow.scheduler.claim_next_batch(
                "ceo",
                shift_id="sh-exp-1",
                now_ns=2_000,
                lease_expires_at_ns=3_000,
                max_batch_size=4,
            )
            uow.scheduler.insert_shift(ShiftRecord("sh-exp-1", "ceo", t1, "{}", "running", 2_000))
            t2, _ = uow.scheduler.claim_next_batch(
                "cfo",
                shift_id="sh-exp-2",
                now_ns=2_000,
                lease_expires_at_ns=3_000,
                max_batch_size=4,
            )
            uow.scheduler.insert_shift(ShiftRecord("sh-exp-2", "cfo", t2, "{}", "running", 2_000))
            uow.commit()

        clock.t = 5_000
        first_batch = coord.reclaim_expired(max_attempts=5, limit=1)
        second_batch = coord.reclaim_expired(max_attempts=5, limit=1)
        assert len(first_batch) == 1 and len(second_batch) == 1
        assert {first_batch[0][0], second_batch[0][0]} == {"sh-exp-1", "sh-exp-2"}
        with state.begin_read() as ro:
            cfo_items = {it.item_id: it for it in ro.scheduler.list_inbox_items(agent_id="cfo")}
            ceo_items = {it.item_id: it for it in ro.scheduler.list_inbox_items(agent_id="ceo")}
            assert cfo_items["inb-cfo-max"].state == "dead_letter"
            assert ceo_items["inb-fresh"].state == "queued"
    finally:
        state.close()


async def test_action_gateway_fencing_validator_rejects_stale_shift(
    tmp_path: pathlib.Path,
) -> None:
    """REQ-REF-01: ActionGateway blocks stale fencing_token with ShiftFencedError (409)."""
    state = SqlStateStore("sqlite:///:memory:", run_migrations=True)
    try:
        _seed_agent(state, "ceo")
        clock = _MutableClock(100)
        coord = InboxCoordinator(state, clock=clock)
        with state.begin_write() as uow:
            uow.scheduler.enqueue_inbox_idempotent(
                InboxItemRecord(
                    "inb-1", "ceo", "ev-1", "message.posted", "{}", 1, "queued", 0, 0, 1, 1
                )
            )
            uow.commit()
        claimed = coord.claim("ceo", shift_id="sh-1", lease_duration_ns=100)
        assert claimed is not None
        stale_token = claimed.fencing_token

        # Reclaim bumps fencing_token monotonically so stale_token is now obsolete.
        clock.t = 500
        assert coord.reclaim_expired() == [("sh-1", "ceo")]

        async def _ping(req: ActionCallRequest) -> dict[str, bool]:
            return {"ok": True}

        catalog = {
            "demo.ping": ActionSpec(
                descriptor=ActionDescriptor(
                    name="demo.ping",
                    namespace="demo",
                    summary="Ping action",
                    input_schema={
                        "type": "object",
                        "properties": {},
                        "additionalProperties": False,
                    },
                ),
                handler=_ping,
            )
        }
        cfg = RuntimeConfig()
        policies = PolicyService(state=state, config_provider=lambda: cfg)
        pol = policies.upsert_policy(
            actor_id=cfg.company.admin_ids[0],
            name="allow-demo",
            description="Allow demo.ping for test",
            statements=(
                PolicyStatementRecord(
                    statement_id="allow-ping",
                    policy_id="",
                    effect="allow",
                    action_pattern="demo.ping",
                    resource_pattern="*",
                ),
            ),
        )
        policies.bind_policy(
            BindPolicyInput(
                actor_id=cfg.company.admin_ids[0],
                policy_id=pol.policy_id,
                subject_id="agent:ceo",
                binding_kind="grant",
                reason="test",
            )
        )
        pause = OperationalPauseService(state_path=tmp_path / "pause.json")
        gateway = ActionGateway(
            catalog=catalog,
            policies=policies,
            pause=pause,
            fencing_validator=coord.assert_current_fencing,
        )

        with pytest.raises(ShiftFencedError) as exc_info:
            await gateway.call_action(
                ActionCallRequest(
                    action="demo.ping",
                    actor_id="agent:ceo",
                    shift_id="sh-1",
                    fencing_token=stale_token,
                    args={},
                )
            )
        assert exc_info.value.status_code == 409
        assert exc_info.value.code.value == "shift_fenced"
        traces = gateway.get_shift_actions("sh-1")
        assert len(traces) == 1
        assert traces[0].outcome == "denied"
        assert traces[0].error_code == "shift_fenced"

        # Current fencing token passes the fencing gate cleanly.
        with state.begin_read() as ro:
            current_agent = ro.agents.get("ceo")
            assert current_agent is not None
            current_token = current_agent.fencing_token
        resp = await gateway.call_action(
            ActionCallRequest(
                action="demo.ping",
                actor_id="agent:ceo",
                shift_id="sh-2",
                fencing_token=current_token,
                args={},
            )
        )
        assert resp.data == {"ok": True}
    finally:
        state.close()


@pytest.mark.asyncio
async def test_admin_event_hub_shift_progress_streaming_and_scrubbing(
    tmp_path: pathlib.Path,
) -> None:
    """shift.progress streams scrubbed live action & LLM turns without bloating durable storage."""
    from sourdough.company import AdminEventHub
    from sourdough.company.admin.overview import ShiftProgressUpdate
    from sourdough.runtime.proxy.llm_codec import ProviderEndpoint
    from sourdough.runtime.proxy.llm_usage import ShiftUsageTracker

    transport = FakeEventTransport()
    hub = AdminEventHub(transport)
    await hub.start()
    stream = hub.subscribe()

    try:
        # 1. Direct publish_shift_progress delivers scrubbed payload with zero durable writes.
        hub.publish_shift_progress(
            ShiftProgressUpdate(
                shift_id="sh-live-1",
                agent_id="ceo",
                action="repo.read",
                outcome="allowed",
                resource="Bearer sk-live-secret-token-1234567890",
                turn=2,
                delta_tokens=450,
                model="gpt-6-luna",
            )
        )
        ev = await stream.__anext__()
        assert ev.event_type == "shift.progress"
        assert ev.data["topic"] == "shift.progress"
        assert ev.data["actor_id"] == "agent:ceo"
        assert "sk-live-secret-token" not in str(ev.data)
        assert ev.data["payload"]["turn"] == 2
        assert ev.data["payload"]["delta_tokens"] == 450
        assert len(transport.events) == 0

        # 2. ShiftUsageTracker callback emits shift.progress turn telemetry cleanly.
        tracker = ShiftUsageTracker(
            on_turn_usage=lambda aid, sid, model, turn, delta: hub.publish_shift_progress(
                ShiftProgressUpdate(
                    shift_id=sid,
                    agent_id=aid,
                    action="llm.turn",
                    outcome="allowed",
                    resource=model,
                    turn=turn,
                    delta_tokens=delta,
                    model=model,
                )
            )
        )
        endpoint = ProviderEndpoint(
            provider="openai_codex",
            upstream_base_url="https://api.openai.com/v1",
            secret_ref="env:OPENAI_API_KEY",
            auth_header="Authorization",
            auth_prefix="Bearer ",
            billing_mode="api_usage",
        )
        tracker.record_turn(
            agent_id="finance",
            shift_id="sh-live-2",
            endpoint=endpoint,
            body=b'{"model":"gpt-6-luna","usage":{"input_tokens":300,"output_tokens":120}}',
        )
        ev2 = await stream.__anext__()
        assert ev2.event_type == "shift.progress"
        assert ev2.data["actor_id"] == "agent:finance"
        assert ev2.data["payload"]["action"] == "llm.turn"
        assert ev2.data["payload"]["delta_tokens"] == 420
        assert ev2.data["payload"]["turn"] == 1
    finally:
        await stream.aclose()
        await hub.stop()
