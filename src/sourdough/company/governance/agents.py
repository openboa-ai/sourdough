"""AI Employee Registry (AgentService) & configurable executive agent resolution."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, TypedDict, Unpack

if TYPE_CHECKING:
    from sourdough.company.budgets import (
        BudgetOverrideEntry,
        BudgetOverrideRequest,
        CompanyBudgetGuard,
    )

from sourdough.company.governance.audit import AuditEventInput, AuditService
from sourdough.company.governance.identity import (
    default_agent_scaffold,
    validate_or_allocate_identity,
)
from sourdough.company.governance.policy import (
    validate_resource_scope,
    verify_non_escalating_delegation,
)
from sourdough.company.governance.policy_service import is_board_actor, load_resolved_bindings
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
from sourdough.foundation.json_codec import dump_json

DEFAULT_EXECUTIVE_AGENT_ID = "ceo"
_AGENT_ID_RE = AGENT_ID_RE
_RESERVED_AGENT_PREFIXES = ("system", "board")


def _is_reserved_agent_id(agent_id: str) -> bool:
    return any(
        agent_id == pref or agent_id.startswith((f"{pref}-", f"{pref}_"))
        for pref in _RESERVED_AGENT_PREFIXES
    )


def resolve_executive_id(config: RuntimeConfig | None = None) -> str:
    """Return configured company.executive_agent_id, falling back to 'ceo'."""
    if config is None:
        return DEFAULT_EXECUTIVE_AGENT_ID
    raw = config.company.executive_agent_id.strip()
    return raw or DEFAULT_EXECUTIVE_AGENT_ID


def resolve_executive_from_provider(
    config_provider: Callable[[], RuntimeConfig] | None = None,
) -> str:
    """Resolve executive_agent_id from an optional live config_provider callback."""
    return resolve_executive_id(config_provider() if config_provider is not None else None)


def resolve_active_executive(
    uow: UnitOfWork,
    config: RuntimeConfig | None = None,
) -> str | None:
    """Return configured executive_agent_id iff that agent currently exists and is active."""
    exec_id = resolve_executive_id(config)
    agent = uow.agents.get(exec_id)
    if agent is not None and agent.status == "active":
        return exec_id
    return None


def resolve_active_executive_targets(
    state: StateStore,
    config: RuntimeConfig | None = None,
) -> tuple[str, ...]:
    """Return (executive_agent_id,) when the configured executive is active, else ()."""
    with state.begin_read() as ro:
        exec_id = resolve_active_executive(ro, config)
    return (exec_id,) if exec_id is not None else ()


@dataclass(frozen=True, slots=True)
class RetireAgentResult:
    """Atomic result of retiring an employee including orphaned active work & executive status."""

    agent: AgentRecord
    orphaned_work_ids: tuple[str, ...]
    ceo_active: bool
    executive_agent_id: str = DEFAULT_EXECUTIVE_AGENT_ID


@dataclass(frozen=True, slots=True)
class HireAgentInput:
    """Parameters for hiring a new autonomous AI employee."""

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
    budget_guard: CompanyBudgetGuard | None = None
    clock: Clock | None = None
    ids: IdGenerator | None = None


class AgentUpdateOptions(TypedDict, total=False):
    """Optional mutable fields accepted by AgentService.update."""

    execution_profile_ref: str | None
    mission: str | None
    role: str | None
    budget_override: BudgetOverrideRequest | None


@dataclass(frozen=True, slots=True)
class _HireContext:
    """Resolved hire transaction context shared across policy and lifecycle helpers."""

    req: HireAgentInput
    subject: str
    now_ns: int
    boundary_ids: tuple[str, ...]
    grant_ids: tuple[str, ...]


def _resolve_profile(config: RuntimeConfig, profile_ref: str) -> ExecutionProfileConfig:
    profile = config.execution_profiles.get(profile_ref)
    if profile is None:
        raise NotFoundError(
            f"ExecutionProfile '{profile_ref}' does not exist in RuntimeConfig.",
            hint="Inspect available execution_profiles via company.status.",
        )
    return profile


def _provision_default_lifecycle(
    uow: UnitOfWork,
    ctx: _HireContext,
    *,
    active_count: int,
    ids: IdGenerator,
) -> None:
    """Provision scoped sync-conflict sub and universal 2-rhythm timers."""
    agent_id = ctx.req.agent_id
    actor_id = ctx.req.actor_id
    now_ns = ctx.now_ns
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
                payload_json=dump_json(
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
                payload_json=dump_json(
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
        self._budget_guard: CompanyBudgetGuard | None = h.budget_guard

    @property
    def budget_guard(self) -> CompanyBudgetGuard | None:
        return self._budget_guard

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
        ctx: _HireContext,
        cfg: RuntimeConfig,
    ) -> None:
        delegator = load_resolved_bindings(uow, ctx.req.actor_id, now_ns=ctx.now_ns)
        for pid, kind in (
            *((p, "boundary") for p in ctx.boundary_ids),
            *((p, "grant") for p in ctx.grant_ids),
        ):
            k: Literal["boundary", "grant"] = "boundary" if kind == "boundary" else "grant"
            verify_non_escalating_delegation(
                delegator_bindings=delegator,
                candidate_statements=uow.policies.list_statements(pid),
                candidate_resource_scope=ctx.req.resource_scope,
                company_denied_actions=cfg.company.denied_actions,
                now_ns=ctx.now_ns,
                target_binding_kind=k,
            )

    def _bind_hire_policies(self, uow: UnitOfWork, ctx: _HireContext) -> None:
        groups: tuple[tuple[Literal["grant", "boundary"], tuple[str, ...], str], ...] = (
            ("boundary", ctx.boundary_ids, "hire_boundary"),
            ("grant", ctx.grant_ids, "hire_grant"),
        )
        for kind, pids, reason in groups:
            for pid in pids:
                uow.policies.bind_policy(
                    PolicyBindingRecord(
                        binding_id=self._ids.new_id("bnd"),
                        subject_id=ctx.subject,
                        policy_id=pid,
                        binding_kind=kind,
                        resource_scope=ctx.req.resource_scope,
                        granted_by=ctx.req.actor_id,
                        created_at_ns=ctx.now_ns,
                        reason=reason,
                    )
                )

    def hire(self, req: HireAgentInput) -> AgentRecord:
        """Hire an employee atomically: 4-field identity, boundary, repo scaffold & lifecycle."""
        if not _AGENT_ID_RE.match(req.agent_id):
            raise ValidationFailedError(
                f"Invalid agent_id '{req.agent_id}'. Must match ^[a-z][a-z0-9_-]{{1,47}}$.",
            )
        if _is_reserved_agent_id(req.agent_id):
            raise ValidationFailedError(
                f"Agent ID '{req.agent_id}' uses a reserved system/board identity prefix.",
                hint="Choose an employee agent_id that does not start with 'system' or 'board'.",
            )
        validate_resource_scope(req.resource_scope)
        cfg = self._config_provider()
        profile = _resolve_profile(cfg, req.execution_profile_ref)
        now_ns = self._clock.now_ns()
        is_board = is_board_actor(req.actor_id, cfg)
        if not is_board and not req.boundary_policy_ids:
            raise PolicyDeniedError(
                "Non-Board hiring MUST specify at least one contained boundary_policy_id."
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
            hire_ctx = _HireContext(
                req=req,
                subject=subject,
                now_ns=now_ns,
                boundary_ids=tuple(
                    self._resolve_policy_id(uow, p) for p in req.boundary_policy_ids
                ),
                grant_ids=tuple(self._resolve_policy_id(uow, p) for p in req.grant_policy_ids),
            )
            if not is_board:
                self._verify_hire_delegation(uow, hire_ctx, cfg)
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
            self._bind_hire_policies(uow, hire_ctx)
            _provision_default_lifecycle(
                uow, hire_ctx, active_count=len(active_agents), ids=self._ids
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
                initial_files=default_agent_scaffold(
                    agent.agent_id, agent.name, agent.role, agent.mission
                )
            )
        return agent

    def update(
        self,
        agent_id: str,
        *,
        actor_id: str,
        **opts: Unpack[AgentUpdateOptions],
    ) -> AgentRecord:
        """Update same-provider profile/mission/role & optional budget override atomically."""
        cfg = self._config_provider()
        now_ns = self._clock.now_ns()
        committed_override: tuple[str, BudgetOverrideEntry] | None = None
        with self._state.begin_write() as uow:
            existing = uow.agents.get(agent_id)
            if existing is None:
                raise NotFoundError(f"Agent '{agent_id}' not found.")
            if existing.status != "active":
                raise DomainRefused(f"Retired agent '{agent_id}' cannot be updated.")
            next_ref = opts.get("execution_profile_ref") or existing.execution_profile_ref
            profile = _resolve_profile(cfg, next_ref)
            if profile.adapter != existing.adapter or profile.provider != existing.provider:
                raise DomainRefused(
                    f"Cannot switch agent '{agent_id}' from "
                    f"{existing.adapter}/{existing.provider} to "
                    f"{profile.adapter}/{profile.provider} (immutable identity).",
                    hint="Retire this employee and hire a new employee for a different provider.",
                )
            raw_mission = opts.get("mission")
            raw_role = opts.get("role")
            next_mission = existing.mission if raw_mission is None else raw_mission
            next_role = existing.role if raw_role is None else raw_role.strip()
            updated = uow.agents.update_profile_and_mission(
                agent_id, execution_profile_ref=next_ref, mission=next_mission, role=next_role
            )
            budget_override = opts.get("budget_override")
            if budget_override is not None:
                if self._budget_guard is None:
                    raise DomainRefused("Budget guard is not configured on this Control Plane.")
                committed_override = self._budget_guard.prepare_override_in_uow(
                    uow, budget_override, now_ns=now_ns
                )
                updated = uow.agents.get(agent_id) or updated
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
        if committed_override is not None and self._budget_guard is not None:
            self._budget_guard.after_override_committed(
                committed_override[0], committed_override[1], actor_id=actor_id, now_ns=now_ns
            )
        return updated

    def executive_agent_id(self) -> str:
        return resolve_executive_id(self._config_provider())

    def retire(self, agent_id: str, *, actor_id: str, reason: str = "") -> RetireAgentResult:
        """Retire an employee, cancel timers/inbox, collect orphaned work & audit."""
        now_ns = self._clock.now_ns()
        cfg = self._config_provider()
        exec_id = resolve_executive_id(cfg)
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
            exec_active = resolve_active_executive(uow, cfg) is not None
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
            ceo_active=exec_active,
            executive_agent_id=exec_id,
        )


__all__ = [
    "DEFAULT_EXECUTIVE_AGENT_ID",
    "AgentService",
    "AgentServiceHooks",
    "HireAgentInput",
    "RetireAgentResult",
    "resolve_active_executive",
    "resolve_active_executive_targets",
    "resolve_executive_from_provider",
    "resolve_executive_id",
]
