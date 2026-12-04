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
class ResolvedBinding:
    """Active PolicyBinding paired with its policy's normalized PolicyStatements."""

    binding: PolicyBindingRecord
    statements: tuple[PolicyStatementRecord, ...]


@dataclass(frozen=True, slots=True)
class AccessDecision:
    """Deterministic result of evaluate_access()."""

    allowed: bool
    reason_code: str
    matched_binding_id: str | None = None
    matched_statement_id: str | None = None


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


def _first_match(
    bindings: Sequence[ResolvedBinding],
    req: AccessRequest,
    *,
    effect: str,
    kind: str | None = None,
) -> tuple[str, str] | None:
    for rb in bindings:
        if kind is not None and rb.binding.binding_kind != kind:
            continue
        for stmt in rb.statements:
            if stmt.effect == effect and _stmt_matches(rb.binding, stmt, req):
                return rb.binding.binding_id, stmt.statement_id
    return None


def _boundaries_allow(bindings: Sequence[ResolvedBinding], req: AccessRequest) -> str | None:
    """Return failing boundary_id if any active boundary fails to allow req, else None."""
    for rb in bindings:
        if rb.binding.binding_kind != "boundary":
            continue
        if not any(
            s.effect == "allow" and _stmt_matches(rb.binding, s, req) for s in rb.statements
        ):
            return rb.binding.binding_id
    return None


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
    deny_hit = _first_match(active, req, effect="deny")
    if deny_hit is not None:
        return AccessDecision(False, "explicit_deny", deny_hit[0], deny_hit[1])
    failed_boundary = _boundaries_allow(active, req)
    if failed_boundary is not None:
        return AccessDecision(False, "boundary_not_allowed", failed_boundary)
    grant_hit = _first_match(active, req, effect="allow", kind="grant")
    if grant_hit is not None:
        return AccessDecision(True, "grant_allowed", grant_hit[0], grant_hit[1])
    return AccessDecision(allowed=False, reason_code="default_deny")


def can_action_possibly_be_allowed(
    action: str,
    bindings: Sequence[ResolvedBinding],
    *,
    company_denied_actions: Sequence[str] = (),
    now_ns: int,
) -> bool:
    """Partial evaluator for GET /v1/actions discovery (REQ-AUTH-05)."""
    if any(action_matches(pat, action) for pat in company_denied_actions):
        return False
    active = [
        rb
        for rb in bindings
        if rb.binding.revoked_at_ns is None
        and (rb.binding.expires_at_ns is None or rb.binding.expires_at_ns > now_ns)
    ]
    # Unconditional wildcard-resource explicit deny removes action completely from discovery.
    for rb in active:
        for s in rb.statements:
            if (
                s.effect == "deny"
                and action_matches(s.action_pattern, action)
                and rb.binding.resource_scope == "*"
                and s.resource_pattern == "*"
                and not parse_condition_json(s.condition_json)
            ):
                return False
    for rb in active:
        if rb.binding.binding_kind == "boundary" and not any(
            s.effect == "allow" and action_matches(s.action_pattern, action) for s in rb.statements
        ):
            return False
    return any(
        rb.binding.binding_kind == "grant"
        and any(
            s.effect == "allow" and action_matches(s.action_pattern, action) for s in rb.statements
        )
        for rb in active
    )
