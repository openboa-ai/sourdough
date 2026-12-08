"""Pure 5-step Dynamic Policy Evaluator & Partial Action Evaluator (<= 80 LOC core, REQ-AUTH)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from sourdough.company.access.matcher import (
    action_matches,
    condition_matches,
    parse_condition_json,
    resource_matches,
)
from sourdough.foundation.contracts.state_models import PolicyBindingRecord, PolicyStatementRecord


@dataclass(frozen=True, slots=True)
class AccessRequest:
    """Single authorization query evaluated purely without I/O or wall clocks."""

    subject_id: str
    action: str
    resource: str = "*"
    context: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ActionCandidate:
    """Discovery candidate with optional known resource & ABAC context for partial evaluation."""

    action: str
    resource: str | None = None
    context: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ResolvedBinding:
    """Active PolicyBinding paired with its policy's normalized PolicyStatements."""

    binding: PolicyBindingRecord
    statements: tuple[PolicyStatementRecord, ...]


@dataclass(frozen=True, slots=True)
class AccessDecision:
    """Deterministic result of evaluate_access()."""

    allowed: bool
    reason_code: str


def _stmt_matches(
    binding: PolicyBindingRecord,
    stmt: PolicyStatementRecord,
    req: AccessRequest,
) -> bool:
    return (
        action_matches(stmt.action_pattern, req.action)
        and resource_matches(binding.resource_scope, req.resource)
        and resource_matches(stmt.resource_pattern, req.resource)
        and condition_matches(parse_condition_json(stmt.condition_json), req.context)
    )


def _has_match(
    bindings: Sequence[ResolvedBinding],
    req: AccessRequest,
    *,
    effect: str,
    kind: str | None = None,
) -> bool:
    for rb in bindings:
        if kind is not None and rb.binding.binding_kind != kind:
            continue
        if any(
            stmt.effect == effect and _stmt_matches(rb.binding, stmt, req) for stmt in rb.statements
        ):
            return True
    return False


def _boundaries_allow(bindings: Sequence[ResolvedBinding], req: AccessRequest) -> bool:
    """Return True iff every active boundary binding allows req."""
    for rb in bindings:
        if rb.binding.binding_kind != "boundary":
            continue
        if not any(
            s.effect == "allow" and _stmt_matches(rb.binding, s, req) for s in rb.statements
        ):
            return False
    return True


def evaluate_access(
    req: AccessRequest,
    bindings: Sequence[ResolvedBinding],
    *,
    company_denied_actions: Sequence[str] = (),
    allow_live_connectors: bool = False,
    now_ns: int,
) -> AccessDecision:
    """Pure 5-step authorization evaluator (REQ-AUTH-01..03, REQ-CON-03): zero I/O, zero clock."""
    active = [
        rb
        for rb in bindings
        if rb.binding.revoked_at_ns is None
        and (rb.binding.expires_at_ns is None or rb.binding.expires_at_ns > now_ns)
    ]
    if any(action_matches(pat, req.action) for pat in company_denied_actions):
        return AccessDecision(allowed=False, reason_code="company_guardrail_deny")
    if (
        not allow_live_connectors
        and req.action.startswith("connector.")
        and req.action != "connector.list"
        and req.context.get("env") == "live"
    ):
        return AccessDecision(allowed=False, reason_code="company_guardrail_live_denied")
    if _has_match(active, req, effect="deny"):
        return AccessDecision(allowed=False, reason_code="explicit_deny")
    if not _boundaries_allow(active, req):
        return AccessDecision(allowed=False, reason_code="boundary_not_allowed")
    if _has_match(active, req, effect="allow", kind="grant"):
        return AccessDecision(allowed=True, reason_code="grant_allowed")
    return AccessDecision(allowed=False, reason_code="default_deny")


def _condition_possibly_matches(condition: Mapping[str, Any], context: Mapping[str, Any]) -> bool:
    """Evaluate all known context keys in condition_json; unknown keys remain satisfiable."""
    if not condition:
        return True
    if "__invalid__" in condition:
        return False
    for key, rule in condition.items():
        if key in context and not condition_matches({key: rule}, context):
            return False
    return True


def _condition_definitely_matches(condition: Mapping[str, Any], context: Mapping[str, Any]) -> bool:
    """Return True iff condition is unconditionally satisfied by the known candidate context."""
    if not condition:
        return True
    if "__invalid__" in condition:
        return False
    return all(key in context for key in condition) and condition_matches(condition, context)


def _deny_definitely_matches(
    binding: PolicyBindingRecord, stmt: PolicyStatementRecord, cand: ActionCandidate
) -> bool:
    if stmt.effect != "deny" or not action_matches(stmt.action_pattern, cand.action):
        return False
    if cand.resource is None:
        if binding.resource_scope != "*" or stmt.resource_pattern != "*":
            return False
    elif not (
        resource_matches(binding.resource_scope, cand.resource)
        and resource_matches(stmt.resource_pattern, cand.resource)
    ):
        return False
    return _condition_definitely_matches(parse_condition_json(stmt.condition_json), cand.context)


def _allow_possibly_matches(
    binding: PolicyBindingRecord, stmt: PolicyStatementRecord, cand: ActionCandidate
) -> bool:
    if stmt.effect != "allow" or not action_matches(stmt.action_pattern, cand.action):
        return False
    if cand.resource is not None and not (
        resource_matches(binding.resource_scope, cand.resource)
        and resource_matches(stmt.resource_pattern, cand.resource)
    ):
        return False
    return _condition_possibly_matches(parse_condition_json(stmt.condition_json), cand.context)


def can_action_possibly_be_allowed(
    action: str | ActionCandidate,
    bindings: Sequence[ResolvedBinding],
    *,
    company_denied_actions: Sequence[str] = (),
    allow_live_connectors: bool = False,
    now_ns: int,
) -> bool:
    """Resource- and context-aware partial evaluator for discovery across all surfaces."""
    cand = action if isinstance(action, ActionCandidate) else ActionCandidate(action=action)
    if any(action_matches(pat, cand.action) for pat in company_denied_actions):
        return False
    if (
        not allow_live_connectors
        and cand.action.startswith("connector.")
        and cand.action != "connector.list"
        and cand.context.get("env") == "live"
    ):
        return False
    active = [
        rb
        for rb in bindings
        if rb.binding.revoked_at_ns is None
        and (rb.binding.expires_at_ns is None or rb.binding.expires_at_ns > now_ns)
    ]
    if any(
        _deny_definitely_matches(rb.binding, stmt, cand) for rb in active for stmt in rb.statements
    ):
        return False
    for rb in active:
        if rb.binding.binding_kind == "boundary" and not any(
            _allow_possibly_matches(rb.binding, stmt, cand) for stmt in rb.statements
        ):
            return False
    return any(
        rb.binding.binding_kind == "grant"
        and any(_allow_possibly_matches(rb.binding, stmt, cand) for stmt in rb.statements)
        for rb in active
    )
