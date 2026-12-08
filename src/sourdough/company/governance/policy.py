"""Pure Dynamic Policy Engine: pattern matching, 5-step evaluator, partial eval & delegation."""

from __future__ import annotations

import fnmatch
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from sourdough.foundation.contracts.state_models import PolicyBindingRecord, PolicyStatementRecord
from sourdough.foundation.errors import PolicyDeniedError, ValidationFailedError

_RESOURCE_SCOPE_RE = re.compile(r"^[a-z][a-z0-9_-]*:[a-zA-Z0-9_*:.-]+$")


def validate_resource_scope(scope: str) -> str:
    """Validate Core OS policy resource_scope fail-closed (rejects Git paths & malformed scopes)."""
    cleaned = scope.strip()
    if cleaned == "*":
        return "*"
    if not _RESOURCE_SCOPE_RE.match(cleaned):
        raise ValidationFailedError(
            f"Invalid policy resource_scope '{scope}'.",
            hint=(
                "Omit resource_scope or use '*' for general employees, or use a typed Core OS "
                "resource pattern like 'channel:<id>', 'work:<id>', or 'connector:<name>' "
                "(Git repository paths are NOT valid policy resource scopes)."
            ),
        )
    return cleaned


def action_matches(pattern: str, action: str) -> bool:
    """Match dot-delimited action names supporting '*', 'prefix.*', and 'prefix.>'."""
    if pattern in {"*", ">"}:
        return True
    if pattern.endswith((".>", ".*")):
        prefix = pattern[:-2]
        return action.startswith(f"{prefix}.")
    return fnmatch.fnmatchcase(action, pattern)


def resource_matches(pattern: str, resource: str) -> bool:
    """Match a resource identifier (e.g. 'channel:alpha', 'connector:billing') against a pattern."""
    if pattern in {"*", ""}:
        return True
    return fnmatch.fnmatchcase(resource, pattern)


def parse_condition_json(raw: str) -> dict[str, Any]:
    """Parse condition_json safely; invalid JSON fails closed via an unsatisfiable marker."""
    if not raw or raw.strip() == "{}":
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {"__invalid__": True}
    return parsed if isinstance(parsed, dict) else {"__invalid__": True}


def _is_number(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool)


def _match_numeric(op: str, expected: Any, actual: Any) -> bool:
    if not (_is_number(actual) and _is_number(expected)):
        return False
    if op == "lte":
        return bool(actual <= expected)
    if op == "lt":
        return bool(actual < expected)
    if op == "gte":
        return bool(actual >= expected)
    if op == "gt":
        return bool(actual > expected)
    return False


def _match_operator(op: str, expected: Any, actual: Any) -> bool:
    if op == "eq":
        return bool(actual == expected)
    if op == "neq":
        return bool(actual != expected)
    if op == "in":
        return isinstance(expected, list) and actual in expected
    if op == "not_in":
        return isinstance(expected, list) and actual not in expected
    if op == "prefix":
        return isinstance(actual, str) and isinstance(expected, str) and actual.startswith(expected)
    return _match_numeric(op, expected, actual)


def condition_matches(condition: Mapping[str, Any], context: Mapping[str, Any]) -> bool:
    """Evaluate deterministic ABAC predicates against request context (fail-closed)."""
    if not condition:
        return True
    if "__invalid__" in condition:
        return False
    for key, rule in condition.items():
        if key not in context:
            return False
        actual = context[key]
        if isinstance(rule, Mapping):
            if not rule:
                return False
            for op, expected in rule.items():
                if not _match_operator(str(op), expected, actual):
                    return False
        elif actual != rule:
            return False
    return True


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
    """Pure 5-step authorization evaluator: zero I/O, zero wall clock, zero role inspection."""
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


def is_action_pattern_subset(child: str, parent: str) -> bool:
    """Return True iff every concrete action matched by child is also matched by parent."""
    if parent in {"*", ">"}:
        return True
    if child in {"*", ">"}:
        return False
    if parent.endswith((".>", ".*")):
        p_prefix = parent[:-2] + "."
        if child.endswith((".>", ".*")):
            c_prefix = child[:-2] + "."
            return c_prefix.startswith(p_prefix)
        return child.startswith(p_prefix)
    if child.endswith((".>", ".*")) or "*" in child or "?" in child:
        return child == parent
    return action_matches(parent, child)


