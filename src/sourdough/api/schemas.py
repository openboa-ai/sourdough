"""Strict Pydantic v2 request schemas (`extra='forbid'`) for `/api/v1` endpoints."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from sourdough.domain.types import (
    AgentStatus,
    CompanyStatus,
    ConnectorKind,
    FulfillmentStatus,
    PresenceState,
    ProposalActionKind,
    ProposalStatus,
    SecretScope,
    StopKind,
    TriggerKind,
    WorkPriority,
    WorkStatus,
    WritePolicy,
)


class StrictModel(BaseModel):
    """Base DTO rejecting unknown fields (`extra='forbid'`)."""

    model_config = ConfigDict(extra="forbid")


class InitCompanyRequest(StrictModel):
    """`POST /api/v1/company/init` payload."""

    name: str = Field(min_length=1, max_length=120)
    charter_md: str = "# Company Charter\n"


class UpdatePolicyRequest(StrictModel):
    """`PUT /api/v1/company/policy` payload."""

    policy: dict[str, object]


class PauseCompanyRequest(StrictModel):
    """`POST /api/v1/company/pause` payload."""

    reason: str = "Founder pause"


class AttachWorkspaceRequest(StrictModel):
    """`POST /api/v1/workspaces` payload."""

    slug: str
    root_path: str
    kind: Literal["git", "directory"] = "git"
    default_branch: str = "main"


class UpdateWorkspaceRequest(StrictModel):
    """`PATCH /api/v1/workspaces/{workspace_id}` payload."""

    enabled: bool | None = None
    default_branch: str | None = None


class WriteProtectedFileRequest(StrictModel):
    """`PUT /api/v1/workspaces/{slug}/protected-file` payload."""

    path: str
    content: str
    reason: str = "Founder protected file update"


class CreateAgentRequest(StrictModel):
    """`POST /api/v1/agents` payload."""

    slug: str
    name: str
    mandate: str = ""
    harness: str
    model: str
    harness_options: dict[str, object] = Field(default_factory=dict)
    allowed_connectors: list[str] | None = None
    allowed_web_domains: list[str] = Field(default_factory=list)
    daily_budget_micros: int = 10_000_000
    max_concurrent_runs: int = 2


class UpdateAgentRequest(StrictModel):
    """`PATCH /api/v1/agents/{agent_id}` payload."""

    status: AgentStatus | None = None
    mandate: str | None = None
    allowed_web_domains: list[str] | None = None
    daily_budget_micros: int | None = None
    max_concurrent_runs: int | None = None


class CreateTriggerRequest(StrictModel):
    """`POST /api/v1/triggers` payload."""

    kind: TriggerKind
    agent_id: str | None = None
    schedule_expr: str | None = None
    connector_slug: str | None = None
    signal_filter: dict[str, object] | None = None
    precheck_cmd: list[str] | None = None
    work_template: dict[str, object] = Field(default_factory=dict)


class UpdateTriggerRequest(StrictModel):
    """`PATCH /api/v1/triggers/{trigger_id}` payload."""

    enabled: bool | None = None


class CreateWorkRequest(StrictModel):
    """`POST /api/v1/work` payload."""

    title: str
    instructions: str
    agent_id: str | None = None
    agent_slug: str | None = None
    workspace_id: str | None = None
    workspace_slug: str | None = None
    partition_key: str | None = None
    priority: WorkPriority = 2
    available_at: str | None = None
    claim_key: str | None = None
    depends_on: list[str] = Field(default_factory=list)
    max_tree_cost_micros: int | None = None


class SteerWorkRequest(StrictModel):
    """`POST /api/v1/work/{work_id}/steer` payload."""

    note: str


class CancelWorkRequest(StrictModel):
    """`POST /api/v1/work/{work_id}/cancel` payload."""

    reason: str = "Cancelled by founder"


ResolutionAction = Literal["approve", "steer", "reject", "reconcile"]
ReconcileOutcome = Literal["succeeded", "failed"]


class ResolveProposalRequest(StrictModel):
    """`POST /api/v1/proposals/{proposal_id}/resolve` payload."""

    action: ResolutionAction
    expected_payload_sha256: str
    resolution_note: str = ""
    reconcile_outcome: ReconcileOutcome | None = None


class UpsertSecretRequest(StrictModel):
    """`POST /api/v1/secrets` payload."""

    slug: str
    scope: SecretScope
    plaintext: str


class CreateConnectorRequest(StrictModel):
    """`POST /api/v1/connectors` payload."""

    slug: str
    kind: ConnectorKind
    base_url: str
    allowed_hosts: list[str] = Field(default_factory=list)
    default_write_policy: WritePolicy = "approve"
    operation_rules: list[dict[str, object]] = Field(default_factory=list)
    reconcile_rules: list[dict[str, object]] = Field(default_factory=list)
    secret_slug: str | None = None
    webhook_secret_slug: str | None = None
    auth_injection: dict[str, object] | None = None


class UpdateConnectorRequest(StrictModel):
    """`PATCH /api/v1/connectors/{connector_id}` payload."""

    enabled: bool | None = None
    default_write_policy: WritePolicy | None = None


class IngestSignalRequest(StrictModel):
    """`POST /api/v1/signals` JSON payload (verified over raw body bytes first)."""

    connector_slug: str
    external_event_id: str
    correlation_key: str | None = None
    occurred_at: str | None = None
    payload: dict[str, object] = Field(default_factory=dict)


class ProposalResponse(StrictModel):
    """Canonical proposal record serialized in Control Plane responses."""

    proposal_id: str
    work_id: str | None
    run_id: str | None
    agent_id: str | None
    external_action_id: str | None
    dedup_key: str | None
    stop_kind: StopKind
    action_kind: ProposalActionKind
    title: str
    summary: str
    payload_sha256: str
    payload_json: str
    status: ProposalStatus
    resolution_note: str | None
    fulfillment_status: FulfillmentStatus
    created_at: str
    resolved_at: str | None


class CompletedWorkSummaryResponse(StrictModel):
    """Compact recently completed work entry in `GET /api/v1/briefing`."""

    work_id: str
    title: str
    completed_at: str | None


class BriefingCountsResponse(StrictModel):
    """Active queue and running counts in `GET /api/v1/briefing`."""

    running: int
    waiting: int
    open_board: int


class BriefingSpendResponse(StrictModel):
    """Exact integer micro-USD spend ledger totals in `GET /api/v1/briefing`."""

    day_key: str
    month_key: str
    daily_spent_micros: int
    monthly_spent_micros: int
    financial_committed_micros: int


class BriefingResponse(StrictModel):
    """Authoritative `$0`-LLM response schema for `GET /api/v1/briefing`."""

    company_id: str
    company_name: str
    status: CompanyStatus
    pause_reason: str | None
    presence: PresenceState
    pending_proposals: list[ProposalResponse]
    completed_work: list[CompletedWorkSummaryResponse]
    counts: BriefingCountsResponse
    spend: BriefingSpendResponse


class WorkSummaryResponse(BaseModel):
    """Client projection of a `WorkRecord` item returned by `GET /api/v1/work`."""

    model_config = ConfigDict(extra="ignore")

    work_id: str
    title: str
    status: WorkStatus
    agent_id: str | None
    priority: WorkPriority
    updated_at: str
    completed_at: str | None


class WorkListResponse(StrictModel):
    """Envelope returned by `GET /api/v1/work`."""

    items: list[WorkSummaryResponse]


class AgentSummaryResponse(BaseModel):
    """Client projection of an `AgentRecord` item returned by `GET /api/v1/agents`."""

    model_config = ConfigDict(extra="ignore")

    agent_id: str
    slug: str
    name: str
    status: AgentStatus
    harness: str
    model: str


class AgentListResponse(StrictModel):
    """Envelope returned by `GET /api/v1/agents`."""

    items: list[AgentSummaryResponse]
