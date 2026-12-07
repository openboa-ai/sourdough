"""Pure non-escalating delegation & Permissions Boundary subset verification (REQ-AUTH-04)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Literal

from sourdough.company.access.evaluator import ResolvedBinding
from sourdough.company.access.matcher import action_matches, parse_condition_json
from sourdough.foundation.contracts.state_models import PolicyStatementRecord
from sourdough.foundation.errors import PolicyDeniedError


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
                f"Cannot delegate company-denied action '{stmt.action_pattern}' (REQ-AUTH-04)."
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
