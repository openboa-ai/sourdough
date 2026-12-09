"""Dynamic Policy Engine unit + Hypothesis property suites (REQ-AUTH-01..05)."""

from __future__ import annotations

import json
import pathlib
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from sourdough.company.governance import (
    AccessRequest,
    BindPolicyInput,
    PolicyService,
    PolicyServiceHooks,
    ResolvedBinding,
    can_action_possibly_be_allowed,
    evaluate_access,
    is_condition_subset,
    verify_non_escalating_delegation,
)
from sourdough.company.governance.audit import AuditService
from sourdough.company.governance.policy import condition_matches
from sourdough.foundation.config import ConfigManager
from sourdough.foundation.contracts.state_models import PolicyBindingRecord, PolicyStatementRecord
from sourdough.foundation.errors import PolicyDeniedError
from sourdough.foundation.storage import SqlStateStore


def _binding(
    bid: str,
    *,
    kind: str = "grant",
    scope: str = "*",
    expires_at_ns: int | None = None,
    revoked_at_ns: int | None = None,
) -> PolicyBindingRecord:
    return PolicyBindingRecord(
        binding_id=bid,
        subject_id="agent:worker",
        policy_id=f"pol-{bid}",
        binding_kind="boundary" if kind == "boundary" else "grant",
        resource_scope=scope,
        granted_by="board:owner",
        created_at_ns=10,
        expires_at_ns=expires_at_ns,
        revoked_at_ns=revoked_at_ns,
    )


def _stmt(
    sid: str,
    *,
    effect: str = "allow",
    action: str = "*",
    resource: str = "*",
    cond: dict[str, Any] | None = None,
) -> PolicyStatementRecord:
    return PolicyStatementRecord(
        statement_id=sid,
        policy_id="pol",
        effect="deny" if effect == "deny" else "allow",
        action_pattern=action,
        resource_pattern=resource,
        condition_json=json.dumps(cond or {}),
    )


def test_five_step_evaluator_single_binding_containment_and_boundary_intersection() -> None:
    # REQ-AUTH-03: Binding A grants work.* on channel:alpha, Binding B grants collab.* on *.
    # Requesting work.claim on channel:beta MUST BE DENIED (no cross-binding scope stitching!).
    b1 = ResolvedBinding(
        _binding("b1", kind="grant", scope="channel:alpha"),
        (_stmt("s1", action="work.*", resource="*"),),
    )
    b2 = ResolvedBinding(
        _binding("b2", kind="grant", scope="*"),
        (_stmt("s2", action="collab.*", resource="*"),),
    )
    denied = evaluate_access(
        AccessRequest("agent:worker", "work.claim", "channel:beta"),
        [b1, b2],
        now_ns=100,
    )
    assert denied.allowed is False
    assert denied.reason_code == "default_deny"

    # Inside single binding b1 scope -> ALLOWED.
    allowed = evaluate_access(
        AccessRequest("agent:worker", "work.claim", "channel:alpha"),
        [b1, b2],
        now_ns=100,
    )
    assert allowed.allowed is True

    # Adding a Permissions Boundary excluding work.claim -> DENIED even with broad grant.
    boundary = ResolvedBinding(
        _binding("bnd-1", kind="boundary", scope="*"),
        (_stmt("sb1", action="collab.*", resource="*"),),
    )
    blocked = evaluate_access(
        AccessRequest("agent:worker", "work.claim", "channel:alpha"),
        [b1, b2, boundary],
        now_ns=100,
    )
    assert blocked.allowed is False
    assert blocked.reason_code == "boundary_not_allowed"

    # Expired or revoked grant is ignored in Step 0.
    expired = ResolvedBinding(
        _binding("b-exp", kind="grant", scope="*", expires_at_ns=50),
        (_stmt("se", action="work.*"),),
    )
    assert (
        evaluate_access(AccessRequest("agent:worker", "work.claim"), [expired], now_ns=100).allowed
        is False
    )

    # Partial evaluation strips unauthorized & company-denied actions (REQ-AUTH-05).
    assert (
        can_action_possibly_be_allowed("collab.message.post", [b1, b2, boundary], now_ns=100)
        is True
    )
    assert can_action_possibly_be_allowed("work.claim", [b1, b2, boundary], now_ns=100) is False
    assert (
        can_action_possibly_be_allowed(
            "collab.message.post",
            [b1, b2, boundary],
            company_denied_actions=("collab.*",),
            now_ns=100,
        )
        is False
    )


