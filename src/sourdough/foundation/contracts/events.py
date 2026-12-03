"""Port 5: Pluggable generic EventTransport contract (zero Company OS logic)."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol


@dataclass(frozen=True, slots=True)
class EventEnvelope:
    """Universal, transport-agnostic immutable event envelope."""

    event_id: str
    topic: str
    source: str
    actor_id: str | None = None
    resource_ref: str = ""
    target_ids: tuple[str, ...] = ()
    dedupe_key: str | None = None
    correlation_id: str = ""
    causation_id: str | None = None
    loop_depth: int = 0
    occurred_at_ns: int = 0
    payload: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class PublishReceipt:
    """Transport acknowledgment returned by EventTransport.publish()."""

    event_id: str
    duplicate: bool = False
    sequence: int | None = None


class ConsumerHandle(Protocol):
    """Cancellable handle for an active EventTransport durable consumer."""

    consumer_name: str

    async def stop(self) -> None: ...


class EventTransport(Protocol):
    """Port 5: Pluggable durable event transport (zero Company OS domain logic)."""

    transport_name: str

    def is_available(self) -> tuple[bool, str | None]: ...

    async def publish(self, event: EventEnvelope) -> PublishReceipt: ...

    async def pull_consume(
        self,
        *,
        consumer_name: str,
        topic_filter: str,
        batch_size: int,
        handler: Callable[[Sequence[EventEnvelope]], Awaitable[None]],
    ) -> ConsumerHandle: ...
