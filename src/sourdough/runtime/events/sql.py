"""Port 5 default adapter: SqlEventTransport (zero Company OS logic, REQ-EVT-02)."""

from __future__ import annotations

import asyncio
import contextlib
import pathlib
from collections.abc import Awaitable, Callable, Sequence

from sourdough.foundation.contracts.events import ConsumerHandle, EventEnvelope, PublishReceipt
from sourdough.foundation.storage.event_stream import SqlEventStreamStore
from sourdough.runtime.events.topic import topic_matches, validate_topic, validate_topic_filter


class _SqlConsumerHandle:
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


class SqlEventTransport:
    """Zero-infrastructure SQL-backed Port 5 EventTransport with post-commit ack semantics."""

    transport_name = "sql"

    def __init__(
        self,
        store: SqlEventStreamStore,
        *,
        poll_interval_seconds: float = 0.05,
    ) -> None:
        self._store = store
        self._poll_interval = poll_interval_seconds
        self._notify_events: set[asyncio.Event] = set()

    @classmethod
    def from_data_dir(cls, data_dir: pathlib.Path) -> SqlEventTransport:
        return cls(SqlEventStreamStore.from_data_dir(data_dir))

    def is_available(self) -> tuple[bool, str | None]:
        return True, None

    async def publish(self, event: EventEnvelope) -> PublishReceipt:
        validate_topic(event.topic)
        receipt = await asyncio.to_thread(self._store.append_event, event)
        if not receipt.duplicate:
            for ev in list(self._notify_events):
                ev.set()
        return receipt

    async def drain_once(
        self,
        *,
        consumer_name: str,
        topic_filter: str,
        batch_size: int,
        handler: Callable[[Sequence[EventEnvelope]], Awaitable[None]],
    ) -> int:
        """Deliver one pending batch and ack consumer offset STRICTLY after handler succeeds."""
        validate_topic_filter(topic_filter, allow_catch_all=True)
        max_seq, batch = await asyncio.to_thread(
            self._store.fetch_pending,
            consumer_name=consumer_name,
            matcher=lambda t: topic_matches(topic_filter, t),
            batch_size=max(1, batch_size),
        )
        if batch:
            await handler(batch)
            await asyncio.to_thread(self._store.ack_offset, consumer_name, max_seq)
            return len(batch)
        if max_seq > 0:
            await asyncio.to_thread(self._store.ack_offset, consumer_name, max_seq)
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
        wakeup_ev = asyncio.Event()
        self._notify_events.add(wakeup_ev)

        async def _loop() -> None:
            try:
                while not stop_ev.is_set():
                    wakeup_ev.clear()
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
                        await asyncio.wait_for(wakeup_ev.wait(), timeout=self._poll_interval)
            finally:
                self._notify_events.discard(wakeup_ev)

        task = asyncio.create_task(_loop(), name=f"sql-event-consumer:{consumer_name}")
        return _SqlConsumerHandle(consumer_name, task, stop_ev)

    def close(self) -> None:
        self._store.close()
