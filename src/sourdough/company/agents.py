"""AI Employee Registry (AgentService): immutable (adapter, provider), hiring & retirement."""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Literal

from sourdough.company.access.delegation import verify_non_escalating_delegation
from sourdough.company.access.matcher import validate_resource_scope
from sourdough.company.access.service import is_board_actor, load_resolved_bindings
from sourdough.company.audit import AuditEventInput, AuditService
from sourdough.company.identity_catalog import validate_or_allocate_identity
from sourdough.company.scheduler.timers import compute_next_cron_ns
from sourdough.foundation.config import ExecutionProfileConfig, RuntimeConfig
from sourdough.foundation.contracts.repos import RepoStore
from sourdough.foundation.contracts.state import StateStore, UnitOfWork
from sourdough.foundation.contracts.state_models import (
    AgentRecord,
    AgentStatus,
    EventSubscriptionRecord,
    PolicyBindingRecord,
    TimerRecord,
)
from sourdough.foundation.contracts.types import (
    AGENT_ID_RE,
    Clock,
    IdGenerator,
    SystemClock,
    UuidIdGenerator,
)
from sourdough.foundation.errors import (
    DomainRefused,
    NotFoundError,
    PolicyDeniedError,
    ValidationFailedError,
)

_AGENT_ID_RE = AGENT_ID_RE


@dataclass(frozen=True, slots=True)
class RetireAgentResult:
    """Atomic result of retiring an employee including orphaned active work & CEO status."""

    agent: AgentRecord
    orphaned_work_ids: tuple[str, ...]
    ceo_active: bool


@dataclass(frozen=True, slots=True)
class HireAgentInput:
    """Parameters for hiring a new autonomous AI employee (REQ-AGT-03, REQ-AUTH-04, ADR-40)."""

    agent_id: str
    mission: str
    execution_profile_ref: str
    actor_id: str
    name: str | None = None
    role: str = ""
    avatar_type: str | None = None
    avatar_color: str | None = None
    grant_policy_ids: tuple[str, ...] = ()
    boundary_policy_ids: tuple[str, ...] = ()
    resource_scope: str = "*"


@dataclass(frozen=True, slots=True)
class AgentServiceHooks:
    """Optional collaborator hooks for AgentService."""

    repo: RepoStore | None = None
    revoke_agent_tokens: Callable[[str], int] | None = None
    destroy_agent_sandbox: Callable[[str], int] | None = None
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


def _default_agent_scaffold(
    agent_id: str, name: str, role: str = "", mission: str = ""
) -> dict[str, bytes]:
    header = f"# {name} (`{agent_id}`)" + (f" — {role}" if role else "")
    mission_note = mission.strip() or "Deliver CHARTER.md within your authorized policy boundary."
    return {
        f"agents/{agent_id}/AGENTS.md": (
            f"{header} Operating Manual\n\n"
            "Personal operating playbook owned 100% by this employee "
            "(keep <= 200 lines / 16 KiB).\n\n"
            f"## Role & Mission\n- {mission_note}\n\n"
            "## Operating Habits\n"
            "- Inherit and apply company shared skills in `/repo/.agents/skills/` "
            "(`code-mode-batching`, `work-execution-protocol`, `proactive-operations`, "
            "`financial-reconciliation`).\n"
            "- On periodic `work-checkin` wakes, follow `proactive-operations/SKILL.md`: advance "
            "unblocked work or parallel tracks when blocked on Board; exit `NO_OP` when idle.\n"
            "- Register any role-specific recurring cadence yourself via `timer.set`.\n"
            "- Keep durable learnings in `MEMORY.md`, daily observations in `memory/daily/`, "
            "deep notes in `memory/topics/`, checkpoints in `state/progress.json`, and personal "
            "reusable workflows in `.agents/skills/`.\n"
        ).encode(),
        f"agents/{agent_id}/MEMORY.md": (
            f"{header} Curated Memory\n\n"
            "High-signal durable facts, decisions & verified lessons "
            "(keep <= 200 lines / 16 KiB).\n\n"
            "## Facts & Conventions\n\n"
            "## Verified Lessons\n\n"
            "## Skill References\n"
        ).encode(),
        f"agents/{agent_id}/memory/daily/.gitkeep": b"",
        f"agents/{agent_id}/memory/topics/.gitkeep": b"",
        f"agents/{agent_id}/state/progress.json": (
            json.dumps({"schema_version": 1, "active_work_id": None, "notes": []}, indent=2) + "\n"
        ).encode(),
        f"agents/{agent_id}/.agents/skills/.gitkeep": b"",
    }


