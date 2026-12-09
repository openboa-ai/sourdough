"""Port 5 high-burst adapter: NatsJetStreamTransport (lazy nats-py + event_outbox relay)."""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import importlib.util
from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from typing import Any, Protocol, cast

from sourdough.foundation.config import NatsConfig
from sourdough.foundation.contracts.events import ConsumerHandle, EventEnvelope, PublishReceipt
from sourdough.foundation.contracts.types import Clock, SystemClock
from sourdough.foundation.errors import (
    ExternalTransportError,
    PreconditionFailedError,
    SourdoughError,
)
from sourdough.foundation.storage.event_stream import (
    SqlEventStreamStore,
    deserialize_envelope,
    serialize_envelope,
)
from sourdough.foundation.telemetry import get_logger
from sourdough.foundation.topics import validate_topic, validate_topic_filter

_log = get_logger("sourdough.events.nats")


class _NatsMsgProto(Protocol):
    data: bytes

    async def ack(self) -> None: ...


class _NatsSubProto(Protocol):
    async def fetch(self, *, batch: int, timeout: float) -> Sequence[_NatsMsgProto]: ...


class _JetStreamProto(Protocol):
    async def add_stream(
        self, *, name: str, subjects: list[str], duplicate_window: float
    ) -> object: ...

    async def publish(
        self, subject: str, payload: bytes, *, headers: Mapping[str, str]
    ) -> object: ...

    async def pull_subscribe(self, subject: str, *, durable: str) -> _NatsSubProto: ...


class _NatsClientProto(Protocol):
    def jetstream(self) -> _JetStreamProto: ...

    async def close(self) -> None: ...


def _load_nats_base_error() -> type[Exception] | None:
    try:
        mod = importlib.import_module("nats.errors")
    except ImportError:
        return None
    err_cls = getattr(mod, "Error", None)
    if isinstance(err_cls, type) and issubclass(err_cls, Exception):
        return err_cls
    return None


def _nats_boundary_errors() -> tuple[type[Exception], ...]:
    base: list[type[Exception]] = [
        SourdoughError,
        OSError,
        TimeoutError,
        RuntimeError,
        ValueError,
        LookupError,
    ]
    nats_cls = _load_nats_base_error()
    if nats_cls is not None:
        base.append(nats_cls)
    return tuple(base)


def _is_nats_timeout(exc: Exception) -> bool:
    return type(exc).__name__ == "TimeoutError" and type(exc).__module__.startswith("nats")


def _is_nats_error(exc: Exception) -> bool:
    if type(exc).__module__.startswith("nats"):
        return True
    nats_cls = _load_nats_base_error()
    return nats_cls is not None and isinstance(exc, nats_cls)


@contextlib.contextmanager
def _translate_nats_boundary(operation: str) -> Iterator[None]:
    """Translate raw nats-py exceptions into Port 5 TimeoutError / ExternalTransportError."""
    try:
        yield
    except SourdoughError:
        raise
    except Exception as exc:
        if _is_nats_timeout(exc):
            raise TimeoutError(f"NATS {operation} timed out: {exc}") from exc
        if _is_nats_error(exc):
            raise ExternalTransportError(f"NATS {operation} failed: {exc}") from exc
        raise


async def _fetch_nats_batch(sub: _NatsSubProto, batch_size: int) -> Sequence[_NatsMsgProto]:
    try:
        return await sub.fetch(batch=max(1, batch_size), timeout=0.5)
    except TimeoutError:
        return ()
    except Exception as exc:
        if _is_nats_timeout(exc):
            return ()
        raise


class _NatsConsumerHandle:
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


