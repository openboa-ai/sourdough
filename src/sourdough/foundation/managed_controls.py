"""Pure Two-Direction Managed Controls classifier & `.sourdough/policies/*.json` evaluator."""

from __future__ import annotations

import fnmatch
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal, TypeGuard

from sourdough.foundation.checks_config import CHECKS_MANIFEST_FILE, parse_checks_manifest
from sourdough.foundation.errors import ValidationFailedError
from sourdough.foundation.protected_paths import (
    PROTECTED_PATHS_CONFIG_FILE,
    parse_protected_paths_config,
)

POLICY_FILES_PREFIX = ".sourdough/policies/"

ControlDirection = Literal["hard_control", "operating_default", "unknown"]

HARD_CONTROL_KEYS: frozenset[str] = frozenset(
    {
        "denied_actions",
        "company.denied_actions",
        "external_effect_policy",
        "company.external_effect_policy",
        "boundary",
        "protected_paths",
        "budgets.company_daily_usd_minor",
        "budgets.company_daily_tokens",
        "budgets.enabled",
        "sandbox",
        "sandbox.policy",
        "sandbox.policy.read_only_root",
        "sandbox.policy.allow_network",
        "sandbox.policy.frozen",
        "sandbox.policy.max_llm_requests_per_shift",
        "pace_caps",
        "company.max_parallel_agents",
        "company.max_loop_depth",
        "company.max_review_rounds",
        "require_verification_for_merge",
    }
)

OPERATING_DEFAULT_KEYS: frozenset[str] = frozenset(
    {
        "execution_profile",
        "execution_profile_ref",
        "reasoning_effort",
        "max_turns",
        "dreaming_cadence",
    }
)

_VALID_EFFECTS = frozenset({"allow", "deny", "require_approval"})
_VALID_EFFORTS = frozenset({"low", "medium", "high"})
_EFFECT_POLICY_DISPOSITION_RANK: Mapping[str, int] = {
    "deny": 0,
    "require_approval": 1,
    "allow": 2,
}
_DEFAULT_EFFECT_POLICY: Mapping[str, str] = {
    "read": "allow",
    "internal_write": "allow",
    "external_commit": "require_approval",
    "financial_commit": "deny",
}
_EFFECT_POLICY_KEYS = frozenset({"external_effect_policy", "company.external_effect_policy"})
_EFFECT_POLICY_PREFIXES = ("external_effect_policy.", "company.external_effect_policy.")


def classify_control(key: str) -> ControlDirection:
    """Classify a governance/config key into Top-Down Hard Control vs. Bottom-Up Default."""
    clean = key.strip()
    if clean in HARD_CONTROL_KEYS or clean.startswith(
        (
            "budgets.company_",
            "sandbox.",
            "pace_caps.",
            "external_effect_policy.",
            "company.external_effect_policy.",
        )
    ):
        return "hard_control"
    if clean in OPERATING_DEFAULT_KEYS:
        return "operating_default"
    return "unknown"


def clamp_operating_defaults(
    proposed: Mapping[str, Any],
    *,
    max_turns_ceiling: int = 24,
    allowed_profiles: Sequence[str] = (),
    min_dreaming_cadence_seconds: int = 300,
) -> dict[str, Any]:
    """Clamp Bottom-Up Operating Defaults so they can never exceed Top-Down Hard Controls."""
    out: dict[str, Any] = {}
    for key, val in proposed.items():
        if classify_control(key) != "operating_default":
            continue
        if key == "max_turns" and isinstance(val, int) and not isinstance(val, bool):
            clamped = max(1, val)
            out[key] = min(clamped, max_turns_ceiling) if max_turns_ceiling > 0 else clamped
        elif key == "reasoning_effort" and isinstance(val, str):
            norm = val.strip().lower()
            out[key] = norm if norm in _VALID_EFFORTS else "medium"
        elif key == "dreaming_cadence" and isinstance(val, int) and not isinstance(val, bool):
            out[key] = max(min_dreaming_cadence_seconds, val)
        elif key in {"execution_profile", "execution_profile_ref"} and isinstance(val, str):
            cand = val.strip()
            if not allowed_profiles or cand in allowed_profiles:
                out[key] = cand
            elif allowed_profiles:
                out[key] = allowed_profiles[0]
    return out


