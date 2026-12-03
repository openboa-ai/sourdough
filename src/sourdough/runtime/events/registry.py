"""Fail-closed Port 5 EventTransport registry selecting sql or nats from EventsConfig."""

from __future__ import annotations

import pathlib

from sourdough.foundation.config import EventsConfig
from sourdough.foundation.contracts.events import EventTransport
from sourdough.foundation.errors import PreconditionFailedError, ValidationFailedError
from sourdough.foundation.storage.event_stream import SqlEventStreamStore
from sourdough.runtime.events.nats import NatsJetStreamTransport
from sourdough.runtime.events.sql import SqlEventTransport


def create_event_transport(
    config: EventsConfig,
    *,
    data_dir: pathlib.Path,
    database_url: str | None = None,
    require_available: bool = True,
) -> EventTransport:
    """Instantiate configured EventTransport backend and fail closed if unavailable."""
    transport: EventTransport
    if config.transport == "sql":
        store = (
            SqlEventStreamStore(database_url)
            if database_url
            else SqlEventStreamStore.from_data_dir(data_dir)
        )
        transport = SqlEventTransport(store)
    elif config.transport == "nats":
        outbox = (
            SqlEventStreamStore(database_url)
            if database_url
            else SqlEventStreamStore.from_data_dir(data_dir)
        )
        transport = NatsJetStreamTransport(config.nats, outbox_store=outbox)
    else:
        raise ValidationFailedError(
            f"EventTransport backend '{config.transport}' is not available in local runtime."
        )

    if require_available:
        ok, reason = transport.is_available()
        if not ok:
            raise PreconditionFailedError(
                reason or f"EventTransport '{config.transport}' is unavailable."
            )
    return transport
