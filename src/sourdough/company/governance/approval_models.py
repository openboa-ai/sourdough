"""Pure DTOs, hashing, serialization & approver authority checks for ApprovalService."""

from __future__ import annotations

import hashlib
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import TypedDict

from sourdough.company.governance.audit import AuditService
from sourdough.company.governance.policy_service import PolicyService
from sourdough.foundation.config import ConfigManager
from sourdough.foundation.config_patch import canonical_json_bytes
from sourdough.foundation.contracts.events import EventTransport
from sourdough.foundation.contracts.state_models import ApprovalRequestRecord
from sourdough.foundation.contracts.types import Clock, IdGenerator, normalize_agent_id
from sourdough.foundation.errors import PolicyDeniedError
from sourdough.foundation.json_codec import (
    JsonMapping,
    JsonObject,
    dump_json,
    parse_json_object,
)
from sourdough.foundation.scrubbing import contains_raw_secret, contains_redacted_sentinel

DEFAULT_APPROVAL_TTL_NS = 24 * 3600 * 1_000_000_000
LOCAL_CORE_APPROVAL_ACTIONS: frozenset[str] = frozenset(
    {
        "config.stage_patch",
        "agent.hire",
        "agent.update",
        "policy.upsert",
        "policy.binding",
    }
)

LocalActionExecutor = Callable[
    [str, JsonMapping, str, str],
    Awaitable[JsonMapping],
]


class SerializedApprovalRecord(TypedDict):
    """Canonical serialized approval_requests payload matching ApprovalItemDto."""

    approval_id: str
    requester_id: str
    action: str
    resource: str
    args_redacted: JsonObject
    args_hash: str
    preview: JsonObject
    work_id: str | None
    required_approver: str
    status: str
    decided_by: str | None
    decision_note: str
    expires_at_ns: int | None
    consumed_at_ns: int | None
    executed_at_ns: int | None
    created_at_ns: int
    has_local_payload: bool


def compute_args_hash(action: str, resource: str, args: JsonMapping) -> str:
    """Compute deterministic SHA-256 over canonical (action, resource, args)."""
    payload = {"action": action, "resource": resource, "args": dict(args)}
    return hashlib.sha256(canonical_json_bytes(payload)).hexdigest()


def is_local_core_approval_action(action: str) -> bool:
    """Return True iff action is a secret-free local Core action executed on approval."""
    if action.startswith("connector."):
        return False
    return action in LOCAL_CORE_APPROVAL_ACTIONS


def serialize_approval_record(rec: ApprovalRequestRecord) -> SerializedApprovalRecord:
    """Serialize ApprovalRequestRecord for action responses and :8080 Admin API."""
    return {
        "approval_id": rec.approval_id,
        "requester_id": rec.requester_id,
        "action": rec.action,
        "resource": rec.resource,
        "args_redacted": parse_json_object(rec.args_redacted_json),
        "args_hash": rec.args_hash,
        "preview": parse_json_object(rec.preview_json),
        "work_id": rec.work_id,
        "required_approver": rec.required_approver,
        "status": rec.status,
        "decided_by": rec.decided_by,
        "decision_note": rec.decision_note,
        "expires_at_ns": rec.expires_at_ns,
        "consumed_at_ns": rec.consumed_at_ns,
        "executed_at_ns": rec.executed_at_ns,
        "created_at_ns": rec.created_at_ns,
        "has_local_payload": rec.payload_json is not None,
    }


@dataclass(frozen=True, slots=True)
class ApprovalRequestInput:
    """Validated parameters for creating or deduplicating an approval request."""

    requester_id: str
    action: str
    resource: str
    args: JsonMapping
    preview: JsonMapping | None = None
    work_id: str | None = None
    required_approver: str = "board"
    ttl_ns: int | None = DEFAULT_APPROVAL_TTL_NS


@dataclass(frozen=True, slots=True)
class ApprovalDecisionResult:
    """Outcome of decide_approval covering reject, external approve & atomic local execution."""

    record: ApprovalRequestRecord
    execution_result: JsonMapping | None = None
    execution_error: str | None = None