def _check_set_hard_control(
    key: str, base_val: object, prop_val: object, violations: list[str]
) -> None:
    if isinstance(base_val, list) and isinstance(prop_val, list):
        removed = sorted({str(x) for x in base_val} - {str(x) for x in prop_val})
        if removed:
            violations.append(
                f"Hard control '{key}' cannot drop existing entries: {', '.join(removed[:5])}."
            )
    elif isinstance(base_val, list) and prop_val is None and base_val:
        violations.append(f"Hard control '{key}' cannot be cleared.")


def _check_numeric_ceiling(
    key: str, base_val: object, prop_val: object, violations: list[str]
) -> None:
    if not (isinstance(base_val, (int, float)) and not isinstance(base_val, bool)):
        return
    if prop_val is None and base_val > 0:
        violations.append(f"Hard control '{key}' cannot clear ceiling ({base_val}).")
        return
    if not (isinstance(prop_val, (int, float)) and not isinstance(prop_val, bool)):
        return
    if base_val > 0 and (prop_val <= 0 or prop_val > base_val):
        violations.append(f"Hard control '{key}' cannot weaken ceiling ({base_val} -> {prop_val}).")


def _check_effect_disposition(
    label: str, base_disp: object, prop_disp: object, violations: list[str]
) -> None:
    base_rank = _EFFECT_POLICY_DISPOSITION_RANK.get(str(base_disp))
    prop_rank = _EFFECT_POLICY_DISPOSITION_RANK.get(str(prop_disp))
    if base_rank is None:
        return
    if prop_rank is None or prop_rank > base_rank:
        violations.append(
            f"Hard control '{label}' cannot weaken disposition ({base_disp} -> {prop_disp})."
        )


def _check_effect_policy_mapping(
    key: str, base_val: object, prop_val: object, violations: list[str]
) -> None:
    if not isinstance(base_val, Mapping):
        return
    if not isinstance(prop_val, Mapping):
        violations.append(f"Hard control '{key}' cannot be cleared or replaced with non-object.")
        return
    for eff_cls, base_disp in base_val.items():
        if eff_cls not in prop_val:
            if _EFFECT_POLICY_DISPOSITION_RANK.get(str(base_disp), 2) < 2:
                violations.append(f"Hard control '{key}.{eff_cls}' cannot be dropped.")
            continue
        _check_effect_disposition(f"{key}.{eff_cls}", base_disp, prop_val[eff_cls], violations)
    for eff_cls, prop_disp in prop_val.items():
        if eff_cls not in base_val:
            default_disp = _DEFAULT_EFFECT_POLICY.get(str(eff_cls))
            if default_disp is not None:
                _check_effect_disposition(f"{key}.{eff_cls}", default_disp, prop_disp, violations)


def _check_new_effect_policy(key: str, prop_val: object, violations: list[str]) -> None:
    if key in _EFFECT_POLICY_KEYS and isinstance(prop_val, Mapping):
        for eff_cls, prop_disp in prop_val.items():
            default_disp = _DEFAULT_EFFECT_POLICY.get(str(eff_cls))
            if default_disp is not None:
                _check_effect_disposition(f"{key}.{eff_cls}", default_disp, prop_disp, violations)
        return
    if key.startswith(_EFFECT_POLICY_PREFIXES):
        eff_cls = key.rsplit(".", 1)[-1]
        default_disp = _DEFAULT_EFFECT_POLICY.get(eff_cls)
        if default_disp is not None:
            _check_effect_disposition(key, default_disp, prop_val, violations)


