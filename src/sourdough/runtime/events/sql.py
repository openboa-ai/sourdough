"""Port 5 default adapter: SqlEventTransport (zero Company OS logic)."""

from __future__ import annotations

import asyncio
import contextlib
import pathlib
from collections.abc import Awaitable, Callable, Sequence

from sourdough.foundation.contracts.events import ConsumerHandle, EventEnvelope, PublishReceipt
from sourdough.foundation.errors import SourdoughError
from sourdough.foundation.storage.event_stream import SqlEventStreamStore
from sourdough.foundation.telemetry import get_logger
from sourdough.foundation.topics import topic_matches, validate_topic, validate_topic_filter

_log = get_logger("sourdough.events.sql")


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
            consecutive_errors = 0
            try:
                while not stop_ev.is_set():
                    wakeup_ev.clear()
                    delivered = 0
                    try:
                        delivered = await self.drain_once(
                            consumer_name=consumer_name,
                            topic_filter=topic_filter,
                            batch_size=batch_size,
                            handler=handler,
                        )
                        consecutive_errors = 0
                    except asyncio.CancelledError:
                        raise
                    except (
                        SourdoughError,
                        OSError,
                        TimeoutError,
                        RuntimeError,
                        ValueError,
                        LookupError,
                    ) as exc:
                        consecutive_errors += 1
                        _log.warning(
                            "sql_event_consumer_error",
                            consumer=consumer_name,
                            consecutive_errors=consecutive_errors,
                            error=str(exc),
                        )
                    if delivered > 0:
                        continue
                    wait_s = (
                        min(
                            10.0, max(0.05, self._poll_interval) * (2 ** min(consecutive_errors, 8))
                        )
                        if consecutive_errors > 0
                        else self._poll_interval
                    )
                    wait_ev = stop_ev if consecutive_errors > 0 else wakeup_ev
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(wait_ev.wait(), timeout=wait_s)
            finally:
                self._notify_events.discard(wakeup_ev)

        task = asyncio.create_task(_loop(), name=f"sql-event-consumer:{consumer_name}")
        return _SqlConsumerHandle(consumer_name, task, stop_ev)

    def close(self) -> None:
        self._store.close()
