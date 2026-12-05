"""6 workflow-consolidated agent.* and policy.* Core actions."""

from __future__ import annotations

import contextlib
import functools
from collections.abc import Mapping
from typing import Any

from sourdough.company.access import PolicyService
from sourdough.company.agents import AgentService, HireAgentInput
from sourdough.company.handlers.common import (
    ActionSpec,
    optional_int,
    optional_str,
    paginate_items,
    require_str,
    str_tuple,
)
from sourdough.company.handlers.policies import build_policy_actions
from sourdough.foundation.contracts.events import EventEnvelope, EventTransport
from sourdough.foundation.contracts.proxy import ActionCallRequest, ActionDescriptor
from sourdough.foundation.contracts.state import StateStore
from sourdough.foundation.contracts.state_models import AgentRecord, AgentStatus
from sourdough.foundation.contracts.types import Clock, IdGenerator, SystemClock, UuidIdGenerator
from sourdough.foundation.errors import DomainRefused, ValidationFailedError


def _serialize_agent(a: AgentRecord) -> dict[str, Any]:
    return {
        "agent_id": a.agent_id,
        "name": a.name,
        "display_name": a.name,
        "role": a.role,
        "avatar": {"type": a.avatar_type, "color": a.avatar_color},
        "agent_dir": a.agent_dir,
        "mission": a.mission,
        "adapter": a.adapter,
        "provider": a.provider,
        "execution_profile_ref": a.execution_profile_ref,
        "status": a.status,
    }


def _parse_avatar_arg(args: Mapping[str, Any]) -> tuple[str | None, str | None]:
    raw_av = args.get("avatar")
    if raw_av is not None:
        if not isinstance(raw_av, Mapping):
            raise ValidationFailedError("'avatar' must be an object with 'type' and 'color'.")
        av_t = str(raw_av.get("type") or "").strip() or None
        av_c = str(raw_av.get("color") or "").strip() or None
        return av_t, av_c
    return optional_str(args, "avatar_type"), optional_str(args, "avatar_color")


async def _emit_agent_event(
    transport: EventTransport | None,
    *,
    topic: str,
    actor_id: str,
    agent_id: str,
    payload: Mapping[str, Any],
    target_ids: tuple[str, ...] = (),
) -> None:
    if transport is None:
        return
    ev_id = UuidIdGenerator().new_id("ev")
    with contextlib.suppress(Exception):
        await transport.publish(
            EventEnvelope(
                event_id=ev_id,
                topic=topic,
                source="core.governance",
                actor_id=actor_id,
                resource_ref=f"agent:{agent_id}",
                target_ids=target_ids,
                dedupe_key=f"{topic}:{ev_id}",
                occurred_at_ns=SystemClock().now_ns(),
                payload=dict(payload),
            )
        )


async def _agent_list(req: ActionCallRequest, *, agents: AgentService) -> Mapping[str, Any]:
    raw_st = optional_str(req.args, "status")
    if raw_st is not None and raw_st not in {"active", "retired"}:
        raise ValidationFailedError(f"Invalid agent status '{raw_st}'.")
    st_val: AgentStatus | None = raw_st  # type: ignore[assignment]
    rows = agents.list(status=st_val)
    page, nxt = paginate_items(
        rows, cursor=optional_str(req.args, "cursor"), limit=optional_int(req.args, "limit")
    )
    return {
        "agents": [_serialize_agent(a) for a in page],
        "next_cursor": nxt,
    }


async def _agent_hire(
    req: ActionCallRequest, *, agents: AgentService, transport: EventTransport | None
) -> Mapping[str, Any]:
    aid = require_str(req.args, "agent_id")
    prof = optional_str(req.args, "execution_profile_ref") or "default"
    if req.dry_run:
        return {"dry_run": True, "agent_id": aid, "execution_profile_ref": prof}
    av_type, av_color = _parse_avatar_arg(req.args)
    hired = agents.hire(
        HireAgentInput(
            agent_id=aid,
            name=optional_str(req.args, "name"),
            display_name=optional_str(req.args, "display_name"),
            role=optional_str(req.args, "role") or "",
            avatar_type=av_type,
            avatar_color=av_color,
            mission=optional_str(req.args, "mission") or "",
            execution_profile_ref=prof,
            actor_id=req.actor_id,
            grant_policy_ids=str_tuple(req.args, "grant_policy_ids"),
            boundary_policy_ids=str_tuple(req.args, "boundary_policy_ids"),
            resource_scope=optional_str(req.args, "resource_scope") or "*",
        )
    )
    await _emit_agent_event(
        transport,
        topic="agent.hired",
        actor_id=req.actor_id,
        agent_id=hired.agent_id,
        payload={
            "agent_id": hired.agent_id,
            "name": hired.name,
            "role": hired.role,
            "avatar": {"type": hired.avatar_type, "color": hired.avatar_color},
            "execution_profile_ref": hired.execution_profile_ref,
        },
    )
    return _serialize_agent(hired)


