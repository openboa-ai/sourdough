"""Pure Dynamic Policy Engine: pattern matching, 6-step lattice, partial eval & delegation."""

from __future__ import annotations

import fnmatch
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from fractions import Fraction
from typing import Literal, TypedDict, TypeGuard, Unpack

from sourdough.foundation.contracts.state_models import PolicyBindingRecord, PolicyStatementRecord
from sourdough.foundation.errors import PolicyDeniedError, ValidationFailedError
from sourdough.foundation.json_codec import (
    JsonMapping,
    JsonObject,
    json_dict,
    parse_json_object,
)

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
                "Use '*' or typed scope ('channel:<id>', 'work:<id>', 'connector:<name>'); "
                "Git repository paths are NOT valid policy resource scopes."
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


def parse_condition_json(raw: str) -> JsonObject:
    """Parse condition_json safely; invalid JSON fails closed via an unsatisfiable marker."""
    if not raw or raw.strip() == "{}":
        return {}
    try:
        return parse_json_object(raw, strict=True)
    except ValueError:
        return {"__invalid__": True}


def _is_number(val: object) -> TypeGuard[int | float]:
    return isinstance(val, (int, float)) and not isinstance(val, bool)


def _match_numeric(op: str, expected: object, actual: object) -> bool:
    if not (_is_number(actual) and _is_number(expected)):
        return False
    ops = {"lte": actual <= expected, "lt": actual < expected, "gte": actual >= expected}
    return bool(ops.get(op, actual > expected if op == "gt" else False))


def _active_bindings(bindings: Sequence[ResolvedBinding], now_ns: int) -> list[ResolvedBinding]:
    return [
        rb
        for rb in bindings
        if rb.binding.revoked_at_ns is None
        and (rb.binding.expires_at_ns is None or rb.binding.expires_at_ns > now_ns)
    ]


def _match_operator(op: str, expected: object, actual: object) -> bool:
    if op in {"eq", "neq"}:
        return bool(actual == expected) if op == "eq" else bool(actual != expected)
    if op in {"in", "not_in"}:
        return isinstance(expected, list) and (
            (actual in expected) if op == "in" else (actual not in expected)
        )
    if op == "prefix":
        return isinstance(actual, str) and isinstance(expected, str) and actual.startswith(expected)
    return _match_numeric(op, expected, actual)


def condition_matches(condition: JsonMapping, context: JsonMapping) -> bool:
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
    context: JsonMapping = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ActionCandidate:
    """Discovery candidate with optional known resource & ABAC context for partial evaluation."""

    action: str
    resource: str | None = None
    context: JsonMapping = field(default_factory=dict)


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
    requires_approval: bool = False


class EvaluateAccessOptions(TypedDict, total=False):
    """Optional guardrail and approval flags for evaluate_access."""

    company_denied_actions: Sequence[str]
    external_effect_policy: Mapping[str, str] | None
    approval_granted: bool


class DelegationCheckOptions(TypedDict, total=False):
    """Optional guardrail and binding-kind flags for verify_non_escalating_delegation."""

    company_denied_actions: Sequence[str]
    target_binding_kind: Literal["grant", "boundary"]


_GRANT_LIKE_EFFECTS = frozenset({"allow", "require_approval"})
_VALID_EFFECT_DISPOSITIONS = frozenset({"allow", "require_approval", "deny"})


def _connector_effect_disposition(
    action: str, context: JsonMapping, policy: Mapping[str, str] | None
) -> str | None:
    if policy is None or not action.startswith("connector.") or action == "connector.list":
        return None
    raw_eff = context.get("effect_class")
    eff = (
        raw_eff
        if isinstance(raw_eff, str) and raw_eff
        else ("read" if action == "connector.view" else "external_commit")
    )
    disp = policy.get(eff, "deny")
    return disp if disp in _VALID_EFFECT_DISPOSITIONS else "deny"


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
    effect: str | frozenset[str],
    kind: str | None = None,
) -> bool:
    effects = {effect} if isinstance(effect, str) else effect
    return any(
        (kind is None or rb.binding.binding_kind == kind)
        and any(
            stmt.effect in effects and _stmt_matches(rb.binding, stmt, req)
            for stmt in rb.statements
        )
        for rb in bindings
    )