def _check_single_hard_control(
    key: str, base_val: object, prop_val: object, violations: list[str]
) -> None:
    if key in {"denied_actions", "company.denied_actions", "protected_paths"}:
        _check_set_hard_control(key, base_val, prop_val, violations)
        return
    if key in _EFFECT_POLICY_KEYS:
        _check_effect_policy_mapping(key, base_val, prop_val, violations)
        return
    if key.startswith(_EFFECT_POLICY_PREFIXES):
        _check_effect_disposition(key, base_val, prop_val, violations)
        return
    if key == "sandbox.policy.allow_network":
        if base_val is False and prop_val is not False:
            violations.append(f"Hard control '{key}' cannot be weakened from false.")
        return
    if key in {
        "require_verification_for_merge",
        "budgets.enabled",
        "sandbox.policy.read_only_root",
        "sandbox.policy.frozen",
    }:
        if base_val is True and prop_val is not True:
            violations.append(f"Hard control '{key}' cannot be weakened from true.")
        return
    _check_numeric_ceiling(key, base_val, prop_val, violations)


def _is_restrictive_effect_policy(key: str, base_val: object) -> bool:
    if key in _EFFECT_POLICY_KEYS and isinstance(base_val, Mapping):
        return any(_EFFECT_POLICY_DISPOSITION_RANK.get(str(v), 2) < 2 for v in base_val.values())
    if key.startswith(_EFFECT_POLICY_PREFIXES):
        return _EFFECT_POLICY_DISPOSITION_RANK.get(str(base_val), 2) < 2
    return False


def _check_dropped_hard_control(key: str, base_val: object, violations: list[str]) -> None:
    if key in {"denied_actions", "company.denied_actions", "protected_paths"}:
        if isinstance(base_val, list) and base_val:
            violations.append(f"Hard control '{key}' cannot be dropped.")
        return
    if key in _EFFECT_POLICY_KEYS or key.startswith(_EFFECT_POLICY_PREFIXES):
        if _is_restrictive_effect_policy(key, base_val):
            violations.append(f"Hard control '{key}' cannot be dropped.")
        return
    if key == "sandbox.policy.allow_network":
        if base_val is False:
            violations.append(f"Hard control '{key}' cannot be dropped.")
        return
    if key in {
        "require_verification_for_merge",
        "budgets.enabled",
        "sandbox.policy.read_only_root",
        "sandbox.policy.frozen",
    }:
        if base_val is True:
            violations.append(f"Hard control '{key}' cannot be dropped.")
        return
    if isinstance(base_val, (int, float)) and not isinstance(base_val, bool) and base_val > 0:
        violations.append(f"Hard control '{key}' cannot drop ceiling ({base_val}).")


def validate_hard_control_non_weakening(
    base_controls: Mapping[str, Any], proposed_controls: Mapping[str, Any]
) -> list[str]:
    """Detect any attempt to weaken or drop Top-Down Hard Controls (returns violation messages)."""
    violations: list[str] = []
    for key, base_val in base_controls.items():
        if classify_control(key) == "hard_control" and key not in proposed_controls:
            _check_dropped_hard_control(key, base_val, violations)
    for key, prop_val in proposed_controls.items():
        if classify_control(key) != "hard_control":
            continue
        if key not in base_controls:
            if key in _EFFECT_POLICY_KEYS or key.startswith(_EFFECT_POLICY_PREFIXES):
                _check_new_effect_policy(key, prop_val, violations)
            if key == "require_verification_for_merge" and prop_val is False:
                violations.append(f"Hard control '{key}' cannot disable verification via push.")
            if (
                key in {"sandbox.policy.read_only_root", "sandbox.policy.frozen"}
                and prop_val is False
            ):
                violations.append(f"Hard control '{key}' cannot disable sandbox isolation.")
            if key == "sandbox.policy.allow_network" and prop_val is True:
                violations.append(f"Hard control '{key}' cannot enable raw sandbox network.")
            continue
        _check_single_hard_control(key, base_controls[key], prop_val, violations)
    return violations


