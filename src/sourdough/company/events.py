"""In-process SSE event broadcaster with monotonic IDs and `Last-Event-ID` catch-up buffer."""

from __future__ import annotations

import asyncio
import contextlib
from collections import deque
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Mapping


@dataclass(frozen=True, slots=True)
class CompanyEvent:
    """One immutable server-sent event emitted by the Company OS."""

    event_id: int
    event_type: str
    occurred_at: str
    payload: dict[str, object]


class EventBroker:
    """Bounded in-process pub/sub broker supporting `Last-Event-ID` reconnection catch-up."""

    def __init__(self, *, max_history: int = 1000) -> None:
        """Initialize bounded ring buffer and subscriber registry."""
        self._seq = 0
        self._history: deque[CompanyEvent] = deque(maxlen=max_history)
        self._subscribers: set[asyncio.Queue[CompanyEvent]] = set()

    def publish(
        self,
        event_type: str,
        occurred_at: str,
        payload: Mapping[str, object],
    ) -> CompanyEvent:
        """Append event to replay buffer and fan out non-blockingly to live SSE subscribers."""
        self._seq += 1
        event = CompanyEvent(
            event_id=self._seq,
            event_type=event_type,
            occurred_at=occurred_at,
            payload=dict(payload),
        )
        self._history.append(event)
        for queue in tuple(self._subscribers):
            if queue.full():
                with contextlib.suppress(asyncio.QueueEmpty):
                    queue.get_nowait()
            with contextlib.suppress(asyncio.QueueFull):
                queue.put_nowait(event)
        return event

    def replay_since(self, last_event_id: int) -> tuple[CompanyEvent, ...]:
        """Return buffered events with `event_id > last_event_id`."""
        return tuple(ev for ev in self._history if ev.event_id > last_event_id)

    async def subscribe(self, *, last_event_id: int | None = None) -> AsyncIterator[CompanyEvent]:
        """Yield missed events after `last_event_id`, then stream live events."""
        queue: asyncio.Queue[CompanyEvent] = asyncio.Queue(maxsize=256)
        self._subscribers.add(queue)
        try:
            if last_event_id is not None:
                for past in self.replay_since(last_event_id):
                    yield past
            while True:
                yield await queue.get()
        finally:
            self._subscribers.discard(queue)
