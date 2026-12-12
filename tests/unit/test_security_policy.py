"""Unit tests for L2 pure Policy engine, Protected-Path Gate, narrowing, and skill validator."""

from __future__ import annotations

import pytest

from sourdough.foundation.errors import ValidationError
from sourdough.foundation.types import AgentPolicy, CompanyPolicy, ReviewPolicy
from sourdough.security.policy import (
    ActionIntent,
    ActorContext,
    BudgetSnapshot,
    classify_workspace_path,
    evaluate_policy,
    validate_agent_policy_narrowing,
    validate_skill_markdown,
)


def test_policy_verdicts_isolation_egress_lock_and_protected_paths() -> None:
    """Verify open-web isolation, browser denial, egress lock, financial caps, and path gates."""
    comp = CompanyPolicy(
        allowed_connectors=("con_crm",),
        allowed_hosts=("api.crm.example",),
        financial_auto_limit_micros=10_000_000,
        daily_financial_limit_micros=25_000_000,
        monthly_financial_limit_micros=100_000_000,
        review_policy=ReviewPolicy(
            require_owner_approval_paths=("src/risk/**",),
            require_non_author_review_paths=("docs/**",),
        ),
    )
    agent_pol = AgentPolicy(writable_path_globs=("src/**", "docs/**", "memory/**", "skills/**"))
    std_actor = ActorContext("agt_1", "builder", "standard", "tsk_1")
    blind_actor = ActorContext("agt_1", "builder", "workspace_blind", "tsk_1")

    # Immutable browser eval denial.
    v_eval = evaluate_policy(comp, agent_pol, blind_actor, ActionIntent("read", "browser_evaluate"))
    assert v_eval.decision == "deny"

    # Open web forbidden in standard, allowed in workspace_blind.
    assert (
        evaluate_policy(
            comp, agent_pol, std_actor, ActionIntent("read", "web_search", is_open_web=True)
        ).decision
        == "deny"
    )
    assert (
        evaluate_policy(
            comp, agent_pol, blind_actor, ActionIntent("read", "web_search", is_open_web=True)
        ).decision
        == "allow"
    )

    # Read-tool egress lock escalates dynamic outbound reads after untrusted external exposure!
    exposed_actor = ActorContext(
        "agt_1",
        "builder",
        "standard",
        "tsk_1",
        has_private_workspace_context=True,
        has_ingested_untrusted_external=True,
    )
    egress_v = evaluate_policy(
        comp,
        agent_pol,
        exposed_actor,
        ActionIntent(
            "read",
            "web_fetch",
            target_host="api.crm.example",
            has_dynamic_freeform_args=True,
        ),
    )
    assert egress_v.decision == "require_proposal"
    assert egress_v.reason_code == "read_egress_lock_triggered"

    # Financial auto-approval vs. cross-day unknown financial circuit stop!
    fin_intent = ActionIntent(
        "financial",
        "wire_transfer",
        connector_id="con_crm",
        amount_micros=5_000_000,
    )
    assert (
        evaluate_policy(comp, agent_pol, std_actor, fin_intent, BudgetSnapshot()).decision
        == "allow"
    )
    blocked_unknown = evaluate_policy(
        comp,
        agent_pol,
        std_actor,
        fin_intent,
        BudgetSnapshot(has_unknown_financial_on_connector=True),
    )
    assert blocked_unknown.decision == "require_proposal"
    assert blocked_unknown.required_role == "owner"

    # Protected-Path Gate classification.
    assert (
        classify_workspace_path(
            normalized_path="COMPANY.md",
            acting_agent_slug="builder",
            company_policy=comp,
            agent_policy=AgentPolicy(),
        )
        == "owner_proposal"
    )
    assert (
        classify_workspace_path(
            normalized_path="skills/learning/SKILL.md",
            acting_agent_slug="builder",
            company_policy=comp,
            agent_policy=AgentPolicy(),
            is_delete=True,
        )
        == "hard_denied"
    )
    assert (
        classify_workspace_path(
            normalized_path="agents/other-agent/memory.md",
            acting_agent_slug="builder",
            company_policy=comp,
            agent_policy=AgentPolicy(),
        )
        == "hard_denied"
    )
    assert (
        classify_workspace_path(
            normalized_path="src/risk/limits.py",
            acting_agent_slug="builder",
            company_policy=comp,
            agent_policy=agent_pol,
        )
        == "owner_proposal"
    )
    assert (
        classify_workspace_path(
            normalized_path="docs/guide.md",
            acting_agent_slug="builder",
            company_policy=comp,
            agent_policy=agent_pol,
        )
        == "peer_review"
    )

    # Monotonic agent policy narrowing rejects wider caps!
    with pytest.raises(ValidationError):
        validate_agent_policy_narrowing(comp, AgentPolicy(financial_auto_limit_micros=99_000_000))

    # agentskills.io frontmatter validator.
    valid_skill = b"---\nname: sql-audit\ndescription: Audit SQL queries.\n---\n# Body\n"
    validate_skill_markdown("skills/sql-audit/SKILL.md", valid_skill)
    with pytest.raises(ValidationError):
        validate_skill_markdown(
            "skills/sql-audit/SKILL.md",
            b"---\nname: wrong-slug\ndescription: Bad.\n---\nBody\n",
        )
