"""Canonical immutable domain records, state enums, and value objects."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final, Literal

if TYPE_CHECKING:
    import pathlib

CompanyStatus = Literal["active", "paused"]
AgentStatus = Literal["active", "paused", "retired"]
WorkspaceKind = Literal["company", "attached_git"]
TriggerKind = Literal["cron", "timer", "signal"]
WorkOrigin = Literal["founder", "agent", "peer", "trigger", "signal"]
TrustLevel = Literal["founder", "system", "internal_peer", "untrusted_external"]
WorkMode = Literal["execute", "audit", "isolated_research"]
WorkStatus = Literal[
    "open",
    "queued",
    "running",
    "waiting",
    "blocked",
    "done",
    "no_op",
    "failed",
    "cancelled",
]
WorkPriority = Literal[1, 2, 3]
RunStatus = Literal["running", "completed", "failed", "cancelled", "interrupted"]
CostBasis = Literal[
    "exact_proxy",
    "partial_proxy",
    "harness_reported",
    "unpriced_tokens",
    "unknown_killed",
]
ChangesetStatus = Literal[
    "pending_audit",
    "pending_proposal",
    "merging",
    "merged",
    "rejected",
    "reverted",
]
FindingSeverity = Literal["info", "warning", "critical"]
FindingOutcome = Literal["approved", "changes_requested"]
FindingStatus = Literal["open", "acknowledged", "dismissed"]
StopKind = Literal[
    "financial_threshold",
    "authority_expansion",
    "irreversible_external",
    "unresolvable_deadlock",
]
ProposalActionKind = Literal["gated_changeset", "external_action", "decision"]
ProposalStatus = Literal[
    "pending",
    "approved",
    "steered",
    "rejected",
    "reconciled",
    "superseded",
]
FulfillmentStatus = Literal["none", "pending", "completed", "failed"]
ConnectorKind = Literal["http", "mcp"]
SecretScope = Literal["connector", "llm_provider"]
SecretStatus = Literal["active", "revoked"]
ActionRisk = Literal["read", "external_write", "financial"]
ActionStatus = Literal[
    "held",
    "executing",
    "succeeded",
    "failed",
    "unknown",
    "reconciled",
    "cancelled",
]
ReconcileProbeStatus = Literal["none", "matched_committed", "matched_failed", "inconclusive"]
BudgetWindowKind = Literal[
    "company_daily",
    "company_monthly",
    "agent_daily",
    "audit_daily",
    "connector_window",
    "connector_agent_window",
    "peer_post_window",
]
ActorType = Literal["founder", "agent", "system"]
PresenceState = Literal["waiting_on_you", "working", "quiet"]
SubmitAction = Literal["complete", "checkpoint", "no_op"]
VerificationTier = Literal["tier0_auto", "tier1_audit", "tier2_proposal"]

ACTIVE_WORK_STATUSES: Final[frozenset[WorkStatus]] = frozenset(
    {"open", "queued", "running", "waiting", "blocked"}
)
TERMINAL_WORK_STATUSES: Final[frozenset[WorkStatus]] = frozenset(
    {"done", "no_op", "failed", "cancelled"}
)
SLUG_RE: Final[re.Pattern[str]] = re.compile(r"^[a-z][a-z0-9_-]{0,63}\Z")
HARNESS_SLUG_RE: Final[re.Pattern[str]] = re.compile(r"^[a-z][a-z0-9_-]{0,31}\Z")
BUILT_IN_PROTECTED_COMPANY_PATHS: Final[tuple[str, ...]] = (
    "company.md",
    ".sourdough/**",
    "memory/company/founder-decisions.md",
    "skills/learning/skill.md",
    "skills/verification/skill.md",
)


@dataclass(frozen=True, slots=True)
class CompanyPolicy:
    """Hard deterministic operating ceilings and governance rules for one company."""

    company_daily_limit_micros: int = 50_000_000
    company_monthly_limit_micros: int = 1_000_000_000
    audit_budget_cap_bps: int = 2_000
    financial_auto_approve_micros: int = 0
    financial_monthly_limit_micros: int = 0
    max_concurrent_runs: int = 4
    p1_reserved_slots: int = 1
    priority_aging_seconds: int = 1_800
    default_lease_seconds: int = 600
    max_submit_attempts_per_run: int = 5
    max_audit_rounds_per_work: int = 3
    max_tree_cost_micros: int = 25_000_000
    max_peer_posts_per_hour: int = 10
    max_pending_decision_proposals: int = 5
    max_triggers_per_agent: int = 10
    min_trigger_interval_seconds: int = 60
    max_company_memory_bytes: int = 256 * 1024
    allow_agent_prechecks: bool = False
    audit_external_actions: bool = False
    require_owner_approval_paths: tuple[str, ...] = ()
    audit_required_paths: tuple[str, ...] = ()
    audit_allowed_read_connectors: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        """Serialize policy fields to a JSON-safe dictionary."""
        return {
            "company_daily_limit_micros": self.company_daily_limit_micros,
            "company_monthly_limit_micros": self.company_monthly_limit_micros,
            "audit_budget_cap_bps": self.audit_budget_cap_bps,
            "financial_auto_approve_micros": self.financial_auto_approve_micros,
            "financial_monthly_limit_micros": self.financial_monthly_limit_micros,
            "max_concurrent_runs": self.max_concurrent_runs,
            "p1_reserved_slots": self.p1_reserved_slots,
            "priority_aging_seconds": self.priority_aging_seconds,
            "default_lease_seconds": self.default_lease_seconds,
            "max_submit_attempts_per_run": self.max_submit_attempts_per_run,
            "max_audit_rounds_per_work": self.max_audit_rounds_per_work,
            "max_tree_cost_micros": self.max_tree_cost_micros,
            "max_peer_posts_per_hour": self.max_peer_posts_per_hour,
            "max_pending_decision_proposals": self.max_pending_decision_proposals,
            "max_triggers_per_agent": self.max_triggers_per_agent,
            "min_trigger_interval_seconds": self.min_trigger_interval_seconds,
            "max_company_memory_bytes": self.max_company_memory_bytes,
            "allow_agent_prechecks": self.allow_agent_prechecks,
            "audit_external_actions": self.audit_external_actions,
            "require_owner_approval_paths": list(self.require_owner_approval_paths),
            "audit_required_paths": list(self.audit_required_paths),
            "audit_allowed_read_connectors": list(self.audit_allowed_read_connectors),
        }


@dataclass(frozen=True, slots=True)
class OperationRule:
    """Server-owned classification rule for an outbound HTTP or MCP operation."""

    action_risk: ActionRisk
    requires_approval: bool = False
    methods: tuple[str, ...] = ()
    path_prefix: str | None = None
    tool_name: str | None = None
    amount_json_pointer: str | None = None


@dataclass(frozen=True, slots=True)
class ReconcileRule:
    """Declarative read-only probe rule for Query-First reconciliation of `unknown` writes."""

    method: str = "GET"
    path_template: str = ""
    tool_name: str | None = None
    committed_field: str = "status"
    committed_values: tuple[str, ...] = ("committed", "succeeded", "completed")
    failed_values: tuple[str, ...] = ("failed", "rejected", "not_found", "absent")


@dataclass(frozen=True, slots=True)
class RateLimitPolicy:
    """Shared connector commons quota parameters."""

    window_seconds: int = 3600
    max_calls: int = 100
    per_agent_max_calls: int = 50
    p1_reserved_calls: int = 10


@dataclass(frozen=True, slots=True)
class StandingCheckSpec:
    """One air-gapped standing check defined in `.sourdough/checks.json`."""

    name: str
    command: tuple[str, ...]
    timeout_seconds: int = 60


@dataclass(frozen=True, slots=True)
class WorkUpdate:
    """One monotonic steering or event update appended to `work.updates_json`."""

    seq: int
    occurred_at: str
    actor_type: ActorType
    actor_id: str
    kind: str
    note: str


@dataclass(frozen=True, slots=True)
class CompanyRecord:
    """Singleton Sovereign Node company row."""

    company_id: str
    name: str
    status: CompanyStatus
    pause_reason: str | None
    policy: CompanyPolicy
    created_at: str
    updated_at: str


@dataclass(frozen=True, slots=True)
class AgentRecord:
    """Persistent living company member."""

    agent_id: str
    slug: str
    name: str
    mandate: str
    harness: str
    harness_options: tuple[tuple[str, object], ...]
    model: str
    writable_paths: tuple[str, ...]
    allowed_connectors: tuple[str, ...] | None
    daily_budget_micros: int
    max_concurrent_runs: int
    status: AgentStatus
    created_at: str
    updated_at: str


@dataclass(frozen=True, slots=True)
class WorkspaceRecord:
    """Built-in `company` or external `attached_git` Git workspace."""

    workspace_id: str
    slug: str
    kind: WorkspaceKind
    root_path: str
    default_branch: str
    check_policy_json: str
    enabled: bool
    created_at: str
    updated_at: str


@dataclass(frozen=True, slots=True)
class TriggerRecord:
    """`$0`-idle cron, timer, or signal-routing rule."""

    trigger_id: str
    agent_id: str | None
    kind: TriggerKind
    schedule_expr: str | None
    connector_id: str | None
    signal_filter_json: str | None
    precheck_cmd: tuple[str, ...] | None
    work_template_json: str
    enabled: bool
    next_fire_at: str | None
    last_fired_at: str | None
    consecutive_failures: int
    created_at: str
    updated_at: str


@dataclass(frozen=True, slots=True)
class WorkRecord:
    """Unified Work Board & partitioned priority queue row."""

    work_id: str
    parent_work_id: str | None
    root_work_id: str
    agent_id: str | None
    trigger_id: str | None
    workspace_id: str
    title: str
    instructions: str
    origin: WorkOrigin
    trust_level: TrustLevel
    mode: WorkMode
    status: WorkStatus
    partition_key: str
    priority: WorkPriority
    available_at: str
    lease_until: str | None
    claim_key: str | None
    owned_paths: tuple[str, ...]
    depends_on: tuple[str, ...]
    wait_connector_id: str | None
    wait_correlation_key: str | None
    wait_since_at: str | None
    target_changeset_id: str | None
    updates: tuple[WorkUpdate, ...]
    latest_update_seq: int
    failure_retries: int
    audit_rounds: int
    max_tree_cost_micros: int | None
    wip_ref: str | None
    created_at: str
    updated_at: str
    completed_at: str | None
    company_wip_ref: str | None = None
    harness_session_id: str | None = None
    harness_session_harness: str | None = None
    harness_session_agent_id: str | None = None
    harness_session_update_seq: int = 0
    sandbox_base_sha: str | None = None
    sandbox_company_base_sha: str | None = None


@dataclass(frozen=True, slots=True)
class RunRecord:
    """Ephemeral isolated compute execution of one `Work`."""

    run_id: str
    work_id: str
    agent_id: str
    harness: str
    model: str
    mode: WorkMode
    status: RunStatus
    sandbox_id: str | None
    trace_id: str
    submit_attempts: int
    started_at: str
    finished_at: str | None
    input_tokens: int
    cached_input_tokens: int
    output_tokens: int
    cost_micros: int | None
    cost_basis: CostBasis
    exit_code: int | None
    log_path: str | None
    summary: str | None


@dataclass(frozen=True, slots=True)
class ChangesetRecord:
    """Immutable host-staged Git settlement (`0..N` per `Work`) with 1-click `[Undo]`."""

    changeset_id: str
    work_id: str
    run_id: str
    workspace_id: str
    agent_id: str
    base_sha: str
    checked_sha: str
    status: ChangesetStatus
    pending_merge_id: str | None
    merge_sha: str | None
    reverted_sha: str | None
    undone_at: str | None
    check_receipt_json: str | None
    created_at: str
    updated_at: str


@dataclass(frozen=True, slots=True)
class FindingRecord:
    """Verbatim-evidence observation or clean-room `audit` verdict."""

    finding_id: str
    work_id: str | None
    run_id: str | None
    agent_id: str | None
    audited_changeset_id: str | None
    supersedes_finding_id: str | None
    dedup_key: str | None
    severity: FindingSeverity
    title: str
    summary: str
    evidence_json: str
    outcome: FindingOutcome | None
    status: FindingStatus
    created_at: str
    updated_at: str


@dataclass(frozen=True, slots=True)
class ProposalRecord:
    """Persisted sovereign decision at one of the 4 Irreducible Human Stops."""

    proposal_id: str
    work_id: str | None
    run_id: str | None
    agent_id: str | None
    changeset_id: str | None
    external_action_id: str | None
    dedup_key: str | None
    stop_kind: StopKind
    action_kind: ProposalActionKind
    title: str
    summary: str
    base_main_sha: str | None
    payload_sha256: str
    payload_json: str
    status: ProposalStatus
    resolution_note: str | None
    fulfillment_status: FulfillmentStatus
    created_at: str
    resolved_at: str | None


@dataclass(frozen=True, slots=True)
class ConnectorRecord:
    """Registered external HTTP or MCP capability with allowlists and security pins."""

    connector_id: str
    slug: str
    kind: ConnectorKind
    base_url: str
    allowed_hosts: tuple[str, ...]
    allowed_methods: tuple[str, ...]
    allowed_paths: tuple[str, ...]
    allowed_tools: tuple[str, ...]
    pinned_tools_sha256: str | None
    operation_rules: tuple[OperationRule, ...]
    reconcile_rules: tuple[ReconcileRule, ...]
    rate_limit_policy: RateLimitPolicy | None
    secret_id: str | None
    webhook_secret_id: str | None
    auth_injection_json: str | None
    enabled: bool
    created_at: str
    updated_at: str


@dataclass(frozen=True, slots=True)
class SecretRecord:
    """Server-side metadata index for encrypted secrets in `SecretStore`."""

    secret_id: str
    slug: str
    scope: SecretScope
    version: int
    status: SecretStatus
    created_at: str
    rotated_at: str | None
    revoked_at: str | None


@dataclass(frozen=True, slots=True)
class ExternalActionRecord:
    """Outbound mediated external world action row."""

    external_action_id: str
    idempotency_key: str
    work_id: str
    run_id: str
    agent_id: str
    connector_id: str
    action_risk: ActionRisk
    amount_micros: int | None
    budget_window_key: str | None
    budget_reserved: bool
    method: str
    path: str
    request_sha256: str
    request_json: str
    status: ActionStatus
    reconcile_probe_status: ReconcileProbeStatus
    response_status: int | None
    response_summary_json: str | None
    created_at: str
    updated_at: str


@dataclass(frozen=True, slots=True)
class ExternalSignalRecord:
    """Symmetric inbound untrusted external world signal row."""

    external_signal_id: str
    connector_id: str
    external_event_id: str
    correlation_key: str | None
    occurred_at: str
    received_at: str
    payload_sha256: str
    payload_json: str
    routed_work_id: str | None


@dataclass(frozen=True, slots=True)
class AuditEntryRecord:
    """Append-only scrubbed audit log row with W3C causal trace correlation."""

    audit_id: str
    occurred_at: str
    trace_id: str | None
    span_id: str | None
    actor_type: ActorType
    actor_id: str
    event_type: str
    resource_type: str
    resource_id: str
    detail_json: str


@dataclass(frozen=True, slots=True)
class GuestPaths:
    """Host-to-guest path translation owned by `SandboxProvider` (zero backend leaks)."""

    work_dir: str
    company_dir: str | None = None
    config_dir: str | None = None
    tmp_dir: str = "/tmp"


@dataclass(frozen=True, slots=True)
class SandboxLaunchSpec:
    """Immutable launch specification handed to `SandboxProvider.spawn_worker`."""

    run_id: str
    work_dir: pathlib.Path
    command: tuple[str, ...]
    env: tuple[tuple[str, str], ...] = ()
    writable: bool = True
    internal_network: str = "none"
    company_clone_dir: pathlib.Path | None = None
    company_clone_writable: bool = False
    extra_ro_mounts: tuple[tuple[pathlib.Path, str], ...] = ()
    extra_rw_mounts: tuple[tuple[pathlib.Path, str], ...] = ()
    work_id: str | None = None


@dataclass(frozen=True, slots=True)
class SandboxCommandResult:
    """Bounded output from an air-gapped check or precheck command."""

    exit_code: int
    stdout: str
    stderr: str
    duration_ms: int
    timed_out: bool


@dataclass(frozen=True, slots=True)
class TokenUsage:
    """Lossless raw token observation decoupled from local pricing tables."""

    input_tokens: int = 0
    cached_input_tokens: int = 0
    output_tokens: int = 0


@dataclass(frozen=True, slots=True)
class WorkerRunSpec:
    """Immutable execution context passed to `WorkerPort.run`."""

    run_id: str
    work_id: str
    agent_id: str
    agent_slug: str
    harness: str
    harness_options: tuple[tuple[str, object], ...]
    model: str
    mode: WorkMode
    prompt: str
    work_dir: pathlib.Path
    company_clone_dir: pathlib.Path | None
    worker_plane_url: str
    mcp_token: str
    llm_proxy_token: str | None
    llm_provider: str | None
    log_path: pathlib.Path
    timeout_seconds: int
    trace_id: str
    writable: bool = True
    internal_network: str = "none"
    is_production: bool = False
    allow_host_auth: bool = True
    harness_home_dir: pathlib.Path | None = None
    resume_session_id: str | None = None
    persistent_home: bool = False
    scripted_payload: tuple[tuple[str, object], ...] = field(default_factory=tuple)


@dataclass(frozen=True, slots=True)
class WorkerRunResult:
    """Observed execution outcome from one `WorkerPort.run`."""

    exit_code: int
    usage: TokenUsage
    cost_micros: int | None
    cost_basis: CostBasis
    summary: str | None = None
    sandbox_id: str | None = None
    session_id: str | None = None
    killed: bool = False
    timed_out: bool = False
    error_message: str | None = None
