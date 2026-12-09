"""3 workflow-consolidated policy.* Core actions (list/get/bindings, upsert, binding)."""

from __future__ import annotations

import functools
from dataclasses import dataclass
from typing import Literal

from pydantic import Field, StrictBool, StrictInt, model_validator

from sourdough.company.governance import BindPolicyInput, PolicyService
from sourdough.company.handlers.common import (
    ActionArgsModel,
    ActionSpec,
    NonEmptyStr,
    paginate_items,
    typed_action,
)
from sourdough.foundation.contracts.events import EventEnvelope, EventTransport
from sourdough.foundation.contracts.proxy import ActionCallRequest, ActionDescriptor
from sourdough.foundation.contracts.state import StateStore
from sourdough.foundation.contracts.state_models import (
    BindingKind,
    PolicyEffect,
    PolicyStatementRecord,
)
from sourdough.foundation.contracts.types import Clock, IdGenerator
from sourdough.foundation.errors import NotFoundError, SourdoughError, ValidationFailedError
from sourdough.foundation.json_codec import (
    JsonMapping,
    JsonObject,
    dump_json,
    parse_json_object,
)
from sourdough.foundation.telemetry import get_logger

_log = get_logger("sourdough.handlers.policies")


@dataclass(frozen=True, slots=True)
class _PolicyHandlerRuntime:
    """Collaborators bound into mutating policy action handlers."""

    policies: PolicyService
    transport: EventTransport | None
    clk: Clock
    idg: IdGenerator


class PolicyListArgs(ActionArgsModel):
    mode: Literal["list", "get", "bindings"] = "list"
    policy_id: str | None = None
    name: str | None = None
    subject_id: str | None = None
    binding_kind: BindingKind | None = None
    include_statements: StrictBool = False
    cursor: str | None = None
    limit: StrictInt | None = None


class PolicyStatementArg(ActionArgsModel):
    effect: PolicyEffect
    action_pattern: NonEmptyStr
    resource_pattern: str = "*"
    condition: JsonObject = Field(default_factory=dict)


class PolicyUpsertArgs(ActionArgsModel):
    name: NonEmptyStr
    description: str = ""
    expected_version: StrictInt | None = None
    statements: tuple[PolicyStatementArg, ...] = Field(min_length=1)


class PolicyBindingArgs(ActionArgsModel):
    mode: Literal["bind", "revoke"]
    subject_id: str | None = None
    policy_id: str | None = None
    binding_kind: BindingKind = "grant"
    resource_scope: str = "*"
    expires_at_ns: StrictInt | None = None
    reason: str = ""
    binding_id: str | None = Field(default=None, description="Required when mode='revoke'.")

    @model_validator(mode="after")
    def _validate_mode_requirements(self) -> PolicyBindingArgs:
        if self.mode == "revoke":
            if not self.binding_id or not self.binding_id.strip():
                raise ValueError("binding_id is required when mode='revoke'")
            self.binding_id = self.binding_id.strip()
        else:
            if not self.subject_id or not self.subject_id.strip():
                raise ValueError("subject_id is required when mode='bind'")
            if not self.policy_id or not self.policy_id.strip():
                raise ValueError("policy_id is required when mode='bind'")
            self.subject_id = self.subject_id.strip()
            self.policy_id = self.policy_id.strip()
        return self


def _to_statement_records(items: tuple[PolicyStatementArg, ...]) -> list[PolicyStatementRecord]:
    return [
        PolicyStatementRecord(
            statement_id="",
            policy_id="",
            effect=item.effect,
            action_pattern=item.action_pattern,
            resource_pattern=item.resource_pattern or "*",
            condition_json=dump_json(item.condition, sort_keys=True),
        )
        for item in items
    ]


def _serialize_statement(st: PolicyStatementRecord) -> JsonObject:
    return {
        "statement_id": st.statement_id,
        "effect": st.effect,
        "action_pattern": st.action_pattern,
        "resource_pattern": st.resource_pattern,
        "condition": parse_json_object(st.condition_json),
    }


