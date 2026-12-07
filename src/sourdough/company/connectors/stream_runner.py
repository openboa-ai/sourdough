"""Protocol-neutral outbound-initiated SSE inbound stream supervisor (REQ-CONN-04)."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from pydantic import BaseModel

from sourdough.company.connectors.http_client import PinnedSsrfHttpClient
from sourdough.foundation.contracts.connector import (
    AuthContext,
    ConnectorAdapter,
    NormalizedInboundEvent,
    StreamableConnectorAdapter,
)
from sourdough.foundation.contracts.proxy import PauseGuard
from sourdough.foundation.contracts.state_models import ConnectorRecord
from sourdough.foundation.contracts.types import Clock, SystemClock
from sourdough.foundation.errors import PausedError
from sourdough.foundation.telemetry import get_logger

_log = get_logger("sourdough.connectors.stream")

InboundEventSink = Callable[[ConnectorRecord, NormalizedInboundEvent], Awaitable[bool]]


@dataclass(frozen=True, slots=True)
class StreamTarget:
    """Resolved connector record, adapter, validated config, HTTP client & optional auth."""

    rec: ConnectorRecord
    adapter: ConnectorAdapter
    cfg: BaseModel
    http: PinnedSsrfHttpClient
    auth: AuthContext | None = None


@dataclass(frozen=True, slots=True)
class StreamPassOptions:
    """Optional tuning and callbacks for a single outbound stream pass."""

    pause_guard: PauseGuard | None = None
    clock: Clock | None = None
    last_event_id: str | None = None
    max_events: int | None = None
    on_connected: Callable[[], None] | None = None


@dataclass(frozen=True, slots=True)
class StreamManagerDeps:
    """Dependencies wired into ConnectorStreamManager."""

    list_connectors: Callable[[], list[ConnectorRecord]]
    resolve_stream_target: Callable[[ConnectorRecord], Awaitable[StreamTarget]]
    on_event: InboundEventSink
    pause_guard: PauseGuard | None = None
    clock: Clock | None = None
    eof_backoff_seconds: float = 1.0
    pause_poll_seconds: float = 0.5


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
        if ev_id:
            cursor = ev_id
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
            if opts.max_events is not None and dispatched >= opts.max_events:
                break
    return dispatched, cursor


class ConnectorStreamManager:
    """Supervises background outbound-initiated inbound streams in Plane 1."""

    def __init__(self, deps: StreamManagerDeps) -> None:
        self._deps = deps
        self._clock: Clock = deps.clock or SystemClock()
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._task_sigs: dict[str, tuple[str, str | None, str, str]] = {}
        self._status: dict[str, str] = {}
        self._cursors: dict[str, str] = {}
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

    def forget_connector(self, name: str) -> None:
        """Cancel any active task and clear status & cursor state for a deleted connector."""
        task = self._tasks.pop(name, None)
        self._task_sigs.pop(name, None)
        if task is not None:
            task.cancel()
        self._status.pop(name, None)
        self._cursors.pop(name, None)

    async def start(self) -> None:
        self._running = True
        self.reconcile()

    async def stop(self) -> None:
        self._running = False
        tasks = list(self._tasks.values())
        self._tasks.clear()
        self._task_sigs.clear()
        for task in tasks:
            task.cancel()
        for task in tasks:
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                _log.warning("connector_stream_stop_failed", error=str(exc))

    def reconcile(self) -> None:
        """Align running stream supervisor tasks with active inbound_mode='stream' connectors."""
        if not self._running:
            return
        all_connectors = self._deps.list_connectors()
        known_names = {c.name for c in all_connectors}
        active = {
            c.name: c for c in all_connectors if c.status == "active" and c.inbound_mode == "stream"
        }
        for stale_cursor in [k for k in self._cursors if k not in known_names]:
            self._cursors.pop(stale_cursor, None)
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
                raise
            except PausedError:
                self._status[rec.name] = "paused"
                await asyncio.sleep(max(0.05, self._deps.pause_poll_seconds))
            except Exception as exc:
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
