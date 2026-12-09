"""Dual-direction Managed Controls & structured config diff previews for governance."""

from __future__ import annotations

from collections.abc import Mapping

from sourdough.foundation.config import RuntimeConfig
from sourdough.foundation.json_codec import JsonMapping, JsonObject, json_dict
from sourdough.foundation.managed_controls import (
    HARD_CONTROL_KEYS,
    OPERATING_DEFAULT_KEYS,
    POLICY_FILES_PREFIX,
    ControlDirection,
    RepoPolicyCase,
    RepoPolicyStatement,
    clamp_operating_defaults,
    classify_control,
    evaluate_repo_policy_file,
    validate_hard_control_non_weakening,
    validate_repo_hard_control_files,
)
from sourdough.foundation.scrubbing import scrub_value


def extract_hard_controls_from_config(cfg: RuntimeConfig) -> JsonObject:
    """Project live RuntimeConfig Top-Down Hard Controls into a flat canonical mapping."""
    return {
        "company.denied_actions": list(cfg.company.denied_actions),
        "company.external_effect_policy": cfg.company.external_effect_policy.model_dump(),
        "company.max_parallel_agents": cfg.company.max_parallel_agents,
        "company.max_loop_depth": cfg.company.max_loop_depth,
        "company.max_review_rounds": cfg.company.max_review_rounds,
        "budgets.enabled": cfg.budgets.enabled,
        "budgets.company_daily_usd_minor": cfg.budgets.company_daily_usd_minor,
        "budgets.company_daily_tokens": cfg.budgets.company_daily_tokens,
        "sandbox.policy.read_only_root": cfg.sandbox.policy.read_only_root,
        "sandbox.policy.allow_network": cfg.sandbox.policy.allow_network,
        "sandbox.policy.frozen": cfg.sandbox.policy.frozen,
        "sandbox.policy.max_llm_requests_per_shift": cfg.sandbox.policy.max_llm_requests_per_shift,
    }


def clamp_agent_operating_defaults(proposed: JsonMapping, cfg: RuntimeConfig) -> JsonObject:
    """Clamp Bottom-Up Operating Defaults against live RuntimeConfig Hard Controls."""
    return json_dict(
        clamp_operating_defaults(
            proposed,
            max_turns_ceiling=cfg.sandbox.policy.max_llm_requests_per_shift,
            allowed_profiles=tuple(sorted(cfg.execution_profiles.keys())),
        )
    )


def _diff_mappings(
    before: JsonMapping,
    after: JsonMapping,
    *,
    prefix: str,
    changes: list[JsonObject],
) -> None:
    keys = sorted(set(before.keys()) | set(after.keys()))
    for key in keys:
        path = f"{prefix}.{key}" if prefix else str(key)
        in_before = key in before
        in_after = key in after
        b_val = before.get(key)
        a_val = after.get(key)
        if in_before and in_after and isinstance(b_val, Mapping) and isinstance(a_val, Mapping):
            _diff_mappings(json_dict(b_val), json_dict(a_val), prefix=path, changes=changes)
        elif b_val != a_val or in_before != in_after:
            changes.append(
                {
                    "path": path,
                    "direction": classify_control(path),
                    "before": scrub_value(b_val) if in_before else None,
                    "after": scrub_value(a_val) if in_after else None,
                }
            )


def build_config_patch_diff(
    before: JsonMapping,
    after: JsonMapping,
    *,
    reason: str = "",
) -> JsonObject:
    """Build a scrubbed structured JSON diff preview for StageConfigChanges."""
    changes: list[JsonObject] = []
    _diff_mappings(before, after, prefix="", changes=changes)
    hard_touched = [c["path"] for c in changes if c["direction"] == "hard_control"]
    return {
        "changed_count": len(changes),
        "hard_controls_touched": hard_touched,
        "reason": reason.strip(),
        "changes": changes,
    }


__all__ = [
    "HARD_CONTROL_KEYS",
    "OPERATING_DEFAULT_KEYS",
    "POLICY_FILES_PREFIX",
    "ControlDirection",
    "RepoPolicyCase",
    "RepoPolicyStatement",
    "build_config_patch_diff",
    "clamp_agent_operating_defaults",
    "clamp_operating_defaults",
    "classify_control",
    "evaluate_repo_policy_file",
    "extract_hard_controls_from_config",
    "validate_hard_control_non_weakening",
    "validate_repo_hard_control_files",
]
