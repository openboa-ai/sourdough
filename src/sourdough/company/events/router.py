"""Transport-agnostic EventRouter (above Port 5 EventTransport)."""

from __future__ import annotations

import fnmatch
from collections import OrderedDict, deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from sourdough.company.governance import (
    AuditEventInput,
    AuditService,
    resolve_executive_from_provider,
)
from sourdough.foundation.config import RuntimeConfig
from sourdough.foundation.contracts.events import ConsumerHandle, EventEnvelope, EventTransport
from sourdough.foundation.contracts.state import StateStore
from sourdough.foundation.contracts.state_models import EventSubscriptionRecord, InboxItemRecord
from sourdough.foundation.contracts.types import (
    Clock,
    IdGenerator,
    SystemClock,
    UuidIdGenerator,
    is_board_principal,
    normalize_agent_id,
)
from sourdough.foundation.errors import SourdoughError
from sourdough.foundation.inbox_payload import InboxPayloadEnvelope, encode_inbox_payload
from sourdough.foundation.telemetry import get_logger
from sourdough.foundation.topics import topic_matches

_log = get_logger("sourdough.router")
_PUBLISH_ERRORS = (SourdoughError, OSError, TimeoutError, RuntimeError, ValueError)
MAX_LOOP_DEPTH = 12
_MAX_TRACKED_SOURCES = 1024


@dataclass(frozen=True, slots=True)
class SourceRateLimit:
    """Sliding-window rate-limit / coalescing config for noisy external sources."""

    max_events_per_window: int = 30
    window_ns: int = 10_000_000_000  # 10 seconds


@dataclass(frozen=True, slots=True)
class RouteStats:
    """Deterministic routing outcome for one batch of EventEnvelopes."""

    enqueued: int = 0
    deduplicated: int = 0
    dropped_loop_depth: int = 0
    dropped_rate_limited: int = 0
    escalations: tuple[EventEnvelope, ...] = ()


@dataclass(frozen=True, slots=True)
class EventRouterHooks:
    """Optional config, transport, and audit hooks for EventRouter."""

    config_provider: Callable[[], RuntimeConfig] | None = None
    max_loop_depth: int | None = None
    transport: EventTransport | None = None
    audit: AuditService | None = None


def _actor_agent_id(actor_id: str | None) -> str | None:
    if actor_id and actor_id.startswith("agent:"):
        return normalize_agent_id(actor_id)
    return None


def _resource_filter_matches(resource_filter: str | None, resource_ref: str) -> bool:
    if not resource_filter or resource_filter == "*":
        return True
    return fnmatch.fnmatchcase(resource_ref, resource_filter)


def resolve_recipients(
    envelope: EventEnvelope,
    *,
    active_agent_ids: frozenset[str],
    subscriptions: Sequence[EventSubscriptionRecord],
    max_loop_depth: int = MAX_LOOP_DEPTH,
) -> tuple[str, ...]:
    """Pure recipient resolution enforcing loop_depth < max_loop_depth and anti-self-wake."""
    if envelope.source != "core.router" and envelope.loop_depth >= max_loop_depth:
        return ()

    self_agent = _actor_agent_id(envelope.actor_id)
    allow_self_timer = envelope.topic == "timer.due" or envelope.source == "core.scheduler"
    recipients: list[str] = []
    seen: set[str] = set()

    for target in envelope.target_ids:
        if target not in active_agent_ids or target in seen:
            continue
        if target == self_agent and not allow_self_timer:
            continue
        seen.add(target)
        recipients.append(target)

    for sub in subscriptions:
        if not sub.enabled or sub.agent_id not in active_agent_ids or sub.agent_id in seen:
            continue
        if sub.agent_id == self_agent:
            continue
        if topic_matches(sub.topic_pattern, envelope.topic) and _resource_filter_matches(
            sub.resource_filter, envelope.resource_ref
        ):
            seen.add(sub.agent_id)
            recipients.append(sub.agent_id)

    return tuple(recipients)


