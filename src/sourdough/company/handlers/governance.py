"""6 workflow-consolidated agent.* and policy.* Core actions."""

from __future__ import annotations

import functools
import json
from collections.abc import Mapping
from typing import Any, Literal

from sourdough.company.access import BindPolicyInput, PolicyService
from sourdough.company.agents import AgentService, HireAgentInput
from sourdough.company.handlers.common import (
    ActionSpec,
    optional_int,
    optional_str,
    paginate_items,
    require_str,
    str_tuple,
)
from sourdough.foundation.contracts.proxy import ActionCallRequest, ActionDescriptor
from sourdough.foundation.contracts.state import StateStore
from sourdough.foundation.contracts.state_models import (
    AgentStatus,
    BindingKind,
    PolicyStatementRecord,
)
from sourdough.foundation.errors import ValidationFailedError


def _parse_statements(raw_list: Any) -> list[PolicyStatementRecord]:
    if not isinstance(raw_list, list) or not raw_list:
        raise ValidationFailedError("policy.upsert requires non-empty list 'statements'.")
    out: list[PolicyStatementRecord] = []
    for item in raw_list:
        if not isinstance(item, Mapping):
            raise ValidationFailedError("Each statement must be a JSON object.")
        eff = item.get("effect")
        if eff not in {"allow", "deny"}:
            raise ValidationFailedError(f"Invalid statement effect '{eff}'.")
        effect: Literal["allow", "deny"] = eff
        act = item.get("action_pattern")
        if not isinstance(act, str) or not act.strip():
            raise ValidationFailedError("Statement requires non-empty 'action_pattern'.")
        res = item.get("resource_pattern", "*")
        cond = item.get("condition", {})
        cond_json = json.dumps(cond, sort_keys=True) if isinstance(cond, Mapping) else str(cond)
        out.append(
            PolicyStatementRecord(
                statement_id="",
                policy_id="",
                effect=effect,
                action_pattern=act.strip(),
                resource_pattern=str(res) if res else "*",
                condition_json=cond_json,
            )
        )
    return out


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
        "agents": [
            {
                "agent_id": a.agent_id,
                "display_name": a.display_name,
                "agent_dir": a.agent_dir,
                "mission": a.mission,
                "adapter": a.adapter,
                "provider": a.provider,
                "execution_profile_ref": a.execution_profile_ref,
                "status": a.status,
            }
            for a in page
        ],
        "next_cursor": nxt,
    }


async def _agent_hire(req: ActionCallRequest, *, agents: AgentService) -> Mapping[str, Any]:
    aid = require_str(req.args, "agent_id")
    prof = optional_str(req.args, "execution_profile_ref") or "default"
    if req.dry_run:
        return {"dry_run": True, "agent_id": aid, "execution_profile_ref": prof}
    hired = agents.hire(
        HireAgentInput(
            agent_id=aid,
            display_name=optional_str(req.args, "display_name") or aid,
            mission=optional_str(req.args, "mission") or "",
            execution_profile_ref=prof,
            actor_id=req.actor_id,
            grant_policy_ids=str_tuple(req.args, "grant_policy_ids"),
            boundary_policy_ids=str_tuple(req.args, "boundary_policy_ids"),
            resource_scope=optional_str(req.args, "resource_scope") or "*",
        )
    )
    return {
        "agent_id": hired.agent_id,
        "agent_dir": hired.agent_dir,
        "adapter": hired.adapter,
        "provider": hired.provider,
        "execution_profile_ref": hired.execution_profile_ref,
    }


async def _agent_update(req: ActionCallRequest, *, agents: AgentService) -> Mapping[str, Any]:
    aid = require_str(req.args, "agent_id")
    mode = optional_str(req.args, "mode") or "update"
    if req.dry_run:
        return {"dry_run": True, "agent_id": aid, "mode": mode}
    if mode == "retire":
        retired = agents.retire(
            aid, actor_id=req.actor_id, reason=optional_str(req.args, "reason") or ""
        )
        return {
            "agent_id": retired.agent_id,
            "status": retired.status,
            "fencing_token": retired.fencing_token,
        }
    updated = agents.update(
        aid,
        execution_profile_ref=optional_str(req.args, "execution_profile_ref"),
        mission=optional_str(req.args, "mission"),
        actor_id=req.actor_id,
    )
    return {
        "agent_id": updated.agent_id,
        "execution_profile_ref": updated.execution_profile_ref,
        "mission": updated.mission,
    }