def test_non_escalating_delegation_and_policy_service_persistence(tmp_path: pathlib.Path) -> None:
    cfg_mgr = ConfigManager(tmp_path / "config.json", environ={})
    state = SqlStateStore.from_data_dir(tmp_path / "db")
    audit = AuditService(state)
    svc = PolicyService(
        state=state,
        config_provider=lambda: cfg_mgr.get().config,
        hooks=PolicyServiceHooks(audit=audit),
    )
    try:
        # Board grants manager scoped connector.billing.pay with amount_minor <= 10000 in test env.
        mgr_pol = svc.upsert_policy(
            name="mgr-billing",
            description="Manager billing policy",
            statements=[
                _stmt(
                    "s-mgr",
                    action="connector.billing.*",
                    resource="connector:billing",
                    cond={"ledger_authority": "simulated", "amount_minor": {"lte": 10_000}},
                )
            ],
            actor_id="board:owner",
        )
        svc.bind_policy(
            BindPolicyInput(
                subject_id="agent:mgr",
                policy_id=mgr_pol.policy_id,
                binding_kind="grant",
                resource_scope="connector:billing",
                actor_id="board:owner",
            )
        )

        # Manager CAN delegate strictly narrower subset (amount_minor <= 5000, simulated).
        narrow = svc.upsert_policy(
            name="junior-billing",
            description="Junior narrowed billing",
            statements=[
                _stmt(
                    "s-jr",
                    action="connector.billing.pay",
                    resource="connector:billing",
                    cond={"ledger_authority": "simulated", "amount_minor": {"lte": 5_000}},
                )
            ],
            actor_id="agent:mgr",
        )
        svc.bind_policy(
            BindPolicyInput(
                subject_id="agent:junior",
                policy_id=narrow.policy_id,
                binding_kind="grant",
                resource_scope="connector:billing",
                actor_id="agent:mgr",
            )
        )

        # Manager CANNOT escalate ceiling (amount_minor <= 20000 -> PolicyDeniedError!).
        with pytest.raises(PolicyDeniedError):
            svc.upsert_policy(
                name="escalated-billing",
                description="Too high",
                statements=[
                    _stmt(
                        "s-esc",
                        action="connector.billing.pay",
                        resource="connector:billing",
                        cond={"ledger_authority": "simulated", "amount_minor": {"lte": 20_000}},
                    )
                ],
                actor_id="agent:mgr",
            )

        # Manager CANNOT grant authoritative ledger when only simulated granted.
        with pytest.raises(PolicyDeniedError):
            svc.upsert_policy(
                name="auth-billing",
                description="Authoritative escalation",
                statements=[
                    _stmt(
                        "s-auth",
                        action="connector.billing.pay",
                        resource="connector:billing",
                        cond={"ledger_authority": "authoritative", "amount_minor": {"lte": 1_000}},
                    )
                ],
                actor_id="agent:mgr",
            )

        # Junior allowed for 4000 in simulated internal_write, denied for 6000.
        assert (
            svc.authorize(
                actor_id="agent:junior",
                action="connector.billing.pay",
                resource="connector:billing",
                context={
                    "ledger_authority": "simulated",
                    "effect_class": "internal_write",
                    "amount_minor": 4_000,
                },
            ).allowed
            is True
        )
        assert (
            svc.authorize(
                actor_id="agent:junior",
                action="connector.billing.pay",
                resource="connector:billing",
                context={
                    "ledger_authority": "simulated",
                    "effect_class": "internal_write",
                    "amount_minor": 6_000,
                },
            ).allowed
            is False
        )
    finally:
        state.close()


_ACTIONS = st.sampled_from(["work.list", "work.claim", "collab.post", "ledger.post", "agent.hire"])
_ACTION_PATTERNS = st.sampled_from(["*", "work.*", "collab.*", "ledger.post", "agent.hire"])
_RESOURCES = st.sampled_from(["*", "channel:alpha", "channel:beta", "connector:billing"])


