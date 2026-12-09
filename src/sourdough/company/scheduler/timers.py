"""TimerScheduler delegating cron/DST to croniter & publishing timer.due to EventTransport."""

from __future__ import annotations

import datetime
from dataclasses import dataclass
from typing import TypedDict, Unpack
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from croniter import croniter

from sourdough.foundation.contracts.events import EventEnvelope, EventTransport
from sourdough.foundation.contracts.proxy import PauseGuard
from sourdough.foundation.contracts.state import StateStore
from sourdough.foundation.contracts.state_models import (
    EventSubscriptionRecord,
    TimerKind,
    TimerRecord,
    TimerStatus,
)
from sourdough.foundation.contracts.types import Clock, IdGenerator, SystemClock, UuidIdGenerator
from sourdough.foundation.errors import PolicyDeniedError, SourdoughError, ValidationFailedError
from sourdough.foundation.json_codec import JsonMapping, JsonObject, dump_json, parse_json_value
from sourdough.foundation.telemetry import get_logger
from sourdough.foundation.topics import validate_topic_filter

_log = get_logger("sourdough.timers")
_ALLOWED_LIFECYCLE_TOPICS = frozenset({"memory.consolidation_due", "work.outcome_due"})
_PUBLISH_ERRORS = (SourdoughError, OSError, TimeoutError, RuntimeError, ValueError)


class UpsertSubscriptionOptions(TypedDict, total=False):
    """Optional enablement and resource filter settings for TimerScheduler.upsert_subscription."""

    enabled: bool
    resource_filter: str | None


@dataclass(frozen=True, slots=True)
class ScheduleTimerInput:
    """Parameters for creating or updating a durable Timer."""

    agent_id: str
    kind: TimerKind
    label: str
    actor_id: str
    due_at_ns: int | None = None
    cron_expr: str | None = None
    interval_ns: int | None = None
    timezone: str = "UTC"
    payload: JsonMapping | None = None
    timer_id: str | None = None


def _load_timezone(tz_name: str) -> ZoneInfo:
    try:
        return ZoneInfo(tz_name)
    except ZoneInfoNotFoundError as exc:
        raise ValidationFailedError(f"Unknown IANA timezone '{tz_name}'.") from exc


def compute_next_cron_ns(cron_expr: str, tz_name: str, *, after_ns: int) -> int:
    """Compute next cron occurrence strictly after after_ns using croniter (DST-aware)."""
    if not croniter.is_valid(cron_expr):
        raise ValidationFailedError(f"Invalid cron expression '{cron_expr}'.")
    tz = _load_timezone(tz_name)
    base_dt = datetime.datetime.fromtimestamp(after_ns / 1_000_000_000, tz=tz)
    nxt_dt = croniter(cron_expr, base_dt).get_next(datetime.datetime)
    return int(nxt_dt.timestamp() * 1_000_000_000)


def compute_next_interval_ns(due_at_ns: int, interval_ns: int, *, after_ns: int) -> int:
    """Advance an interval timer past after_ns, coalescing any missed periods into 1 step."""
    if interval_ns <= 0:
        raise ValidationFailedError("interval_ns must be positive.")
    if due_at_ns > after_ns:
        return due_at_ns
    missed = (after_ns - due_at_ns) // interval_ns + 1
    return due_at_ns + missed * interval_ns


def _compute_initial_due_ns(req: ScheduleTimerInput, *, now_ns: int) -> int:
    """Validate timer schedule mode and compute the initial due_at_ns timestamp."""
    if req.kind == "once":
        if req.cron_expr is not None or req.interval_ns is not None:
            raise ValidationFailedError("One-shot timer cannot specify cron_expr/interval_ns.")
        return req.due_at_ns if req.due_at_ns is not None else now_ns
    if bool(req.cron_expr) == bool(req.interval_ns):
        raise ValidationFailedError(
            "Recurring timer MUST specify exactly one of cron_expr or interval_ns."
        )
    if req.cron_expr is not None:
        if not croniter.is_valid(req.cron_expr):
            raise ValidationFailedError(f"Invalid cron expression '{req.cron_expr}'.")
        return (
            req.due_at_ns
            if req.due_at_ns is not None
            else compute_next_cron_ns(req.cron_expr, req.timezone, after_ns=now_ns)
        )
    if req.interval_ns is None:
        raise ValidationFailedError("Recurring timer requires interval_ns.")
    if req.interval_ns <= 0:
        raise ValidationFailedError("interval_ns must be > 0.")
    return req.due_at_ns if req.due_at_ns is not None else now_ns + req.interval_ns