def _boundaries_allow(bindings: Sequence[ResolvedBinding], req: AccessRequest) -> bool:
    """Return True iff every active boundary binding allows or require_approval-matches req."""
    return all(
        any(
            s.effect in _GRANT_LIKE_EFFECTS and _stmt_matches(rb.binding, s, req)
            for s in rb.statements
        )
        for rb in bindings
        if rb.binding.binding_kind == "boundary"
    )


def evaluate_access(
    req: AccessRequest,
    bindings: Sequence[ResolvedBinding],
    *,
    now_ns: int,
    **opts: Unpack[EvaluateAccessOptions],
) -> AccessDecision:
    """Pure 6-step monotonic lattice (deny > require_approval > allow > default_deny)."""
    company_denied_actions = opts.get("company_denied_actions", ())
    external_effect_policy = opts.get("external_effect_policy")
    approval_granted = opts.get("approval_granted", False)
    active = _active_bindings(bindings, now_ns)
    if any(action_matches(pat, req.action) for pat in company_denied_actions):
        return AccessDecision(allowed=False, reason_code="company_guardrail_deny")
    eff_disp = _connector_effect_disposition(req.action, req.context, external_effect_policy)
    if eff_disp == "deny":
        return AccessDecision(allowed=False, reason_code="company_guardrail_effect_denied")
    if _has_match(active, req, effect="deny"):
        return AccessDecision(allowed=False, reason_code="explicit_deny")
    if not _boundaries_allow(active, req):
        return AccessDecision(allowed=False, reason_code="boundary_not_allowed")
    if not _has_match(active, req, effect=_GRANT_LIKE_EFFECTS, kind="grant"):
        return AccessDecision(allowed=False, reason_code="default_deny")
    if eff_disp == "require_approval" or _has_match(active, req, effect="require_approval"):
        if approval_granted:
            return AccessDecision(allowed=True, reason_code="approval_granted")
        return AccessDecision(
            allowed=False, reason_code="approval_required", requires_approval=True
        )
    return AccessDecision(allowed=True, reason_code="grant_allowed")


def _condition_possibly_matches(condition: JsonMapping, context: JsonMapping) -> bool:
    """Evaluate all known context keys in condition_json; unknown keys remain satisfiable."""
    if not condition:
        return True
    if "__invalid__" in condition:
        return False
    for key, rule in condition.items():
        if key in context and not condition_matches({key: rule}, context):
            return False
    return True


def _condition_definitely_matches(condition: JsonMapping, context: JsonMapping) -> bool:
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
    if stmt.effect not in _GRANT_LIKE_EFFECTS or not action_matches(
        stmt.action_pattern, cand.action
    ):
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
    external_effect_policy: Mapping[str, str] | None = None,
    now_ns: int,
) -> bool:
    """Resource- and context-aware partial evaluator for discovery across all surfaces."""
    cand = action if isinstance(action, ActionCandidate) else ActionCandidate(action=action)
    if any(action_matches(pat, cand.action) for pat in company_denied_actions):
        return False
    if _connector_effect_disposition(cand.action, cand.context, external_effect_policy) == "deny":
        return False
    active = _active_bindings(bindings, now_ns)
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


def _normalize_rule(rule: object) -> JsonObject:
    return json_dict(rule) if isinstance(rule, Mapping) else {"eq": rule}


