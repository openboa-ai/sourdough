"""Strict Pydantic v2 request schemas (`extra='forbid'`) for `/api/v1` endpoints."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from sourdough.domain.types import (
    AgentStatus,
    ConnectorKind,
    FindingStatus,
    SecretScope,
    TriggerKind,
    WorkMode,
    WorkPriority,
)


class StrictModel(BaseModel):
    """Base DTO rejecting unknown fields (`extra='forbid'`)."""

    model_config = ConfigDict(extra="forbid")


class InitCompanyRequest(StrictModel):
    """`POST /api/v1/company/init` payload."""

    name: str = Field(min_length=1, max_length=120)
    charter_md: str = "# Company Charter\n"
    checks_json: str | None = None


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
    default_branch: str = "main"
    check_policy_json: str = "{}"


class UpdateWorkspaceRequest(StrictModel):
    """`PATCH /api/v1/workspaces/{workspace_id}` payload."""

    enabled: bool | None = None
    default_branch: str | None = None
    check_policy_json: str | None = None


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
    writable_paths: list[str] = Field(default_factory=list)
    allowed_connectors: list[str] | None = None
    daily_budget_micros: int = 10_000_000
    max_concurrent_runs: int = 2


class UpdateAgentRequest(StrictModel):
    """`PATCH /api/v1/agents/{agent_id}` payload."""

    status: AgentStatus | None = None
    mandate: str | None = None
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
    mode: WorkMode = "execute"
    partition_key: str | None = None
    priority: WorkPriority = 2
    available_at: str | None = None
    claim_key: str | None = None
    owned_paths: list[str] = Field(default_factory=list)
    depends_on: list[str] = Field(default_factory=list)
    max_tree_cost_micros: int | None = None


class SteerWorkRequest(StrictModel):
    """`POST /api/v1/work/{work_id}/steer` payload."""

    note: str


class CancelWorkRequest(StrictModel):
    """`POST /api/v1/work/{work_id}/cancel` payload."""

    reason: str = "Cancelled by founder"


class UndoChangesetRequest(StrictModel):
    """`POST /api/v1/changesets/{changeset_id}/undo` payload."""

    reason: str = "Founder 1-click undo"


class ResolveProposalRequest(StrictModel):
    """`POST /api/v1/proposals/{proposal_id}/resolve` payload."""

    action: Literal["approve", "steer", "reject", "reconcile"]
    expected_payload_sha256: str
    resolution_note: str = ""
    reconcile_outcome: Literal["succeeded", "failed"] | None = None


class UpdateFindingRequest(StrictModel):
    """`PATCH /api/v1/findings/{finding_id}` payload."""

    status: FindingStatus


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
    allowed_methods: list[str] = Field(default_factory=list)
    allowed_paths: list[str] = Field(default_factory=list)
    allowed_tools: list[str] = Field(default_factory=list)
    pinned_tools_sha256: str | None = None
    operation_rules: list[dict[str, object]] = Field(default_factory=list)
    reconcile_rules: list[dict[str, object]] = Field(default_factory=list)
    rate_limit_policy: dict[str, object] | None = None
    secret_slug: str | None = None
    webhook_secret_slug: str | None = None
    auth_injection: dict[str, object] | None = None


class UpdateConnectorRequest(StrictModel):
    """`PATCH /api/v1/connectors/{connector_id}` payload."""

    enabled: bool | None = None
    pinned_tools_sha256: str | None = None


class IngestSignalRequest(StrictModel):
    """`POST /api/v1/signals` JSON payload (verified over raw body bytes first)."""

    connector_slug: str
    external_event_id: str
    correlation_key: str | None = None
    occurred_at: str | None = None
    payload: dict[str, object] = Field(default_factory=dict)
