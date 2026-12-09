"""Protocol-neutral outbound-initiated SSE inbound stream supervisor."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Protocol

import httpx
from pydantic import BaseModel

from sourdough.foundation.contracts.connector import (
    AuthContext,
    ConnectorAdapter,
    HttpClient,
    NormalizedInboundEvent,
    StreamableConnectorAdapter,
)
from sourdough.foundation.contracts.proxy import PauseGuard
from sourdough.foundation.contracts.state_models import ConnectorRecord
from sourdough.foundation.contracts.types import Clock, SystemClock
from sourdough.foundation.errors import PausedError, SourdoughError
from sourdough.foundation.telemetry import get_logger

_log = get_logger("sourdough.connectors.stream")
_CURSOR_FLUSH_ERRORS = (SourdoughError, OSError, TimeoutError, RuntimeError, ValueError, TypeError)
_STREAM_SUPERVISE_ERRORS = (
    SourdoughError,
    httpx.HTTPError,
    OSError,
    TimeoutError,
    RuntimeError,
    ValueError,
    TypeError,
    KeyError,
    AttributeError,
)

InboundEventSink = Callable[[ConnectorRecord, NormalizedInboundEvent], Awaitable[bool]]


class StreamHttpClient(HttpClient, Protocol):
    """HttpClient extended with bounded SSE streaming."""

    def stream_sse(
        self,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        timeout_seconds: float = 60.0,
        on_connected: Callable[[], None] | None = None,
    ) -> AsyncIterator[tuple[str | None, str, str]]: ...


@dataclass(frozen=True, slots=True)
class StreamTarget:
    """Resolved connector record, adapter, validated config, HTTP client & optional auth."""

    rec: ConnectorRecord
    adapter: ConnectorAdapter
    cfg: BaseModel
    http: StreamHttpClient
    auth: AuthContext | None = None


@dataclass(frozen=True, slots=True)
class StreamPassOptions:
    """Optional tuning and callbacks for a single outbound stream pass."""

    pause_guard: PauseGuard | None = None
    clock: Clock | None = None
    last_event_id: str | None = None
    max_events: int | None = None
    on_connected: Callable[[], None] | None = None
    on_cursor: Callable[[str], None] | None = None


@dataclass(frozen=True, slots=True)
class StreamManagerDeps:
    """Dependencies wired into ConnectorStreamManager."""

    list_connectors: Callable[[], list[ConnectorRecord]]
    resolve_stream_target: Callable[[ConnectorRecord], Awaitable[StreamTarget]]
    on_event: InboundEventSink
    pause_guard: PauseGuard | None = None
    persist_cursor: Callable[[str, str, int], None] | None = None
    clock: Clock | None = None
    eof_backoff_seconds: float = 1.0
    pause_poll_seconds: float = 0.5
    cursor_flush_interval_seconds: float = 2.0
    cursor_flush_event_threshold: int = 10


async def run_connector_stream_once(
    target: StreamTarget,
    *,
    on_event: InboundEventSink,
    options: StreamPassOptions | None = None,
) -> tuple[int, str | None]:
    """Run one outbound stream pass via StreamableConnectorAdapter."""
    opts = options or StreamPassOptions()
    if not isinstance(target.adapter, StreamableConnectorAdapter):
        return 0, opts.last_event_id
    clk = opts.clock or SystemClock()
    if opts.pause_guard is not None and opts.pause_guard.is_paused(connector_name=target.rec.name):
        raise PausedError(f"Connector '{target.rec.name}' is paused.")
    open_spec = await target.adapter.prepare_stream(
        target.cfg,
        http=target.http,
        auth=target.auth,
        last_event_id=opts.last_event_id,
    )
    if open_spec is None:
        return 0, opts.last_event_id
    dispatched = 0
    cursor = opts.last_event_id
    async for ev_id, ev_name, data_str in target.http.stream_sse(
        open_spec.url,
        headers=open_spec.headers,
        on_connected=opts.on_connected,
    ):
        if opts.pause_guard is not None and opts.pause_guard.is_paused(
            connector_name=target.rec.name
        ):
            break
        ev = target.adapter.parse_stream_event(
            target.cfg,
            event_id=ev_id,
            event_type=ev_name,
            data=data_str,
            now_ns=clk.now_ns(),
        )
        if ev is not None:
            await on_event(target.rec, ev)
            dispatched += 1
        if ev_id:
            cursor = ev_id
            if opts.on_cursor is not None:
                opts.on_cursor(ev_id)
        if ev is not None and opts.max_events is not None and dispatched >= opts.max_events:
            break
    return dispatched, cursor


def _current_task_safe() -> asyncio.Task[object] | None:
    try:
        return asyncio.current_task()
    except RuntimeError:
        return None


class ConnectorStreamManager:
    """Supervises background outbound-initiated inbound streams in Plane 1."""

    def __init__(self, deps: StreamManagerDeps) -> None:
        self._deps = deps
        self._clock: Clock = deps.clock or SystemClock()
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._flush_tasks: dict[str, asyncio.Task[None]] = {}
        self._task_sigs: dict[str, tuple[str, str | None, str, str]] = {}
        self._status: dict[str, str] = {}
        self._cursors: dict[str, str] = {}
        self._persisted_cursors: dict[str, str] = {}
        self._dirty_events: dict[str, int] = {}
        self._last_flush_ns: dict[str, int] = {}
        self._running = False

    @staticmethod
    def _record_sig(rec: ConnectorRecord) -> tuple[str, str | None, str, str]:
        return (rec.config_json, rec.secret_ref, rec.call_policy_json, rec.auth_kind)

    def get_status(self, name: str) -> str | None:
        return self._status.get(name)

    def get_cursor(self, name: str) -> str | None:
        return self._cursors.get(name)

    def _is_paused(self, name: str) -> bool:
        return bool(
            self._deps.pause_guard is not None
            and self._deps.pause_guard.is_paused(connector_name=name)
        )

    def _cancel_flush_task(self, name: str) -> None:
        task = self._flush_tasks.pop(name, None)
        if task is not None and task is not _current_task_safe():
            task.cancel()

    def _schedule_delayed_flush(self, name: str, *, delay_seconds: float) -> None:
        existing = self._flush_tasks.get(name)
        if existing is not None and not existing.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._flush_tasks[name] = loop.create_task(
            self._delayed_flush(name, delay_seconds),
            name=f"sourdough-stream-cursor-flush-{name}",
        )

    async def _delayed_flush(self, name: str, delay_seconds: float) -> None:
        try:
            if delay_seconds > 0:
                await asyncio.sleep(delay_seconds)
            self._flush_cursor(name, force=True)
        finally:
            if self._flush_tasks.get(name) is _current_task_safe():
                self._flush_tasks.pop(name, None)

    def forget_connector(self, name: str) -> None:
        """Cancel any active task and clear status & cursor state for a deleted connector."""
        task = self._tasks.pop(name, None)
        self._task_sigs.pop(name, None)
        if task is not None:
            task.cancel()
        self._cancel_flush_task(name)
        self._status.pop(name, None)
        self._cursors.pop(name, None)
        self._persisted_cursors.pop(name, None)
        self._dirty_events.pop(name, None)
        self._last_flush_ns.pop(name, None)

    def _flush_cursor(self, name: str, *, force: bool = False) -> None:
        if self._deps.persist_cursor is None:
            return
        cursor = self._cursors.get(name)
        if not cursor or cursor == self._persisted_cursors.get(name):
            self._cancel_flush_task(name)
            return
        now_ns = self._clock.now_ns()
        interval_ns = int(max(0.0, self._deps.cursor_flush_interval_seconds) * 1_000_000_000)
        threshold = max(1, self._deps.cursor_flush_event_threshold)
        dirty = self._dirty_events.get(name, 0)
        last_ns = self._last_flush_ns.get(name, 0)
        if not force and dirty < threshold and (now_ns - last_ns) < interval_ns:
            remaining_s = max(0.0, (interval_ns - (now_ns - last_ns)) / 1_000_000_000)
            self._schedule_delayed_flush(name, delay_seconds=remaining_s)
            return
        try:
            self._deps.persist_cursor(name, cursor, now_ns)
        except _CURSOR_FLUSH_ERRORS as exc:
            _log.warning("connector_stream_cursor_flush_failed", connector=name, error=str(exc))
            return
        self._persisted_cursors[name] = cursor
        self._dirty_events[name] = 0
        self._last_flush_ns[name] = now_ns
        self._cancel_flush_task(name)

    def _on_cursor_observed(self, name: str, cursor: str) -> None:
        if not cursor:
            return
        self._cursors[name] = cursor
        self._dirty_events[name] = self._dirty_events.get(name, 0) + 1
        self._flush_cursor(name, force=False)

    def flush_all_cursors(self) -> None:
        """Flush all dirty in-memory SSE cursors durably to SQLite."""
        for name in list(self._cursors):
            self._flush_cursor(name, force=True)

    async def start(self) -> None:
        self._running = True
        self.reconcile()

    async def stop(self) -> None:
        self._running = False
        tasks = list(self._tasks.values()) + list(self._flush_tasks.values())
        self._tasks.clear()
        self._flush_tasks.clear()
        self._task_sigs.clear()
        for task in tasks:
            task.cancel()
        for task in tasks:
            try:
                await task
            except asyncio.CancelledError:
                pass
            except _STREAM_SUPERVISE_ERRORS as exc:
                _log.warning("connector_stream_stop_failed", error=str(exc))
        self.flush_all_cursors()

    def _sync_cursors(self, all_connectors: list[ConnectorRecord]) -> None:
        known_names = {c.name for c in all_connectors}
        for stale_cursor in [k for k in self._cursors if k not in known_names]:
            self._cancel_flush_task(stale_cursor)
            self._cursors.pop(stale_cursor, None)
            self._persisted_cursors.pop(stale_cursor, None)
            self._dirty_events.pop(stale_cursor, None)
            self._last_flush_ns.pop(stale_cursor, None)
        for c in all_connectors:
            if c.stream_cursor and c.name not in self._cursors:
                self._cursors[c.name] = c.stream_cursor
                self._persisted_cursors[c.name] = c.stream_cursor

    def reconcile(self) -> None:
        """Align running stream supervisor tasks with active inbound_mode='stream' connectors."""
        if not self._running:
            return
        all_connectors = self._deps.list_connectors()
        self._sync_cursors(all_connectors)
        active = {
            c.name: c for c in all_connectors if c.status == "active" and c.inbound_mode == "stream"
        }
        for stale in list(self._tasks):
            if stale not in active:
                self._tasks.pop(stale).cancel()
                self._task_sigs.pop(stale, None)
                self._status.pop(stale, None)
        for name, rec in active.items():
            if self._is_paused(name):
                task = self._tasks.pop(name, None)
                self._task_sigs.pop(name, None)
                if task is not None:
                    task.cancel()
                self._status[name] = "paused"
                continue
            sig = self._record_sig(rec)
            if name in self._tasks and self._task_sigs.get(name) != sig:
                self._tasks.pop(name).cancel()
                self._task_sigs.pop(name, None)
            if name not in self._tasks or self._tasks[name].done():
                self._status[name] = "connecting"
                self._task_sigs[name] = sig
                self._tasks[name] = asyncio.create_task(
                    self._supervise(rec), name=f"sourdough-stream-{name}"
                )

    def _mark_connected(self, name: str) -> None:
        if self._running and not self._is_paused(name):
            self._status[name] = "connected"

    async def _watch_pause(self, name: str) -> None:
        poll = max(0.05, self._deps.pause_poll_seconds)
        while self._running and not self._is_paused(name):
            await asyncio.sleep(poll)

    async def _run_one_pass(self, rec: ConnectorRecord) -> tuple[bool, int]:
        target = await self._deps.resolve_stream_target(rec)
        if not isinstance(target.adapter, StreamableConnectorAdapter):
            self._status[rec.name] = "idle"
            await asyncio.sleep(5.0)
            return False, 0
        opts = StreamPassOptions(
            pause_guard=self._deps.pause_guard,
            clock=self._clock,
            last_event_id=self._cursors.get(rec.name),
            on_connected=lambda: self._mark_connected(rec.name),
            on_cursor=lambda cid: self._on_cursor_observed(rec.name, cid),
        )
        stream_task = asyncio.create_task(
            run_connector_stream_once(target, on_event=self._deps.on_event, options=opts)
        )
        if self._deps.pause_guard is None:
            try:
                dispatched, cur = await stream_task
            except asyncio.CancelledError:
                stream_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await stream_task
                raise
        else:
            watch_task = asyncio.create_task(self._watch_pause(rec.name))
            try:
                done, _ = await asyncio.wait(
                    {stream_task, watch_task}, return_when=asyncio.FIRST_COMPLETED
                )
                if watch_task in done and stream_task not in done:
                    stream_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await stream_task
                    raise PausedError(f"Connector '{rec.name}' paused during active stream.")
                dispatched, cur = await stream_task
            finally:
                watch_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await watch_task
                if not stream_task.done():
                    stream_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await stream_task
        if cur:
            self._cursors[rec.name] = cur
            self._flush_cursor(rec.name, force=True)
        return True, dispatched

    async def _supervise(self, rec: ConnectorRecord) -> None:
        err_backoff = 1.0
        eof_backoff = max(0.05, self._deps.eof_backoff_seconds)
        while self._running:
            if self._is_paused(rec.name):
                self._status[rec.name] = "paused"
                await asyncio.sleep(max(0.05, self._deps.pause_poll_seconds))
                continue
            try:
                self._status[rec.name] = "connecting"
                streamed, dispatched = await self._run_one_pass(rec)
                err_backoff = 1.0
                if streamed:
                    if dispatched > 0:
                        eof_backoff = max(0.05, self._deps.eof_backoff_seconds)
                    await asyncio.sleep(eof_backoff)
                    eof_backoff = min(eof_backoff * 2.0, 30.0)
            except asyncio.CancelledError:
                self._flush_cursor(rec.name, force=True)
                raise
            except PausedError:
                self._flush_cursor(rec.name, force=True)
                self._status[rec.name] = "paused"
                await asyncio.sleep(max(0.05, self._deps.pause_poll_seconds))
            except _STREAM_SUPERVISE_ERRORS as exc:
                self._flush_cursor(rec.name, force=True)
                self._status[rec.name] = f"error:{type(exc).__name__}"
                _log.warning("connector_stream_error", connector=rec.name, error=str(exc))
                await asyncio.sleep(err_backoff)
                err_backoff = min(err_backoff * 2.0, 30.0)


__all__ = [
    "ConnectorStreamManager",
    "StreamManagerDeps",
    "StreamPassOptions",
    "StreamTarget",
    "run_connector_stream_once",
]