async def _policy_list(req: ActionCallRequest, *, state: StateStore) -> Mapping[str, Any]:
    with state.begin_read() as ro:
        pols = ro.policies.list_policies()
    page, nxt = paginate_items(
        pols, cursor=optional_str(req.args, "cursor"), limit=optional_int(req.args, "limit")
    )
    return {
        "policies": [
            {
                "policy_id": p.policy_id,
                "name": p.name,
                "description": p.description,
                "version": p.version,
            }
            for p in page
        ],
        "next_cursor": nxt,
    }


async def _policy_upsert(req: ActionCallRequest, *, policies: PolicyService) -> Mapping[str, Any]:
    name = require_str(req.args, "name")
    stmts = _parse_statements(req.args.get("statements"))
    if req.dry_run:
        return {"dry_run": True, "name": name, "statement_count": len(stmts)}
    saved = policies.upsert_policy(
        name=name,
        description=optional_str(req.args, "description") or "",
        statements=stmts,
        actor_id=req.actor_id,
        expected_version=optional_int(req.args, "expected_version"),
    )
    return {"policy_id": saved.policy_id, "name": saved.name, "version": saved.version}


async def _policy_binding(req: ActionCallRequest, *, policies: PolicyService) -> Mapping[str, Any]:
    mode = require_str(req.args, "mode")
    if mode == "revoke":
        bid = require_str(req.args, "binding_id")
        if req.dry_run:
            return {"dry_run": True, "mode": "revoke", "binding_id": bid}
        return {"revoked": policies.revoke_binding(bid, actor_id=req.actor_id), "binding_id": bid}
    if mode != "bind":
        raise ValidationFailedError("policy.binding mode must be 'bind' or 'revoke'.")
    subj = require_str(req.args, "subject_id")
    pid = require_str(req.args, "policy_id")
    raw_kind = optional_str(req.args, "binding_kind") or "grant"
    if raw_kind not in {"grant", "boundary"}:
        raise ValidationFailedError("binding_kind must be 'grant' or 'boundary'.")
    kind: BindingKind = raw_kind  # type: ignore[assignment]
    scope = optional_str(req.args, "resource_scope") or "*"
    if req.dry_run:
        return {"dry_run": True, "mode": "bind", "subject_id": subj, "policy_id": pid}
    rec = policies.bind_policy(
        BindPolicyInput(
            subject_id=subj,
            policy_id=pid,
            binding_kind=kind,
            actor_id=req.actor_id,
            resource_scope=scope,
            reason=optional_str(req.args, "reason") or "",
            expires_at_ns=optional_int(req.args, "expires_at_ns"),
        )
    )
    return {
        "binding_id": rec.binding_id,
        "subject_id": rec.subject_id,
        "policy_id": rec.policy_id,
        "binding_kind": rec.binding_kind,
        "resource_scope": rec.resource_scope,
    }


def build_governance_actions(
    *,
    state: StateStore,
    agents: AgentService,
    policies: PolicyService,
) -> list[ActionSpec]:
    """Build agent.list, agent.hire, agent.update, policy.list, policy.upsert, policy.binding."""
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
            handler=functools.partial(_agent_hire, agents=agents),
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
            handler=functools.partial(_agent_update, agents=agents),
        ),
        ActionSpec(
            descriptor=ActionDescriptor(
                name="policy.list",
                namespace="policy",
                summary="List dynamic policy documents.",
                input_schema={"type": "object"},
            ),
            handler=functools.partial(_policy_list, state=state),
        ),
        ActionSpec(
            descriptor=ActionDescriptor(
                name="policy.upsert",
                namespace="policy",
                summary="Create or CAS-update a policy with non-escalating delegation check.",
                input_schema={"type": "object", "required": ["name", "statements"]},
                mutating=True,
                supports_dry_run=True,
            ),
            handler=functools.partial(_policy_upsert, policies=policies),
        ),
        ActionSpec(
            descriptor=ActionDescriptor(
                name="policy.binding",
                namespace="policy",
                summary="Bind (grant/boundary) or revoke a 3-tuple policy binding.",
                input_schema={"type": "object", "required": ["mode"]},
                mutating=True,
                supports_dry_run=True,
            ),
            handler=functools.partial(_policy_binding, policies=policies),
        ),
    ]
