"""L2 pure deterministic Policy engine, Protected-Path Gate, skill validation, and egress lock."""

from __future__ import annotations

import fnmatch
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

import yaml

from sourdough.foundation.errors import ValidationError

if TYPE_CHECKING:
    from sourdough.foundation.types import (
        ActionRisk,
        AgentPolicy,
        CompanyPolicy,
        IsolationScope,
        MemberRole,
        PolicyDecisionKind,
        ProposalActionKind,
        StopKind,
    )

type WorkspacePathGate = Literal["hard_denied", "owner_proposal", "peer_review", "autonomous"]

_SKILL_SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_FRONTMATTER_RE = re.compile(r"\A---\r?\n(.*?)\r?\n---(?:\r?\n(.*))\Z", re.DOTALL)

_IMMUTABLE_OWNER_PROPOSAL_FILES: frozenset[str] = frozenset(
    {
        "company.md",
        "skills/learning/skill.md",
        "skills/verification/skill.md",
    },
)
_NON_DELETABLE_META_SKILLS: frozenset[str] = frozenset(
    {
        "skills/learning/skill.md",
        "skills/verification/skill.md",
    },
)
_DENIED_BROWSER_TOOLS: frozenset[str] = frozenset({"browser_evaluate", "browser_run_code"})


@dataclass(frozen=True, slots=True)
class ActorContext:
    """Identity and isolation scope of the acting Agent/Session."""

    agent_id: str
    agent_slug: str
    isolation_scope: IsolationScope
    task_id: str
    has_private_workspace_context: bool = False
    has_ingested_untrusted_external: bool = False


@dataclass(frozen=True, slots=True)
class ActionIntent:
    """Normalized action request evaluated deterministically by `evaluate_policy`."""

    action_risk: ActionRisk
    tool_name: str
    connector_id: str | None = None
    connector_slug: str | None = None
    target_host: str | None = None
    target_path: str | None = None
    amount_micros: int | None = None
    is_open_web: bool = False
    is_unclassified_connector_tool: bool = False
    has_dynamic_freeform_args: bool = False
    has_distinct_peer_agent: bool = False
    is_delete: bool = False
    allowed_isolation_scopes: frozenset[IsolationScope] | None = None


@dataclass(frozen=True, slots=True)
class BudgetSnapshot:
    """Read-only budget headroom & unresolved-unknown state supplied to pure `evaluate_policy`."""

    company_daily_financial_spent_micros: int = 0
    company_daily_financial_inflight_micros: int = 0
    company_monthly_financial_spent_micros: int = 0
    company_monthly_financial_inflight_micros: int = 0
    agent_daily_financial_spent_micros: int = 0
    agent_daily_financial_inflight_micros: int = 0
    has_unknown_financial_on_connector: bool = False


@dataclass(frozen=True, slots=True)
class PolicyVerdict:
    """Deterministic authorization outcome from `evaluate_policy`."""

    decision: PolicyDecisionKind
    reason_code: str
    stop_kind: StopKind | None = None
    action_kind: ProposalActionKind | None = None
    required_role: MemberRole | None = None
    remediation: str = ""


def _effective_optional_min(company_val: int | None, agent_val: int | None) -> int | None:
    if company_val is None:
        return agent_val
    if agent_val is None:
        return company_val
    return min(company_val, agent_val)


def effective_financial_auto_limit(company: CompanyPolicy, agent: AgentPolicy) -> int:
    """Compute monotonic runtime intersection of per-action financial auto-approval limit."""
    if agent.financial_auto_limit_micros is None:
        return company.financial_auto_limit_micros
    return min(company.financial_auto_limit_micros, agent.financial_auto_limit_micros)


def effective_daily_financial_limit(company: CompanyPolicy, agent: AgentPolicy) -> int:
    """Compute monotonic runtime intersection of daily autonomous financial cap."""
    if agent.daily_financial_limit_micros is None:
        return company.daily_financial_limit_micros
    return min(company.daily_financial_limit_micros, agent.daily_financial_limit_micros)


