"""Sourdough Company OS domain package (Tier 1, strict DIP over foundation/contracts/)."""

from sourdough.company.access import (
    AccessDecision,
    AccessRequest,
    BindPolicyInput,
    PolicyService,
    PolicyServiceHooks,
    ResolvedBinding,
    can_action_possibly_be_allowed,
    evaluate_access,
    verify_non_escalating_delegation,
)
from sourdough.company.agents import AgentService, AgentServiceHooks, HireAgentInput
from sourdough.company.audit import AuditEventInput, AuditService
from sourdough.company.dispatcher import CompanyDispatcher, DispatcherHooks, DispatchOutcome
from sourdough.company.events import EventRouter, RouteStats, SourceRateLimit, resolve_recipients
from sourdough.company.pause import OperationalPauseService, PauseHooks
from sourdough.company.scheduler import (
    ClaimedShiftBatch,
    InboxCoordinator,
    ScheduleTimerInput,
    TimerScheduler,
)

__all__ = [
    "AccessDecision",
    "AccessRequest",
    "AgentService",
    "AgentServiceHooks",
    "AuditEventInput",
    "AuditService",
    "BindPolicyInput",
    "ClaimedShiftBatch",
    "CompanyDispatcher",
    "DispatchOutcome",
    "DispatcherHooks",
    "EventRouter",
    "HireAgentInput",
    "InboxCoordinator",
    "OperationalPauseService",
    "PauseHooks",
    "PolicyService",
    "PolicyServiceHooks",
    "ResolvedBinding",
    "RouteStats",
    "ScheduleTimerInput",
    "SourceRateLimit",
    "TimerScheduler",
    "can_action_possibly_be_allowed",
    "evaluate_access",
    "resolve_recipients",
    "verify_non_escalating_delegation",
]
