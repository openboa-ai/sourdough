"""3 workflow-consolidated policy.* Core actions (list/get/bindings, upsert, binding)."""

from __future__ import annotations

import contextlib
import functools
import json
from collections.abc import Mapping
from typing import Any, Literal

from sourdough.company.access import BindPolicyInput, PolicyService
from sourdough.company.handlers.common import (
    ActionSpec,
    optional_int,
    optional_str,
    paginate_items,
    require_str,
)
from sourdough.foundation.contracts.events import EventEnvelope, EventTransport
from sourdough.foundation.contracts.proxy import ActionCallRequest, ActionDescriptor
from sourdough.foundation.contracts.state import StateStore
from sourdough.foundation.contracts.state_models import BindingKind, PolicyStatementRecord
from sourdough.foundation.contracts.types import Clock, IdGenerator
from sourdough.foundation.errors import NotFoundError, ValidationFailedError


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


def _serialize_statement(st: PolicyStatementRecord) -> dict[str, Any]:
    return {
        "statement_id": st.statement_id,
        "effect": st.effect,
        "action_pattern": st.action_pattern,
        "resource_pattern": st.resource_pattern,
        "condition": json.loads(st.condition_json or "{}"),
    }


async def _emit_policy(
    transport: EventTransport | None,
    *,
    actor_id: str,
    resource_ref: str,
    payload: Mapping[str, Any],
    clk: Clock,
    idg: IdGenerator,
) -> None:
    if transport is None:
        return
    ev_id = idg.new_id("ev")
    with contextlib.suppress(Exception):
        await transport.publish(
            EventEnvelope(
                event_id=ev_id,
                topic="policy.updated",
                source="core.governance",
                actor_id=actor_id,
                resource_ref=resource_ref,
                dedupe_key=f"policy.updated:{ev_id}",
                occurred_at_ns=clk.now_ns(),
                payload=dict(payload),
            )
        )


async def _policy_list(
    req: ActionCallRequest, *, state: StateStore, clk: Clock
) -> Mapping[str, Any]:
    mode = optional_str(req.args, "mode") or "list"
    if mode == "get":
        pid = optional_str(req.args, "policy_id")
        name = optional_str(req.args, "name")
        with state.begin_read() as ro:
            pol = (
                ro.policies.get_policy(pid)
                if pid
                else (ro.policies.get_policy_by_name(name) if name else None)
            )
            if pol is None:
                raise NotFoundError(f"Policy '{pid or name or ''}' not found.")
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
    if mode == "bindings":
        subj = optional_str(req.args, "subject_id")
        raw_kind = optional_str(req.args, "binding_kind")
        if raw_kind is not None and raw_kind not in {"grant", "boundary"}:
            raise ValidationFailedError("binding_kind must be 'grant' or 'boundary'.")
        kind: BindingKind | None = raw_kind  # type: ignore[assignment]
        now_ns = clk.now_ns()
        with state.begin_read() as ro:
            pol_map = {p.policy_id: p for p in ro.policies.list_policies()}
            stmt_map = {
                pid: [_serialize_statement(s) for s in ro.policies.list_statements(pid)]
                for pid in pol_map
            }
            subjects = [subj] if subj else [f"agent:{a.agent_id}" for a in ro.agents.list()]
            rows = [
                b
                for s in subjects
                for b in ro.policies.list_active_bindings(s, now_ns=now_ns, binding_kind=kind)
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
    include_stmts = bool(req.args.get("include_statements", False))
    with state.begin_read() as ro:
        pols = ro.policies.list_policies()
        stmt_by_id = (
            {
                p.policy_id: [
                    _serialize_statement(s) for s in ro.policies.list_statements(p.policy_id)
                ]
                for p in pols
            }
            if include_stmts
            else {}
        )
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
                **({"statements": stmt_by_id.get(p.policy_id, [])} if include_stmts else {}),
            }
            for p in page
        ],
        "next_cursor": nxt,
    }


async def _policy_upsert(
    req: ActionCallRequest,
    *,
    policies: PolicyService,
    transport: EventTransport | None,
    clk: Clock,
    idg: IdGenerator,
) -> Mapping[str, Any]:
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
    await _emit_policy(
        transport,
        actor_id=req.actor_id,
        resource_ref=f"policy:{saved.policy_id}",
        payload={"policy_id": saved.policy_id, "name": saved.name, "version": saved.version},
        clk=clk,
        idg=idg,
    )
    return {"policy_id": saved.policy_id, "name": saved.name, "version": saved.version}


async def _policy_binding(
    req: ActionCallRequest,
    *,
    policies: PolicyService,
    transport: EventTransport | None,
    clk: Clock,
    idg: IdGenerator,
) -> Mapping[str, Any]:
    mode = require_str(req.args, "mode")
    if mode == "revoke":
        bid = require_str(req.args, "binding_id")
        if req.dry_run:
            return {"dry_run": True, "mode": "revoke", "binding_id": bid}
        revoked = policies.revoke_binding(bid, actor_id=req.actor_id)
        await _emit_policy(
            transport,
            actor_id=req.actor_id,
            resource_ref=f"binding:{bid}",
            payload={"mode": "revoke", "binding_id": bid, "revoked": revoked},
            clk=clk,
            idg=idg,
        )
        return {"revoked": revoked, "binding_id": bid}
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
    await _emit_policy(
        transport,
        actor_id=req.actor_id,
        resource_ref=f"binding:{rec.binding_id}",
        payload={
            "mode": "bind",
            "binding_id": rec.binding_id,
            "subject_id": rec.subject_id,
            "policy_id": rec.policy_id,
            "binding_kind": rec.binding_kind,
        },
        clk=clk,
        idg=idg,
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
    return [
        ActionSpec(
            descriptor=ActionDescriptor(
                name="policy.list",
                namespace="policy",
                summary="List policies, inspect statements (mode='get'), or active bindings.",
                input_schema={"type": "object"},
            ),
            handler=functools.partial(_policy_list, state=state, clk=clk),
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
            handler=functools.partial(
                _policy_upsert, policies=policies, transport=transport, clk=clk, idg=idg
            ),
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
            handler=functools.partial(
                _policy_binding, policies=policies, transport=transport, clk=clk, idg=idg
            ),
        ),
    ]