def effective_allowed_hosts(company: CompanyPolicy, agent: AgentPolicy) -> frozenset[str]:
    """Compute monotonic intersection of allowlisted external hosts."""
    company_hosts = frozenset(h.lower() for h in company.allowed_hosts)
    if agent.allowed_hosts is None:
        return company_hosts
    return company_hosts & frozenset(h.lower() for h in agent.allowed_hosts)


def effective_allowed_connectors(company: CompanyPolicy, agent: AgentPolicy) -> frozenset[str]:
    """Compute monotonic intersection of allowlisted connector IDs/slugs."""
    company_conns = frozenset(company.allowed_connectors)
    if agent.allowed_connectors is None:
        return company_conns
    return company_conns & frozenset(agent.allowed_connectors)


def validate_agent_policy_narrowing(company: CompanyPolicy, agent: AgentPolicy) -> None:
    """Reject (`422`) any `agents.policy_json` field attempting to widen `company.policy_json`."""
    if (
        agent.financial_auto_limit_micros is not None
        and agent.financial_auto_limit_micros > company.financial_auto_limit_micros
    ):
        raise ValidationError(
            "agent_policy_wider_than_company",
            "Agent financial_auto_limit_micros cannot exceed company policy.",
        )
    if (
        agent.daily_financial_limit_micros is not None
        and agent.daily_financial_limit_micros > company.daily_financial_limit_micros
    ):
        raise ValidationError(
            "agent_policy_wider_than_company",
            "Agent daily_financial_limit_micros cannot exceed company policy.",
        )
    if (
        agent.daily_operating_budget_micros is not None
        and agent.daily_operating_budget_micros > company.daily_budget_micros
    ):
        raise ValidationError(
            "agent_policy_wider_than_company",
            "Agent daily_operating_budget_micros cannot exceed company daily_budget_micros.",
        )
    if (
        agent.max_concurrent_sessions is not None
        and agent.max_concurrent_sessions > company.max_concurrent_sessions
    ):
        raise ValidationError(
            "agent_policy_wider_than_company",
            "Agent max_concurrent_sessions cannot exceed company max_concurrent_sessions.",
        )
    if agent.allowed_hosts is not None:
        comp_hosts = {h.lower() for h in company.allowed_hosts}
        extra = {h.lower() for h in agent.allowed_hosts} - comp_hosts
        if extra:
            raise ValidationError(
                "agent_policy_wider_than_company",
                f"Agent allowed_hosts widens company policy: {sorted(extra)}",
            )
    if agent.allowed_connectors is not None:
        extra_c = set(agent.allowed_connectors) - set(company.allowed_connectors)
        if extra_c:
            raise ValidationError(
                "agent_policy_wider_than_company",
                f"Agent allowed_connectors widens company policy: {sorted(extra_c)}",
            )
    _validate_override_narrowing(company, agent)


def _validate_override_narrowing(company: CompanyPolicy, agent: AgentPolicy) -> None:
    rank = {"allow": 0, "require_proposal": 1, "deny": 2}
    for action_key, agent_rule in agent.action_risk_overrides.items():
        comp_rule = company.action_risk_overrides.get(action_key, "require_proposal")
        if rank[agent_rule] < rank[comp_rule]:
            raise ValidationError(
                "agent_policy_wider_than_company",
                f"Agent override '{action_key}' ({agent_rule}) widens company ({comp_rule}).",
            )


def _effective_action_override(
    company: CompanyPolicy,
    agent: AgentPolicy,
    key: str,
    *,
    action_risk: ActionRisk,
) -> PolicyDecisionKind | None:
    rank = {"allow": 0, "require_proposal": 1, "deny": 2}
    comp_rule = company.action_risk_overrides.get(key)
    agent_rule = agent.action_risk_overrides.get(key)
    if comp_rule is None and agent_rule is None:
        return None
    effective_comp: PolicyDecisionKind = (
        comp_rule
        if comp_rule is not None
        else ("require_proposal" if action_risk in {"external_write", "financial"} else "allow")
    )
    if agent_rule is None:
        return comp_rule
    return agent_rule if rank[agent_rule] >= rank[effective_comp] else effective_comp


