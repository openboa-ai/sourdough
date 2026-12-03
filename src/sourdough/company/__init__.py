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
from sourdough.company.collab import (
    CreateWorkInput,
    MessengerService,
    PostMessageInput,
    PostMessageResult,
    UpdateWorkInput,
    WorkBoardService,
    WorkItemDetails,
)
from sourdough.company.dispatcher import CompanyDispatcher, DispatcherHooks, DispatchOutcome
from sourdough.company.events import EventRouter, RouteStats, SourceRateLimit, resolve_recipients
from sourdough.company.gateway import ActionGateway, DynamicConnectorBridge
from sourdough.company.handlers import ActionSpec, CoreCatalogDeps, build_core_action_catalog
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
    "ActionGateway",
    "ActionSpec",
    "AgentService",
    "AgentServiceHooks",
    "AuditEventInput",
    "AuditService",
    "BindPolicyInput",
    "ClaimedShiftBatch",
    "CompanyDispatcher",
    "CoreCatalogDeps",
    "CreateWorkInput",
    "DispatchOutcome",
    "DispatcherHooks",
    "DynamicConnectorBridge",
    "EventRouter",
    "HireAgentInput",
    "InboxCoordinator",
    "MessengerService",
    "OperationalPauseService",
    "PauseHooks",
    "PolicyService",
    "PolicyServiceHooks",
    "PostMessageInput",
    "PostMessageResult",
    "ResolvedBinding",
    "RouteStats",
    "ScheduleTimerInput",
    "SourceRateLimit",
    "TimerScheduler",
    "UpdateWorkInput",
    "WorkBoardService",
    "WorkItemDetails",
    "build_core_action_catalog",
    "can_action_possibly_be_allowed",
    "evaluate_access",
    "resolve_recipients",
    "verify_non_escalating_delegation",
]
