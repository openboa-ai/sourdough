"""Background Control Plane orchestration loop (EventRouter + Timers + Shift Dispatcher)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from sourdough.company.dispatch import CompanyDispatcher, DispatchOutcome
from sourdough.company.events import EventRouter
from sourdough.company.gateway import ActionGateway
from sourdough.company.scheduler import TimerScheduler
from sourdough.company.watchdog import HealthWatchdog
from sourdough.foundation.config import RuntimeConfig
from sourdough.foundation.contracts.events import ConsumerHandle, EventTransport
from sourdough.foundation.contracts.state import StateStore
from sourdough.foundation.contracts.types import Clock, SystemClock
from sourdough.foundation.errors import SourdoughError
from sourdough.foundation.telemetry import get_logger

_ORCHESTRATOR_BOUNDARY_ERRORS = (
    SourdoughError,
    OSError,
    TimeoutError,
    RuntimeError,
    ValueError,
    TypeError,
    LookupError,
)


@dataclass(frozen=True, slots=True)
class OrchestratorDeps:
    """Bounded dependencies wired into ControlPlaneOrchestrator."""

    state: StateStore
    config_provider: Callable[[], RuntimeConfig]
    events: EventTransport
    event_router: EventRouter
    timers: TimerScheduler
    dispatcher: CompanyDispatcher
    gateway: ActionGateway
    watchdog: HealthWatchdog | None = None
    sweep_idle_sandboxes: Callable[[], int] | None = None
    sweep_expired_artifacts: Callable[[], int] | None = None
    checkpoint_state: Callable[[], object] | None = None
    resume_expired_pauses: Callable[[], object] | None = None
    reconcile_due_outbox: Callable[[], Awaitable[int]] | None = None
    clock: Clock | None = None
    poll_interval_seconds: float = 0.25
    reclaim_interval_seconds: float = 30.0
    checkpoint_interval_seconds: float = 300.0
    outbox_reconcile_interval_seconds: float = 15.0
    artifact_sweep_interval_seconds: float = 3600.0


class ControlPlaneOrchestrator:
    """Runs EventRouter consumer, TimerScheduler ticks, and bounded per-agent Shift dispatch."""

    def __init__(self, deps: OrchestratorDeps) -> None:
        self._deps = deps
        self._clock: Clock = deps.clock or SystemClock()
        self._logger = get_logger("sourdough.orchestrator")
        self._in_flight: dict[str, asyncio.Task[DispatchOutcome]] = {}
        self._last_reclaim_ns: int = 0
        self._last_idle_sweep_ns: int = 0
        self._last_checkpoint_ns: int = 0
        self._last_outbox_reconcile_ns: int = 0
        self._last_artifact_sweep_ns: int = 0

    async def _run_agent_shift(self, agent_id: str) -> DispatchOutcome:
        try:
            descriptors = await self._deps.gateway.list_actions(f"agent:{agent_id}")
            authorized = tuple(d.name for d in descriptors)
            outcome = await self._deps.dispatcher.dispatch_agent(
                agent_id,
                authorized_actions=authorized,
            )
            if outcome.dispatched:
                self._logger.info(
                    "shift_completed",
                    agent_id=agent_id,
                    shift_id=outcome.shift_id,
                    status=outcome.result.status if outcome.result else "unknown",
                )
        except Exception as exc:
            self._logger.exception("shift_dispatch_error", agent_id=agent_id, error=str(exc))
            return DispatchOutcome(dispatched=False, reason=f"error:{exc}")
        else:
            return outcome
        finally:
            self._in_flight.pop(agent_id, None)

    def _resume_expired_pauses_safe(self) -> None:
        if self._deps.resume_expired_pauses is None:
            return
        try:
            self._deps.resume_expired_pauses()
        except _ORCHESTRATOR_BOUNDARY_ERRORS as exc:
            self._logger.warning("resume_expired_pauses_error", error=str(exc))

    async def _reconcile_due_outbox_safe(self, now_ns: int) -> None:
        if self._deps.reconcile_due_outbox is None:
            return
        interval_ns = int(self._deps.outbox_reconcile_interval_seconds * 1_000_000_000)
        if now_ns - self._last_outbox_reconcile_ns < interval_ns:
            return
        self._last_outbox_reconcile_ns = now_ns
        try:
            processed = await self._deps.reconcile_due_outbox()
            if processed > 0:
                self._logger.info("reconciled_due_outbox", processed=processed)
        except _ORCHESTRATOR_BOUNDARY_ERRORS as exc:
            self._logger.warning("periodic_outbox_reconcile_error", error=str(exc))

    async def _sweep_expired_artifacts_safe(self, now_ns: int) -> None:
        if self._deps.sweep_expired_artifacts is None:
            return
        interval_ns = int(self._deps.artifact_sweep_interval_seconds * 1_000_000_000)
        if now_ns - self._last_artifact_sweep_ns < interval_ns:
            return
        self._last_artifact_sweep_ns = now_ns
        try:
            swept = await asyncio.to_thread(self._deps.sweep_expired_artifacts)
            if swept > 0:
                self._logger.info("swept_expired_artifacts", deleted=swept)
        except _ORCHESTRATOR_BOUNDARY_ERRORS as exc:
            self._logger.warning("sweep_expired_artifacts_error", error=str(exc))

    async def _run_periodic_maintenance(self, now_ns: int) -> None:
        self._resume_expired_pauses_safe()
        await self._reconcile_due_outbox_safe(now_ns)
        await self._sweep_expired_artifacts_safe(now_ns)
        interval_ns = int(self._deps.reclaim_interval_seconds * 1_000_000_000)
        if now_ns - self._last_reclaim_ns >= interval_ns:
            self._last_reclaim_ns = now_ns
            try:
                reclaimed = list(await self._deps.dispatcher.reclaim_expired_shifts())
                if reclaimed:
                    self._logger.warning(
                        "reclaimed_expired_shifts",
                        count=len(reclaimed),
                        shift_ids=reclaimed,
                    )
            except Exception as exc:
                self._logger.exception("reclaim_expired_shifts_error", error=str(exc))
        if (
            self._deps.sweep_idle_sandboxes is not None
            and now_ns - self._last_idle_sweep_ns >= interval_ns
        ):
            self._last_idle_sweep_ns = now_ns
            try:
                destroyed = await asyncio.to_thread(self._deps.sweep_idle_sandboxes)
                if destroyed > 0:
                    self._logger.info("swept_idle_sandboxes", destroyed=destroyed)
            except Exception as exc:
                self._logger.exception("sweep_idle_sandboxes_error", error=str(exc))
        ckpt_interval_ns = int(self._deps.checkpoint_interval_seconds * 1_000_000_000)
        if (
            self._deps.checkpoint_state is not None
            and now_ns - self._last_checkpoint_ns >= ckpt_interval_ns
        ):
            self._last_checkpoint_ns = now_ns
            try:
                await asyncio.to_thread(self._deps.checkpoint_state)
            except _ORCHESTRATOR_BOUNDARY_ERRORS as exc:
                self._logger.warning("wal_checkpoint_error", error=str(exc))

    async def tick_once(self) -> list[str]:
        """Fire due timers, run bounded maintenance/watchdog, and dispatch eligible shifts."""
        now_ns = self._clock.now_ns()
        await self._run_periodic_maintenance(now_ns)
        await self._deps.timers.tick()
        if self._deps.watchdog is not None:
            try:
                await self._deps.watchdog.check_if_due()
            except _ORCHESTRATOR_BOUNDARY_ERRORS as exc:
                self._logger.warning("orchestrator_watchdog_error", error=str(exc))
        cfg = self._deps.config_provider()
        capacity = max(0, cfg.company.max_parallel_agents - len(self._in_flight))
        if capacity <= 0:
            return []

        now_ns = self._clock.now_ns()
        coalesce_ns = int(cfg.company.dispatch_coalesce_seconds * 1_000_000_000)
        with self._deps.state.begin_read() as ro:
            due_agents = list(
                ro.scheduler.list_due_agent_ids(
                    now_ns=now_ns, limit=capacity + 4, coalesce_ns=coalesce_ns
                )
            )

        launched: list[str] = []
        for agent_id in due_agents:
            if agent_id in self._in_flight:
                continue
            if len(self._in_flight) >= cfg.company.max_parallel_agents:
                break
            self._in_flight[agent_id] = asyncio.create_task(
                self._run_agent_shift(agent_id), name=f"shift-{agent_id}"
            )
            launched.append(agent_id)
        return launched

    async def run(self, stop_event: asyncio.Event) -> None:
        """Run the EventRouter consumer and periodic scheduler/dispatch loop until stopped."""
        consumer: ConsumerHandle = await self._deps.event_router.start_consumer(
            self._deps.events, consumer_name="sourdough-router"
        )
        consecutive_errors = 0
        try:
            while not stop_event.is_set():
                try:
                    await self.tick_once()
                    consecutive_errors = 0
                except Exception as exc:
                    consecutive_errors += 1
                    self._logger.exception(
                        "orchestrator_tick_error",
                        error=str(exc),
                        consecutive_errors=consecutive_errors,
                    )
                base_wait = max(0.05, self._deps.poll_interval_seconds)
                wait_s = (
                    min(30.0, base_wait * (2 ** min(consecutive_errors, 8)))
                    if consecutive_errors > 0
                    else base_wait
                )
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=wait_s)
                except TimeoutError:
                    continue
        finally:
            await consumer.stop()
            try:
                await self._deps.dispatcher.interrupt_active_shifts()
            except _ORCHESTRATOR_BOUNDARY_ERRORS as exc:
                self._logger.warning("orchestrator_shutdown_interrupt_failed", error=str(exc))
            tasks = list(self._in_flight.values())
            if tasks:
                _, pending = await asyncio.wait(tasks, timeout=2.0)
                for task in pending:
                    task.cancel()
                results = await asyncio.gather(*tasks, return_exceptions=True)
                for res in results:
                    if isinstance(res, Exception) and not isinstance(res, asyncio.CancelledError):
                        self._logger.warning("orchestrator_shutdown_task_error", error=str(res))