def _matches_any_glob(path_lower: str, globs: tuple[str, ...] | list[str]) -> bool:
    for pattern in globs:
        pat = pattern.strip().lower()
        if not pat:
            continue
        if pat.endswith("/**"):
            prefix = pat[:-3]
            if path_lower == prefix or path_lower.startswith(f"{prefix}/"):
                return True
        if fnmatch.fnmatch(path_lower, pat):
            return True
    return False


def classify_workspace_path(
    *,
    normalized_path: str,
    acting_agent_slug: str,
    company_policy: CompanyPolicy,
    agent_policy: AgentPolicy,
    is_delete: bool = False,
) -> WorkspacePathGate:
    """Classify one normalized workspace path under Protected-Path & Ownership gates."""
    low = normalized_path.lower()
    # 1. Hard-Denied paths (never Proposal-eligible on agent branch writes).
    if low in {".git", ".gitattributes", ".gitmodules"} or low.startswith(".git/"):
        return "hard_denied"
    if low.startswith("agents/"):
        parts = low.split("/")
        if len(parts) >= 2 and parts[1] != acting_agent_slug.lower():
            return "hard_denied"
    if is_delete and low in _NON_DELETABLE_META_SKILLS:
        return "hard_denied"
    if agent_policy.writable_path_globs is not None:
        own_mem = f"agents/{acting_agent_slug.lower()}/memory.md"
        if low != own_mem and not _matches_any_glob(low, agent_policy.writable_path_globs):
            return "hard_denied"

    # 2. Owner Proposal-Gated governance & security paths.
    if (
        low in _IMMUTABLE_OWNER_PROPOSAL_FILES
        or low == ".sourdough"
        or low.startswith(".sourdough/")
    ):
        return "owner_proposal"
    if _matches_any_glob(low, company_policy.review_policy.require_owner_approval_paths):
        return "owner_proposal"

    # 3. Optional non-security peer quality-review paths.
    if _matches_any_glob(low, company_policy.review_policy.require_non_author_review_paths):
        return "peer_review"

    return "autonomous"


def validate_skill_markdown(normalized_path: str, raw_bytes: bytes) -> None:
    """Enforce verbatim `agentskills.io` frontmatter contract on `skills/<slug>/SKILL.md`."""
    parts = normalized_path.split("/")
    if len(parts) != 3 or parts[0] != "skills" or parts[2] != "SKILL.md":
        return
    dir_slug = parts[1]
    if not _SKILL_SLUG_RE.match(dir_slug) or len(dir_slug) > 64:
        raise ValidationError(
            "invalid_skill_slug",
            f"Skill directory '{dir_slug}' must match ^[a-z0-9]+(?:-[a-z0-9]+)*$ (1-64 chars).",
        )
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValidationError("invalid_skill_encoding", "SKILL.md must be valid UTF-8.") from exc
    match = _FRONTMATTER_RE.match(text)
    if match is None:
        raise ValidationError(
            "invalid_skill_frontmatter",
            f"{normalized_path} requires valid YAML frontmatter delimited by '---'.",
        )
    try:
        meta = yaml.safe_load(match.group(1))
    except yaml.YAMLError as exc:
        raise ValidationError(
            "invalid_skill_frontmatter", f"Malformed YAML in {normalized_path}."
        ) from exc
    if not isinstance(meta, dict):
        raise ValidationError("invalid_skill_frontmatter", "Skill frontmatter must be a mapping.")
    name = meta.get("name")
    desc = meta.get("description")
    body = match.group(2).strip()
    if not isinstance(name, str) or name != dir_slug:
        raise ValidationError(
            "invalid_skill_name",
            f"Skill frontmatter name '{name}' must exactly match directory slug '{dir_slug}'.",
        )
    if not isinstance(desc, str) or not (1 <= len(desc.strip()) <= 1024):
        raise ValidationError(
            "invalid_skill_description",
            f"Skill frontmatter description in {normalized_path} must be 1-1024 chars.",
        )
    if not body:
        raise ValidationError("empty_skill_body", f"{normalized_path} must have a non-empty body.")


def _has_connector_ref(action: ActionIntent) -> bool:
    return action.connector_id is not None or action.connector_slug is not None