def _negation_op_subset(child_rules: JsonMapping, p_op: str, p_val: object) -> bool:
    c_not_in = child_rules.get("not_in")
    if p_op == "neq":
        return (
            child_rules.get("neq") == p_val
            or ("eq" in child_rules and bool(child_rules["eq"] != p_val))
            or (isinstance(c_not_in, list) and p_val in c_not_in)
        )
    if p_op == "not_in" and isinstance(p_val, list):
        return (isinstance(c_not_in, list) and all(item in c_not_in for item in p_val)) or (
            "eq" in child_rules and child_rules["eq"] not in p_val
        )
    return False


def _numeric_op_subset(child_rules: JsonMapping, p_op: str, p_val: int | float) -> bool:
    c_eq = child_rules.get("eq")
    if _is_number(c_eq):
        return _match_numeric(p_op, p_val, c_eq)
    c_lte, c_lt = child_rules.get("lte"), child_rules.get("lt")
    c_gte, c_gt = child_rules.get("gte"), child_rules.get("gt")
    if p_op == "lte":
        return (_is_number(c_lte) and c_lte <= p_val) or (_is_number(c_lt) and c_lt <= p_val)
    if p_op == "lt":
        return (_is_number(c_lt) and c_lt <= p_val) or (_is_number(c_lte) and c_lte < p_val)
    if p_op == "gte":
        return (_is_number(c_gte) and c_gte >= p_val) or (_is_number(c_gt) and c_gt >= p_val)
    return (_is_number(c_gt) and c_gt >= p_val) or (_is_number(c_gte) and c_gte > p_val)


def _op_is_subset(child_rules: JsonMapping, p_op: str, p_val: object) -> bool:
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
    if p_op in {"lte", "lt", "gte", "gt"} and _is_number(p_val):
        return _numeric_op_subset(child_rules, p_op, p_val)
    return _negation_op_subset(child_rules, p_op, p_val)


def is_condition_subset(child_cond: JsonMapping, parent_cond: JsonMapping) -> bool:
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
    child_cond: JsonMapping,
    rb: ResolvedBinding,
    allowed_effects: frozenset[str] = frozenset({"allow"}),
) -> bool:
    for p_stmt in rb.statements:
        if p_stmt.effect not in allowed_effects:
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


def _globs_intersect(a: str, b: str) -> bool:
    """Return True if any string can match both wildcard patterns (exact DP; fail-closed >256)."""
    if a in {"*", ""} or b in {"*", ""}:
        return True
    if len(a) > 256 or len(b) > 256 or "[" in a or "[" in b:
        return True
    memo: dict[tuple[int, int], bool] = {}

    def _dp(i: int, j: int) -> bool:
        key = (i, j)
        if key in memo:
            return memo[key]
        if i == len(a) and j == len(b):
            res = True
        elif i < len(a) and a[i] == "*":
            res = _dp(i + 1, j) or (j < len(b) and _dp(i, j + 1))
        elif j < len(b) and b[j] == "*":
            res = _dp(i, j + 1) or (i < len(a) and _dp(i + 1, j))
        elif i < len(a) and j < len(b) and (a[i] == b[j] or a[i] == "?" or b[j] == "?"):
            res = _dp(i + 1, j + 1)
        else:
            res = False
        memo[key] = res
        return res

    return _dp(0, 0)


def _action_patterns_overlap(a: str, b: str) -> bool:
    if is_action_pattern_subset(a, b) or is_action_pattern_subset(b, a):
        return True
    na = f"{a[:-1]}*" if a.endswith(">") else a
    nb = f"{b[:-1]}*" if b.endswith(">") else b
    return _globs_intersect(na, nb)


def _resource_pair_overlaps(c_scope: str, c_pat: str, d_scope: str, d_pat: str) -> bool:
    if not (_globs_intersect(c_scope, c_pat) and _globs_intersect(d_scope, d_pat)):
        return False
    return (
        _globs_intersect(c_scope, d_scope)
        and _globs_intersect(c_scope, d_pat)
        and _globs_intersect(c_pat, d_scope)
        and _globs_intersect(c_pat, d_pat)
    )


