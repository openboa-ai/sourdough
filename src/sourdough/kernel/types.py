"""Immutable domain records, literals, and exact-integer policy models."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

JsonScalar = str | int | float | bool | None
JsonValue = JsonScalar | list["JsonValue"] | dict[str, "JsonValue"]
JsonObject = dict[str, JsonValue]

CompanyStatus = Literal["active", "paused"]
AgentStatus = Literal["active", "paused", "retired"]
HarnessKind = Literal["codex", "claude", "gemini", "scripted"]
TaskMode = Literal["standard", "review", "blind_research"]
TaskStatus = Literal[
    "queued",
    "running",
    "waiting_children",
    "blocked_proposal",
    "done",
    "failed",
    "cancelled",
]
SessionStatus = Literal["running", "completed", "failed", "cancelled", "interrupted"]
CostBasis = Literal["exact_proxy", "partial_proxy", "harness_reported", "unknown_killed"]
TriggerKind = Literal["cron", "timer"]
FindingSeverity = Literal["info", "warning", "critical"]
FindingStatus = Literal["open", "acknowledged", "dismissed"]
StopKind = Literal[
    "financial_threshold",
    "authority_expansion",
    "irreversible_external",
    "unresolvable_deadlock",
]
ProposalActionKind = Literal["gated_merge", "external_action", "decision"]
ProposalStatus = Literal["pending", "approved", "steered", "rejected", "reconciled", "superseded"]
FulfillmentStatus = Literal["none", "pending", "completed", "failed"]
ConnectorKind = Literal["http", "mcp"]
SecretScope = Literal["connector", "llm_provider"]
SecretStatus = Literal["active", "revoked"]
ActionRisk = Literal["read", "external_write", "financial"]
ExternalActionStatus = Literal[
    "held",
    "executing",
    "succeeded",
    "failed",
    "unknown",
    "reconciled",
    "cancelled",
]
BudgetWindowKind = Literal["company_daily", "company_monthly", "agent_daily"]
ActorType = Literal["founder", "agent", "system"]
PresenceState = Literal["waiting_on_you", "working", "quiet"]


@dataclass(frozen=True, slots=True)
class CompanyPolicy:
    """Deterministic server-enforced company policy and exact-integer ceilings."""

    daily_budget_micros: int = 25_000_000
    monthly_budget_micros: int = 500_000_000
    financial_auto_approve_micros: int = 0
    financial_monthly_limit_micros: int = 0
    max_concurrent_sessions: int = 3
    session_timeout_seconds: int = 900
    max_submit_attempts_per_session: int = 5
    max_children_per_task: int = 8
    max_failure_retries: int = 1
    max_triggers_per_agent: int = 16
    min_trigger_interval_seconds: int = 300
    allow_agent_precheck_cmds: bool = False
    require_owner_approval_paths: tuple[str, ...] = ()
    require_non_author_review_paths: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class StandingCheckSpec:
    """One deterministic standing check parsed from pinned `main` `.sourdough/checks.json`."""

    name: str
    command: tuple[str, ...]
    timeout_seconds: int = 120


@dataclass(frozen=True, slots=True)
class StandingCheckResult:
    """Observed exit status and scrubbed output of one standing check execution."""

    name: str
    passed: bool
    exit_code: int
    stdout: str
    stderr: str
    duration_ms: int


@dataclass(frozen=True, slots=True)
class ConnectorOperationRule:
    """Server-owned risk classification rule for one HTTP route or MCP tool."""

    action_risk: ActionRisk
    requires_approval: bool = False
    methods: tuple[str, ...] = ()
    path_globs: tuple[str, ...] = ()
    tool_names: tuple[str, ...] = ()
    amount_field: str | None = None


@dataclass(frozen=True, slots=True)
class TaskUpdate:
    """Chronologically ordered update or steering note attached to a `Task`."""

    seq: int
    received_at: str
    source: str
    text: str


@dataclass(frozen=True, slots=True)
class SandboxCommandResult:
    """Result of executing one bounded command inside `SandboxProvider`."""

    exit_code: int
    stdout: str
    stderr: str
    duration_ms: int
    timed_out: bool = False


@dataclass(frozen=True, slots=True)
class WorkerSessionRequest:
    """Immutable launch specification passed from Company OS to `WorkerPort`."""

    session_id: str
    task_id: str
    agent_id: str
    harness: HarnessKind
    model: str
    mode: TaskMode
    clone_dir: str
    log_path: str
    prompt: str
    mcp_url: str
    mcp_token: str
    allowed_mcp_tools: tuple[str, ...]
    timeout_seconds: int
    llm_proxy_url: str | None = None
    llm_proxy_token: str | None = None
    extra_env: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True, slots=True)
class WorkerSessionResult:
    """Observed outcome and honest token/cost accounting of one finished `Session`."""

    exit_code: int
    summary: str
    input_tokens: int | None = None
    cached_input_tokens: int | None = None
    output_tokens: int | None = None
    cost_micros: int | None = None
    cost_basis: CostBasis = "unknown_killed"
    timed_out: bool = False
    killed: bool = False
    sandbox_id: str | None = None


@dataclass(frozen=True, slots=True)
class PolicyEvaluation:
    """Pure policy check decision carrying reason code and stop classification."""

    allowed: bool
    stop_kind: StopKind | None = None
    code: str = "ok"
    reason: str = ""
    matched_paths: tuple[str, ...] = field(default_factory=tuple)


@dataclass(frozen=True, slots=True)
class BearerAuth:
    """Server-owned `Authorization: Bearer <secret>` outbound auth injection config."""

    kind: Literal["bearer"] = "bearer"


@dataclass(frozen=True, slots=True)
class BasicAuth:
    """Server-owned `Authorization: Basic base64(username:secret)` outbound auth config."""

    username: str
    kind: Literal["basic"] = "basic"


@dataclass(frozen=True, slots=True)
class HeaderAuth:
    """Server-owned custom header (`<name>: <prefix><secret>`) outbound auth config."""

    name: str
    prefix: str = ""
    kind: Literal["header"] = "header"


type AuthInjection = BearerAuth | BasicAuth | HeaderAuth
