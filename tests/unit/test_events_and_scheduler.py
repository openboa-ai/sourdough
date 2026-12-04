"""EventRouter, TimerScheduler (croniter + Pause coalescing) & Hypothesis lease/fencing suite."""

from __future__ import annotations

import pathlib

import pytest
from hypothesis import settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, rule
from tests.fakes.events import FakeEventTransport

from sourdough.company import (
    EventRouter,
    InboxCoordinator,
    OperationalPauseService,
    ScheduleTimerInput,
    SourceRateLimit,
    TimerScheduler,
)
from sourdough.foundation.contracts.events import EventEnvelope
from sourdough.foundation.contracts.state_models import (
    AgentRecord,
    EventSubscriptionRecord,
    InboxItemRecord,
)
from sourdough.foundation.errors import VersionConflictError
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
                display_name=agent_id.upper(),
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
        reclaimed = list(self.coord.reclaim_expired())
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
        self.coord.settle(
            agent_id="ceo",
            shift_id=sid,
            fencing_token=tok,
            shift_status="succeeded" if succeed else "failed",
            final_inbox_state="done" if succeed else "queued",
        )
        self.active_shift = None

    @rule()
    def stale_worker_cannot_settle(self) -> None:
        if not self.stale_shifts:
            return
        sid, stale_tok = self.stale_shifts[-1]
        with pytest.raises(VersionConflictError):
            self.coord.settle(
                agent_id="ceo",
                shift_id=sid,
                fencing_token=stale_tok,
                shift_status="succeeded",
                final_inbox_state="done",
            )

    def teardown(self) -> None:
        self.state.close()


_InboxLeaseFencingMachine.TestCase.settings = settings(
    max_examples=40, stateful_step_count=25, deadline=None
)
TestInboxLeaseFencingStateMachine = _InboxLeaseFencingMachine.TestCase
