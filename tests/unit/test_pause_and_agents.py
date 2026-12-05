"""Tests for OperationalPauseService (Kill Switch), AuditService & AgentService lifecycle."""

from __future__ import annotations

import pathlib

import pytest

from sourdough.company import (
    AgentService,
    AgentServiceHooks,
    AuditService,
    HireAgentInput,
    OperationalPauseService,
    PauseHooks,
    PolicyService,
    PolicyServiceHooks,
)
from sourdough.foundation.config import ConfigManager, ExecutionProfileConfig
from sourdough.foundation.contracts.proxy import ShiftPrincipal
from sourdough.foundation.contracts.state_models import PolicyStatementRecord
from sourdough.foundation.errors import DomainRefused, PolicyDeniedError, UnauthorizedError
from sourdough.foundation.storage import SqlStateStore
from sourdough.runtime.proxy import ShiftTokenRegistry
from sourdough.runtime.repos import LocalGitRepoStore


def test_operational_pause_persists_revokes_tokens_and_audits(tmp_path: pathlib.Path) -> None:
    state = SqlStateStore.from_data_dir(tmp_path / "db")
    audit = AuditService(state)
    tokens = ShiftTokenRegistry()
    pause_file = tmp_path / "state" / "pause_state.json"

    try:
        t1 = tokens.mint(ShiftPrincipal("inst-a", "ceo", "sh-1", 1, expires_at_ns=10**19))
        t2 = tokens.mint(ShiftPrincipal("inst-a", "fin", "sh-2", 1, expires_at_ns=10**19))
        assert tokens.verify(t1) is not None
        assert tokens.verify(t2) is not None

        svc = OperationalPauseService(
            state_path=pause_file,
            hooks=PauseHooks(
                revoke_all_tokens=tokens.revoke_all,
                revoke_agent_tokens=tokens.revoke_agent,
                audit=audit,
            ),
        )

        # Agent-scoped pause revokes ONLY ceo's token.
        st_ceo, rev = svc.engage("agent:ceo", reason="Review anomaly", actor_id="board:owner")
        assert st_ceo.scope == "agent:ceo"
        assert rev == 1
        with pytest.raises(UnauthorizedError):
            tokens.verify(t1)
        assert tokens.verify(t2) is not None
        assert svc.is_paused(agent_id="ceo") is not None
        assert svc.is_paused(agent_id="fin") is None

        # Persists cleanly across Control Plane restarts (0o600).
        reloaded = OperationalPauseService(state_path=pause_file)
        assert reloaded.is_paused(agent_id="ceo") is not None
        assert (pause_file.stat().st_mode & 0o777) == 0o600

        # Global company:all pause revokes remaining tokens and blocks all scopes.
        _, rev_all = svc.engage("company:all", reason="Emergency halt", actor_id="board:owner")
        assert rev_all == 1
        with pytest.raises(UnauthorizedError):
            tokens.verify(t2)
        assert svc.is_paused(agent_id="fin") is not None
        assert svc.is_paused(connector_name="billing") is not None

        assert svc.resume("company:all", actor_id="board:owner") is True
        assert svc.is_paused(agent_id="fin") is None
        assert len(audit.list_entries()) == 3
    finally:
        state.close()


def test_agent_service_hire_immutable_provider_boundary_and_retire(tmp_path: pathlib.Path) -> None:
    cfg_mgr = ConfigManager(tmp_path / "config.json", environ={})
    # Add a second same-provider profile and a cross-provider profile.
    snap = cfg_mgr.get()
    cfg_mgr.patch(
        {
            "execution_profiles": {
                "codex_fast": ExecutionProfileConfig(
                    adapter="acp", provider="openai_codex", model="gpt-6-luna"
                ).model_dump(mode="json"),
                "claude_main": ExecutionProfileConfig(
                    adapter="acp", provider="anthropic_claude", model="claude-sonnet"
                ).model_dump(mode="json"),
            }
        },
        base_hash=snap.base_hash,
    )
    state = SqlStateStore.from_data_dir(tmp_path / "db")
    repo = LocalGitRepoStore(tmp_path / "repo.git")
    repo.ensure_repo(initial_files={"CHARTER.md": b"# Charter\n"})
    audit = AuditService(state)
    tokens = ShiftTokenRegistry()
    policies = PolicyService(
        state=state,
        config_provider=lambda: cfg_mgr.get().config,
        hooks=PolicyServiceHooks(audit=audit),
    )
    agents = AgentService(
        state=state,
        config_provider=lambda: cfg_mgr.get().config,
        hooks=AgentServiceHooks(repo=repo, revoke_agent_tokens=tokens.revoke_agent, audit=audit),
    )

    try:
        ceo_pol = policies.upsert_policy(
            name="ceo-pol",
            description="CEO permissions",
            statements=[
                PolicyStatementRecord("s1", "p", "allow", "work.*"),
                PolicyStatementRecord("s2", "p", "allow", "agent.hire"),
            ],
            actor_id="board:owner",
        )
        ceo = agents.hire(
            HireAgentInput(
                agent_id="ceo",
                display_name="Executive Lead",
                mission="Deliver Charter",
                execution_profile_ref="default",
                actor_id="board:owner",
                grant_policy_ids=(ceo_pol.policy_id,),
            )
        )
        assert ceo.adapter == "acp"
        assert ceo.provider == "openai_codex"
        assert repo.read_file("agents/ceo/AGENTS.md") is not None

        # Same-provider profile update succeeds.
        updated = agents.update(
            "ceo",
            execution_profile_ref="codex_fast",
            mission="Updated mission",
            actor_id="board:owner",
        )
        assert updated.execution_profile_ref == "codex_fast"
        assert updated.mission == "Updated mission"

        # Cross-provider profile update MUST fail closed (REQ-AGT-03).
        with pytest.raises(DomainRefused, match="immutable identity"):
            agents.update("ceo", execution_profile_ref="claude_main", actor_id="board:owner")

        # Non-Board hire WITHOUT boundary_policy_ids MUST fail closed (REQ-AUTH-04).
        with pytest.raises(PolicyDeniedError, match="boundary_policy_id"):
            agents.hire(
                HireAgentInput(
                    agent_id="analyst",
                    display_name="Analyst",
                    mission="Analyze",
                    execution_profile_ref="default",
                    actor_id="agent:ceo",
                )
            )

        # Non-Board hire WITH contained boundary succeeds.
        worker_pol = policies.upsert_policy(
            name="worker-work",
            description="Work only",
            statements=[PolicyStatementRecord("sw1", "p", "allow", "work.*")],
            actor_id="agent:ceo",
        )
        analyst = agents.hire(
            HireAgentInput(
                agent_id="analyst",
                display_name="Analyst",
                mission="Analyze",
                execution_profile_ref="claude_main",
                actor_id="agent:ceo",
                boundary_policy_ids=(worker_pol.policy_id,),
                grant_policy_ids=(worker_pol.policy_id,),
            )
        )
        assert analyst.provider == "anthropic_claude"

        # Retire bumps fencing token and revokes active tokens.
        tok = tokens.mint(ShiftPrincipal("inst-a", "analyst", "sh-a", 1, expires_at_ns=10**19))
        retired = agents.retire("analyst", actor_id="board:owner", reason="Done")
        assert retired.agent.status == "retired"
        assert retired.agent.fencing_token == 2
        with pytest.raises(UnauthorizedError):
            tokens.verify(tok)
    finally:
        state.close()
