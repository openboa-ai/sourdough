"""In-memory test-only FakeEventTransport for deterministic offline Port 5 testing."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable, Sequence

from sourdough.foundation.contracts.events import ConsumerHandle, EventEnvelope, PublishReceipt
from sourdough.foundation.topics import topic_matches, validate_topic, validate_topic_filter


class _FakeConsumerHandle:
    def __init__(
        self, consumer_name: str, task: asyncio.Task[None], stop_ev: asyncio.Event
    ) -> None:
        self.consumer_name = consumer_name
        self._task = task
        self._stop_ev = stop_ev

    async def stop(self) -> None:
        self._stop_ev.set()
        self._task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._task


class FakeEventTransport:
    """In-memory Port 5 EventTransport supporting dedupe_key, wildcards & post-commit ack."""

    transport_name = "fake"

    def __init__(self) -> None:
        self.events: list[EventEnvelope] = []
        self._seen_ids: dict[str, int] = {}
        self._seen_dedupe: dict[str, tuple[str, int]] = {}
        self._offsets: dict[str, int] = {}
        self._waiters: set[asyncio.Event] = set()

    def is_available(self) -> tuple[bool, str | None]:
        return True, None

    async def publish(self, event: EventEnvelope) -> PublishReceipt:
        validate_topic(event.topic)
        if event.event_id in self._seen_ids:
            return PublishReceipt(
                event_id=event.event_id, duplicate=True, sequence=self._seen_ids[event.event_id]
            )
        if event.dedupe_key is not None and event.dedupe_key in self._seen_dedupe:
            orig_id, seq = self._seen_dedupe[event.dedupe_key]
            return PublishReceipt(event_id=orig_id, duplicate=True, sequence=seq)
        seq = len(self.events) + 1
        self.events.append(event)
        self._seen_ids[event.event_id] = seq
        if event.dedupe_key is not None:
            self._seen_dedupe[event.dedupe_key] = (event.event_id, seq)
        for ev in list(self._waiters):
            ev.set()
        return PublishReceipt(event_id=event.event_id, duplicate=False, sequence=seq)

    async def drain_once(
        self,
        *,
        consumer_name: str,
        topic_filter: str,
        batch_size: int,
        handler: Callable[[Sequence[EventEnvelope]], Awaitable[None]],
    ) -> int:
        validate_topic_filter(topic_filter, allow_catch_all=True)
        last_seq = self._offsets.get(consumer_name, 0)
        matched: list[EventEnvelope] = []
        max_seq = last_seq
        for idx in range(last_seq, len(self.events)):
            seq = idx + 1
            env = self.events[idx]
            if topic_matches(topic_filter, env.topic):
                matched.append(env)
                max_seq = seq
                if len(matched) >= batch_size:
                    break
            elif not matched:
                max_seq = seq
        if matched:
            await handler(matched)
            self._offsets[consumer_name] = max_seq
            return len(matched)
        if max_seq > last_seq:
            self._offsets[consumer_name] = max_seq
        return 0

    async def pull_consume(
        self,
        *,
        consumer_name: str,
        topic_filter: str,
        batch_size: int,
        handler: Callable[[Sequence[EventEnvelope]], Awaitable[None]],
    ) -> ConsumerHandle:
        validate_topic_filter(topic_filter, allow_catch_all=True)
        stop_ev = asyncio.Event()
        wake_ev = asyncio.Event()
        self._waiters.add(wake_ev)

        async def _loop() -> None:
            try:
                while not stop_ev.is_set():
                    wake_ev.clear()
                    delivered = 0
                    with contextlib.suppress(Exception):
                        delivered = await self.drain_once(
                            consumer_name=consumer_name,
                            topic_filter=topic_filter,
                            batch_size=batch_size,
                            handler=handler,
                        )
                    if delivered > 0:
                        continue
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(wake_ev.wait(), timeout=0.05)
            finally:
                self._waiters.discard(wake_ev)

        task = asyncio.create_task(_loop())
        return _FakeConsumerHandle(consumer_name, task, stop_ev)
