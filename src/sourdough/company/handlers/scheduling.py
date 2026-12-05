"""4 workflow-consolidated timer.* and subscription.* Core actions."""

from __future__ import annotations

import functools
from collections.abc import Mapping
from typing import Any, Literal

from sourdough.company.handlers.common import (
    ActionSpec,
    optional_int,
    optional_str,
    paginate_items,
    require_str,
)
from sourdough.company.scheduler import ScheduleTimerInput, TimerScheduler
from sourdough.foundation.contracts.proxy import ActionCallRequest, ActionDescriptor
from sourdough.foundation.contracts.state import StateStore
from sourdough.foundation.contracts.state_models import EventSubscriptionRecord
from sourdough.foundation.contracts.types import Clock, IdGenerator, SystemClock, UuidIdGenerator
from sourdough.foundation.errors import ValidationFailedError
from sourdough.foundation.topics import validate_topic_filter


def _target_agent(req: ActionCallRequest) -> str:
    explicit = optional_str(req.args, "agent_id")
    if explicit:
        return explicit.removeprefix("agent:")
    if req.actor_id.startswith("agent:"):
        return req.actor_id.removeprefix("agent:")
    raise ValidationFailedError("Field 'agent_id' is required for non-agent actors.")


async def _timer_list(
    req: ActionCallRequest, *, state: StateStore, clk: Clock
) -> Mapping[str, Any]:
    del clk
    aid = optional_str(req.args, "agent_id")
    clean_aid = aid.removeprefix("agent:") if aid else None
    with state.begin_read() as ro:
        timers = ro.scheduler.list_timers(agent_id=clean_aid, status="active", limit=5000)
    page, nxt = paginate_items(
        timers, cursor=optional_str(req.args, "cursor"), limit=optional_int(req.args, "limit")
    )
    return {
        "timers": [
            {
                "timer_id": t.timer_id,
                "agent_id": t.agent_id,
                "kind": t.kind,
                "label": t.label,
                "due_at_ns": t.due_at_ns,
                "cron_expr": t.cron_expr,
                "status": t.status,
            }
            for t in page
        ],
        "next_cursor": nxt,
    }


async def _timer_set(
    req: ActionCallRequest, *, state: StateStore, timers: TimerScheduler, clk: Clock
) -> Mapping[str, Any]:
    mode = require_str(req.args, "mode")
    if mode == "cancel":
        tid = require_str(req.args, "timer_id")
        if req.dry_run:
            return {"dry_run": True, "mode": "cancel", "timer_id": tid}
        now_ns = clk.now_ns()
        with state.begin_write() as uow:
            existing = next(
                (t for t in uow.scheduler.list_timers(limit=5000) if t.timer_id == tid),
                None,
            )
            uow.scheduler.update_timer_schedule(
                tid,
                due_at_ns=existing.due_at_ns if existing is not None else now_ns,
                status="cancelled",
                fire_count=existing.fire_count if existing is not None else 0,
                updated_at_ns=now_ns,
            )
            uow.commit()
        return {"timer_id": tid, "status": "cancelled"}
    if mode not in {"once", "recurring"}:
        raise ValidationFailedError("timer.set mode must be 'once', 'recurring', or 'cancel'.")
    kind: Literal["once", "recurring"] = mode  # type: ignore[assignment]
    agent_id = _target_agent(req)
    label = require_str(req.args, "label")
    if req.dry_run:
        return {"dry_run": True, "mode": kind, "agent_id": agent_id, "label": label}
    payload = req.args.get("payload")
    rec = timers.create_timer(
        ScheduleTimerInput(
            agent_id=agent_id,
            kind=kind,
            label=label,
            actor_id=req.actor_id,
            due_at_ns=optional_int(req.args, "due_at_ns"),
            cron_expr=optional_str(req.args, "cron_expr"),
            interval_ns=optional_int(req.args, "interval_ns"),
            timezone=optional_str(req.args, "timezone") or "UTC",
            payload=payload if isinstance(payload, Mapping) else None,
            timer_id=optional_str(req.args, "timer_id"),
        )
    )
    return {"timer_id": rec.timer_id, "agent_id": rec.agent_id, "due_at_ns": rec.due_at_ns}


