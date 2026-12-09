"""6 workflow-consolidated agent.* and policy.* Core actions."""

from __future__ import annotations

import functools
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal, TypedDict, Unpack

from pydantic import Field, StrictInt, model_validator

from sourdough.company.budgets import BudgetOverrideRequest
from sourdough.company.governance import AgentService, HireAgentInput, PolicyService
from sourdough.company.handlers.common import (
    ActionArgsModel,
    ActionSpec,
    NonEmptyStr,
    paginate_items,
    typed_action,
)
from sourdough.company.handlers.policies import build_policy_actions
from sourdough.foundation.contracts.events import EventEnvelope, EventTransport
from sourdough.foundation.contracts.proxy import ActionCallRequest, ActionDescriptor
from sourdough.foundation.contracts.state import StateStore
from sourdough.foundation.contracts.state_models import AgentRecord, AgentStatus
from sourdough.foundation.contracts.types import Clock, IdGenerator, SystemClock, UuidIdGenerator
from sourdough.foundation.errors import DomainRefused, SourdoughError
from sourdough.foundation.json_codec import JsonMapping, JsonObject, parse_json_object
from sourdough.foundation.telemetry import get_logger

_log = get_logger("sourdough.handlers.governance")
_IMMUTABLE_AGENT_KEYS = ("name", "avatar", "avatar_type", "avatar_color")


class GovernanceActionsOptions(TypedDict, total=False):
    """Optional event transport, clock, and ID generator for build_governance_actions."""

    transport: EventTransport | None
    clock: Clock | None
    ids: IdGenerator | None


@dataclass(frozen=True, slots=True)
class _GovernanceRuntime:
    """Collaborators bound into mutating agent governance handlers."""

    agents: AgentService
    transport: EventTransport | None
    clk: Clock
    idg: IdGenerator


class AgentListArgs(ActionArgsModel):
    status: AgentStatus | None = None
    cursor: str | None = None
    limit: StrictInt | None = None


class AvatarArg(ActionArgsModel):
    type: str | None = None
    color: str | None = None


class AgentHireArgs(ActionArgsModel):
    agent_id: NonEmptyStr = Field(description="Immutable slug matching ^[a-z][a-z0-9_-]{1,47}$.")
    name: str | None = Field(
        default=None, description="Optional immutable unique display name (omit to auto-assign)."
    )
    role: str = Field(default="", description="Descriptive mutable role title (not an auth key).")
    mission: str = Field(default="", description="Layer 1 standing mission statement.")
    execution_profile_ref: str = Field(
        default="default", description="Compute profile preset in config.json."
    )
    grant_policy_ids: tuple[str, ...] = Field(
        default=(), description="Policy IDs or exact names (from policy.list) to grant."
    )
    boundary_policy_ids: tuple[str, ...] = Field(
        default=(),
        description="Permissions Boundary policy IDs or exact names (required for non-Board).",
    )
    resource_scope: str = Field(
        default="*",
        description="Core OS resource scope (default '*' for standard employees).",
    )
    avatar: AvatarArg | None = Field(
        default=None, description="Optional explicit neutral avatar (omit to auto-allocate)."
    )
    avatar_type: str | None = None
    avatar_color: str | None = None


class AgentUpdateArgs(ActionArgsModel):
    agent_id: NonEmptyStr
    mode: Literal["update", "retire"] = "update"
    role: str | None = Field(default=None, description="Updated descriptive role title.")
    mission: str | None = Field(default=None, description="Updated standing mission.")
    execution_profile_ref: str | None = Field(
        default=None, description="Same-provider execution profile ref."
    )
    daily_usd_minor: StrictInt | None = Field(
        default=None, ge=0, description="Optional audited subordinate daily USD ceiling (minor)."
    )
    daily_tokens: StrictInt | None = Field(
        default=None, ge=0, description="Optional audited subordinate daily token ceiling."
    )
    work_id: str | None = Field(
        default=None, description="Required justifying work_id for non-Board budget raises."
    )
    reason: str = ""

    @model_validator(mode="before")
    @classmethod
    def _reject_immutable_identity_fields(cls, raw: object) -> object:
        if isinstance(raw, Mapping):
            aid = str(raw.get("agent_id") or "")
            for forbidden in _IMMUTABLE_AGENT_KEYS:
                if forbidden in raw and raw[forbidden] is not None:
                    raise DomainRefused(
                        f"Cannot mutate immutable identity field '{forbidden}' on agent '{aid}'.",
                        hint=(
                            "Update 'role', 'mission', or same-provider "
                            "'execution_profile_ref' instead."
                        ),
                    )
        return raw


