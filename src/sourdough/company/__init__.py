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
from sourdough.company.admin import (
    AdminHandlerDeps,
    BootstrapDeps,
    BootstrapRequest,
    CompanyAdminHandler,
    build_portable_export,
    load_template_bundle,
    run_bootstrap,
    write_export_bundle,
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
from sourdough.company.connectors import (
    BoundedViewCache,
    ConnectorService,
    ConnectorServiceHooks,
    PinnedSsrfHttpClient,
    RegisterConnectorInput,
    SecretStoreAuthContext,
    SsrfPolicy,
    compute_request_hash,
)
from sourdough.company.dispatcher import CompanyDispatcher, DispatcherHooks, DispatchOutcome
from sourdough.company.events import EventRouter, RouteStats, SourceRateLimit, resolve_recipients
from sourdough.company.gateway import ActionGateway, DynamicConnectorBridge
from sourdough.company.handlers import ActionSpec, CoreCatalogDeps, build_core_action_catalog
from sourdough.company.ledger import (
    FinancialSettledEvent,
    LedgerService,
    compute_api_cost_minor,
    deterministic_external_idempotency_key,
)
from sourdough.company.loop import ControlPlaneOrchestrator, OrchestratorDeps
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
    "AdminHandlerDeps",
    "AgentService",
    "AgentServiceHooks",
    "AuditEventInput",
    "AuditService",
    "BindPolicyInput",
    "BootstrapDeps",
    "BootstrapRequest",
    "BoundedViewCache",
    "ClaimedShiftBatch",
    "CompanyAdminHandler",
    "CompanyDispatcher",
    "ConnectorService",
    "ConnectorServiceHooks",
    "ControlPlaneOrchestrator",
    "CoreCatalogDeps",
    "CreateWorkInput",
    "DispatchOutcome",
    "DispatcherHooks",
    "DynamicConnectorBridge",
    "EventRouter",
    "FinancialSettledEvent",
    "HireAgentInput",
    "InboxCoordinator",
    "LedgerService",
    "MessengerService",
    "OperationalPauseService",
    "OrchestratorDeps",
    "PauseHooks",
    "PinnedSsrfHttpClient",
    "PolicyService",
    "PolicyServiceHooks",
    "PostMessageInput",
    "PostMessageResult",
    "RegisterConnectorInput",
    "ResolvedBinding",
    "RouteStats",
    "ScheduleTimerInput",
    "SecretStoreAuthContext",
    "SourceRateLimit",
    "SsrfPolicy",
    "TimerScheduler",
    "UpdateWorkInput",
    "WorkBoardService",
    "WorkItemDetails",
    "build_core_action_catalog",
    "build_portable_export",
    "can_action_possibly_be_allowed",
    "compute_api_cost_minor",
    "compute_request_hash",
    "deterministic_external_idempotency_key",
    "evaluate_access",
    "load_template_bundle",
    "resolve_recipients",
    "run_bootstrap",
    "verify_non_escalating_delegation",
    "write_export_bundle",
]