async def _agent_update(
    req: ActionCallRequest,
    *,
    state: StateStore,
    agents: AgentService,
    transport: EventTransport | None,
) -> Mapping[str, Any]:
    aid = require_str(req.args, "agent_id")
    mode = optional_str(req.args, "mode") or "update"
    immutable_keys = ("name", "display_name", "avatar", "avatar_type", "avatar_color")
    for forbidden in immutable_keys:
        if forbidden in req.args and req.args[forbidden] is not None:
            raise DomainRefused(
                f"Cannot mutate immutable identity field '{forbidden}' on agent '{aid}' (ADR-40).",
                hint="Update 'role', 'mission', or same-provider 'execution_profile_ref' instead.",
            )
    if req.dry_run:
        return {"dry_run": True, "agent_id": aid, "mode": mode}
    if mode == "retire":
        reason = optional_str(req.args, "reason") or ""
        retired = agents.retire(aid, actor_id=req.actor_id, reason=reason)
        with state.begin_read() as ro:
            orphaned_ids = [
                w.work_id
                for w in ro.collab.list_work_items(assignee_id=retired.agent_id, limit=200)
                if w.status in {"open", "in_progress", "needs_input", "blocked", "in_review"}
            ]
            ceo = ro.agents.get("ceo")
            ceo_active = ceo is not None and ceo.status == "active"
        retire_targets: tuple[str, ...] = (
            ("ceo",) if orphaned_ids and retired.agent_id != "ceo" and ceo_active else ()
        )
        await _emit_agent_event(
            transport,
            topic="agent.retired",
            actor_id=req.actor_id,
            agent_id=retired.agent_id,
            payload={
                "agent_id": retired.agent_id,
                "reason": reason,
                "fencing_token": retired.fencing_token,
                "orphaned_work_ids": orphaned_ids,
            },
            target_ids=retire_targets,
        )
        return {
            "agent_id": retired.agent_id,
            "status": retired.status,
            "fencing_token": retired.fencing_token,
            "orphaned_work_ids": orphaned_ids,
        }
    mission = optional_str(req.args, "mission")
    role = optional_str(req.args, "role")
    updated = agents.update(
        aid,
        execution_profile_ref=optional_str(req.args, "execution_profile_ref"),
        mission=mission,
        role=role,
        actor_id=req.actor_id,
    )
    targets: tuple[str, ...] = ("ceo",) if mission is not None and updated.agent_id != "ceo" else ()
    await _emit_agent_event(
        transport,
        topic="agent.updated",
        actor_id=req.actor_id,
        agent_id=updated.agent_id,
        payload={
            "agent_id": updated.agent_id,
            "role": updated.role,
            "execution_profile_ref": updated.execution_profile_ref,
            "mission_updated": mission is not None,
        },
        target_ids=targets,
    )
    return _serialize_agent(updated)


def build_governance_actions(
    *,
    state: StateStore,
    agents: AgentService,
    policies: PolicyService,
    transport: EventTransport | None = None,
    clock: Clock | None = None,
    ids: IdGenerator | None = None,
) -> list[ActionSpec]:
    """Build agent.list, agent.hire, agent.update, policy.list, policy.upsert, policy.binding."""
    clk: Clock = clock or SystemClock()
    idg: IdGenerator = ids or UuidIdGenerator()
    return [
        ActionSpec(
            descriptor=ActionDescriptor(
                name="agent.list",
                namespace="agent",
                summary="List autonomous employees with profile & status.",
                input_schema={"type": "object", "properties": {"status": {"type": "string"}}},
            ),
            handler=functools.partial(_agent_list, agents=agents),
        ),
        ActionSpec(
            descriptor=ActionDescriptor(
                name="agent.hire",
                namespace="agent",
                summary="Hire an employee with immutable (adapter, provider) & boundary checks.",
                input_schema={"type": "object", "required": ["agent_id"]},
                mutating=True,
                supports_dry_run=True,
            ),
            handler=functools.partial(_agent_hire, agents=agents, transport=transport),
        ),
        ActionSpec(
            descriptor=ActionDescriptor(
                name="agent.update",
                namespace="agent",
                summary="Update same-provider profile/mission or retire an employee.",
                input_schema={"type": "object", "required": ["agent_id"]},
                mutating=True,
                supports_dry_run=True,
            ),
            handler=functools.partial(
                _agent_update, state=state, agents=agents, transport=transport
            ),
        ),
        *build_policy_actions(
            state=state, policies=policies, transport=transport, clk=clk, idg=idg
        ),
    ]
