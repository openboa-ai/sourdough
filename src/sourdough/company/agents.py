"""AI Employee Registry (AgentService): immutable (adapter, provider), hiring & retirement."""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from sourdough.company.access.delegation import verify_non_escalating_delegation
from sourdough.company.access.service import is_board_actor, load_resolved_bindings
from sourdough.company.audit import AuditEventInput, AuditService
from sourdough.foundation.config import ExecutionProfileConfig, RuntimeConfig
from sourdough.foundation.contracts.repos import RepoStore
from sourdough.foundation.contracts.state import StateStore
from sourdough.foundation.contracts.state_models import (
    AgentRecord,
    AgentStatus,
    PolicyBindingRecord,
)
from sourdough.foundation.contracts.types import Clock, IdGenerator, SystemClock, UuidIdGenerator
from sourdough.foundation.errors import (
    DomainRefused,
    NotFoundError,
    PolicyDeniedError,
    ValidationFailedError,
)

_AGENT_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{1,47}$")


@dataclass(frozen=True, slots=True)
class HireAgentInput:
    """Parameters for hiring a new autonomous AI employee (REQ-AGT-03, REQ-AUTH-04)."""

    agent_id: str
    display_name: str
    mission: str
    execution_profile_ref: str
    actor_id: str
    grant_policy_ids: tuple[str, ...] = ()
    boundary_policy_ids: tuple[str, ...] = ()
    resource_scope: str = "*"


@dataclass(frozen=True, slots=True)
class AgentServiceHooks:
    """Optional collaborator hooks for AgentService."""

    repo: RepoStore | None = None
    revoke_agent_tokens: Callable[[str], int] | None = None
    audit: AuditService | None = None
    clock: Clock | None = None
    ids: IdGenerator | None = None


def _resolve_profile(config: RuntimeConfig, profile_ref: str) -> ExecutionProfileConfig:
    profile = config.execution_profiles.get(profile_ref)
    if profile is None:
        raise NotFoundError(
            f"ExecutionProfile '{profile_ref}' does not exist in RuntimeConfig.",
            hint="Inspect available execution_profiles via config.get.",
        )
    return profile


def _default_agent_scaffold(agent_id: str, display_name: str) -> dict[str, bytes]:
    return {
        f"agents/{agent_id}/AGENTS.md": (
            f"# {display_name} (`{agent_id}`) Operating Manual\n\n"
            "Personal operating playbook owned 100% by this employee.\n"
        ).encode(),
        f"agents/{agent_id}/MEMORY.md": (
            f"# {display_name} (`{agent_id}`) Curated Memory\n\n"
            "High-signal durable facts & lessons (keep <= 200 lines / 16 KiB).\n"
        ).encode(),
    }


