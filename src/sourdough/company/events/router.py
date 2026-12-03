"""Transport-agnostic EventRouter (above Port 5 EventTransport, REQ-EVT-01..05)."""

from __future__ import annotations

import fnmatch
import json
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass

from sourdough.foundation.contracts.events import ConsumerHandle, EventEnvelope, EventTransport
from sourdough.foundation.contracts.state import StateStore
from sourdough.foundation.contracts.state_models import EventSubscriptionRecord, InboxItemRecord
from sourdough.foundation.contracts.types import Clock, IdGenerator, SystemClock, UuidIdGenerator
from sourdough.foundation.topics import topic_matches

MAX_LOOP_DEPTH = 6


@dataclass(frozen=True, slots=True)
class SourceRateLimit:
    """Sliding-window rate-limit / coalescing config for noisy external sources (REQ-EVT-05)."""

    max_events_per_window: int = 30
    window_ns: int = 10_000_000_000  # 10 seconds


@dataclass(frozen=True, slots=True)
class RouteStats:
    """Deterministic routing outcome for one batch of EventEnvelopes."""

    enqueued: int = 0
    deduplicated: int = 0
    dropped_loop_depth: int = 0
    dropped_rate_limited: int = 0


def _actor_agent_id(actor_id: str | None) -> str | None:
    if actor_id and actor_id.startswith("agent:"):
        return actor_id.removeprefix("agent:")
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
) -> tuple[str, ...]:
    """Pure recipient resolution enforcing loop_depth < 6 and anti-self-wake (REQ-EVT-05)."""
    if envelope.loop_depth >= MAX_LOOP_DEPTH:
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
    """In-memory per-source sliding-window rate limiter for external burst protection."""

    def __init__(self, limit: SourceRateLimit) -> None:
        self._limit = limit
        self._windows: dict[str, deque[int]] = {}

    def allow(self, source: str, now_ns: int) -> bool:
        if not source.startswith("connector."):
            return True
        bucket = self._windows.setdefault(source, deque())
        cutoff = now_ns - self._limit.window_ns
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()
        if len(bucket) >= self._limit.max_events_per_window:
            return False
        bucket.append(now_ns)
        return True


def _priority_for_topic(topic: str) -> int:
    if topic.startswith("work.review"):
        return 1
    if topic.startswith(("message.", "timer.", "work.")):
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
    ) -> None:
        self._state = state
        self._limiter = _SlidingSourceLimiter(rate_limit or SourceRateLimit())
        self._clock: Clock = clock or SystemClock()
        self._ids: IdGenerator = ids or UuidIdGenerator()

    async def handle_batch(self, envelopes: Sequence[EventEnvelope]) -> None:
        """Commit idempotent inbox rows BEFORE returning so transport acks post-commit."""
        self.route_batch(envelopes)

    def route_batch(self, envelopes: Sequence[EventEnvelope]) -> RouteStats:
        """Synchronously route a batch of EventEnvelopes atomically into inbox."""
        if not envelopes:
            return RouteStats()
        now_ns = self._clock.now_ns()
        enqueued = 0
        deduped = 0
        dropped_loop = 0
        dropped_rate = 0

        with self._state.begin_write() as uow:
            active_ids = frozenset(a.agent_id for a in uow.agents.list(status="active"))
            subs = uow.scheduler.list_subscriptions(enabled_only=True)

            for env in envelopes:
                if env.loop_depth >= MAX_LOOP_DEPTH:
                    dropped_loop += 1
                    continue
                if not self._limiter.allow(env.source, now_ns):
                    dropped_rate += 1
                    continue
                recipients = resolve_recipients(
                    env, active_agent_ids=active_ids, subscriptions=subs
                )
                if not recipients:
                    continue
                payload_json = json.dumps(
                    {
                        "source": env.source,
                        "actor_id": env.actor_id,
                        "resource_ref": env.resource_ref,
                        "correlation_id": env.correlation_id,
                        "causation_id": env.causation_id,
                        "loop_depth": env.loop_depth,
                        "payload": dict(env.payload),
                    },
                    sort_keys=True,
                    ensure_ascii=False,
                )
                prio = _priority_for_topic(env.topic)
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