@settings(max_examples=120)
@given(
    action=_ACTIONS,
    resource=_RESOURCES,
    grant_patterns=st.lists(_ACTION_PATTERNS, min_size=0, max_size=4),
    deny_patterns=st.lists(_ACTION_PATTERNS, min_size=0, max_size=3),
    boundary_patterns=st.lists(_ACTION_PATTERNS, min_size=0, max_size=3),
    guardrail_denies=st.lists(_ACTION_PATTERNS, min_size=0, max_size=2),
)
def test_hypothesis_explicit_deny_always_wins_and_boundary_never_amplifies(
    action: str,
    resource: str,
    grant_patterns: list[str],
    deny_patterns: list[str],
    boundary_patterns: list[str],
    guardrail_denies: list[str],
) -> None:
    """Property: adding a deny or a boundary can NEVER flip DENY -> ALLOW (monotonicity)."""
    base_bindings: list[ResolvedBinding] = [
        ResolvedBinding(
            _binding(f"g-{i}", kind="grant", scope="*"),
            (_stmt(f"sg-{i}", effect="allow", action=pat),),
        )
        for i, pat in enumerate(grant_patterns)
    ]
    req = AccessRequest("agent:worker", action, resource)
    base_decision = evaluate_access(req, base_bindings, now_ns=100)

    # Adding company guardrails, explicit denies, and boundaries can only keep or restrict access.
    restricted = list(base_bindings)
    for i, pat in enumerate(deny_patterns):
        restricted.append(
            ResolvedBinding(
                _binding(f"d-{i}", kind="grant", scope="*"),
                (_stmt(f"sd-{i}", effect="deny", action=pat),),
            )
        )
    for i, pat in enumerate(boundary_patterns):
        restricted.append(
            ResolvedBinding(
                _binding(f"b-{i}", kind="boundary", scope="*"),
                (_stmt(f"sb-{i}", effect="allow", action=pat),),
            )
        )
    restricted_decision = evaluate_access(
        req, restricted, company_denied_actions=guardrail_denies, now_ns=100
    )
    if not base_decision.allowed:
        assert restricted_decision.allowed is False

    # Adding an unconditional explicit deny for `action` MUST always yield DENY.
    with_explicit_deny = [
        *restricted,
        ResolvedBinding(
            _binding("d-exact", kind="grant", scope="*"),
            (_stmt("sd-exact", effect="deny", action=action),),
        ),
    ]
    assert (
        evaluate_access(
            req, with_explicit_deny, company_denied_actions=guardrail_denies, now_ns=100
        ).allowed
        is False
    )


@settings(max_examples=120)
@given(
    parent_cap=st.integers(min_value=0, max_value=10_000),
    child_cap=st.integers(min_value=0, max_value=10_000),
    actual_amount=st.integers(min_value=-100, max_value=15_000),
    parent_envs=st.lists(
        st.sampled_from(["sandbox", "test", "live"]), min_size=1, max_size=3, unique=True
    ),
    child_env=st.sampled_from(["sandbox", "test", "live"]),
    actual_env=st.sampled_from(["sandbox", "test", "live"]),
)
def test_hypothesis_condition_subset_soundness_implication(
    parent_cap: int,
    child_cap: int,
    actual_amount: int,
    parent_envs: list[str],
    child_env: str,
    actual_env: str,
) -> None:
    """Property: if is_condition_subset(child, parent), then child(ctx) => parent(ctx) ALWAYS."""
    parent_cond = {"amount_minor": {"lte": parent_cap}, "env": {"in": parent_envs}}
    child_cond = {"amount_minor": {"lte": child_cap}, "env": child_env}
    ctx = {"amount_minor": actual_amount, "env": actual_env}

    if is_condition_subset(child_cond, parent_cond):
        if condition_matches(child_cond, ctx):
            assert condition_matches(parent_cond, ctx) is True

        # Soundness check through verify_non_escalating_delegation too.
        delegator = [
            ResolvedBinding(
                _binding("g-p", kind="grant"),
                (_stmt("sp", action="connector.pay.*", cond=parent_cond),),
            )
        ]
        verify_non_escalating_delegation(
            delegator_bindings=delegator,
            candidate_statements=[_stmt("sc", action="connector.pay.send", cond=child_cond)],
            candidate_resource_scope="*",
            now_ns=100,
        )