async def _emit_policy(
    rt: _PolicyHandlerRuntime,
    *,
    actor_id: str,
    resource_ref: str,
    payload: JsonMapping,
) -> None:
    if rt.transport is None:
        return
    ev_id = rt.idg.new_id("ev")
    try:
        await rt.transport.publish(
            EventEnvelope(
                event_id=ev_id,
                topic="policy.updated",
                source="core.governance",
                actor_id=actor_id,
                resource_ref=resource_ref,
                dedupe_key=f"policy.updated:{ev_id}",
                occurred_at_ns=rt.clk.now_ns(),
                payload=dict(payload),
            )
        )
    except (SourdoughError, OSError, RuntimeError, ValueError) as exc:
        _log.warning("policy_event_publish_failed", resource=resource_ref, error=str(exc))


async def _policy_list(
    req: ActionCallRequest, args: PolicyListArgs, *, state: StateStore, clk: Clock
) -> JsonMapping:
    del req
    if args.mode == "get":
        with state.begin_read() as ro:
            pol = (
                ro.policies.get_policy(args.policy_id)
                if args.policy_id
                else (ro.policies.get_policy_by_name(args.name) if args.name else None)
            )
            if pol is None:
                raise NotFoundError(f"Policy '{args.policy_id or args.name or ''}' not found.")
            stmts = ro.policies.list_statements(pol.policy_id)
        return {
            "policy": {
                "policy_id": pol.policy_id,
                "name": pol.name,
                "description": pol.description,
                "version": pol.version,
                "statements": [_serialize_statement(s) for s in stmts],
            }
        }
    if args.mode == "bindings":
        now_ns = clk.now_ns()
        with state.begin_read() as ro:
            pol_map = {p.policy_id: p for p in ro.policies.list_policies()}
            stmt_map = {
                pid: [_serialize_statement(s) for s in ro.policies.list_statements(pid)]
                for pid in pol_map
            }
            subjects = (
                [args.subject_id]
                if args.subject_id
                else [f"agent:{a.agent_id}" for a in ro.agents.list()]
            )
            rows = [
                b
                for s in subjects
                for b in ro.policies.list_active_bindings(
                    s, now_ns=now_ns, binding_kind=args.binding_kind
                )
            ]
        return {
            "bindings": [
                {
                    "binding_id": b.binding_id,
                    "subject_id": b.subject_id,
                    "policy_id": b.policy_id,
                    "policy_name": pol_map[b.policy_id].name if b.policy_id in pol_map else "",
                    "binding_kind": b.binding_kind,
                    "resource_scope": b.resource_scope,
                    "granted_by": b.granted_by,
                    "reason": b.reason,
                    "expires_at_ns": b.expires_at_ns,
                    "statements": stmt_map.get(b.policy_id, []),
                }
                for b in rows
            ]
        }
    with state.begin_read() as ro:
        pols = ro.policies.list_policies()
        stmt_by_id = (
            {
                p.policy_id: [
                    _serialize_statement(s) for s in ro.policies.list_statements(p.policy_id)
                ]
                for p in pols
            }
            if args.include_statements
            else {}
        )
    page, nxt = paginate_items(pols, cursor=args.cursor, limit=args.limit)
    return {
        "policies": [
            {
                "policy_id": p.policy_id,
                "name": p.name,
                "description": p.description,
                "version": p.version,
                **(
                    {"statements": stmt_by_id.get(p.policy_id, [])}
                    if args.include_statements
                    else {}
                ),
            }
            for p in page
        ],
        "next_cursor": nxt,
    }


