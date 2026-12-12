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


def test_policy_fail_closed_financial_evidence_overrides_slug_allowlist_and_delete() -> None:
    """Verify missing budget evidence, global narrowing overrides, slug-only checks, and delete."""
    comp = CompanyPolicy(
        allowed_connectors=("stripe",),
        financial_auto_limit_micros=500_000,
        daily_financial_limit_micros=1_000_000,
        action_risk_overrides={
            "stripe:read_balance": "deny",
            "stripe:charge": "deny",
        },
    )
    agent_pol = AgentPolicy()
    actor = ActorContext(
        agent_id="agt_1",
        agent_slug="builder",
        isolation_scope="standard",
        task_id="tsk_1",
    )

    # 1. Omitting budget_state for financial actions MUST fail closed to owner proposal.
    v_missing_budget = evaluate_policy(
        comp,
        agent_pol,
        actor,
        ActionIntent(
            action_risk="financial",
            tool_name="payout",
            connector_slug="stripe",
            amount_micros=100_000,
        ),
        budget_state=None,
    )
    assert v_missing_budget.decision == "require_proposal"
    assert v_missing_budget.reason_code == "financial_budget_evidence_missing"

    # 2. Narrowing deny overrides apply across read and financial actions.
    v_read_denied = evaluate_policy(
        comp,
        agent_pol,
        actor,
        ActionIntent(action_risk="read", tool_name="read_balance", connector_slug="stripe"),
    )
    assert v_read_denied.decision == "deny"
    assert v_read_denied.reason_code == "action_override_denied"

    v_fin_denied = evaluate_policy(
        comp,
        agent_pol,
        actor,
        ActionIntent(
            action_risk="financial",
            tool_name="charge",
            connector_slug="stripe",
            amount_micros=10_000,
        ),
        budget_state=BudgetSnapshot(),
    )
    assert v_fin_denied.decision == "deny"
    assert v_fin_denied.reason_code == "action_override_denied"

    # 3. Slug-only unallowlisted connector is rejected for read & financial actions.
    v_slug_denied = evaluate_policy(
        comp,
        agent_pol,
        actor,
        ActionIntent(action_risk="read", tool_name="fetch", connector_slug="unlisted_crm"),
    )
    assert v_slug_denied.decision == "deny"
    assert v_slug_denied.reason_code == "connector_not_allowed"

    # 4. Deletion of built-in meta-skill returns unconditional deny via evaluate_policy.
    v_meta_del = evaluate_policy(
        comp,
        agent_pol,
        actor,
        ActionIntent(
            action_risk="internal_write",
            tool_name="delete_file",
            target_path="skills/learning/SKILL.md",
            is_delete=True,
        ),
    )
    assert v_meta_del.decision == "deny"
    assert v_meta_del.reason_code == "hard_denied_path"

    # 5. Stale agent `allow` override cannot bypass restored company proposal default.
    stale_agent = AgentPolicy(action_risk_overrides={"stripe:create_refund": "allow"})
    v_stale = evaluate_policy(
        comp,
        stale_agent,
        actor,
        ActionIntent(
            action_risk="external_write", tool_name="create_refund", connector_slug="stripe"
        ),
    )
    assert v_stale.decision == "require_proposal"

    # 6. Isolation scopes deny internal writes for read_only and workspace_blind actors.
    ro_actor = ActorContext(
        agent_id="agt_2",
        agent_slug="reviewer",
        isolation_scope="read_only",
        task_id="tsk_1",
    )
    v_ro_write = evaluate_policy(
        comp,
        agent_pol,
        ro_actor,
        ActionIntent(action_risk="internal_write", tool_name="write_file", target_path="src/a.py"),
    )
    assert v_ro_write.decision == "deny"
    assert v_ro_write.reason_code == "isolation_scope_denied"

    v_ro_allowed_exception = evaluate_policy(
        comp,
        agent_pol,
        ro_actor,
        ActionIntent(
            action_risk="internal_write",
            tool_name="record_finding",
            allowed_isolation_scopes=frozenset({"standard", "read_only"}),
        ),
    )
    assert v_ro_allowed_exception.decision == "allow"

    # 7. workspace_blind denies workspace/connector reads when scope contract omitted.
    blind_actor = ActorContext(
        agent_id="agt_3",
        agent_slug="researcher",
        isolation_scope="workspace_blind",
        task_id="tsk_1",
    )
    v_blind_read = evaluate_policy(
        comp,
        agent_pol,
        blind_actor,
        ActionIntent(action_risk="read", tool_name="workspace_read", target_path="README.md"),
    )
    assert v_blind_read.decision == "deny"
    assert v_blind_read.reason_code == "workspace_blind_access_denied"
    v_blind_conn = evaluate_policy(
        comp,
        agent_pol,
        blind_actor,
        ActionIntent(action_risk="read", tool_name="fetch", connector_slug="stripe"),
    )
    assert v_blind_conn.decision == "deny"
    assert v_blind_conn.reason_code == "workspace_blind_access_denied"

    # 8. Free-form connector read fails closed to proposal even without untrusted provenance!
    v_freeform_conn = evaluate_policy(
        comp,
        agent_pol,
        actor,
        ActionIntent(
            action_risk="read",
            tool_name="query",
            connector_slug="stripe",
            has_dynamic_freeform_args=True,
        ),
    )
    assert v_freeform_conn.decision == "require_proposal"
    assert v_freeform_conn.reason_code == "connector_freeform_read_requires_proposal"
