"""AdminEventHub: single Port 5 EventTransport consumer fanning out live SSE frames (ADR-33)."""

from __future__ import annotations

import asyncio
import itertools
import time
from collections import deque
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass

from sourdough.foundation.contracts.events import ConsumerHandle, EventEnvelope, EventTransport
from sourdough.foundation.contracts.proxy import AdminSseEvent
from sourdough.foundation.errors import PreconditionFailedError
from sourdough.foundation.scrubbing import scrub_value

DEFAULT_RING_SIZE = 500
DEFAULT_SUBSCRIBER_QUEUE_SIZE = 128
DEFAULT_MAX_SUBSCRIBERS = 64


@dataclass(frozen=True, slots=True)
class ShiftProgressUpdate:
    """Typed ephemeral live progress frame emitted during an active shift."""

    shift_id: str
    agent_id: str
    action: str
    outcome: str = "allowed"
    resource: str = ""
    turn: int | None = None
    delta_tokens: int | None = None
    model: str | None = None


def _envelope_to_sse(env: EventEnvelope) -> AdminSseEvent:
    return AdminSseEvent(
        event_id=env.event_id,
        event_type=env.topic,
        data=scrub_value(
            {
                "event_id": env.event_id,
                "topic": env.topic,
                "source": env.source,
                "actor_id": env.actor_id,
                "resource_ref": env.resource_ref,
                "occurred_at_ns": env.occurred_at_ns,
                "payload": dict(env.payload),
            }
        ),
    )