async def _policy_upsert(
    req: ActionCallRequest,
    args: PolicyUpsertArgs,
    *,
    rt: _PolicyHandlerRuntime,
) -> JsonMapping:
    stmts = _to_statement_records(args.statements)
    if req.dry_run:
        return {"dry_run": True, "name": args.name, "statement_count": len(stmts)}
    saved = rt.policies.upsert_policy(
        name=args.name,
        description=args.description,
        statements=stmts,
        actor_id=req.actor_id,
        expected_version=args.expected_version,
    )
    await _emit_policy(
        rt,
        actor_id=req.actor_id,
        resource_ref=f"policy:{saved.policy_id}",
        payload={"policy_id": saved.policy_id, "name": saved.name, "version": saved.version},
    )
    return {"policy_id": saved.policy_id, "name": saved.name, "version": saved.version}


async def _policy_binding(
    req: ActionCallRequest,
    args: PolicyBindingArgs,
    *,
    rt: _PolicyHandlerRuntime,
) -> JsonMapping:
    if args.mode == "revoke":
        if args.binding_id is None:
            raise ValidationFailedError("policy.binding mode='revoke' requires 'binding_id'.")
        if req.dry_run:
            return {"dry_run": True, "mode": "revoke", "binding_id": args.binding_id}
        revoked = rt.policies.revoke_binding(args.binding_id, actor_id=req.actor_id)
        await _emit_policy(
            rt,
            actor_id=req.actor_id,
            resource_ref=f"binding:{args.binding_id}",
            payload={"mode": "revoke", "binding_id": args.binding_id, "revoked": revoked},
        )
        return {"revoked": revoked, "binding_id": args.binding_id}
    if args.subject_id is None or args.policy_id is None:
        raise ValidationFailedError(
            "policy.binding mode='bind' requires 'subject_id' and 'policy_id'."
        )
    if req.dry_run:
        return {
            "dry_run": True,
            "mode": "bind",
            "subject_id": args.subject_id,
            "policy_id": args.policy_id,
        }
    rec = rt.policies.bind_policy(
        BindPolicyInput(
            subject_id=args.subject_id,
            policy_id=args.policy_id,
            binding_kind=args.binding_kind,
            actor_id=req.actor_id,
            resource_scope=args.resource_scope or "*",
            reason=args.reason,
            expires_at_ns=args.expires_at_ns,
        )
    )
    await _emit_policy(
        rt,
        actor_id=req.actor_id,
        resource_ref=f"binding:{rec.binding_id}",
        payload={
            "mode": "bind",
            "binding_id": rec.binding_id,
            "subject_id": rec.subject_id,
            "policy_id": rec.policy_id,
            "binding_kind": rec.binding_kind,
        },
    )
    return {
        "binding_id": rec.binding_id,
        "subject_id": rec.subject_id,
        "policy_id": rec.policy_id,
        "binding_kind": rec.binding_kind,
        "resource_scope": rec.resource_scope,
    }


def build_policy_actions(
    *,
    state: StateStore,
    policies: PolicyService,
    transport: EventTransport | None,
    clk: Clock,
    idg: IdGenerator,
) -> list[ActionSpec]:
    """Build policy.list, policy.upsert, and policy.binding action specs."""
    rt = _PolicyHandlerRuntime(policies=policies, transport=transport, clk=clk, idg=idg)
    return [
        typed_action(
            PolicyListArgs,
            functools.partial(_policy_list, state=state, clk=clk),
            descriptor=ActionDescriptor(
                name="policy.list",
                namespace="policy",
                summary="List policies, inspect statements (mode='get'), or active bindings.",
                input_schema={},
            ),
        ),
        typed_action(
            PolicyUpsertArgs,
            functools.partial(_policy_upsert, rt=rt),
            descriptor=ActionDescriptor(
                name="policy.upsert",
                namespace="policy",
                summary="Create or CAS-update a policy with non-escalating delegation check.",
                input_schema={},
                mutating=True,
                supports_dry_run=True,
            ),
        ),
        typed_action(
            PolicyBindingArgs,
            functools.partial(_policy_binding, rt=rt),
            descriptor=ActionDescriptor(
                name="policy.binding",
                namespace="policy",
                summary="Bind or revoke a grant/boundary policy on a principal.",
                input_schema={},
                mutating=True,
                supports_dry_run=True,
            ),
        ),
    ]