def _serialize_agent(a: AgentRecord) -> JsonObject:
    return {
        "agent_id": a.agent_id,
        "name": a.name,
        "role": a.role,
        "avatar": {"type": a.avatar_type, "color": a.avatar_color},
        "agent_dir": a.agent_dir,
        "mission": a.mission,
        "adapter": a.adapter,
        "provider": a.provider,
        "execution_profile_ref": a.execution_profile_ref,
        "status": a.status,
    }


@dataclass(frozen=True, slots=True)
class _AgentEventSpec:
    topic: str
    actor_id: str
    agent_id: str
    payload: JsonMapping
    target_ids: tuple[str, ...] = ()


async def _emit_agent_event(rt: _GovernanceRuntime, spec: _AgentEventSpec) -> None:
    if rt.transport is None:
        return
    ev_id = rt.idg.new_id("ev")
    try:
        await rt.transport.publish(
            EventEnvelope(
                event_id=ev_id,
                topic=spec.topic,
                source="core.governance",
                actor_id=spec.actor_id,
                resource_ref=f"agent:{spec.agent_id}",
                target_ids=spec.target_ids,
                dedupe_key=f"{spec.topic}:{ev_id}",
                occurred_at_ns=rt.clk.now_ns(),
                payload=dict(spec.payload),
            )
        )
    except (SourdoughError, OSError, RuntimeError, ValueError) as exc:
        _log.warning(
            "governance_event_publish_failed",
            topic=spec.topic,
            agent_id=spec.agent_id,
            error=str(exc),
        )


async def _agent_list(
    req: ActionCallRequest, args: AgentListArgs, *, agents: AgentService
) -> JsonMapping:
    del req
    rows = agents.list(status=args.status)
    page, nxt = paginate_items(rows, cursor=args.cursor, limit=args.limit)
    return {"agents": [_serialize_agent(a) for a in page], "next_cursor": nxt}


async def _agent_hire(
    req: ActionCallRequest,
    args: AgentHireArgs,
    *,
    rt: _GovernanceRuntime,
) -> JsonMapping:
    prof = args.execution_profile_ref.strip() or "default"
    if req.dry_run:
        return {"dry_run": True, "agent_id": args.agent_id, "execution_profile_ref": prof}
    av_type = (
        (args.avatar.type or "").strip() or None if args.avatar is not None else args.avatar_type
    )
    av_color = (
        (args.avatar.color or "").strip() or None if args.avatar is not None else args.avatar_color
    )
    hired = rt.agents.hire(
        HireAgentInput(
            agent_id=args.agent_id,
            name=args.name,
            role=args.role,
            avatar_type=av_type,
            avatar_color=av_color,
            mission=args.mission,
            execution_profile_ref=prof,
            actor_id=req.actor_id,
            grant_policy_ids=args.grant_policy_ids,
            boundary_policy_ids=args.boundary_policy_ids,
            resource_scope=args.resource_scope or "*",
        )
    )
    await _emit_agent_event(
        rt,
        _AgentEventSpec(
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
        ),
    )
    return _serialize_agent(hired)