class AgentService:
    """Manages autonomous AI employee lifecycle with immutable provider binding & SoD."""

    def __init__(
        self,
        *,
        state: StateStore,
        config_provider: Callable[[], RuntimeConfig],
        hooks: AgentServiceHooks | None = None,
    ) -> None:
        h = hooks or AgentServiceHooks()
        self._state = state
        self._config_provider = config_provider
        self._repo = h.repo
        self._revoke_agent = h.revoke_agent_tokens
        self._audit = h.audit
        self._clock: Clock = h.clock or SystemClock()
        self._ids: IdGenerator = h.ids or UuidIdGenerator()

    def get(self, agent_id: str) -> AgentRecord:
        with self._state.begin_read() as ro:
            agent = ro.agents.get(agent_id)
        if agent is None:
            raise NotFoundError(f"Agent '{agent_id}' not found.")
        return agent

    def list(self, *, status: AgentStatus | None = None) -> Sequence[AgentRecord]:
        with self._state.begin_read() as ro:
            return ro.agents.list(status=status)

    def hire(self, req: HireAgentInput) -> AgentRecord:
        """Hire an employee with immutable (adapter, provider) and non-escalating boundary."""
        if not _AGENT_ID_RE.match(req.agent_id):
            raise ValidationFailedError(
                f"Invalid agent_id '{req.agent_id}'. Must match ^[a-z][a-z0-9_-]{{1,47}}$.",
            )
        cfg = self._config_provider()
        profile = _resolve_profile(cfg, req.execution_profile_ref)
        now_ns = self._clock.now_ns()
        is_board = is_board_actor(req.actor_id, cfg)
        if not is_board and not req.boundary_policy_ids:
            raise PolicyDeniedError(
                "Non-Board hiring MUST specify at least one contained boundary_policy_id "
                "(REQ-AUTH-04)."
            )

        agent = AgentRecord(
            agent_id=req.agent_id,
            display_name=req.display_name.strip() or req.agent_id,
            agent_dir=f"agents/{req.agent_id}",
            mission=req.mission,
            adapter=profile.adapter,
            provider=profile.provider,
            execution_profile_ref=req.execution_profile_ref,
            fencing_token=1,
            status="active",
            created_at_ns=now_ns,
        )
        subject = f"agent:{req.agent_id}"

        with self._state.begin_write() as uow:
            if not is_board:
                delegator = load_resolved_bindings(uow, req.actor_id, now_ns=now_ns)
                for pid in (*req.boundary_policy_ids, *req.grant_policy_ids):
                    if uow.policies.get_policy(pid) is None:
                        raise NotFoundError(f"Policy '{pid}' not found.")
                    verify_non_escalating_delegation(
                        delegator_bindings=delegator,
                        candidate_statements=uow.policies.list_statements(pid),
                        candidate_resource_scope=req.resource_scope,
                        company_denied_actions=cfg.company.denied_actions,
                        now_ns=now_ns,
                    )
            uow.agents.insert(agent)
            for pid in req.boundary_policy_ids:
                uow.policies.bind_policy(
                    PolicyBindingRecord(
                        binding_id=self._ids.new_id("bnd"),
                        subject_id=subject,
                        policy_id=pid,
                        binding_kind="boundary",
                        resource_scope=req.resource_scope,
                        granted_by=req.actor_id,
                        created_at_ns=now_ns,
                        reason="hire_boundary",
                    )
                )
            for pid in req.grant_policy_ids:
                uow.policies.bind_policy(
                    PolicyBindingRecord(
                        binding_id=self._ids.new_id("bnd"),
                        subject_id=subject,
                        policy_id=pid,
                        binding_kind="grant",
                        resource_scope=req.resource_scope,
                        granted_by=req.actor_id,
                        created_at_ns=now_ns,
                        reason="hire_grant",
                    )
                )
            if self._audit is not None:
                self._audit.record_in_uow(
                    uow,
                    AuditEventInput(
                        actor_id=req.actor_id,
                        action="agent.hire",
                        resource=subject,
                        outcome="allowed",
                        reason_code="agent_hired",
                        metadata={
                            "adapter": agent.adapter,
                            "provider": agent.provider,
                            "profile": agent.execution_profile_ref,
                        },
                    ),
                    now_ns=now_ns,
                )
            uow.commit()

        if self._repo is not None:
            self._ensure_agent_dir_scaffold(agent)
        return agent

    def _ensure_agent_dir_scaffold(self, agent: AgentRecord) -> None:
        assert self._repo is not None
        self._repo.ensure_repo(
            initial_files=_default_agent_scaffold(agent.agent_id, agent.display_name)
        )

    def update(
        self,
        agent_id: str,
        *,
        execution_profile_ref: str | None = None,
        mission: str | None = None,
        actor_id: str,
    ) -> AgentRecord:
        """Update execution_profile_ref (same adapter/provider ONLY) and/or mission."""
        cfg = self._config_provider()
        now_ns = self._clock.now_ns()
        with self._state.begin_write() as uow:
            existing = uow.agents.get(agent_id)
            if existing is None:
                raise NotFoundError(f"Agent '{agent_id}' not found.")
            if existing.status != "active":
                raise DomainRefused(f"Retired agent '{agent_id}' cannot be updated.")
            next_ref = execution_profile_ref or existing.execution_profile_ref
            profile = _resolve_profile(cfg, next_ref)
            if profile.adapter != existing.adapter or profile.provider != existing.provider:
                raise DomainRefused(
                    f"Cannot switch agent '{agent_id}' from "
                    f"{existing.adapter}/{existing.provider} to "
                    f"{profile.adapter}/{profile.provider} (immutable identity, REQ-AGT-03).",
                    hint="Retire this employee and hire a new employee for a different provider.",
                )
            next_mission = existing.mission if mission is None else mission
            updated = uow.agents.update_profile_and_mission(
                agent_id, execution_profile_ref=next_ref, mission=next_mission
            )
            if self._audit is not None:
                self._audit.record_in_uow(
                    uow,
                    AuditEventInput(
                        actor_id=actor_id,
                        action="agent.update",
                        resource=f"agent:{agent_id}",
                        outcome="allowed",
                        reason_code="agent_updated",
                        metadata={"profile": next_ref},
                    ),
                    now_ns=now_ns,
                )
            uow.commit()
            return updated

    def retire(self, agent_id: str, *, actor_id: str, reason: str = "") -> AgentRecord:
        """Retire an employee, bump fencing_token, revoke active ShiftTokens, and audit."""
        now_ns = self._clock.now_ns()
        with self._state.begin_write() as uow:
            retired = uow.agents.retire(agent_id, retired_at_ns=now_ns)
            if self._audit is not None:
                self._audit.record_in_uow(
                    uow,
                    AuditEventInput(
                        actor_id=actor_id,
                        action="agent.retire",
                        resource=f"agent:{agent_id}",
                        outcome="allowed",
                        reason_code="agent_retired",
                        metadata={"reason": reason, "fencing_token": retired.fencing_token},
                    ),
                    now_ns=now_ns,
                )
            uow.commit()
        if self._revoke_agent is not None:
            self._revoke_agent(agent_id)
        return retired
