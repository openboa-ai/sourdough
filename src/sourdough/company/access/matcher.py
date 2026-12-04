"""Pure pattern matching & ABAC condition evaluation helpers for the Dynamic Policy Engine."""

from __future__ import annotations

import fnmatch
import json
import re
from collections.abc import Mapping
from typing import Any

from sourdough.foundation.errors import ValidationFailedError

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
    if pattern.endswith(".>"):
        prefix = pattern[:-2]
        return action.startswith(f"{prefix}.")
    if pattern.endswith(".*"):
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