def _override_key(action: ActionIntent) -> str:
    return (
        f"{action.connector_slug}:{action.tool_name}"
        if action.connector_slug is not None
        else action.tool_name
    )


def _narrow_verdict_by_override(
    verdict: PolicyVerdict,
    action: ActionIntent,
    override: PolicyDecisionKind | None,
) -> PolicyVerdict:
    if override != "require_proposal" or verdict.decision != "allow":
        return verdict
    if action.action_risk == "financial":
        return PolicyVerdict(
            decision="require_proposal",
            reason_code="action_override_requires_proposal",
            stop_kind="financial_threshold",
            action_kind="external_action",
            required_role="owner",
        )
    if action.action_risk == "internal_write":
        return PolicyVerdict(
            decision="require_proposal",
            reason_code="action_override_requires_proposal",
            stop_kind="authority_expansion",
            action_kind="gated_merge",
            required_role="owner",
        )
    return PolicyVerdict(
        decision="require_proposal",
        reason_code="action_override_requires_proposal",
        stop_kind="irreversible_external",
        action_kind="external_action",
        required_role="operator",
    )


def evaluate_policy(
    company_policy: CompanyPolicy,
    agent_policy: AgentPolicy,
    actor: ActorContext,
    action: ActionIntent,
    budget_state: BudgetSnapshot | None = None,
) -> PolicyVerdict:
    """Pure, deterministic policy evaluator (zero hidden I/O, fail-closed defaults)."""
    # Immutable floor #1: unconditionally deny arbitrary browser script evaluation.
    if action.tool_name in _DENIED_BROWSER_TOOLS:
        return PolicyVerdict(
            decision="deny",
            reason_code="immutable_browser_script_denied",
            remediation="Browser script evaluation tools are unconditionally forbidden.",
        )

    if _has_connector_ref(action) and not _is_connector_allowed(
        company_policy,
        agent_policy,
        action,
    ):
        return PolicyVerdict(decision="deny", reason_code="connector_not_allowed")

    if (
        action.allowed_isolation_scopes is not None
        and actor.isolation_scope not in action.allowed_isolation_scopes
    ) or (
        action.allowed_isolation_scopes is None
        and action.action_risk != "read"
        and actor.isolation_scope != "standard"
    ):
        return PolicyVerdict(
            decision="deny",
            reason_code="isolation_scope_denied",
            remediation=(
                f"Tool '{action.tool_name}' is not permitted in '{actor.isolation_scope}' scope."
            ),
        )

    if action.is_open_web and actor.isolation_scope != "workspace_blind":
        return PolicyVerdict(
            decision="deny",
            reason_code="open_web_requires_workspace_blind",
            remediation="Spawn a workspace_blind child session for open-web access.",
        )

    override = _effective_action_override(
        company_policy,
        agent_policy,
        _override_key(action),
        action_risk=action.action_risk,
    )
    if override == "deny":
        return PolicyVerdict(decision="deny", reason_code="action_override_denied")

    if action.action_risk == "read":
        verdict = _evaluate_read(company_policy, agent_policy, actor, action)
    elif action.action_risk == "internal_write":
        verdict = _evaluate_internal_write(company_policy, agent_policy, actor, action)
    elif action.action_risk == "external_write":
        verdict = _evaluate_external_write(company_policy, agent_policy, action, override=override)
    else:
        verdict = _evaluate_financial(
            company_policy,
            agent_policy,
            action,
            budget_state,
        )
    return _narrow_verdict_by_override(verdict, action, override)