class AdminEventHub:
    """Single-consumer Port 5 SSE hub with bounded 500-event replay ring & non-blocking drop."""

    def __init__(
        self,
        transport: EventTransport,
        *,
        consumer_name: str = "admin_sse_hub",
        ring_size: int = DEFAULT_RING_SIZE,
        subscriber_queue_size: int = DEFAULT_SUBSCRIBER_QUEUE_SIZE,
        max_subscribers: int = DEFAULT_MAX_SUBSCRIBERS,
    ) -> None:
        self._transport = transport
        self._consumer_name = consumer_name
        self._ring: deque[AdminSseEvent] = deque(maxlen=max(1, ring_size))
        self._queue_size = max(1, subscriber_queue_size)
        self._max_subscribers = max(1, max_subscribers)
        self._subscribers: set[asyncio.Queue[AdminSseEvent | None]] = set()
        self._handle: ConsumerHandle | None = None
        self._start_lock = asyncio.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._progress_seq = itertools.count(1)
        self._closed = False

    async def start(self) -> None:
        """Idempotently start the single Port 5 pull_consume loop (topic_filter='>')."""
        async with self._start_lock:
            self._loop = asyncio.get_running_loop()
            if self._handle is not None or self._closed:
                return
            self._handle = await self._transport.pull_consume(
                consumer_name=self._consumer_name,
                topic_filter=">",
                batch_size=32,
                handler=self._handle_batch,
            )

    async def stop(self) -> None:
        """Stop the underlying EventTransport consumer and wake all active subscribers."""
        async with self._start_lock:
            self._closed = True
            handle = self._handle
            self._handle = None
        if handle is not None:
            await handle.stop()
        for queue in list(self._subscribers):
            if queue.full():
                queue.get_nowait()
            queue.put_nowait(None)

    async def _handle_batch(self, envelopes: Sequence[EventEnvelope]) -> None:
        for env in envelopes:
            self.publish_local(_envelope_to_sse(env))

    def publish_local(self, event: AdminSseEvent) -> None:
        """Append scrubbed event to ring buffer and fan out non-blockingly to subscribers."""
        self._ring.append(event)
        for queue in list(self._subscribers):
            if queue.full():
                queue.get_nowait()
            queue.put_nowait(event)

    def publish_shift_progress(self, update: ShiftProgressUpdate) -> AdminSseEvent:
        """Emit an ephemeral, scrubbed shift.progress SSE frame without bloating durable storage."""
        seq = next(self._progress_seq)
        event_id = f"progress:{update.shift_id}:{seq}"
        norm_agent = update.agent_id.removeprefix("agent:")
        actor_id = f"agent:{norm_agent}"
        payload: dict[str, object] = {
            "shift_id": update.shift_id,
            "agent_id": norm_agent,
            "action": update.action,
            "outcome": update.outcome,
        }
        if update.resource:
            payload["resource"] = update.resource
        if update.turn is not None:
            payload["turn"] = update.turn
        if update.delta_tokens is not None:
            payload["delta_tokens"] = update.delta_tokens
        if update.model:
            payload["model"] = update.model

        event = AdminSseEvent(
            event_id=event_id,
            event_type="shift.progress",
            data=scrub_value(
                {
                    "event_id": event_id,
                    "topic": "shift.progress",
                    "source": "control_plane",
                    "actor_id": actor_id,
                    "resource_ref": update.resource or update.shift_id,
                    "occurred_at_ns": time.time_ns(),
                    "payload": payload,
                }
            ),
        )
        loop = self._loop
        if loop is not None and loop.is_running():
            try:
                running = asyncio.get_running_loop()
            except RuntimeError:
                running = None
            if running is not loop:
                loop.call_soon_threadsafe(self.publish_local, event)
                return event
        self.publish_local(event)
        return event

    def replay_with_gap(self, last_event_id: str | None) -> tuple[list[AdminSseEvent], bool]:
        """Return (replayed_events, has_gap) when last_event_id was evicted or server restarted."""
        if not last_event_id:
            return [], False
        snapshot = list(self._ring)
        for idx, ev in enumerate(snapshot):
            if ev.event_id == last_event_id:
                return snapshot[idx + 1 :], False
        return [], True

    def subscribe(self, *, last_event_id: str | None = None) -> _ReservedEventStream:
        """Reserve a subscriber slot eagerly and stream replayed + live AdminSseEvents."""
        if len(self._subscribers) >= self._max_subscribers:
            raise PreconditionFailedError(
                f"Maximum concurrent SSE subscribers ({self._max_subscribers}) reached.",
                hint="Close idle event stream connections before opening a new one.",
            )
        queue: asyncio.Queue[AdminSseEvent | None] = asyncio.Queue(maxsize=self._queue_size)
        self._subscribers.add(queue)

        async def _iter() -> AsyncIterator[AdminSseEvent]:
            replayed_ids: set[str] = set()
            await self.start()
            replayed, has_gap = self.replay_with_gap(last_event_id)
            if has_gap:
                yield AdminSseEvent(
                    event_id="replay-gap",
                    event_type="sse.replay_gap",
                    data={
                        "topic": "sse.replay_gap",
                        "last_event_id": last_event_id,
                        "reason": "ring_evicted_or_restarted",
                    },
                )
            for ev in replayed:
                replayed_ids.add(ev.event_id)
                yield ev
            while not self._closed:
                nxt = await queue.get()
                if nxt is None:
                    break
                if nxt.event_id in replayed_ids:
                    continue
                yield nxt

        return _ReservedEventStream(_iter(), release=lambda: self._subscribers.discard(queue))


class _ReservedEventStream(AsyncIterator[AdminSseEvent]):
    """Async iterator wrapper guaranteeing subscriber slot release even if never started."""

    def __init__(self, inner: AsyncIterator[AdminSseEvent], *, release: Callable[[], None]) -> None:
        self._inner = inner
        self._release = release
        self._released = False

    def _finish(self) -> None:
        if not self._released:
            self._released = True
            self._release()

    def __aiter__(self) -> AsyncIterator[AdminSseEvent]:
        return self

    async def __anext__(self) -> AdminSseEvent:
        try:
            return await self._inner.__anext__()
        except StopAsyncIteration:
            self._finish()
            raise
        except BaseException:
            self._finish()
            raise

    async def aclose(self) -> None:
        try:
            aclose = getattr(self._inner, "aclose", None)
            if callable(aclose):
                await aclose()
        finally:
            self._finish()


__all__ = [
    "DEFAULT_RING_SIZE",
    "DEFAULT_SUBSCRIBER_QUEUE_SIZE",
    "AdminEventHub",
    "ShiftProgressUpdate",
]