def _exact_num(val: object) -> Fraction | None:
    if isinstance(val, int) and not isinstance(val, bool):
        return Fraction(val)
    return Fraction(val) if isinstance(val, float) and math.isfinite(val) else None


def _numeric_bounds(
    rules: JsonMapping,
) -> tuple[tuple[Fraction, bool] | None, tuple[Fraction, bool] | None]:
    if (eq_n := _exact_num(rules.get("eq"))) is not None:
        return (eq_n, False), (eq_n, False)
    lo_cands = [
        (n, s)
        for op, s in (("gte", False), ("gt", True))
        if (n := _exact_num(rules.get(op))) is not None
    ]
    hi_cands = [
        (n, s)
        for op, s in (("lte", False), ("lt", True))
        if (n := _exact_num(rules.get(op))) is not None
    ]
    lo = max(lo_cands, key=lambda x: (x[0], x[1])) if lo_cands else None
    hi = min(hi_cands, key=lambda x: (x[0], not x[1])) if hi_cands else None
    return lo, hi


def _bounds_disjoint(lo: tuple[Fraction, bool] | None, hi: tuple[Fraction, bool] | None) -> bool:
    return bool(lo and hi and (hi[0] < lo[0] or (hi[0] == lo[0] and (lo[1] or hi[1]))))


def _rules_provably_disjoint(a: JsonMapping, b: JsonMapping) -> bool:
    """Return True only when no single value can satisfy both normalized rules."""
    if "eq" in a and "eq" in b and a["eq"] != b["eq"]:
        return True
    if ("eq" in a and "neq" in b and a["eq"] == b["neq"]) or (
        "eq" in b and "neq" in a and b["eq"] == a["neq"]
    ):
        return True
    a_in, b_in = a.get("in"), b.get("in")
    if ("eq" in a and isinstance(b_in, list) and a["eq"] not in b_in) or (
        "eq" in b and isinstance(a_in, list) and b["eq"] not in a_in
    ):
        return True
    if isinstance(a_in, list) and isinstance(b_in, list) and not any(item in b_in for item in a_in):
        return True
    a_lo, a_hi = _numeric_bounds(a)
    b_lo, b_hi = _numeric_bounds(b)
    return _bounds_disjoint(b_lo, a_hi) or _bounds_disjoint(a_lo, b_hi)


def _conditions_may_overlap(c_cond: JsonMapping, d_cond: JsonMapping) -> bool:
    if "__invalid__" in c_cond or "__invalid__" in d_cond:
        return False
    for key in set(c_cond.keys()) & set(d_cond.keys()):
        if _rules_provably_disjoint(_normalize_rule(c_cond[key]), _normalize_rule(d_cond[key])):
            return False
    return True


@dataclass(frozen=True, slots=True)
class _DelegatedCandidate:
    """Candidate statement coordinates evaluated against a delegator's active bindings."""

    action_pattern: str
    resource_scope: str
    resource_pattern: str
    condition: JsonMapping


@dataclass(frozen=True, slots=True)
class _DelegatorAuthority:
    """Pre-partitioned active authority held by a delegator."""

    active: tuple[ResolvedBinding, ...]
    boundaries: tuple[ResolvedBinding, ...]
    grants: tuple[ResolvedBinding, ...]
    company_denied_actions: tuple[str, ...]
    require_grant_coverage: bool


def _has_overlapping_effect_on_delegator(
    active: Sequence[ResolvedBinding],
    candidate: _DelegatedCandidate,
    *,
    effect: str,
) -> bool:
    for rb in active:
        for d_stmt in rb.statements:
            if d_stmt.effect != effect:
                continue
            if (
                _action_patterns_overlap(candidate.action_pattern, d_stmt.action_pattern)
                and _resource_pair_overlaps(
                    candidate.resource_scope,
                    candidate.resource_pattern,
                    rb.binding.resource_scope,
                    d_stmt.resource_pattern,
                )
                and _conditions_may_overlap(
                    candidate.condition, parse_condition_json(d_stmt.condition_json)
                )
            ):
                return True
    return False