def _evaluate_read(
    company_policy: CompanyPolicy,
    agent_policy: AgentPolicy,
    actor: ActorContext,
    action: ActionIntent,
) -> PolicyVerdict:
    if action.is_open_web:
        if actor.isolation_scope != "workspace_blind":
            return PolicyVerdict(
                decision="deny",
                reason_code="open_web_requires_workspace_blind",
                remediation="Spawn a workspace_blind child session for open-web access.",
            )
        return PolicyVerdict(decision="allow", reason_code="open_web_workspace_blind_allowed")

    if actor.isolation_scope == "workspace_blind" and (
        action.allowed_isolation_scopes is None
        or action.target_path is not None
        or _has_connector_ref(action)
    ):
        return PolicyVerdict(
            decision="deny",
            reason_code="workspace_blind_access_denied",
            remediation="workspace_blind sessions have zero workspace or connector access.",
        )

    if _has_connector_ref(action) and not _is_connector_allowed(
        company_policy,
        agent_policy,
        action,
    ):
        return PolicyVerdict(decision="deny", reason_code="connector_not_allowed")

    if action.target_host is not None:
        allowed_hosts = effective_allowed_hosts(company_policy, agent_policy)
        if action.target_host.lower() not in allowed_hosts:
            return PolicyVerdict(
                decision="deny",
                reason_code="host_not_allowlisted",
                remediation="Add host to allowed_hosts or use a workspace_blind child session.",
            )

    # Bounded-parameter connector read gate (gateway.md §2.3): free-form connector reads
    # fail closed to external_write proposal regardless of session provenance flags.
    if _has_connector_ref(action) and action.has_dynamic_freeform_args:
        return PolicyVerdict(
            decision="require_proposal",
            reason_code="connector_freeform_read_requires_proposal",
            stop_kind="irreversible_external",
            action_kind="external_action",
            required_role="operator",
            remediation="Connector reads must use bounded typed parameters, or request approval.",
        )

    # Mechanical Read-Tool Egress Lock (gateway.md §4.3)
    if (
        actor.isolation_scope == "standard"
        and actor.has_private_workspace_context
        and actor.has_ingested_untrusted_external
        and action.has_dynamic_freeform_args
        and (action.target_host is not None or _has_connector_ref(action))
    ):
        return PolicyVerdict(
            decision="require_proposal",
            reason_code="read_egress_lock_triggered",
            stop_kind="irreversible_external",
            action_kind="external_action",
            required_role="operator",
            remediation="Session holds both private workspace data and untrusted external input.",
        )

    return PolicyVerdict(decision="allow", reason_code="read_allowed")


def _evaluate_internal_write(
    company_policy: CompanyPolicy,
    agent_policy: AgentPolicy,
    actor: ActorContext,
    action: ActionIntent,
) -> PolicyVerdict:
    if action.target_path is None:
        return PolicyVerdict(decision="allow", reason_code="internal_write_allowed")
    gate = classify_workspace_path(
        normalized_path=action.target_path,
        acting_agent_slug=actor.agent_slug,
        company_policy=company_policy,
        agent_policy=agent_policy,
        is_delete=action.is_delete,
    )
    if gate == "hard_denied":
        return PolicyVerdict(
            decision="deny",
            reason_code="hard_denied_path",
            remediation=f"Path '{action.target_path}' is outside allowed write boundary.",
        )
    if gate == "owner_proposal":
        return PolicyVerdict(
            decision="require_proposal",
            reason_code="protected_governance_path",
            stop_kind="authority_expansion",
            action_kind="gated_merge",
            required_role="owner",
        )
    if gate == "peer_review" and not action.has_distinct_peer_agent:
        return PolicyVerdict(
            decision="require_proposal",
            reason_code="peer_review_fallback_owner_proposal",
            stop_kind="authority_expansion",
            action_kind="gated_merge",
            required_role="owner",
        )
    return PolicyVerdict(decision="allow", reason_code="internal_write_allowed")


def _evaluate_external_write(
    company_policy: CompanyPolicy,
    agent_policy: AgentPolicy,
    action: ActionIntent,
    *,
    override: PolicyDecisionKind | None = None,
) -> PolicyVerdict:
    connector_allowed = _is_connector_allowed(company_policy, agent_policy, action)
    if _has_connector_ref(action) and not connector_allowed:
        return PolicyVerdict(decision="deny", reason_code="connector_not_allowed")
    if action.is_unclassified_connector_tool and not connector_allowed:
        return PolicyVerdict(
            decision="deny", reason_code="unclassified_tool_non_allowlisted_connector"
        )

    effective_override = (
        override
        if override is not None
        else _effective_action_override(
            company_policy,
            agent_policy,
            _override_key(action),
            action_risk="external_write",
        )
    )
    if effective_override == "deny":
        return PolicyVerdict(decision="deny", reason_code="action_override_denied")
    if effective_override == "allow" and not action.is_unclassified_connector_tool:
        return PolicyVerdict(decision="allow", reason_code="action_override_autonomous")
    return PolicyVerdict(
        decision="require_proposal",
        reason_code="external_write_requires_proposal",
        stop_kind="irreversible_external",
        action_kind="external_action",
        required_role="operator",
    )