def is_resource_pattern_subset(child: str, parent: str) -> bool:
    """Return True iff every resource matched by child is also matched by parent (fail-closed)."""
    if parent in {"*", ""}:
        return True
    if child in {"*", ""}:
        return False
    if parent.endswith("*"):
        p_prefix = parent[:-1]
        c_core = child[:-1] if child.endswith("*") else child
        return c_core.startswith(p_prefix)
    if "*" in child or "?" in child:
        return child == parent
    return child == parent


def _normalize_rule(rule: Any) -> dict[str, Any]:
    return dict(rule) if isinstance(rule, Mapping) else {"eq": rule}


def _negation_op_subset(child_rules: Mapping[str, Any], p_op: str, p_val: Any) -> bool:
    if p_op == "neq":
        return (
            child_rules.get("neq") == p_val
            or ("eq" in child_rules and bool(child_rules["eq"] != p_val))
            or (isinstance(child_rules.get("not_in"), list) and p_val in child_rules["not_in"])
        )
    if p_op == "not_in" and isinstance(p_val, list):
        c_not_in = child_rules.get("not_in")
        return (isinstance(c_not_in, list) and all(item in c_not_in for item in p_val)) or (
            "eq" in child_rules and child_rules["eq"] not in p_val
        )
    return False


def _numeric_op_subset(child_rules: Mapping[str, Any], p_op: str, p_val: int | float) -> bool:
    c_eq = child_rules.get("eq")
    if isinstance(c_eq, (int, float)) and not isinstance(c_eq, bool):
        if p_op == "lte":
            return c_eq <= p_val
        if p_op == "lt":
            return c_eq < p_val
        if p_op == "gte":
            return c_eq >= p_val
        return c_eq > p_val
    c_lte, c_lt = child_rules.get("lte"), child_rules.get("lt")
    c_gte, c_gt = child_rules.get("gte"), child_rules.get("gt")
    if p_op == "lte":
        return (isinstance(c_lte, (int, float)) and c_lte <= p_val) or (
            isinstance(c_lt, (int, float)) and c_lt <= p_val
        )
    if p_op == "lt":
        return (isinstance(c_lt, (int, float)) and c_lt <= p_val) or (
            isinstance(c_lte, (int, float)) and c_lte < p_val
        )
    if p_op == "gte":
        return (isinstance(c_gte, (int, float)) and c_gte >= p_val) or (
            isinstance(c_gt, (int, float)) and c_gt >= p_val
        )
    return (isinstance(c_gt, (int, float)) and c_gt >= p_val) or (
        isinstance(c_gte, (int, float)) and c_gte > p_val
    )


def _op_is_subset(child_rules: Mapping[str, Any], p_op: str, p_val: Any) -> bool:
    if p_op == "eq":
        return child_rules.get("eq") == p_val or child_rules.get("in") == [p_val]
    if p_op == "in" and isinstance(p_val, list):
        c_in = child_rules.get("in")
        return ("eq" in child_rules and child_rules["eq"] in p_val) or (
            isinstance(c_in, list) and all(item in p_val for item in c_in)
        )
    if p_op == "prefix" and isinstance(p_val, str):
        return any(
            isinstance(child_rules.get(k), str) and str(child_rules[k]).startswith(p_val)
            for k in ("prefix", "eq")
        )
    if p_op in {"lte", "lt", "gte", "gt"} and isinstance(p_val, (int, float)):
        return _numeric_op_subset(child_rules, p_op, p_val)
    return _negation_op_subset(child_rules, p_op, p_val)


def is_condition_subset(child_cond: Mapping[str, Any], parent_cond: Mapping[str, Any]) -> bool:
    """Return True iff every context satisfying child_cond MUST satisfy parent_cond."""
    if "__invalid__" in child_cond or "__invalid__" in parent_cond:
        return False
    if not parent_cond:
        return True
    for key, p_raw in parent_cond.items():
        if key not in child_cond:
            return False
        c_rules = _normalize_rule(child_cond[key])
        p_rules = _normalize_rule(p_raw)
        for p_op, p_val in p_rules.items():
            if not _op_is_subset(c_rules, str(p_op), p_val):
                return False
    return True


