"""Dynamic Policy-Based Authorization Engine (zero hardcoded role enums, ADR-10)."""

from sourdough.company.access.delegation import (
    is_action_pattern_subset,
    is_condition_subset,
    is_resource_pattern_subset,
    verify_non_escalating_delegation,
)
from sourdough.company.access.evaluator import (
    AccessDecision,
    AccessRequest,
    ActionCandidate,
    ResolvedBinding,
    can_action_possibly_be_allowed,
    evaluate_access,
)
from sourdough.company.access.service import (
    BindPolicyInput,
    PolicyService,
    PolicyServiceHooks,
    is_board_actor,
    load_resolved_bindings,
)

__all__ = [
    "AccessDecision",
    "AccessRequest",
    "ActionCandidate",
    "BindPolicyInput",
    "PolicyService",
    "PolicyServiceHooks",
    "ResolvedBinding",
    "can_action_possibly_be_allowed",
    "evaluate_access",
    "is_action_pattern_subset",
    "is_board_actor",
    "is_condition_subset",
    "is_resource_pattern_subset",
    "load_resolved_bindings",
    "verify_non_escalating_delegation",
]