def _evaluate_financial(
    company_policy: CompanyPolicy,
    agent_policy: AgentPolicy,
    action: ActionIntent,
    budget: BudgetSnapshot | None,
) -> PolicyVerdict:
    if _has_connector_ref(action) and not _is_connector_allowed(
        company_policy,
        agent_policy,
        action,
    ):
        return PolicyVerdict(decision="deny", reason_code="connector_not_allowed")

    if budget is None:
        return PolicyVerdict(
            decision="require_proposal",
            reason_code="financial_budget_evidence_missing",
            stop_kind="financial_threshold",
            action_kind="external_action",
            required_role="owner",
            remediation=(
                "Supply verified BudgetSnapshot evidence before authorizing financial spend."
            ),
        )

    if action.amount_micros is None or action.amount_micros <= 0:
        return PolicyVerdict(
            decision="require_proposal",
            reason_code="financial_amount_missing",
            stop_kind="financial_threshold",
            action_kind="external_action",
            required_role="owner",
        )
    if budget.has_unknown_financial_on_connector:
        return PolicyVerdict(
            decision="require_proposal",
            reason_code="unknown_financial_action_on_connector",
            stop_kind="financial_threshold",
            action_kind="external_action",
            required_role="owner",
        )

    per_action_cap = effective_financial_auto_limit(company_policy, agent_policy)
    if action.amount_micros > per_action_cap:
        return PolicyVerdict(
            decision="require_proposal",
            reason_code="exceeds_financial_auto_limit",
            stop_kind="financial_threshold",
            action_kind="external_action",
            required_role="owner",
        )

    comp_daily_projected = (
        budget.company_daily_financial_spent_micros
        + budget.company_daily_financial_inflight_micros
        + action.amount_micros
    )
    if comp_daily_projected > company_policy.daily_financial_limit_micros:
        return PolicyVerdict(
            decision="require_proposal",
            reason_code="exceeds_daily_financial_limit",
            stop_kind="financial_threshold",
            action_kind="external_action",
            required_role="owner",
        )

    if company_policy.monthly_financial_limit_micros is not None:
        monthly_projected = (
            budget.company_monthly_financial_spent_micros
            + budget.company_monthly_financial_inflight_micros
            + action.amount_micros
        )
        if monthly_projected > company_policy.monthly_financial_limit_micros:
            return PolicyVerdict(
                decision="require_proposal",
                reason_code="exceeds_monthly_financial_limit",
                stop_kind="financial_threshold",
                action_kind="external_action",
                required_role="owner",
            )

    agent_daily_cap = effective_daily_financial_limit(company_policy, agent_policy)
    agent_daily_projected = (
        budget.agent_daily_financial_spent_micros
        + budget.agent_daily_financial_inflight_micros
        + action.amount_micros
    )
    if agent_daily_projected > agent_daily_cap:
        return PolicyVerdict(
            decision="require_proposal",
            reason_code="exceeds_agent_daily_financial_limit",
            stop_kind="financial_threshold",
            action_kind="external_action",
            required_role="owner",
        )

    return PolicyVerdict(decision="allow", reason_code="financial_within_autonomous_caps")


def _is_connector_allowed(
    company_policy: CompanyPolicy,
    agent_policy: AgentPolicy,
    action: ActionIntent,
) -> bool:
    if action.connector_id is None and action.connector_slug is None:
        return True
    allowed = effective_allowed_connectors(company_policy, agent_policy)
    if action.connector_id is not None and action.connector_id in allowed:
        return True
    return action.connector_slug is not None and action.connector_slug in allowed