def _effective_resource(scope: str, pattern: str) -> str:
    if scope in {"*", ""}:
        return pattern or "*"
    if pattern in {"*", ""}:
        return scope
    if is_resource_pattern_subset(scope, pattern):
        return scope
    if is_resource_pattern_subset(pattern, scope):
        return pattern
    return "__disjoint__"


def _statement_covered_by_binding(
    *,
    child_action: str,
    child_resource: str,
    child_cond: Mapping[str, Any],
    rb: ResolvedBinding,
) -> bool:
    for p_stmt in rb.statements:
        if p_stmt.effect != "allow":
            continue
        p_res = _effective_resource(rb.binding.resource_scope, p_stmt.resource_pattern)
        if p_res == "__disjoint__":
            continue
        p_cond = parse_condition_json(p_stmt.condition_json)
        if (
            is_action_pattern_subset(child_action, p_stmt.action_pattern)
            and is_resource_pattern_subset(child_resource, p_res)
            and is_condition_subset(child_cond, p_cond)
        ):
            return True
    return False


def _is_denied_on_delegator(
    active: Sequence[ResolvedBinding], action_pattern: str, child_resource: str
) -> bool:
    for rb in active:
        for d_stmt in rb.statements:
            if (
                d_stmt.effect == "deny"
                and is_action_pattern_subset(action_pattern, d_stmt.action_pattern)
                and not parse_condition_json(d_stmt.condition_json)
                and is_resource_pattern_subset(
                    child_resource,
                    _effective_resource(rb.binding.resource_scope, d_stmt.resource_pattern),
                )
            ):
                return True
    return False


def verify_non_escalating_delegation(
    *,
    delegator_bindings: Sequence[ResolvedBinding],
    candidate_statements: Sequence[PolicyStatementRecord],
    candidate_resource_scope: str,
    company_denied_actions: Sequence[str] = (),
    now_ns: int,
    target_binding_kind: Literal["grant", "boundary"] = "grant",
) -> None:
    """Fail closed if any candidate allow statement exceeds delegator authority or boundary."""
    active = [
        rb
        for rb in delegator_bindings
        if rb.binding.revoked_at_ns is None
        and (rb.binding.expires_at_ns is None or rb.binding.expires_at_ns > now_ns)
    ]
    grants = [rb for rb in active if rb.binding.binding_kind == "grant"]
    boundaries = [rb for rb in active if rb.binding.binding_kind == "boundary"]
    require_grant_coverage = target_binding_kind != "boundary" or not boundaries

    for stmt in candidate_statements:
        if stmt.effect != "allow":
            continue
        c_res = _effective_resource(candidate_resource_scope, stmt.resource_pattern)
        if c_res == "__disjoint__":
            continue
        c_cond = parse_condition_json(stmt.condition_json)
        if any(is_action_pattern_subset(stmt.action_pattern, d) for d in company_denied_actions):
            raise PolicyDeniedError(
                f"Cannot delegate company-denied action '{stmt.action_pattern}'."
            )
        if _is_denied_on_delegator(active, stmt.action_pattern, c_res):
            raise PolicyDeniedError(
                f"Cannot delegate action '{stmt.action_pattern}' denied on delegator."
            )
        for b_rb in boundaries:
            if not _statement_covered_by_binding(
                child_action=stmt.action_pattern,
                child_resource=c_res,
                child_cond=c_cond,
                rb=b_rb,
            ):
                raise PolicyDeniedError(
                    f"Delegated statement '{stmt.action_pattern}' exceeds delegator boundary."
                )
        if require_grant_coverage and not any(
            _statement_covered_by_binding(
                child_action=stmt.action_pattern,
                child_resource=c_res,
                child_cond=c_cond,
                rb=g_rb,
            )
            for g_rb in grants
        ):
            raise PolicyDeniedError(
                f"Delegated statement '{stmt.action_pattern}' exceeds delegator effective grants."
            )
