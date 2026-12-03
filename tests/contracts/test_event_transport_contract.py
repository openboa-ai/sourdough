"""Port 5 EventTransport contract suite covering Fake, Sql & NATS outbox/fail-closed."""

from __future__ import annotations

import asyncio
import pathlib
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

import pytest
from tests.fakes.events import FakeEventTransport

from sourdough.foundation.config import EventsConfig, NatsConfig
from sourdough.foundation.contracts.events import EventEnvelope
from sourdough.foundation.errors import PreconditionFailedError, ValidationFailedError
from sourdough.foundation.storage.event_stream import SqlEventStreamStore
from sourdough.foundation.topics import topic_matches, validate_topic_filter
from sourdough.runtime.events import (
    NatsJetStreamTransport,
    SqlEventTransport,
    create_event_transport,
)


def _make_transport(kind: str, tmp_path: pathlib.Path) -> FakeEventTransport | SqlEventTransport:
    if kind == "fake":
        return FakeEventTransport()
    return SqlEventTransport.from_data_dir(tmp_path / "sql-ev")


@pytest.mark.parametrize("kind", ["fake", "sql"])
async def test_event_transport_publish_dedupe_wildcards_and_post_commit_ack(
    kind: str, tmp_path: pathlib.Path
) -> None:
    transport = _make_transport(kind, tmp_path)
    try:
        r1 = await transport.publish(
            EventEnvelope(
                event_id="ev-1",
                topic="connector.billing.invoice.paid",
                source="connector.billing",
                dedupe_key="dk-1",
                occurred_at_ns=10,
                payload={"amount": 500},
            )
        )
        assert r1.duplicate is False

        # Duplicate dedupe_key MUST deduplicate idempotently.
        r1_dup = await transport.publish(
            EventEnvelope(
                event_id="ev-1-retry",
                topic="connector.billing.invoice.paid",
                source="connector.billing",
                dedupe_key="dk-1",
                occurred_at_ns=11,
            )
        )
        assert r1_dup.duplicate is True
        assert r1_dup.event_id == "ev-1"

        await transport.publish(
            EventEnvelope(event_id="ev-2", topic="work.unblocked", source="core.collab")
        )

        # Handler failure MUST NOT advance consumer offset -> event redelivered on retry!
        attempts = {"n": 0}
        delivered: list[str] = []

        async def _flaky_handler(batch: Sequence[EventEnvelope]) -> None:
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise RuntimeError("transient db error")
            delivered.extend(ev.event_id for ev in batch)

        with pytest.raises(RuntimeError, match="transient"):
            await transport.drain_once(
                consumer_name="c1",
                topic_filter="connector.>",
                batch_size=10,
                handler=_flaky_handler,
            )
        assert delivered == []

        count = await transport.drain_once(
            consumer_name="c1",
            topic_filter="connector.>",
            batch_size=10,
            handler=_flaky_handler,
        )
        assert count == 1
        assert delivered == ["ev-1"]

        # Subsequent pull sees zero redeliveries for c1.
        count2 = await transport.drain_once(
            consumer_name="c1",
            topic_filter="connector.>",
            batch_size=10,
            handler=_flaky_handler,
        )
        assert count2 == 0
    finally:
        if isinstance(transport, SqlEventTransport):
            transport.close()


@pytest.mark.parametrize("kind", ["fake", "sql"])
async def test_event_transport_background_pull_consume(kind: str, tmp_path: pathlib.Path) -> None:
    transport = _make_transport(kind, tmp_path)
    try:
        await transport.publish(
            EventEnvelope(event_id="ev-2", topic="work.unblocked", source="core.collab")
        )
        seen_bg: list[str] = []
        done = asyncio.Event()

        async def _bg_handler(batch: Sequence[EventEnvelope]) -> None:
            seen_bg.extend(ev.event_id for ev in batch)
            if "ev-3" in seen_bg:
                done.set()

        handle = await transport.pull_consume(
            consumer_name="c2",
            topic_filter="work.*",
            batch_size=4,
            handler=_bg_handler,
        )
        try:
            await transport.publish(
                EventEnvelope(event_id="ev-3", topic="work.done", source="core.collab")
            )
            await asyncio.wait_for(done.wait(), timeout=2.0)
            assert seen_bg == ["ev-2", "ev-3"]
        finally:
            await handle.stop()
    finally:
        if isinstance(transport, SqlEventTransport):
            transport.close()


def test_topic_filter_validation_rejects_bare_catch_all() -> None:
    assert topic_matches("connector.*.paid", "connector.billing.paid") is True
    assert topic_matches("connector.*.paid", "connector.a.b.paid") is False
    assert topic_matches("connector.>", "connector.a.b.paid") is True
    assert topic_matches("connector.>", "connector") is False

    with pytest.raises(ValidationFailedError):
        validate_topic_filter(">", allow_catch_all=False)
    with pytest.raises(ValidationFailedError):
        validate_topic_filter("*", allow_catch_all=False)
    with pytest.raises(ValidationFailedError):
        validate_topic_filter("connector.>.paid", allow_catch_all=True)


async def test_nats_transport_fails_closed_when_extra_missing_and_relays_outbox(
    tmp_path: pathlib.Path,
) -> None:
    with pytest.raises(PreconditionFailedError):
        create_event_transport(EventsConfig(transport="nats"), data_dir=tmp_path / "nats-missing")

    @dataclass
    class _FakeAck:
        duplicate: bool = False
        seq: int = 1

    published: list[tuple[str, dict[str, str]]] = []

    class _FakeJs:
        async def add_stream(self, **_kwargs: Any) -> None:
            return None

        async def publish(
            self, subject: str, payload: bytes, headers: dict[str, str] | None = None
        ) -> _FakeAck:
            del payload
            published.append((subject, dict(headers or {})))
            return _FakeAck(seq=len(published))

    class _FakeNc:
        def jetstream(self) -> _FakeJs:
            return _FakeJs()

        async def close(self) -> None:
            return None

    async def _factory(_url: str) -> _FakeNc:
        return _FakeNc()

    outbox_store = SqlEventStreamStore.from_data_dir(tmp_path / "nats-outbox")
    outbox_store.enqueue_outbox(
        EventEnvelope(
            event_id="ev-ob-1",
            topic="message.posted",
            source="core.collab",
            dedupe_key="msg-1",
        )
    )
    nats_tx = NatsJetStreamTransport(
        NatsConfig(), outbox_store=outbox_store, client_factory=_factory
    )
    try:
        flushed = await nats_tx.flush_outbox_once()
        assert flushed == 1
        assert published == [("message.posted", {"Nats-Msg-Id": "msg-1"})]
        assert await nats_tx.flush_outbox_once() == 0
    finally:
        await nats_tx.close()
