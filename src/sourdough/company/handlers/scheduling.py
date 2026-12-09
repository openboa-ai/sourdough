"""4 workflow-consolidated timer.* and subscription.* Core actions."""

from __future__ import annotations

import functools
from typing import Literal

from pydantic import Field, StrictBool, StrictInt, model_validator

from sourdough.company.handlers.common import (
    ActionArgsModel,
    ActionSpec,
    NonEmptyStr,
    paginate_items,
    typed_action,
)
from sourdough.company.scheduler import ScheduleTimerInput, TimerScheduler
from sourdough.foundation.contracts.proxy import ActionCallRequest, ActionDescriptor
from sourdough.foundation.contracts.state import StateStore
from sourdough.foundation.contracts.state_models import TimerStatus
from sourdough.foundation.contracts.types import (
    Clock,
    IdGenerator,
    normalize_agent_id,
)
from sourdough.foundation.errors import ValidationFailedError
from sourdough.foundation.json_codec import JsonMapping, JsonObject
from sourdough.foundation.topics import validate_topic_filter


class TimerListArgs(ActionArgsModel):
    agent_id: str | None = None
    status: TimerStatus = "active"
    cursor: str | None = None
    limit: StrictInt | None = None


class TimerSetArgs(ActionArgsModel):
    mode: Literal["once", "recurring", "cancel"]
    agent_id: str | None = None
    label: str | None = None
    cron_expr: str | None = None
    interval_ns: StrictInt | None = None
    due_at_ns: StrictInt | None = None
    timezone: str = "UTC"
    payload: JsonObject | None = None
    timer_id: str | None = Field(default=None, description="Required when mode='cancel'.")

    @model_validator(mode="after")
    def _validate_mode_requirements(self) -> TimerSetArgs:
        if self.timer_id is not None:
            stripped_tid = self.timer_id.strip()
            self.timer_id = stripped_tid or None
        if self.mode == "cancel":
            if not self.timer_id:
                raise ValueError("timer_id is required when mode='cancel'")
        elif not self.label or not self.label.strip():
            raise ValueError("label is required when mode is 'once' or 'recurring'")
        else:
            self.label = self.label.strip()
        return self


class SubscriptionListArgs(ActionArgsModel):
    agent_id: str | None = None
    cursor: str | None = None
    limit: StrictInt | None = None


class SubscriptionSetArgs(ActionArgsModel):
    mode: Literal["upsert", "delete"]
    label: NonEmptyStr
    agent_id: str | None = None
    topic_pattern: str | None = Field(
        default=None, description="Dot-delimited topic pattern (no bare */>)."
    )
    resource_filter: str | None = None
    enabled: StrictBool = True

    @model_validator(mode="after")
    def _validate_mode_requirements(self) -> SubscriptionSetArgs:
        if self.mode == "upsert":
            if not self.topic_pattern or not self.topic_pattern.strip():
                raise ValueError("topic_pattern is required when mode='upsert'")
            self.topic_pattern = self.topic_pattern.strip()
        return self


def _optional_agent_id(raw: str | None) -> str | None:
    if raw is None:
        return None
    cleaned = normalize_agent_id(raw)
    return cleaned or None


def _caller_agent_id(req: ActionCallRequest) -> str | None:
    if not req.actor_id.startswith("agent:"):
        return None
    return normalize_agent_id(req.actor_id) or None


def _resolve_target_from_raw(req: ActionCallRequest, raw_agent: object) -> str:
    caller = _caller_agent_id(req)
    if isinstance(raw_agent, str) and raw_agent.strip():
        stripped = raw_agent.strip()
        if stripped.lower() == "self":
            return caller or ""
        return normalize_agent_id(stripped)
    return caller or ""


def _timer_set_context(req: ActionCallRequest, *, state: StateStore) -> JsonMapping:
    """Compute {target_agent_id, is_self} ABAC context across all timer.set modes."""
    caller = _caller_agent_id(req)
    raw_tid = req.args.get("timer_id")
    existing_owner: str | None = None
    if isinstance(raw_tid, str) and raw_tid.strip():
        with state.begin_read() as ro:
            rec = ro.scheduler.get_timer(raw_tid.strip())
        if rec is not None:
            existing_owner = rec.agent_id
    if req.args.get("mode") == "cancel":
        target = existing_owner or ""
        return {"target_agent_id": target, "is_self": bool(caller and target and caller == target)}
    requested = _resolve_target_from_raw(req, req.args.get("agent_id"))
    if existing_owner is not None and existing_owner != requested:
        return {"target_agent_id": existing_owner, "is_self": False}
    target = existing_owner or requested
    return {"target_agent_id": target, "is_self": bool(caller and target and caller == target)}


def _sub_set_context(req: ActionCallRequest) -> JsonMapping:
    """Compute {target_agent_id, is_self} ABAC context for subscription.set."""
    caller = _caller_agent_id(req)
    target = _resolve_target_from_raw(req, req.args.get("agent_id"))
    return {"target_agent_id": target, "is_self": bool(caller and target and caller == target)}


def _target_agent(req: ActionCallRequest, explicit: str | None) -> str:
    if explicit is not None and explicit.strip():
        if explicit.strip().lower() == "self":
            caller = _caller_agent_id(req)
            if caller:
                return caller
            raise ValidationFailedError("Alias 'self' requires an agent actor.")
        cleaned = normalize_agent_id(explicit)
        if not cleaned:
            raise ValidationFailedError("Field 'agent_id' must not be empty.")
        return cleaned
    caller = _caller_agent_id(req)
    if caller:
        return caller
    raise ValidationFailedError("Field 'agent_id' is required for non-agent actors.")


