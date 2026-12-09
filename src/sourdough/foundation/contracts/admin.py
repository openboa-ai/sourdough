"""Frozen response DTOs for all :8080 Admin API contracts."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True, slots=True)
class HealthStatusDto:
    ok: bool
    service: str


@dataclass(frozen=True, slots=True)
class SystemStatusDto:
    instance_id: str
    agent_count: int
    active_pauses: tuple[str, ...]
    repo_backend: str
    repo_available: bool
    repo_error: str | None


@dataclass(frozen=True, slots=True)
class BackendPortHealthDto:
    backend: str
    ok: bool
    detail: str | None = None


@dataclass(frozen=True, slots=True)
class ConfigResponseDto:
    config: Mapping[str, Any]
    base_hash: str
    json_schema: Mapping[str, Any]
    env_overrides: Mapping[str, str]
    backend_health: Mapping[str, BackendPortHealthDto]
    secret_presence: Mapping[str, bool] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ConfigPatchResponseDto:
    config: Mapping[str, Any]
    base_hash: str
    env_overrides: Mapping[str, str]


@dataclass(frozen=True, slots=True)
class PauseEngageDto:
    scope: str
    reason: str
    revoked_tokens: int


@dataclass(frozen=True, slots=True)
class PauseResumeDto:
    scope: str
    resumed: bool


@dataclass(frozen=True, slots=True)
class ConnectorCatalogDto:
    adapters: tuple[Mapping[str, Any], ...]
    presets: tuple[Mapping[str, Any], ...] = ()


@dataclass(frozen=True, slots=True)
class ConnectorSummaryDto:
    connector_id: str
    name: str
    adapter_type: str
    ledger_authority: str
    target_binding: Mapping[str, Any]
    auth_kind: str
    inbound_mode: str
    status: str
    config: Mapping[str, Any]
    call_policy: Mapping[str, Any]
    secret_ref: str | None
    webhook_secret_ref: str | None
    views: tuple[Mapping[str, str], ...]
    secret_present: bool = False
    webhook_secret_present: bool = False
    stream_status: str | None = None
    actions: tuple[str, ...] = ()
    action_effect_classes: Mapping[str, str] = field(default_factory=dict)
    preset_id: str | None = None


@dataclass(frozen=True, slots=True)
class ConnectorListDto:
    connectors: tuple[ConnectorSummaryDto, ...]


@dataclass(frozen=True, slots=True)
class ConnectorRegistrationDto:
    connector_id: str
    name: str
    adapter_type: str
    ledger_authority: str
    target_binding: Mapping[str, Any]
    status: str
    actions: tuple[str, ...]
    preset_id: str | None = None


@dataclass(frozen=True, slots=True)
class ConnectorSyncDto:
    name: str
    actions: tuple[str, ...]
    pending_pins: tuple[Mapping[str, Any], ...] = ()
    approved: bool = False


@dataclass(frozen=True, slots=True)
class SecretPutDto:
    key: str
    secret_ref: str
    stored: bool
    persistent: bool


@dataclass(frozen=True, slots=True)
class SecretDeleteDto:
    key: str
    deleted: bool


@dataclass(frozen=True, slots=True)
class ConnectorTestDto:
    name: str
    ok: bool
    detail: str


@dataclass(frozen=True, slots=True)
class ConnectorDeleteDto:
    name: str
    deleted: bool


@dataclass(frozen=True, slots=True)
class ConnectorReconcileDto:
    outbox_id: str
    connector: str
    idempotency_key: str
    outcome: str
    state: str
    external_ref_id: str | None = None
    detail: str = ""


@dataclass(frozen=True, slots=True)
class RepoFileEntryDto:
    path: str
    kind: str
    size_bytes: int


@dataclass(frozen=True, slots=True)
class RepoFilesDto:
    ref: str
    prefix: str
    files: tuple[RepoFileEntryDto, ...]


@dataclass(frozen=True, slots=True)
class RepoFileContentDto:
    path: str
    ref: str
    content: str
    size_bytes: int
    truncated: bool
    blob_sha: str = ""


@dataclass(frozen=True, slots=True)
class RepoFileWriteDto:
    path: str
    ref: str
    commit_sha: str
    blob_sha: str
    size_bytes: int


@dataclass(frozen=True, slots=True)
class RepoCommitEntryDto:
    sha: str
    author_name: str
    author_email: str
    timestamp_ns: int
    subject: str
    shift_id: str | None
    agent_id: str | None


@dataclass(frozen=True, slots=True)
class RepoLogDto:
    ref: str
    path: str
    commits: tuple[RepoCommitEntryDto, ...]


@dataclass(frozen=True, slots=True)
class RepoDiffDto:
    base: str
    head: str
    path: str
    diff: str
    truncated: bool


@dataclass(frozen=True, slots=True)
class RepoRollbackDto:
    agent_id: str
    path_prefix: str
    commit_sha: str
    target_sha: str


@dataclass(frozen=True, slots=True)
class ShiftListDto:
    shifts: tuple[Mapping[str, Any], ...]
    next_cursor: str | None


@dataclass(frozen=True, slots=True)
class ShiftTranscriptDto:
    shift: Mapping[str, Any]
    receipt: Mapping[str, Any] | None
    session_entries: tuple[Mapping[str, Any], ...]
    audit_entries: tuple[Mapping[str, Any], ...]
    usage: tuple[Mapping[str, Any], ...]


@dataclass(frozen=True, slots=True)
class AgentSteerDto:
    agent_id: str
    mode: str
    inbox_item_id: str
    interrupted_shift_id: str | None
    interrupted: bool
    paused: bool
    pause_scope: str | None


@dataclass(frozen=True, slots=True)
class BoardOverviewDto:
    instance_id: str
    company_name: str
    agent_count: int
    retired_agent_count: int
    active_pauses: tuple[str, ...]
    active_shifts: int
    board_decision_count: int
    board_elicitation_count: int
    triage_count: int
    pending_outcomes_count: int
    exception_count: int
    outcome_unknown_count: int
    dead_letter_count: int
    pending_branch_count: int
    next_scheduled_wake_ns: int | None
    board_ack_at_ns: int | None
    active_alerts: tuple[Mapping[str, Any], ...] = ()
    budget_status: Mapping[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class DigestHighlightDto:
    kind: str
    title: str
    ref: str
    at_ns: int


@dataclass(frozen=True, slots=True)
class BoardDigestDto:
    since_ns: int
    ack_at_ns: int | None
    ack_actor_id: str | None
    now_ns: int
    shifts_completed: int
    shifts_failed: int
    work_completed: int
    decisions_pending: int
    exceptions_count: int
    commits_count: int
    api_cost_delta_minor: int
    tokens_delta: int
    last_run_at_ns: int | None
    next_wake_at_ns: int | None
    highlights: tuple[DigestHighlightDto, ...]


@dataclass(frozen=True, slots=True)
class BoardAckDto:
    ack_at_ns: int
    actor_id: str


@dataclass(frozen=True, slots=True)
class WorkApprovalDto:
    work_id: str
    status: str
    version: int
    merged_branch: str | None
    commit_sha: str | None
    changed_files: tuple[str, ...]
    unblocked_work_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class RepoBranchDto:
    name: str
    sha: str
    timestamp_ns: int
    subject: str
    kind: str
    merged: bool


@dataclass(frozen=True, slots=True)
class RepoBranchesDto:
    prefix: str
    branches: tuple[RepoBranchDto, ...]


@dataclass(frozen=True, slots=True)
class BriefingListDto:
    briefings: tuple[Mapping[str, Any], ...]
    next_cursor: str | None


@dataclass(frozen=True, slots=True)
class InboxItemDto:
    item_id: str
    agent_id: str
    event_id: str
    topic: str
    priority: int
    state: str
    attempt_count: int
    next_attempt_at_ns: int
    shift_id: str | None
    last_error: str | None
    created_at_ns: int
    updated_at_ns: int


@dataclass(frozen=True, slots=True)
class InboxListDto:
    items: tuple[InboxItemDto, ...]


@dataclass(frozen=True, slots=True)
class InboxActionDto:
    item_id: str
    agent_id: str
    state: str


@dataclass(frozen=True, slots=True)
class OutboxResolveDto:
    outbox_id: str
    state: str
    resolved_by: str


@dataclass(frozen=True, slots=True)
class ConnectorPatchDto:
    connector_id: str
    name: str
    adapter_type: str
    ledger_authority: str
    target_binding: Mapping[str, Any]
    auth_kind: str
    inbound_mode: str
    status: str


@dataclass(frozen=True, slots=True)
class OAuthStartDto:
    name: str
    state: str
    authorize_url: str
    token_url: str
    scopes: tuple[str, ...]
    pkce_required: bool


@dataclass(frozen=True, slots=True)
class OAuthCallbackDto:
    name: str
    connected: bool
    adapter_type: str


@dataclass(frozen=True, slots=True)
class AppViewSummaryDto:
    """Plane 1 parsed metadata for one /repo/company/widgets/*.json Company App View."""

    id: str
    path: str
    title: str
    description: str = ""
    refresh_seconds: int | None = None
    blocks: tuple[Mapping[str, Any], ...] = ()
    parse_error: str | None = None


@dataclass(frozen=True, slots=True)
class AppViewListDto:
    """List of Company App Views discovered on Plane 1 from cfg.repo.default_branch."""

    branch: str
    views: tuple[AppViewSummaryDto, ...]


@dataclass(frozen=True, slots=True)
class AppViewRenderedBlockDto:
    """One rendered block inside a Plane 1 Company App View."""

    id: str
    title: str
    layout: str
    source_kind: str
    source_label: str
    cached_at_ns: int
    stale: bool
    data: Mapping[str, Any] | None = None
    span: int | None = None
    connector: str | None = None
    view_id: str | None = None
    error: str | None = None
    error_code: str | None = None
    error_hint: str | None = None


@dataclass(frozen=True, slots=True)
class AppViewRenderDto:
    """Full Plane 1 rendered payload for one Company App View."""

    id: str
    path: str
    title: str
    rendered_at_ns: int
    description: str = ""
    refresh_seconds: int | None = None
    parse_error: str | None = None
    blocks: tuple[AppViewRenderedBlockDto, ...] = ()


@dataclass(frozen=True, slots=True)
class ApprovalItemDto:
    """Serialized approval_requests item surfaced by :8080 Admin API."""

    approval_id: str
    requester_id: str
    action: str
    resource: str
    args_redacted: Mapping[str, Any]
    args_hash: str
    preview: Mapping[str, Any]
    work_id: str | None
    required_approver: str
    status: str
    decided_by: str | None
    decision_note: str
    expires_at_ns: int | None
    consumed_at_ns: int | None
    executed_at_ns: int | None
    created_at_ns: int
    has_local_payload: bool = False


@dataclass(frozen=True, slots=True)
class ApprovalListDto:
    """List of approval_requests rows returned by GET /v1/admin/approvals."""

    items: tuple[ApprovalItemDto, ...]


@dataclass(frozen=True, slots=True)
class ApprovalDecideDto:
    """Outcome of POST /v1/admin/approvals/{approval_id}/decide."""

    approval: ApprovalItemDto
    execution_result: Mapping[str, Any] | None = None
    execution_error: str | None = None


@dataclass(frozen=True, slots=True)
class WorkValidationAssertionDto:
    """Result of one Plane 1 AssertionVerifier check."""

    kind: str
    passed: bool
    summary: str
    details: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class WorkValidationDto:
    """Result of POST /v1/admin/work/{work_id}/validate."""

    work_id: str
    passed: bool
    validation_status: str
    spec_sha256: str
    commit_sha: str | None = None
    entry_id: int | None = None
    dry_run: bool = False
    results: tuple[WorkValidationAssertionDto, ...] = ()


@dataclass(frozen=True, slots=True)
class ReadinessCheckDto:
    """One deterministic, semantic, or custom Company Readiness check."""

    check_id: str
    pillar_id: str
    level: str
    scope: str
    mode: str
    status: str
    severity: str
    title: str
    detail: str
    target_path: str = ""
    remediation_prompt: str = ""


@dataclass(frozen=True, slots=True)
class ReadinessPillarDto:
    """Aggregated score for one of the 8 domain-neutral readiness pillars."""

    pillar_id: str
    title: str
    passed: int
    failed: int
    skipped: int
    score: float


@dataclass(frozen=True, slots=True)
class ReadinessLevelSummaryDto:
    """Per-level maturity score and strict L1-L5 unlock status."""

    level: str
    label: str
    passed: int
    failed: int
    skipped: int
    danger_failures: int
    score: float
    unlocked: bool


@dataclass(frozen=True, slots=True)
class ReadinessCustomSummaryDto:
    """Separate Board custom-criteria summary (never alters L1-L5)."""

    total: int
    passed: int
    failed: int
    skipped: int
    score: float


@dataclass(frozen=True, slots=True)
class CompanyReadinessDto:
    """Evaluated Company Readiness report returned by GET /v1/admin/readiness."""

    level: str
    level_label: str
    overall_score: float
    live_gate_ready: bool
    evaluated_at_ns: int
    pillars: tuple[ReadinessPillarDto, ...]
    levels: tuple[ReadinessLevelSummaryDto, ...]
    checks: tuple[ReadinessCheckDto, ...]
    custom_criteria: tuple[ReadinessCheckDto, ...]
    custom_summary: ReadinessCustomSummaryDto
    coverage: Mapping[str, Any]
    report_artifact_id: str | None = None
    prior_report_artifact_id: str | None = None


@dataclass(frozen=True, slots=True)
class AssignReadinessFixDto:
    """Remediation WorkItem summary returned by POST /v1/admin/readiness/assign-fix."""

    check_id: str
    work_id: str
    title: str
    status: str
    assignee_id: str | None = None
    deduplicated: bool = False


@dataclass(frozen=True, slots=True)
class OperationalSignalDto:
    """Serialized operational_signals item returned by :8080 signals endpoints."""

    signal_id: str
    category: str
    severity: str
    dedupe_key: str
    resource_ref: str
    status: str
    summary: str
    details: Mapping[str, Any]
    detected_at_ns: int
    updated_at_ns: int
    acked_by: str | None = None
    resolved_at_ns: int | None = None


@dataclass(frozen=True, slots=True)
class OperationalSignalListDto:
    """Filtered operational_signals list with explicit epistemic coverage."""

    items: tuple[OperationalSignalDto, ...]
    coverage: Mapping[str, Any]