class TimerScheduler:
    """Durable timer evaluator publishing timer.due strictly to Port 5 EventTransport."""

    def __init__(
        self,
        *,
        state: StateStore,
        transport: EventTransport,
        pause_guard: PauseGuard | None = None,
        clock: Clock | None = None,
        ids: IdGenerator | None = None,
    ) -> None:
        self._state = state
        self._transport = transport
        self._pause_guard = pause_guard
        self._clock: Clock = clock or SystemClock()
        self._ids: IdGenerator = ids or UuidIdGenerator()

    def create_timer(self, req: ScheduleTimerInput) -> TimerRecord:
        """Validate schedule invariants and persist a durable TimerRecord."""
        now_ns = self._clock.now_ns()
        _load_timezone(req.timezone)
        due_ns = _compute_initial_due_ns(req, now_ns=now_ns)
        clean_tid = req.timer_id.strip() if req.timer_id and req.timer_id.strip() else None

        record = TimerRecord(
            timer_id=clean_tid or self._ids.new_id("tmr"),
            agent_id=req.agent_id,
            kind=req.kind,
            label=req.label.strip() or "timer",
            due_at_ns=due_ns,
            timezone=req.timezone,
            payload_json=dump_json(dict(req.payload or {}), sort_keys=True, ensure_ascii=False),
            status="active",
            fire_count=0,
            created_by=req.actor_id,
            created_at_ns=now_ns,
            updated_at_ns=now_ns,
            cron_expr=req.cron_expr,
            interval_ns=req.interval_ns,
        )
        with self._state.begin_write() as uow:
            if clean_tid is not None:
                existing = uow.scheduler.get_timer(clean_tid)
                if existing is not None and existing.agent_id != req.agent_id:
                    raise PolicyDeniedError(
                        f"Timer '{clean_tid}' belongs to agent '{existing.agent_id}' and "
                        f"cannot be modified for agent '{req.agent_id}'.",
                        hint="Omit 'timer_id' to create a new timer or target the existing owner.",
                    )
            uow.scheduler.upsert_timer(record)
            uow.commit()
        return record

    def _paused_agent_ids(self) -> list[str]:
        list_active = getattr(self._pause_guard, "list_active", None)
        if not callable(list_active):
            return []
        return [
            scope.removeprefix("agent:")
            for scope in list_active()
            if isinstance(scope, str) and scope.startswith("agent:")
        ]

    def _build_timer_envelope(
        self, timer: TimerRecord, *, next_count: int, now_ns: int
    ) -> EventEnvelope:
        try:
            raw_payload: object = parse_json_value(timer.payload_json)
        except ValueError:
            raw_payload = {}
        explicit_topic = raw_payload.get("topic") if isinstance(raw_payload, dict) else None
        emitted_topic = (
            str(explicit_topic)
            if isinstance(explicit_topic, str) and explicit_topic in _ALLOWED_LIFECYCLE_TOPICS
            else "timer.due"
        )
        payload: JsonObject = {
            "timer_id": timer.timer_id,
            "label": timer.label,
            "fire_count": next_count,
            "data": raw_payload,
        }
        if isinstance(raw_payload, dict) and isinstance(raw_payload.get("work_id"), str):
            payload["work_id"] = raw_payload["work_id"]
        return EventEnvelope(
            event_id=self._ids.new_id("ev"),
            topic=emitted_topic,
            source="core.scheduler",
            actor_id="system",
            resource_ref=f"timer:{timer.timer_id}",
            target_ids=(timer.agent_id,),
            dedupe_key=f"timer:{timer.timer_id}:{next_count}",
            occurred_at_ns=now_ns,
            payload=payload,
        )

    async def tick(self, *, limit: int = 50) -> list[EventEnvelope]:
        """Fire due timers via EventTransport; coalesce missed recurring intervals after Pause."""
        if self._pause_guard is not None and self._pause_guard.is_paused() is not None:
            return []
        now_ns = self._clock.now_ns()
        to_emit: list[EventEnvelope] = []
        paused_agents = self._paused_agent_ids()

        with self._state.begin_write() as uow:
            due = uow.scheduler.list_due_timers(
                now_ns=now_ns, limit=limit, exclude_agent_ids=paused_agents
            )
            for timer in due:
                if (
                    self._pause_guard is not None
                    and self._pause_guard.is_paused(agent_id=timer.agent_id) is not None
                ):
                    continue
                next_count = timer.fire_count + 1
                next_status: TimerStatus = "done" if timer.kind == "once" else "active"
                if timer.kind == "once":
                    next_due = timer.due_at_ns
                elif timer.cron_expr is not None:
                    # Coalesce any missed ticks during downtime/Pause to next future fire time.
                    next_due = compute_next_cron_ns(
                        timer.cron_expr, timer.timezone, after_ns=now_ns
                    )
                else:
                    if timer.interval_ns is None:
                        raise ValidationFailedError(
                            f"Recurring timer '{timer.timer_id}' is missing interval_ns."
                        )
                    next_due = compute_next_interval_ns(
                        timer.due_at_ns, timer.interval_ns, after_ns=now_ns
                    )
                uow.scheduler.update_timer_schedule(
                    timer.timer_id,
                    due_at_ns=next_due,
                    status=next_status,
                    fire_count=next_count,
                    updated_at_ns=now_ns,
                )
                to_emit.append(
                    self._build_timer_envelope(timer, next_count=next_count, now_ns=now_ns)
                )
            uow.commit()

        # Publish strictly outside the SQL write transaction; isolate per-timer publish errors.
        published: list[EventEnvelope] = []
        for env in to_emit:
            try:
                await self._transport.publish(env)
                published.append(env)
            except _PUBLISH_ERRORS as exc:
                _log.warning(
                    "timer_event_publish_failed",
                    topic=env.topic,
                    resource_ref=env.resource_ref,
                    error=str(exc),
                )
        return published

    def cancel_timer(self, timer_id: str) -> None:
        """Cancel an active timer cleanly inside a write transaction."""
        now_ns = self._clock.now_ns()
        with self._state.begin_write() as uow:
            existing = uow.scheduler.get_timer(timer_id)
            uow.scheduler.update_timer_schedule(
                timer_id,
                due_at_ns=existing.due_at_ns if existing is not None else now_ns,
                status="cancelled",
                fire_count=existing.fire_count if existing is not None else 0,
                updated_at_ns=now_ns,
            )
            uow.commit()

    def upsert_subscription(
        self,
        *,
        agent_id: str,
        label: str,
        topic_pattern: str,
        assigned_by: str,
        **opts: Unpack[UpsertSubscriptionOptions],
    ) -> EventSubscriptionRecord:
        """Validate topic_pattern and persist an agent event subscription."""
        enabled = opts.get("enabled", True)
        resource_filter = opts.get("resource_filter")
        pattern = validate_topic_filter(topic_pattern, allow_catch_all=False)
        now_ns = self._clock.now_ns()
        sub = EventSubscriptionRecord(
            subscription_id=self._ids.new_id("sub"),
            agent_id=agent_id,
            label=label,
            topic_pattern=pattern,
            enabled=enabled,
            assigned_by=assigned_by,
            created_at_ns=now_ns,
            updated_at_ns=now_ns,
            resource_filter=resource_filter,
        )
        with self._state.begin_write() as uow:
            uow.scheduler.upsert_subscription(sub)
            uow.commit()
        return sub

    def delete_subscription(self, agent_id: str, label: str) -> bool:
        """Delete an agent's event subscription by label."""
        with self._state.begin_write() as uow:
            deleted = uow.scheduler.delete_subscription(agent_id, label)
            uow.commit()
        return deleted