async def _timer_list(
    req: ActionCallRequest, args: TimerListArgs, *, state: StateStore
) -> JsonMapping:
    del req
    clean_aid = _optional_agent_id(args.agent_id)
    with state.begin_read() as ro:
        timers = ro.scheduler.list_timers(agent_id=clean_aid, status=args.status, limit=5000)
    page, nxt = paginate_items(timers, cursor=args.cursor, limit=args.limit)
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
    req: ActionCallRequest,
    args: TimerSetArgs,
    *,
    timers: TimerScheduler,
) -> JsonMapping:
    if args.mode == "cancel":
        if args.timer_id is None:
            raise ValidationFailedError("timer.set mode='cancel' requires 'timer_id'.")
        if req.dry_run:
            return {"dry_run": True, "mode": "cancel", "timer_id": args.timer_id}
        timers.cancel_timer(args.timer_id)
        return {"timer_id": args.timer_id, "status": "cancelled"}
    if args.label is None:
        raise ValidationFailedError("timer.set requires 'label' when mode is 'once'/'recurring'.")
    kind: Literal["once", "recurring"] = args.mode
    agent_id = _target_agent(req, args.agent_id)
    if req.dry_run:
        return {"dry_run": True, "mode": kind, "agent_id": agent_id, "label": args.label}
    rec = timers.create_timer(
        ScheduleTimerInput(
            agent_id=agent_id,
            kind=kind,
            label=args.label,
            actor_id=req.actor_id,
            due_at_ns=args.due_at_ns,
            cron_expr=args.cron_expr,
            interval_ns=args.interval_ns,
            timezone=args.timezone,
            payload=args.payload,
            timer_id=args.timer_id,
        )
    )
    return {"timer_id": rec.timer_id, "agent_id": rec.agent_id, "due_at_ns": rec.due_at_ns}


async def _sub_list(
    req: ActionCallRequest, args: SubscriptionListArgs, *, state: StateStore
) -> JsonMapping:
    del req
    clean_aid = _optional_agent_id(args.agent_id)
    with state.begin_read() as ro:
        subs = ro.scheduler.list_subscriptions(agent_id=clean_aid, enabled_only=False)
    page, nxt = paginate_items(subs, cursor=args.cursor, limit=args.limit)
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
    req: ActionCallRequest,
    args: SubscriptionSetArgs,
    *,
    timers: TimerScheduler,
) -> JsonMapping:
    agent_id = _target_agent(req, args.agent_id)
    if args.mode == "delete":
        if req.dry_run:
            return {"dry_run": True, "mode": "delete", "agent_id": agent_id, "label": args.label}
        deleted = timers.delete_subscription(agent_id, args.label)
        return {"deleted": deleted, "agent_id": agent_id, "label": args.label}
    if args.topic_pattern is None:
        raise ValidationFailedError("subscription.set mode='upsert' requires 'topic_pattern'.")
    pattern = validate_topic_filter(args.topic_pattern, allow_catch_all=False)
    if req.dry_run:
        return {"dry_run": True, "mode": "upsert", "agent_id": agent_id, "topic_pattern": pattern}
    sub = timers.upsert_subscription(
        agent_id=agent_id,
        label=args.label,
        topic_pattern=pattern,
        assigned_by=req.actor_id,
        enabled=args.enabled,
        resource_filter=args.resource_filter,
    )
    return {"subscription_id": sub.subscription_id, "agent_id": agent_id, "topic_pattern": pattern}


def build_scheduling_actions(
    *,
    state: StateStore,
    timers: TimerScheduler,
    clock: Clock | None = None,
    ids: IdGenerator | None = None,
) -> list[ActionSpec]:
    """Build timer.list, timer.set, subscription.list, subscription.set (4 actions)."""
    del clock, ids
    return [
        typed_action(
            TimerListArgs,
            functools.partial(_timer_list, state=state),
            descriptor=ActionDescriptor(
                name="timer.list",
                namespace="timer",
                summary="List timers for an employee or the company filtered by status.",
                input_schema={},
            ),
        ),
        typed_action(
            TimerSetArgs,
            functools.partial(_timer_set, timers=timers),
            descriptor=ActionDescriptor(
                name="timer.set",
                namespace="timer",
                summary="Create once/recurring timer (croniter) or cancel an existing timer.",
                input_schema={},
                mutating=True,
                supports_dry_run=True,
            ),
            context_fn=functools.partial(_timer_set_context, state=state),
        ),
        typed_action(
            SubscriptionListArgs,
            functools.partial(_sub_list, state=state),
            descriptor=ActionDescriptor(
                name="subscription.list",
                namespace="subscription",
                summary="List dynamic event_subscriptions.",
                input_schema={},
            ),
        ),
        typed_action(
            SubscriptionSetArgs,
            functools.partial(_sub_set, timers=timers),
            descriptor=ActionDescriptor(
                name="subscription.set",
                namespace="subscription",
                summary="Upsert or delete a topic subscription (rejects bare '*' or '>').",
                input_schema={},
                mutating=True,
                supports_dry_run=True,
            ),
            context_fn=_sub_set_context,
        ),
    ]