async def _sub_list(req: ActionCallRequest, *, state: StateStore) -> Mapping[str, Any]:
    aid = optional_str(req.args, "agent_id")
    with state.begin_read() as ro:
        subs = ro.scheduler.list_subscriptions(agent_id=aid, enabled_only=False)
    page, nxt = paginate_items(
        subs, cursor=optional_str(req.args, "cursor"), limit=optional_int(req.args, "limit")
    )
    return {
        "subscriptions": [
            {
                "subscription_id": s.subscription_id,
                "agent_id": s.agent_id,
                "label": s.label,
                "topic_pattern": s.topic_pattern,
                "resource_filter": s.resource_filter,
                "enabled": s.enabled,
            }
            for s in page
        ],
        "next_cursor": nxt,
    }


async def _sub_set(
    req: ActionCallRequest, *, state: StateStore, clk: Clock, idg: IdGenerator
) -> Mapping[str, Any]:
    mode = require_str(req.args, "mode")
    agent_id = _target_agent(req)
    label = require_str(req.args, "label")
    if mode == "delete":
        if req.dry_run:
            return {"dry_run": True, "mode": "delete", "agent_id": agent_id, "label": label}
        with state.begin_write() as uow:
            deleted = uow.scheduler.delete_subscription(agent_id, label)
            uow.commit()
        return {"deleted": deleted, "agent_id": agent_id, "label": label}
    if mode != "upsert":
        raise ValidationFailedError("subscription.set mode must be 'upsert' or 'delete'.")
    pattern = validate_topic_filter(require_str(req.args, "topic_pattern"), allow_catch_all=False)
    if req.dry_run:
        return {"dry_run": True, "mode": "upsert", "agent_id": agent_id, "topic_pattern": pattern}
    now_ns = clk.now_ns()
    sub = EventSubscriptionRecord(
        subscription_id=idg.new_id("sub"),
        agent_id=agent_id,
        label=label,
        topic_pattern=pattern,
        enabled=bool(req.args.get("enabled", True)),
        assigned_by=req.actor_id,
        created_at_ns=now_ns,
        updated_at_ns=now_ns,
        resource_filter=optional_str(req.args, "resource_filter"),
    )
    with state.begin_write() as uow:
        uow.scheduler.upsert_subscription(sub)
        uow.commit()
    return {"subscription_id": sub.subscription_id, "agent_id": agent_id, "topic_pattern": pattern}


def build_scheduling_actions(
    *,
    state: StateStore,
    timers: TimerScheduler,
    clock: Clock | None = None,
    ids: IdGenerator | None = None,
) -> list[ActionSpec]:
    """Build timer.list, timer.set, subscription.list, subscription.set (4 actions)."""
    clk: Clock = clock or SystemClock()
    idg: IdGenerator = ids or UuidIdGenerator()
    return [
        ActionSpec(
            descriptor=ActionDescriptor(
                name="timer.list",
                namespace="timer",
                summary="List active timers for an employee or the company.",
                input_schema={"type": "object", "properties": {"agent_id": {"type": "string"}}},
            ),
            handler=functools.partial(_timer_list, state=state, clk=clk),
        ),
        ActionSpec(
            descriptor=ActionDescriptor(
                name="timer.set",
                namespace="timer",
                summary="Create once/recurring timer (croniter) or cancel an existing timer.",
                input_schema={"type": "object", "required": ["mode"]},
                mutating=True,
                supports_dry_run=True,
            ),
            handler=functools.partial(_timer_set, state=state, timers=timers, clk=clk),
        ),
        ActionSpec(
            descriptor=ActionDescriptor(
                name="subscription.list",
                namespace="subscription",
                summary="List dynamic event_subscriptions.",
                input_schema={"type": "object", "properties": {"agent_id": {"type": "string"}}},
            ),
            handler=functools.partial(_sub_list, state=state),
        ),
        ActionSpec(
            descriptor=ActionDescriptor(
                name="subscription.set",
                namespace="subscription",
                summary="Upsert or delete a topic subscription (rejects bare '*' or '>').",
                input_schema={"type": "object", "required": ["mode", "label"]},
                mutating=True,
                supports_dry_run=True,
            ),
            handler=functools.partial(_sub_set, state=state, clk=clk, idg=idg),
        ),
    ]