class NatsJetStreamTransport:
    """High-burst NATS JetStream Port 5 EventTransport (lazy nats-py extra)."""

    transport_name = "nats"

    def __init__(
        self,
        config: NatsConfig,
        *,
        outbox_store: SqlEventStreamStore | None = None,
        client_factory: Callable[[str], Awaitable[Any]] | None = None,
        clock: Clock | None = None,
    ) -> None:
        self._cfg = config
        self._outbox = outbox_store
        self._client_factory = client_factory
        self._clock: Clock = clock or SystemClock()
        self._nc: _NatsClientProto | None = None
        self._js: object = None

    def is_available(self) -> tuple[bool, str | None]:
        if self._client_factory is not None:
            return True, None
        if importlib.util.find_spec("nats") is None:
            return (
                False,
                "Optional extra 'nats' is not installed. Run: pip install 'sourdough[nats]'",
            )
        return True, None

    async def _ensure_js(self) -> _JetStreamProto:
        if self._js is not None:
            return cast(_JetStreamProto, self._js)
        ok, err = self.is_available()
        if not ok:
            raise PreconditionFailedError(err or "nats-py is unavailable.")
        with _translate_nats_boundary("connect"):
            if self._client_factory is not None:
                nc: _NatsClientProto = await self._client_factory(self._cfg.url)
            else:
                import nats  # type: ignore[import-not-found]

                nc = await nats.connect(self._cfg.url)
        self._nc = nc
        js = nc.jetstream()
        self._js = js
        try:
            with _translate_nats_boundary("add_stream"):
                await js.add_stream(
                    name=self._cfg.stream_name,
                    subjects=[">"],
                    duplicate_window=self._cfg.duplicate_window_seconds,
                )
        except _nats_boundary_errors() as exc:
            _log.warning(
                "nats_stream_ensure_warning",
                stream=self._cfg.stream_name,
                error=str(exc),
            )
        return js

    async def publish(self, event: EventEnvelope) -> PublishReceipt:
        validate_topic(event.topic)
        js = await self._ensure_js()
        msg_id = event.dedupe_key or event.event_id
        with _translate_nats_boundary("publish"):
            ack = await js.publish(
                event.topic,
                serialize_envelope(event).encode("utf-8"),
                headers={"Nats-Msg-Id": msg_id},
            )
        return PublishReceipt(
            event_id=event.event_id,
            duplicate=bool(getattr(ack, "duplicate", False)),
            sequence=getattr(ack, "seq", None),
        )

    async def flush_outbox_once(self, *, limit: int = 50) -> int:
        """Relay pending transport-private event_outbox rows to JetStream idempotently."""
        if self._outbox is None:
            return 0
        pending = await asyncio.to_thread(self._outbox.list_pending_outbox, limit=limit)
        dispatched: list[int] = []
        for seq, env in pending:
            await self.publish(env)
            dispatched.append(seq)
        if dispatched:
            await asyncio.to_thread(
                self._outbox.mark_outbox_dispatched,
                dispatched,
                dispatched_at_ns=self._clock.now_ns(),
            )
        return len(dispatched)

    async def pull_consume(
        self,
        *,
        consumer_name: str,
        topic_filter: str,
        batch_size: int,
        handler: Callable[[Sequence[EventEnvelope]], Awaitable[None]],
    ) -> ConsumerHandle:
        validate_topic_filter(topic_filter, allow_catch_all=True)
        js = await self._ensure_js()
        with _translate_nats_boundary("pull_subscribe"):
            sub = await js.pull_subscribe(topic_filter, durable=consumer_name)
        stop_ev = asyncio.Event()

        async def _loop() -> None:
            consecutive_errors = 0
            while not stop_ev.is_set():
                try:
                    with _translate_nats_boundary("consume"):
                        msgs = await _fetch_nats_batch(sub, batch_size)
                        if not msgs:
                            consecutive_errors = 0
                            continue
                        envelopes = [deserialize_envelope(m.data.decode("utf-8")) for m in msgs]
                        await handler(envelopes)
                        for msg in msgs:
                            await msg.ack()
                        consecutive_errors = 0
                except asyncio.CancelledError:
                    raise
                except _nats_boundary_errors() as exc:
                    consecutive_errors += 1
                    _log.warning(
                        "nats_event_consumer_error",
                        consumer=consumer_name,
                        consecutive_errors=consecutive_errors,
                        error=str(exc),
                    )
                    wait_s = min(10.0, 0.1 * (2 ** min(consecutive_errors - 1, 7)))
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(stop_ev.wait(), timeout=wait_s)

        task = asyncio.create_task(_loop(), name=f"nats-event-consumer:{consumer_name}")
        return _NatsConsumerHandle(consumer_name, task, stop_ev)

    async def close(self) -> None:
        if self._nc is not None:
            try:
                with _translate_nats_boundary("close"):
                    await self._nc.close()
            finally:
                self._nc = None
                self._js = None
        if self._outbox is not None:
            self._outbox.close()
