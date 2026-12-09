"""Immutable Port 3 StateStore record DTOs covering all 22 normalized Core OS tables."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

AgentStatus = Literal["active", "retired"]
PolicyEffect = Literal["allow", "deny", "require_approval"]
BindingKind = Literal["grant", "boundary"]
ValidationStatus = Literal["pending", "passed", "failed"]
ApprovalStatus = Literal["pending", "approved", "rejected", "expired", "executed", "failed"]
TimerKind = Literal["once", "recurring"]
TimerStatus = Literal["active", "done", "cancelled"]
InboxState = Literal["queued", "running", "batched", "done", "cancelled", "dead_letter"]
ShiftStatus = Literal[
    "running", "succeeded", "failed", "timed_out", "paused", "interrupted", "cancelled"
]
WorkKind = Literal["initiative", "work"]
WorkStatus = Literal[
    "triage", "open", "blocked", "in_progress", "needs_input", "in_review", "done", "cancelled"
]
WorkHealth = Literal["on_track", "at_risk", "off_track"]
WorkOutcomeStatus = Literal["none", "pending", "exceeded", "met", "missed", "mixed"]
WorkEntryKind = Literal[
    "comment",
    "elicitation",
    "status_update",
    "review_feedback",
    "verification",
    "escalation",
    "outcome",
]
WorkRelationKind = Literal["blocks", "follows_up", "relates_to", "duplicates"]
LedgerAuthority = Literal["none", "simulated", "authoritative"]
ConnectorEffectClass = Literal["read", "internal_write", "external_commit", "financial_commit"]
ExternalEffectDisposition = Literal["allow", "require_approval", "deny"]
ConnectorAuthKind = Literal["none", "bearer", "oauth2"]
ConnectorInboundMode = Literal["none", "webhook", "transport", "stream"]
ConnectorStatus = Literal["active", "disabled"]
OutboxState = Literal["pending", "dispatching", "outcome_unknown", "succeeded", "failed"]
AuditOutcome = Literal["allowed", "denied", "error"]
AccountType = Literal["asset", "liability", "equity", "revenue", "expense"]
AccountStatus = Literal["active", "archived"]
LedgerTxStatus = Literal["pending", "posted", "voided"]
EntryDirection = Literal["debit", "credit"]
BillingMode = Literal["api_usage", "subscription"]
ArtifactKind = Literal[
    "repo_commit", "repo_file", "external_ref", "blob", "report", "delivery_spill"
]
SignalCategory = Literal["alert", "readiness", "budget", "connector", "friction", "delight"]
SignalSeverity = Literal["info", "warning", "danger"]
SignalStatus = Literal["open", "acked", "resolved"]


@dataclass(frozen=True, slots=True)
class AgentRecord:
    agent_id: str
    name: str
    agent_dir: str
    mission: str
    adapter: str
    provider: str
    execution_profile_ref: str
    fencing_token: int
    status: AgentStatus
    created_at_ns: int
    role: str = ""
    avatar_type: str = ""
    avatar_color: str = ""
    retired_at_ns: int | None = None
    budget_override_json: str | None = None


@dataclass(frozen=True, slots=True)
class PolicyRecord:
    policy_id: str
    name: str
    description: str
    version: int
    created_by: str
    created_at_ns: int
    updated_at_ns: int


@dataclass(frozen=True, slots=True)
class PolicyStatementRecord:
    statement_id: str
    policy_id: str
    effect: PolicyEffect
    action_pattern: str
    resource_pattern: str = "*"
    condition_json: str = "{}"


@dataclass(frozen=True, slots=True)
class PolicyBindingRecord:
    binding_id: str
    subject_id: str
    policy_id: str
    binding_kind: BindingKind
    resource_scope: str
    granted_by: str
    created_at_ns: int
    reason: str = ""
    expires_at_ns: int | None = None
    revoked_at_ns: int | None = None


@dataclass(frozen=True, slots=True)
class EventSubscriptionRecord:
    subscription_id: str
    agent_id: str
    label: str
    topic_pattern: str
    enabled: bool
    assigned_by: str
    created_at_ns: int
    updated_at_ns: int
    resource_filter: str | None = None


@dataclass(frozen=True, slots=True)
class TimerRecord:
    timer_id: str
    agent_id: str
    kind: TimerKind
    label: str
    due_at_ns: int
    timezone: str
    payload_json: str
    status: TimerStatus
    fire_count: int
    created_by: str
    created_at_ns: int
    updated_at_ns: int
    cron_expr: str | None = None
    interval_ns: int | None = None


@dataclass(frozen=True, slots=True)
class InboxItemRecord:
    item_id: str
    agent_id: str
    event_id: str
    topic: str
    event_payload_json: str
    priority: int
    state: InboxState
    attempt_count: int
    next_attempt_at_ns: int
    created_at_ns: int
    updated_at_ns: int
    shift_id: str | None = None
    fencing_token: int | None = None
    lease_expires_at_ns: int | None = None
    last_error: str | None = None


@dataclass(frozen=True, slots=True)
class ShiftRecord:
    shift_id: str
    agent_id: str
    fencing_token: int
    execution_profile_snapshot_json: str
    status: ShiftStatus
    started_at_ns: int
    sandbox_id: str | None = None
    repo_before_sha: str | None = None
    repo_after_sha: str | None = None
    error_code: str | None = None
    finished_at_ns: int | None = None
    work_id: str | None = None
    session_scope: str = "ops"
    no_op: bool = False


@dataclass(frozen=True, slots=True)
class WorkItemRecord:
    work_id: str
    title: str
    description: str
    priority: int
    status: WorkStatus
    created_by: str
    links_json: str
    version: int
    created_at_ns: int
    updated_at_ns: int
    parent_id: str | None = None
    idempotency_key: str | None = None
    assignee_id: str | None = None
    reviewer_id: str | None = None
    due_at_ns: int | None = None
    kind: WorkKind = "work"
    health: WorkHealth | None = None
    expected_outcome: str = ""
    outcome_status: WorkOutcomeStatus = "none"
    outcome_summary: str = ""
    outcome_review_at_ns: int | None = None
    completed_at_ns: int | None = None
    validation_spec_json: str | None = None
    validation_status: ValidationStatus | None = None
    budget_usd_minor: int | None = None
    budget_tokens: int | None = None
    budget_max_shifts: int | None = None


@dataclass(frozen=True, slots=True)
class WorkEntryRecord:
    entry_id: int
    work_id: str
    author_id: str
    kind: WorkEntryKind
    body: str
    created_at_ns: int
    reply_to_entry_id: int | None = None
    idempotency_key: str | None = None
    body_hash: str = ""
    mentions_json: str = "[]"
    links_json: str = "[]"
    meta_json: str = "{}"
    shift_id: str | None = None


@dataclass(frozen=True, slots=True)
class WorkRelationRecord:
    source_work_id: str
    target_work_id: str
    relation_kind: WorkRelationKind
    created_by: str = "system"
    created_at_ns: int = 0


@dataclass(frozen=True, slots=True)
class WorkExecutionStats:
    """Post-hoc execution telemetry aggregated across shifts bound to a WorkItem."""

    shift_count: int = 0
    total_input_tokens: int = 0
    total_cached_tokens: int = 0
    total_output_tokens: int = 0
    total_api_cost_minor: int = 0
    last_shift_id: str | None = None
    last_shift_at_ns: int | None = None


@dataclass(frozen=True, slots=True)
class ConnectorRecord:
    connector_id: str
    name: str
    adapter_type: str
    config_json: str
    auth_kind: ConnectorAuthKind
    inbound_mode: ConnectorInboundMode
    call_policy_json: str
    status: ConnectorStatus
    created_at_ns: int
    updated_at_ns: int
    ledger_authority: LedgerAuthority = "none"
    target_binding_json: str = "{}"
    secret_ref: str | None = None
    webhook_secret_ref: str | None = None
    cached_actions_json: str = "[]"
    preset_id: str | None = None
    stream_cursor: str | None = None
    stream_cursor_updated_at_ns: int | None = None


@dataclass(frozen=True, slots=True)
class ConnectorOutboxRecord:
    outbox_id: str
    idempotency_key: str
    request_hash: str
    connector_id: str
    action_name: str
    actor_id: str
    state: OutboxState
    attempt_count: int
    request_redacted_json: str
    created_at_ns: int
    updated_at_ns: int
    shift_id: str | None = None
    external_ref_id: str | None = None
    receipt_redacted_json: str | None = None
    next_reconcile_at_ns: int | None = None
    error_code: str | None = None


@dataclass(frozen=True, slots=True)
class AuditLogRecord:
    audit_id: str
    occurred_at_ns: int
    actor_id: str
    action: str
    resource: str
    outcome: AuditOutcome
    reason_code: str
    trace_id: str
    metadata_redacted_json: str
    shift_id: str | None = None


@dataclass(frozen=True, slots=True)
class LedgerAccountRecord:
    account_id: str
    code: str
    name: str
    account_type: AccountType
    currency: str
    minor_exponent: int
    status: AccountStatus
    created_at_ns: int
    owner_id: str | None = None


@dataclass(frozen=True, slots=True)
class LedgerTransactionRecord:
    tx_id: str
    idempotency_key: str
    status: LedgerTxStatus
    description: str
    actor_id: str
    source_ref: str
    metadata_json: str
    created_at_ns: int
    shift_id: str | None = None
    outbox_id: str | None = None
    reversal_of_tx_id: str | None = None
    posted_at_ns: int | None = None
    voided_at_ns: int | None = None


@dataclass(frozen=True, slots=True)
class LedgerEntryRecord:
    entry_id: str
    tx_id: str
    account_id: str
    direction: EntryDirection
    amount_minor: int
    currency: str


@dataclass(frozen=True, slots=True)
class WorkQueryFilter:
    """Query criteria for listing WorkItems (used by storage and board layers)."""

    status: WorkStatus | None = None
    assignee_id: str | None = None
    reviewer_id: str | None = None
    kind: WorkKind | None = None
    outcome_status: WorkOutcomeStatus | None = None
    parent_id: str | None = None
    priority_max: int | None = None
    limit: int = 20


@dataclass(frozen=True, slots=True)
class WorkSubtreeUsage:
    """Deduplicated shift and LLM usage rollup across a WorkItem subtree."""

    shifts_used: int = 0
    usd_used_minor: int = 0
    tokens_used: int = 0
    shift_ids: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class UsageRecord:
    usage_id: str
    recorded_at_ns: int
    agent_id: str
    shift_id: str
    provider: str
    model: str
    billing_mode: BillingMode
    request_count: int
    input_tokens: int
    output_tokens: int
    cached_tokens: int = 0
    reasoning_tokens: int = 0
    peak_context_tokens: int = 0
    cost_minor: int | None = None
    currency: str | None = None
    minor_exponent: int | None = None
    router_reason: str | None = None


@dataclass(frozen=True, slots=True)
class BoardAckRecord:
    """Durable Board visit acknowledgement persisted in board_state."""

    scope: str
    ack_at_ns: int
    ack_by: str
    updated_at_ns: int


@dataclass(frozen=True, slots=True)
class ArtifactRecord:
    """Durable artifact metadata record (content-addressed blob or external/repo ref)."""

    artifact_id: str
    kind: ArtifactKind
    title: str
    uri: str
    sha256: str
    media_type: str
    byte_size: int
    created_by: str
    created_at_ns: int
    work_id: str | None = None
    shift_id: str | None = None
    metadata_json: str = "{}"


@dataclass(frozen=True, slots=True)
class ApprovalRequestRecord:
    """Durable dual-control approval request persisted in approval_requests."""

    approval_id: str
    requester_id: str
    action: str
    resource: str
    args_hash: str
    created_at_ns: int
    args_redacted_json: str = "{}"
    payload_json: str | None = None
    preview_json: str = "{}"
    work_id: str | None = None
    required_approver: str = "board"
    status: ApprovalStatus = "pending"
    decided_by: str | None = None
    decision_note: str = ""
    expires_at_ns: int | None = None
    consumed_at_ns: int | None = None
    executed_at_ns: int | None = None


@dataclass(frozen=True, slots=True)
class OperationalSignalRecord:
    """Durable operational alert, readiness, budget, connector, friction, or delight signal."""

    signal_id: str
    category: SignalCategory
    severity: SignalSeverity
    dedupe_key: str
    summary: str
    detected_at_ns: int
    updated_at_ns: int
    resource_ref: str = ""
    status: SignalStatus = "open"
    details_json: str = "{}"
    acked_by: str | None = None
    resolved_at_ns: int | None = None