async def _agent_update(
    req: ActionCallRequest,
    args: AgentUpdateArgs,
    *,
    rt: _GovernanceRuntime,
) -> JsonMapping:
    if req.dry_run:
        return {"dry_run": True, "agent_id": args.agent_id, "mode": args.mode}
    if args.mode == "retire":
        outcome = rt.agents.retire(args.agent_id, actor_id=req.actor_id, reason=args.reason)
        retired = outcome.agent
        orphaned_ids = list(outcome.orphaned_work_ids)
        exec_id = outcome.executive_agent_id
        retire_targets: tuple[str, ...] = (
            (exec_id,)
            if orphaned_ids and retired.agent_id != exec_id and outcome.ceo_active
            else ()
        )
        await _emit_agent_event(
            rt,
            _AgentEventSpec(
                topic="agent.retired",
                actor_id=req.actor_id,
                agent_id=retired.agent_id,
                payload={
                    "agent_id": retired.agent_id,
                    "reason": args.reason,
                    "fencing_token": retired.fencing_token,
                    "orphaned_work_ids": orphaned_ids,
                },
                target_ids=retire_targets,
            ),
        )
        return {
            "agent_id": retired.agent_id,
            "status": retired.status,
            "fencing_token": retired.fencing_token,
            "orphaned_work_ids": orphaned_ids,
        }
    override_req: BudgetOverrideRequest | None = None
    if args.daily_usd_minor is not None or args.daily_tokens is not None:
        if rt.agents.budget_guard is None:
            raise DomainRefused("Budget guard is not configured on this Control Plane instance.")
        override_req = BudgetOverrideRequest(
            agent_id=args.agent_id,
            actor_id=req.actor_id,
            daily_usd_minor=args.daily_usd_minor,
            daily_tokens=args.daily_tokens,
            reason=args.reason,
            work_id=args.work_id,
        )
    updated = rt.agents.update(
        args.agent_id,
        execution_profile_ref=args.execution_profile_ref,
        mission=args.mission,
        role=args.role,
        actor_id=req.actor_id,
        budget_override=override_req,
    )
    budget_override: JsonObject | None = (
        parse_json_object(updated.budget_override_json)
        if override_req is not None and updated.budget_override_json
        else None
    )
    exec_id = rt.agents.executive_agent_id()
    targets: tuple[str, ...] = (
        (exec_id,) if args.mission is not None and updated.agent_id != exec_id else ()
    )
    await _emit_agent_event(
        rt,
        _AgentEventSpec(
            topic="agent.updated",
            actor_id=req.actor_id,
            agent_id=updated.agent_id,
            payload={
                "agent_id": updated.agent_id,
                "role": updated.role,
                "execution_profile_ref": updated.execution_profile_ref,
                "mission_updated": args.mission is not None,
                "budget_override_updated": budget_override is not None,
            },
            target_ids=targets,
        ),
    )
    out = _serialize_agent(updated)
    if budget_override is not None:
        out["budget_override"] = budget_override
    return out


def build_governance_actions(
    *,
    state: StateStore,
    agents: AgentService,
    policies: PolicyService,
    **opts: Unpack[GovernanceActionsOptions],
) -> list[ActionSpec]:
    """Build agent.list, agent.hire, agent.update, policy.list, policy.upsert, policy.binding."""
    transport = opts.get("transport")
    clk: Clock = opts.get("clock") or SystemClock()
    idg: IdGenerator = opts.get("ids") or UuidIdGenerator()
    rt = _GovernanceRuntime(agents=agents, transport=transport, clk=clk, idg=idg)
    return [
        typed_action(
            AgentListArgs,
            functools.partial(_agent_list, agents=agents),
            descriptor=ActionDescriptor(
                name="agent.list",
                namespace="agent",
                summary="List autonomous employees with profile & status.",
                input_schema={},
            ),
        ),
        typed_action(
            AgentHireArgs,
            functools.partial(_agent_hire, rt=rt),
            descriptor=ActionDescriptor(
                name="agent.hire",
                namespace="agent",
                summary="Hire an employee with immutable (adapter, provider) & boundary checks.",
                input_schema={},
                mutating=True,
                supports_dry_run=True,
            ),
        ),
        typed_action(
            AgentUpdateArgs,
            functools.partial(_agent_update, rt=rt),
            descriptor=ActionDescriptor(
                name="agent.update",
                namespace="agent",
                summary="Update same-provider profile/mission or retire an employee.",
                input_schema={},
                mutating=True,
                supports_dry_run=True,
            ),
        ),
        *build_policy_actions(
            state=state, policies=policies, transport=transport, clk=clk, idg=idg
        ),
    ]