def _action_matches(pattern: str, action: str) -> bool:
    if pattern in {"*", ">"}:
        return True
    if pattern.endswith((".>", ".*")):
        return action.startswith(f"{pattern[:-2]}.")
    return fnmatch.fnmatchcase(action, pattern)


def _resource_matches(pattern: str, resource: str) -> bool:
    if pattern in {"*", ""}:
        return True
    return fnmatch.fnmatchcase(resource, pattern)


def _is_number(value: object) -> TypeGuard[int | float]:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _cond_op_matches(op: str, expected: object, actual: object) -> bool:
    if op in {"eq", "neq", "in", "not_in", "prefix"}:
        if op == "eq":
            return bool(actual == expected)
        if op == "neq":
            return bool(actual != expected)
        if op == "in":
            return isinstance(expected, list) and actual in expected
        if op == "not_in":
            return isinstance(expected, list) and actual not in expected
        return isinstance(actual, str) and isinstance(expected, str) and actual.startswith(expected)
    if not (_is_number(actual) and _is_number(expected)):
        return False
    comparators = {
        "lte": actual <= expected,
        "lt": actual < expected,
        "gte": actual >= expected,
        "gt": actual > expected,
    }
    return bool(comparators.get(op, False))


def _condition_matches(condition: Mapping[str, Any], context: Mapping[str, Any]) -> bool:
    for key, rule in condition.items():
        if key not in context:
            return False
        actual = context[key]
        if isinstance(rule, Mapping):
            if not rule:
                return False
            for op, expected in rule.items():
                if not _cond_op_matches(str(op), expected, actual):
                    return False
        elif actual != rule:
            return False
    return True


@dataclass(frozen=True, slots=True)
class RepoPolicyStatement:
    """Declarative policy statement loaded from /repo/.sourdough/policies/*.json."""

    effect: Literal["allow", "deny", "require_approval"]
    action_pattern: str
    resource_pattern: str = "*"
    condition: Mapping[str, Any] = ()  # type: ignore[assignment]


@dataclass(frozen=True, slots=True)
class RepoPolicyCase:
    """One inline unit assertion inside expect_allow / expect_deny / expect_require_approval."""

    action: str
    resource: str = "*"
    context: Mapping[str, Any] = ()  # type: ignore[assignment]


def _parse_policy_case(raw: object, label: str) -> RepoPolicyCase:
    if isinstance(raw, str) and raw.strip():
        return RepoPolicyCase(action=raw.strip(), resource="*", context={})
    if not isinstance(raw, Mapping):
        raise ValidationFailedError(f"Policy assertion in '{label}' must be a string or object.")
    action = str(raw.get("action") or "").strip()
    if not action:
        raise ValidationFailedError(f"Policy assertion in '{label}' requires non-empty 'action'.")
    resource = str(raw.get("resource") or "*").strip() or "*"
    ctx = raw.get("context") or {}
    if not isinstance(ctx, Mapping):
        raise ValidationFailedError(
            f"Policy assertion in '{label}' field 'context' must be object."
        )
    return RepoPolicyCase(action=action, resource=resource, context=dict(ctx))