def _check_single_delegated_statement(
    stmt: PolicyStatementRecord,
    *,
    candidate_resource_scope: str,
    delegator: _DelegatorAuthority,
) -> None:
    if stmt.effect not in _GRANT_LIKE_EFFECTS:
        return
    if not _globs_intersect(candidate_resource_scope, stmt.resource_pattern):
        return
    c_cond = parse_condition_json(stmt.condition_json)
    if any(
        is_action_pattern_subset(stmt.action_pattern, d) for d in delegator.company_denied_actions
    ):
        raise PolicyDeniedError(f"Cannot delegate company-denied action '{stmt.action_pattern}'.")
    candidate = _DelegatedCandidate(
        action_pattern=stmt.action_pattern,
        resource_scope=candidate_resource_scope,
        resource_pattern=stmt.resource_pattern,
        condition=c_cond,
    )
    if _has_overlapping_effect_on_delegator(delegator.active, candidate, effect="deny"):
        raise PolicyDeniedError(
            f"Cannot delegate action '{stmt.action_pattern}' denied on delegator."
        )
    if stmt.effect == "allow" and _has_overlapping_effect_on_delegator(
        delegator.active, candidate, effect="require_approval"
    ):
        raise PolicyDeniedError(
            f"Cannot delegate unconditional 'allow' for '{stmt.action_pattern}' when delegator "
            "requires approval."
        )
    c_res = _effective_resource(candidate_resource_scope, stmt.resource_pattern)
    if c_res == "__disjoint__":
        raise PolicyDeniedError(
            f"Delegated resource scope '{candidate_resource_scope}' and pattern "
            f"'{stmt.resource_pattern}' overlap without containment; narrow explicitly."
        )
    needed_effects = frozenset({"allow"}) if stmt.effect == "allow" else _GRANT_LIKE_EFFECTS
    for b_rb in delegator.boundaries:
        if not _statement_covered_by_binding(
            child_action=stmt.action_pattern,
            child_resource=c_res,
            child_cond=c_cond,
            rb=b_rb,
            allowed_effects=needed_effects,
        ):
            raise PolicyDeniedError(
                f"Delegated statement '{stmt.action_pattern}' exceeds delegator boundary."
            )
    if delegator.require_grant_coverage and not any(
        _statement_covered_by_binding(
            child_action=stmt.action_pattern,
            child_resource=c_res,
            child_cond=c_cond,
            rb=g_rb,
            allowed_effects=needed_effects,
        )
        for g_rb in delegator.grants
    ):
        raise PolicyDeniedError(
            f"Delegated statement '{stmt.action_pattern}' exceeds delegator effective grants."
        )


def verify_non_escalating_delegation(
    *,
    delegator_bindings: Sequence[ResolvedBinding],
    candidate_statements: Sequence[PolicyStatementRecord],
    candidate_resource_scope: str,
    now_ns: int,
    **opts: Unpack[DelegationCheckOptions],
) -> None:
    """Fail closed if any candidate allow/require_approval statement exceeds delegator authority."""
    active = tuple(_active_bindings(delegator_bindings, now_ns))
    boundaries = tuple(rb for rb in active if rb.binding.binding_kind == "boundary")
    delegator = _DelegatorAuthority(
        active=active,
        boundaries=boundaries,
        grants=tuple(rb for rb in active if rb.binding.binding_kind == "grant"),
        company_denied_actions=tuple(opts.get("company_denied_actions", ())),
        require_grant_coverage=(
            opts.get("target_binding_kind", "grant") != "boundary" or not boundaries
        ),
    )
    for stmt in candidate_statements:
        _check_single_delegated_statement(
            stmt,
            candidate_resource_scope=candidate_resource_scope,
            delegator=delegator,
        )