def _provision_default_lifecycle(
    uow: UnitOfWork,
    *,
    agent_id: str,
    actor_id: str,
    active_count: int,
    now_ns: int,
    ids: IdGenerator,
) -> None:
    """Provision scoped sync-conflict sub and universal 2-rhythm timers."""
    uow.scheduler.upsert_subscription(
        EventSubscriptionRecord(
            subscription_id=ids.new_id("sub"),
            agent_id=agent_id,
            label="sync-conflicts",
            topic_pattern="agent.sync_conflict",
            resource_filter=f"agent:{agent_id}",
            enabled=True,
            assigned_by=actor_id,
            created_at_ns=now_ns,
            updated_at_ns=now_ns,
        )
    )
    existing_labels = {
        t.label for t in uow.scheduler.list_timers(agent_id=agent_id, status="active")
    }
    if "work-checkin" not in existing_labels:
        checkin_min = (active_count * 11) % 60
        checkin_cron = f"{checkin_min} */4 * * *"
        checkin_due = compute_next_cron_ns(checkin_cron, "UTC", after_ns=now_ns)
        uow.scheduler.upsert_timer(
            TimerRecord(
                timer_id=f"tmr_checkin_{agent_id}",
                agent_id=agent_id,
                kind="recurring",
                label="work-checkin",
                due_at_ns=checkin_due,
                timezone="UTC",
                payload_json=json.dumps(
                    {"kind": "work_checkin", "skill": "proactive-operations"}, sort_keys=True
                ),
                status="active",
                fire_count=0,
                created_by=actor_id,
                created_at_ns=now_ns,
                updated_at_ns=now_ns,
                cron_expr=checkin_cron,
            )
        )
    if "dreaming" not in existing_labels:
        dream_min = (active_count * 7) % 60
        dream_cron = f"{dream_min} 3 * * *"
        dream_due = compute_next_cron_ns(dream_cron, "UTC", after_ns=now_ns)
        uow.scheduler.upsert_timer(
            TimerRecord(
                timer_id=f"tmr_dream_{agent_id}",
                agent_id=agent_id,
                kind="recurring",
                label="dreaming",
                due_at_ns=dream_due,
                timezone="UTC",
                payload_json=json.dumps(
                    {"topic": "memory.consolidation_due", "min_shifts": 3}, sort_keys=True
                ),
                status="active",
                fire_count=0,
                created_by=actor_id,
                created_at_ns=now_ns,
                updated_at_ns=now_ns,
                cron_expr=dream_cron,
            )
        )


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
        self._destroy_sandbox = h.destroy_agent_sandbox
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

    def configured_profile_names(self) -> frozenset[str]:
        """Return currently configured execution_profile keys from RuntimeConfig."""
        return frozenset(self._config_provider().execution_profiles.keys())

    def _resolve_policy_id(self, uow: UnitOfWork, ref: str) -> str:
        pol = uow.policies.get_policy(ref) or uow.policies.get_policy_by_name(ref)
        if pol is None:
            raise NotFoundError(
                f"Policy '{ref}' not found.",
                hint="Call policy.list to inspect available policy_id and policy name values.",
            )
        return pol.policy_id

    def _verify_hire_delegation(
        self,
        uow: UnitOfWork,
        req: HireAgentInput,
        cfg: RuntimeConfig,
        now_ns: int,
        *,
        boundary_ids: tuple[str, ...],
        grant_ids: tuple[str, ...],
    ) -> None:
        delegator = load_resolved_bindings(uow, req.actor_id, now_ns=now_ns)
        for pid, kind in (
            *((p, "boundary") for p in boundary_ids),
            *((p, "grant") for p in grant_ids),
        ):
            k: Literal["boundary", "grant"] = "boundary" if kind == "boundary" else "grant"
            verify_non_escalating_delegation(
                delegator_bindings=delegator,
                candidate_statements=uow.policies.list_statements(pid),
                candidate_resource_scope=req.resource_scope,
                company_denied_actions=cfg.company.denied_actions,
                now_ns=now_ns,
                target_binding_kind=k,
            )

    def _bind_hire_policies(
        self,
        uow: UnitOfWork,
        req: HireAgentInput,
        subject: str,
        now_ns: int,
        *,
        boundary_ids: tuple[str, ...],
        grant_ids: tuple[str, ...],
    ) -> None:
        groups: tuple[tuple[Literal["grant", "boundary"], tuple[str, ...], str], ...] = (
            ("boundary", boundary_ids, "hire_boundary"),
            ("grant", grant_ids, "hire_grant"),
        )
        for kind, pids, reason in groups:
            for pid in pids:
                uow.policies.bind_policy(
                    PolicyBindingRecord(
                        binding_id=self._ids.new_id("bnd"),
                        subject_id=subject,
                        policy_id=pid,
                        binding_kind=kind,
                        resource_scope=req.resource_scope,
                        granted_by=req.actor_id,
                        created_at_ns=now_ns,
                        reason=reason,
                    )
                )

    def hire(self, req: HireAgentInput) -> AgentRecord:
        """Hire an employee atomically: 4-field identity, boundary, repo scaffold & lifecycle."""
        if not _AGENT_ID_RE.match(req.agent_id):
            raise ValidationFailedError(
                f"Invalid agent_id '{req.agent_id}'. Must match ^[a-z][a-z0-9_-]{{1,47}}$.",
            )
        validate_resource_scope(req.resource_scope)
        cfg = self._config_provider()
        profile = _resolve_profile(cfg, req.execution_profile_ref)
        now_ns = self._clock.now_ns()
        is_board = is_board_actor(req.actor_id, cfg)
        if not is_board and not req.boundary_policy_ids:
            raise PolicyDeniedError(
                "Non-Board hiring MUST specify at least one contained boundary_policy_id "
                "(REQ-AUTH-04)."
            )
        if bool(req.avatar_type) != bool(req.avatar_color):
            raise ValidationFailedError(
                "Explicit avatar requires both 'type' and 'color' (or omit both for auto-assign)."
            )
        requested_name = (req.name or "").strip() or None
        requested_avatar = (
            (req.avatar_type, req.avatar_color) if req.avatar_type and req.avatar_color else None
        )
        subject = f"agent:{req.agent_id}"

        with self._state.begin_write() as uow:
            boundary_ids = tuple(self._resolve_policy_id(uow, p) for p in req.boundary_policy_ids)
            grant_ids = tuple(self._resolve_policy_id(uow, p) for p in req.grant_policy_ids)
            if not is_board:
                self._verify_hire_delegation(
                    uow, req, cfg, now_ns, boundary_ids=boundary_ids, grant_ids=grant_ids
                )
            active_agents = uow.agents.list(status="active")
            ident = validate_or_allocate_identity(
                active_agents,
                requested_name=requested_name,
                requested_avatar=requested_avatar,
            )
            agent = AgentRecord(
                agent_id=req.agent_id,
                name=ident.name,
                role=req.role.strip(),
                avatar_type=ident.avatar_type,
                avatar_color=ident.avatar_color,
                agent_dir=f"agents/{req.agent_id}",
                mission=req.mission,
                adapter=profile.adapter,
                provider=profile.provider,
                execution_profile_ref=req.execution_profile_ref,
                fencing_token=1,
                status="active",
                created_at_ns=now_ns,
            )
            uow.agents.insert(agent)
            self._bind_hire_policies(
                uow, req, subject, now_ns, boundary_ids=boundary_ids, grant_ids=grant_ids
            )
            _provision_default_lifecycle(
                uow,
                agent_id=agent.agent_id,
                actor_id=req.actor_id,
                active_count=len(active_agents),
                now_ns=now_ns,
                ids=self._ids,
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
                            "name": agent.name,
                            "role": agent.role,
                            "avatar_type": agent.avatar_type,
                            "avatar_color": agent.avatar_color,
                            "adapter": agent.adapter,
                            "provider": agent.provider,
                            "profile": agent.execution_profile_ref,
                        },
                    ),
                    now_ns=now_ns,
                )
            uow.commit()

        if self._repo is not None:
            self._repo.ensure_repo(
                initial_files=_default_agent_scaffold(
                    agent.agent_id, agent.name, agent.role, agent.mission
                )
            )
        return agent

    def update(
        self,
        agent_id: str,
        *,
        execution_profile_ref: str | None = None,
        mission: str | None = None,
        role: str | None = None,
        actor_id: str,
    ) -> AgentRecord:
        """Update execution_profile_ref (same adapter/provider ONLY), mission, and/or role."""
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
            next_role = existing.role if role is None else role.strip()
            updated = uow.agents.update_profile_and_mission(
                agent_id, execution_profile_ref=next_ref, mission=next_mission, role=next_role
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
                        metadata={"profile": next_ref, "role": next_role},
                    ),
                    now_ns=now_ns,
                )
            uow.commit()
            return updated

    def retire(self, agent_id: str, *, actor_id: str, reason: str = "") -> RetireAgentResult:
        """Retire an employee, cancel timers/inbox, collect orphaned work & audit (ADR-46)."""
        now_ns = self._clock.now_ns()
        with self._state.begin_write() as uow:
            retired = uow.agents.retire(agent_id, retired_at_ns=now_ns)
            cancelled_timers = 0
            for timer in uow.scheduler.list_timers(agent_id=agent_id, status="active", limit=500):
                uow.scheduler.update_timer_schedule(
                    timer.timer_id,
                    due_at_ns=timer.due_at_ns,
                    status="cancelled",
                    fire_count=timer.fire_count,
                    updated_at_ns=now_ns,
                )
                cancelled_timers += 1
            cancelled_inbox = 0
            for item in uow.scheduler.list_inbox_items(agent_id=agent_id, limit=500):
                if item.state in {"queued", "batched"}:
                    uow.scheduler.cancel_inbox_item(item.item_id, now_ns=now_ns)
                    cancelled_inbox += 1
            orphaned_ids = tuple(
                w.work_id
                for w in uow.collab.list_work_items(assignee_id=retired.agent_id, limit=200)
                if w.status in {"open", "in_progress", "needs_input", "blocked", "in_review"}
            )
            ceo = uow.agents.get("ceo")
            ceo_active = ceo is not None and ceo.status == "active"
            if self._audit is not None:
                self._audit.record_in_uow(
                    uow,
                    AuditEventInput(
                        actor_id=actor_id,
                        action="agent.retire",
                        resource=f"agent:{agent_id}",
                        outcome="allowed",
                        reason_code="agent_retired",
                        metadata={
                            "reason": reason,
                            "fencing_token": retired.fencing_token,
                            "cancelled_timers": cancelled_timers,
                            "cancelled_inbox": cancelled_inbox,
                            "orphaned_work_count": len(orphaned_ids),
                        },
                    ),
                    now_ns=now_ns,
                )
            uow.commit()
        if self._revoke_agent is not None:
            self._revoke_agent(agent_id)
        if self._destroy_sandbox is not None:
            self._destroy_sandbox(agent_id)
        return RetireAgentResult(
            agent=retired,
            orphaned_work_ids=orphaned_ids,
            ceo_active=ceo_active,
        )