@dataclass(frozen=True, slots=True)
class ApprovalServiceHooks:
    """Optional collaborators wired into ApprovalService."""

    config_mgr: ConfigManager | None = None
    transport: EventTransport | None = None
    audit: AuditService | None = None
    local_executor: LocalActionExecutor | None = None
    autonomous_effect_policy_gate: Callable[..., None] | None = None
    resolve_connector_action_context: (
        Callable[[str, JsonMapping | None], JsonMapping | None] | None
    ) = None
    clock: Clock | None = None
    ids: IdGenerator | None = None


def fallback_connector_effect_class(call_policy_json: str, action_name: str) -> str:
    """Resolve effect_class from persisted call_policy_json when connector resolver is absent."""
    policy_obj = parse_json_object(call_policy_json)
    action_policies = policy_obj.get("action_policies")
    override = action_policies.get(action_name) if isinstance(action_policies, Mapping) else None
    if isinstance(override, Mapping):
        eff = override.get("effect_class")
        if isinstance(eff, str):
            return eff
        if override.get("read_only") is True and override.get("outbox_required") is not True:
            return "read"
    return "external_commit"


def agent_target_from_principal(principal: str) -> tuple[str, ...]:
    if principal.startswith("agent:"):
        clean = normalize_agent_id(principal)
        return (clean,) if clean else ()
    return ()


def is_same_principal(actor_id: str, requester_id: str) -> bool:
    a = actor_id.strip()
    b = requester_id.strip()
    if not a or not b:
        return False
    if a == b:
        return True
    na = normalize_agent_id(a)
    nb = normalize_agent_id(b)
    return bool(na) and na == nb


def check_approver_authority(
    policies: PolicyService,
    req: ApprovalRequestRecord,
    *,
    actor_id: str,
    extra_context: JsonMapping | None = None,
) -> None:
    """Verify non-self-approval, required_approver match & non-Board effective authority."""
    if is_same_principal(actor_id, req.requester_id):
        raise PolicyDeniedError(
            f"Self-approval is prohibited: requester '{req.requester_id}' cannot decide "
            f"approval '{req.approval_id}'.",
            hint="Request an authorized supervisor or Board operator to decide this approval.",
        )
    if policies.is_board_actor(actor_id):
        return
    required = (req.required_approver or "board").strip()
    if required == "board":
        raise PolicyDeniedError(
            f"Approval '{req.approval_id}' requires Board authority.",
            hint="Ask a Board operator to decide this approval request.",
        )
    if required not in {"", "*"} and not is_same_principal(actor_id, required):
        raise PolicyDeniedError(
            f"Approval '{req.approval_id}' requires '{required}' or Board authority.",
            hint=f"Ask '{required}' or a Board operator to decide this approval.",
        )
    auth_ctx: JsonObject = parse_json_object(req.args_redacted_json)
    if extra_context:
        auth_ctx.update(extra_context)
    decision = policies.authorize(
        actor_id=actor_id,
        action=req.action,
        resource=req.resource,
        context=auth_ctx,
        record_audit=False,
    )
    if not decision.allowed:
        raise PolicyDeniedError(
            f"Approver '{actor_id}' lacks effective policy authority for "
            f"'{req.action}' on '{req.resource}' ({decision.reason_code}).",
            hint="Non-Board approvers must hold unconditional allow authority for the action.",
        )


def build_local_payload_json(action: str, args: JsonMapping) -> str | None:
    if not is_local_core_approval_action(action):
        return None
    serialized = dump_json(
        {"action": action, "args": dict(args)}, sort_keys=True, ensure_ascii=False
    )
    if contains_raw_secret(serialized) or contains_redacted_sentinel(args):
        return None
    return serialized


__all__ = [
    "DEFAULT_APPROVAL_TTL_NS",
    "LOCAL_CORE_APPROVAL_ACTIONS",
    "ApprovalDecisionResult",
    "ApprovalRequestInput",
    "ApprovalServiceHooks",
    "LocalActionExecutor",
    "SerializedApprovalRecord",
    "agent_target_from_principal",
    "build_local_payload_json",
    "check_approver_authority",
    "compute_args_hash",
    "is_local_core_approval_action",
    "is_same_principal",
    "serialize_approval_record",
]