def _parse_statements(raw_stmts: object, path: str) -> list[RepoPolicyStatement]:
    if not isinstance(raw_stmts, list) or not raw_stmts:
        raise ValidationFailedError(f"Policy file '{path}' requires non-empty 'statements' list.")
    parsed: list[RepoPolicyStatement] = []
    for idx, item in enumerate(raw_stmts):
        if not isinstance(item, Mapping):
            raise ValidationFailedError(f"Statement #{idx} in '{path}' must be a JSON object.")
        eff = str(item.get("effect") or "").strip()
        if eff not in _VALID_EFFECTS:
            raise ValidationFailedError(f"Statement #{idx} in '{path}' has invalid effect '{eff}'.")
        act = str(item.get("action_pattern") or "").strip()
        if not act:
            raise ValidationFailedError(f"Statement #{idx} in '{path}' requires 'action_pattern'.")
        res = str(item.get("resource_pattern") or "*").strip() or "*"
        cond = item.get("condition") or {}
        if not isinstance(cond, Mapping):
            raise ValidationFailedError(f"Statement #{idx} in '{path}' 'condition' must be object.")
        eff_lit: Literal["allow", "deny", "require_approval"] = eff  # type: ignore[assignment]
        parsed.append(RepoPolicyStatement(eff_lit, act, res, dict(cond)))
    return parsed


def _eval_statement_set(
    statements: Sequence[RepoPolicyStatement], case: RepoPolicyCase
) -> Literal["allow", "deny", "require_approval"]:
    """Evaluate 6-step monotonic precedence (deny > require_approval > allow > default_deny)."""
    matched_effects: set[str] = set()
    for st in statements:
        if (
            _action_matches(st.action_pattern, case.action)
            and _resource_matches(st.resource_pattern, case.resource)
            and _condition_matches(st.condition, case.context)
        ):
            matched_effects.add(st.effect)
    if "deny" in matched_effects:
        return "deny"
    if "require_approval" in matched_effects:
        return "require_approval"
    if "allow" in matched_effects:
        return "allow"
    return "deny"


def _run_inline_assertions(
    path: str,
    parsed: Mapping[str, Any],
    statements: Sequence[RepoPolicyStatement],
) -> list[str]:
    failures: list[str] = []
    specs: tuple[tuple[str, Literal["allow", "deny", "require_approval"]], ...] = (
        ("expect_allow", "allow"),
        ("expect_deny", "deny"),
        ("expect_require_approval", "require_approval"),
    )
    for field_name, expected in specs:
        raw_cases = parsed.get(field_name)
        if raw_cases is None:
            continue
        if not isinstance(raw_cases, list):
            raise ValidationFailedError(f"Policy file '{path}' field '{field_name}' must be list.")
        for raw_case in raw_cases:
            case = _parse_policy_case(raw_case, f"{path}:{field_name}")
            actual = _eval_statement_set(statements, case)
            if actual != expected:
                failures.append(
                    f"{path}: {field_name} failed for ({case.action}, {case.resource}): "
                    f"expected '{expected}', got '{actual}'."
                )
    return failures


def _extract_hard_controls_from_raw(raw: bytes | None) -> Mapping[str, Any]:
    if not raw:
        return {}
    try:
        prev_obj = json.loads(raw.decode("utf-8"))
    except UnicodeDecodeError, json.JSONDecodeError:
        return {}
    if isinstance(prev_obj, Mapping):
        hc = prev_obj.get("hard_controls")
        if isinstance(hc, Mapping):
            return dict(hc)
    return {}


def evaluate_repo_policy_file(
    path: str,
    raw: bytes,
    *,
    previous_raw: bytes | None = None,
) -> list[str]:
    """Parse one `.sourdough/policies/*.json`, check Hard Controls & run inline assertions."""
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return [f"{path}: malformed policy JSON ({exc})."]
    if not isinstance(parsed, Mapping):
        return [f"{path}: policy file root must be a JSON object."]
    try:
        statements = _parse_statements(parsed.get("statements"), path)
        failures = _run_inline_assertions(path, parsed, statements)
    except ValidationFailedError as exc:
        return [exc.message]

    base_hc = _extract_hard_controls_from_raw(previous_raw)
    prop_hc = parsed.get("hard_controls")
    if prop_hc is None:
        if base_hc:
            failures.extend(
                f"{path}: {msg}" for msg in validate_hard_control_non_weakening(base_hc, {})
            )
    elif not isinstance(prop_hc, Mapping):
        failures.append(f"{path}: 'hard_controls' must be a JSON object.")
    else:
        failures.extend(
            f"{path}: {msg}" for msg in validate_hard_control_non_weakening(base_hc, prop_hc)
        )
    return failures