class _SlidingSourceLimiter:
    """Bounded in-memory per-source sliding-window rate limiter for external burst protection."""

    def __init__(self, limit: SourceRateLimit, *, max_sources: int = _MAX_TRACKED_SOURCES) -> None:
        self._limit = limit
        self._max_sources = max(1, max_sources)
        self._windows: OrderedDict[str, deque[int]] = OrderedDict()

    def allow(self, source: str, now_ns: int) -> bool:
        if not source.startswith("connector."):
            return True
        cutoff = now_ns - self._limit.window_ns
        bucket = self._windows.get(source)
        if bucket is None:
            while self._windows:
                oldest_key, oldest_bucket = next(iter(self._windows.items()))
                if not oldest_bucket or oldest_bucket[-1] <= cutoff:
                    self._windows.pop(oldest_key)
                else:
                    break
            while len(self._windows) >= self._max_sources:
                self._windows.popitem(last=False)
            bucket = deque()
            self._windows[source] = bucket
        else:
            self._windows.move_to_end(source)
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()
        if len(bucket) >= self._limit.max_events_per_window:
            return False
        bucket.append(now_ns)
        return True


def _priority_for_topic(
    topic: str, *, actor_id: str | None = None, admin_ids: Sequence[str] | None = None
) -> int:
    is_board = is_board_principal(actor_id, admin_ids)
    if topic == "board.steer" or is_board:
        return 0
    if topic.startswith(
        (
            "work.review",
            "work.changes",
            "work.input_",
            "work.triaged_in",
            "work.ready_unassigned",
            "work.unblocked",
            "work.cancelled",
            "work.children_completed",
            "board.escalation",
        )
    ):
        return 1
    if topic.startswith(("timer.", "work.")):
        return 2
    return 3


