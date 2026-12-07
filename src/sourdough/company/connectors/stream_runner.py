"""Outbound-initiated MCP Streamable HTTP SSE inbound stream supervisor (REQ-CONN-04)."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from sourdough.company.connectors.http_client import PinnedSsrfHttpClient
from sourdough.foundation.contracts.connector import NormalizedInboundEvent
from sourdough.foundation.contracts.proxy import PauseGuard
from sourdough.foundation.contracts.secrets import SecretStore
from sourdough.foundation.contracts.state_models import ConnectorRecord
from sourdough.foundation.contracts.types import Clock, SystemClock
from sourdough.foundation.errors import PausedError
from sourdough.foundation.telemetry import get_logger

_log = get_logger("sourdough.connectors.stream")

InboundEventSink = Callable[[ConnectorRecord, NormalizedInboundEvent], Awaitable[bool]]


@dataclass(frozen=True, slots=True)
class StreamSessionDeps:
    """Collaborators for one MCP SSE inbound stream pass."""

    http: PinnedSsrfHttpClient
    secrets: SecretStore
    on_event: InboundEventSink
    pause_guard: PauseGuard | None = None
    clock: Clock | None = None


@dataclass(frozen=True, slots=True)
class StreamManagerDeps:
    """Dependencies wired into ConnectorStreamManager."""

    list_connectors: Callable[[], list[ConnectorRecord]]
    build_http: Callable[[ConnectorRecord], PinnedSsrfHttpClient]
    build_auth_headers: Callable[[ConnectorRecord], Awaitable[dict[str, str]]]
    secrets: SecretStore
    on_event: InboundEventSink
    pause_guard: PauseGuard | None = None
    clock: Clock | None = None


def _mcp_sse_frame_to_event(
    event_id: str | None, data_str: str, *, now_ns: int
) -> NormalizedInboundEvent | None:
    try:
        msg: Any = json.loads(data_str)
    except json.JSONDecodeError:
        return None
    if not isinstance(msg, dict):
        return None
    method = msg.get("method")
    if not isinstance(method, str) or not method.strip():
        return None
    clean_method = method.strip().lower().replace("/", ".").replace(" ", "_")
    dedupe = event_id or hashlib.sha256(data_str.encode("utf-8")).hexdigest()[:24]
    params = msg.get("params")
    return NormalizedInboundEvent(
        event_type=f"mcp.{clean_method}",
        dedupe_key=dedupe,
        resource_ref=str(params.get("uri", "")) if isinstance(params, dict) else "",
        payload=params if isinstance(params, dict) else {"raw": msg},
        occurred_at_ns=now_ns,
    )


async def run_mcp_sse_once(
    rec: ConnectorRecord,
    deps: StreamSessionDeps,
    *,
    server_url: str,
    headers: dict[str, str],
    last_event_id: str | None = None,
    max_events: int | None = None,
) -> tuple[int, str | None]:
    """Read one MCP Streamable HTTP SSE stream pass and return (count, last_event_id)."""
    clk = deps.clock or SystemClock()
    if deps.pause_guard is not None and deps.pause_guard.is_paused(connector_name=rec.name):
        raise PausedError(f"Connector '{rec.name}' is paused.")
    req_headers = dict(headers)
    if last_event_id:
        req_headers["Last-Event-ID"] = last_event_id
    dispatched = 0
    cursor = last_event_id
    async for ev_id, _ev_name, data_str in deps.http.stream_sse(server_url, headers=req_headers):
        if ev_id:
            cursor = ev_id
        if deps.pause_guard is not None and deps.pause_guard.is_paused(connector_name=rec.name):
            break
        ev = _mcp_sse_frame_to_event(ev_id, data_str, now_ns=clk.now_ns())
        if ev is not None:
            await deps.on_event(rec, ev)
            dispatched += 1
            if max_events is not None and dispatched >= max_events:
                break
    return dispatched, cursor


class ConnectorStreamManager:
    """Supervises background MCP Streamable HTTP SSE inbound streams in Plane 1."""

    def __init__(self, deps: StreamManagerDeps) -> None:
        self._deps = deps
        self._clock: Clock = deps.clock or SystemClock()
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._status: dict[str, str] = {}
        self._cursors: dict[str, str] = {}
        self._running = False

    def get_status(self, name: str) -> str | None:
        return self._status.get(name)

    async def start(self) -> None:
        self._running = True
        self.reconcile()

    async def stop(self) -> None:
        self._running = False
        tasks = list(self._tasks.values())
        self._tasks.clear()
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
        active = {
            c.name: c
            for c in self._deps.list_connectors()
            if c.status == "active" and c.inbound_mode == "stream"
        }
        for stale in list(self._tasks):
            if stale not in active:
                self._tasks.pop(stale).cancel()
                self._status.pop(stale, None)
        for name, rec in active.items():
            if name not in self._tasks or self._tasks[name].done():
                self._status[name] = "connecting"
                self._tasks[name] = asyncio.create_task(
                    self._supervise(rec), name=f"sourdough-stream-{name}"
                )

    async def _run_one_pass(self, rec: ConnectorRecord) -> None:
        cfg = json.loads(rec.config_json or "{}")
        session = StreamSessionDeps(
            http=self._deps.build_http(rec),
            secrets=self._deps.secrets,
            on_event=self._deps.on_event,
            pause_guard=self._deps.pause_guard,
            clock=self._clock,
        )
        if rec.adapter_type == "mcp" and cfg.get("server_url"):
            headers = await self._deps.build_auth_headers(rec)
            _, cur = await run_mcp_sse_once(
                rec,
                session,
                server_url=str(cfg["server_url"]),
                headers=headers,
                last_event_id=self._cursors.get(rec.name),
            )
            if cur:
                self._cursors[rec.name] = cur
            return
        self._status[rec.name] = "idle"
        await asyncio.sleep(5.0)

    async def _supervise(self, rec: ConnectorRecord) -> None:
        backoff = 1.0
        while self._running:
            if self._deps.pause_guard is not None and self._deps.pause_guard.is_paused(
                connector_name=rec.name
            ):
                self._status[rec.name] = "paused"
                await asyncio.sleep(2.0)
                continue
            try:
                self._status[rec.name] = "connected"
                await self._run_one_pass(rec)
                backoff = 1.0
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._status[rec.name] = f"error:{type(exc).__name__}"
                _log.warning("connector_stream_error", connector=rec.name, error=str(exc))
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2.0, 30.0)


__all__ = [
    "ConnectorStreamManager",
    "StreamManagerDeps",
    "StreamSessionDeps",
    "run_mcp_sse_once",
]