def _validate_checks_file_change(
    clean: str, content: bytes | None, prev_raw: bytes | None
) -> list[str]:
    if content is None:
        if prev_raw is None:
            return []
        try:
            old_m = parse_checks_manifest(prev_raw)
        except ValidationFailedError:
            return [f"{clean}: Hard control file cannot be deleted."]
        if old_m.require_verification_for_merge:
            return [
                (
                    f"{clean}: Hard control 'require_verification_for_merge' cannot be "
                    "weakened by deleting checks manifest."
                )
            ]
        return []
    try:
        new_m = parse_checks_manifest(content)
    except ValidationFailedError as exc:
        return [exc.message]
    if prev_raw is None:
        return []
    try:
        old_m = parse_checks_manifest(prev_raw)
    except ValidationFailedError:
        return []
    if old_m.require_verification_for_merge and not new_m.require_verification_for_merge:
        return [
            (
                f"{clean}: Hard control 'require_verification_for_merge' cannot be "
                "weakened from true to false."
            )
        ]
    return []


def _validate_protected_paths_change(content: bytes | None, prev_raw: bytes | None) -> list[str]:
    if content is None:
        if prev_raw is None:
            return []
        try:
            old_globs = parse_protected_paths_config(prev_raw)
        except ValidationFailedError:
            return ["Hard control 'protected_paths' config file cannot be deleted."]
        return validate_hard_control_non_weakening(
            {"protected_paths": list(old_globs)},
            {"protected_paths": []},
        )
    try:
        new_globs = parse_protected_paths_config(content)
    except ValidationFailedError as exc:
        return [exc.message]
    if prev_raw is None:
        return []
    try:
        old_globs = parse_protected_paths_config(prev_raw)
    except ValidationFailedError:
        old_globs = ()
    return validate_hard_control_non_weakening(
        {"protected_paths": list(old_globs)},
        {"protected_paths": list(new_globs)},
    )


def validate_repo_hard_control_files(
    new_file_contents: Mapping[str, bytes],
    old_file_contents: Mapping[str, bytes],
) -> list[str]:
    """Validate `.sourdough/policies/*.json`, `checks.json` & `protected_paths.json` on push."""
    new_map = {p.lstrip("/"): b for p, b in new_file_contents.items()}
    old_map = {p.lstrip("/"): b for p, b in old_file_contents.items()}
    errors: list[str] = []
    for clean in sorted(set(new_map.keys()) | set(old_map.keys())):
        content = new_map.get(clean)
        prev_raw = old_map.get(clean)
        if clean.startswith(POLICY_FILES_PREFIX) and clean.endswith(".json"):
            if content is None:
                base_hc = _extract_hard_controls_from_raw(prev_raw)
                if base_hc:
                    errors.extend(
                        f"{clean}: {msg}"
                        for msg in validate_hard_control_non_weakening(base_hc, {})
                    )
            else:
                errors.extend(evaluate_repo_policy_file(clean, content, previous_raw=prev_raw))
        elif clean == CHECKS_MANIFEST_FILE:
            errors.extend(_validate_checks_file_change(clean, content, prev_raw))
        elif clean == PROTECTED_PATHS_CONFIG_FILE:
            errors.extend(_validate_protected_paths_change(content, prev_raw))
    return errors


__all__ = [
    "HARD_CONTROL_KEYS",
    "OPERATING_DEFAULT_KEYS",
    "POLICY_FILES_PREFIX",
    "ControlDirection",
    "RepoPolicyCase",
    "RepoPolicyStatement",
    "clamp_operating_defaults",
    "classify_control",
    "evaluate_repo_policy_file",
    "validate_hard_control_non_weakening",
    "validate_repo_hard_control_files",
]