class EventRouter:
    """Routes EventTransport envelopes into idempotent per-agent inbox rows post-commit."""

    def __init__(
        self,
        *,
        state: StateStore,
        rate_limit: SourceRateLimit | None = None,
        clock: Clock | None = None,
        ids: IdGenerator | None = None,
        hooks: EventRouterHooks | None = None,
    ) -> None:
        h = hooks or EventRouterHooks()
        self._state = state
        self._limiter = _SlidingSourceLimiter(rate_limit or SourceRateLimit())
        self._clock: Clock = clock or SystemClock()
        self._ids: IdGenerator = ids or UuidIdGenerator()
        self._config_provider = h.config_provider
        self._max_loop_override = h.max_loop_depth
        self._transport = h.transport
        self._audit = h.audit

    def _effective_max_loop_depth(self) -> int:
        if self._max_loop_override is not None:
            return self._max_loop_override
        if self._config_provider is not None:
            return self._config_provider().company.max_loop_depth
        return MAX_LOOP_DEPTH

    async def handle_batch(self, envelopes: Sequence[EventEnvelope]) -> None:
        """Commit idempotent inbox rows BEFORE returning so transport acks post-commit."""
        stats = self.route_batch(envelopes)
        if self._transport is not None and stats.escalations:
            for esc in stats.escalations:
                try:
                    await self._transport.publish(esc)
                except _PUBLISH_ERRORS as exc:
                    _log.warning(
                        "router_escalation_publish_failed",
                        dedupe_key=esc.dedupe_key,
                        error=str(exc),
                    )

    def _build_loop_escalation(
        self,
        env: EventEnvelope,
        *,
        active_ids: frozenset[str],
        max_depth: int,
        now_ns: int,
    ) -> EventEnvelope:
        corr = env.correlation_id or env.event_id
        exec_id = resolve_executive_from_provider(self._config_provider)
        return EventEnvelope(
            event_id=self._ids.new_id("ev"),
            topic="board.escalation",
            source="core.router",
            actor_id="system",
            resource_ref=env.resource_ref or env.topic,
            target_ids=(exec_id,) if exec_id in active_ids else (),
            dedupe_key=f"loop-escalation:{corr}",
            correlation_id=corr,
            causation_id=env.event_id,
            loop_depth=0,
            occurred_at_ns=now_ns,
            payload={
                "reason": "loop_depth_exceeded",
                "dropped_topic": env.topic,
                "dropped_event_id": env.event_id,
                "loop_depth": env.loop_depth,
                "max_loop_depth": max_depth,
                "correlation_id": corr,
            },
        )

    def route_batch(self, envelopes: Sequence[EventEnvelope]) -> RouteStats:
        """Synchronously route a batch of EventEnvelopes atomically into inbox."""
        if not envelopes:
            return RouteStats()
        now_ns = self._clock.now_ns()
        max_depth = self._effective_max_loop_depth()
        enqueued = 0
        deduped = 0
        dropped_loop = 0
        dropped_rate = 0
        escalations: list[EventEnvelope] = []

        with self._state.begin_write() as uow:
            active_ids = frozenset(a.agent_id for a in uow.agents.list(status="active"))
            subs = uow.scheduler.list_subscriptions(enabled_only=True)

            for env in envelopes:
                if env.source != "core.router" and env.loop_depth >= max_depth:
                    dropped_loop += 1
                    escalations.append(
                        self._build_loop_escalation(
                            env, active_ids=active_ids, max_depth=max_depth, now_ns=now_ns
                        )
                    )
                    if self._audit is not None:
                        self._audit.record_in_uow(
                            uow,
                            AuditEventInput(
                                actor_id=env.actor_id or "system",
                                action="event.route",
                                resource=env.resource_ref or env.topic,
                                outcome="denied",
                                reason_code="loop_depth_exceeded",
                                metadata={
                                    "topic": env.topic,
                                    "loop_depth": env.loop_depth,
                                    "max_loop_depth": max_depth,
                                    "correlation_id": env.correlation_id,
                                },
                            ),
                            now_ns=now_ns,
                        )
                    continue
                if not self._limiter.allow(env.source, now_ns):
                    dropped_rate += 1
                    continue
                recipients = resolve_recipients(
                    env,
                    active_agent_ids=active_ids,
                    subscriptions=subs,
                    max_loop_depth=max_depth,
                )
                if not recipients:
                    continue
                payload_json = encode_inbox_payload(
                    InboxPayloadEnvelope(
                        source=env.source,
                        actor_id=env.actor_id,
                        resource_ref=env.resource_ref,
                        correlation_id=env.correlation_id,
                        causation_id=env.causation_id,
                        loop_depth=env.loop_depth,
                        payload=env.payload,
                    )
                )
                admin_ids = (
                    self._config_provider().company.admin_ids
                    if self._config_provider is not None
                    else None
                )
                prio = _priority_for_topic(env.topic, actor_id=env.actor_id, admin_ids=admin_ids)
                for agent_id in recipients:
                    inserted = uow.scheduler.enqueue_inbox_idempotent(
                        InboxItemRecord(
                            item_id=self._ids.new_id("inb"),
                            agent_id=agent_id,
                            event_id=env.event_id,
                            topic=env.topic,
                            event_payload_json=payload_json,
                            priority=prio,
                            state="queued",
                            attempt_count=0,
                            next_attempt_at_ns=now_ns,
                            created_at_ns=now_ns,
                            updated_at_ns=now_ns,
                        )
                    )
                    if inserted:
                        enqueued += 1
                    else:
                        deduped += 1
            uow.commit()

        return RouteStats(
            enqueued=enqueued,
            deduplicated=deduped,
            dropped_loop_depth=dropped_loop,
            dropped_rate_limited=dropped_rate,
            escalations=tuple(escalations),
        )

    async def start_consumer(
        self,
        transport: EventTransport,
        *,
        consumer_name: str = "sourdough-router",
        batch_size: int = 32,
    ) -> ConsumerHandle:
        """Start the durable EventTransport pull consumer feeding EventRouter."""
        return await transport.pull_consume(
            consumer_name=consumer_name,
            topic_filter=">",
            batch_size=batch_size,
            handler=self.handle_batch,
        )
