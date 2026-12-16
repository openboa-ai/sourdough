"""Immutable domain records, literals, and exact-integer policy models."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Final, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from sourdough.domain.errors import ValidationError

_MAX_INT64: Final[int] = (1 << 63) - 1

AgentStatus = Literal["active", "paused", "retired"]
HarnessKind = Literal["codex", "claude", "gemini", "scripted"]
TaskMode = Literal["standard", "review", "blind_research"]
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
ConnectorKind = Literal["http", "mcp"]
SecretScope = Literal["connector", "llm_provider"]
ActionRisk = Literal["read", "external_write", "financial"]
ActorType = Literal["founder", "agent", "system"]
PresenceState = Literal["waiting_on_you", "working", "quiet"]


def validate_glob_sequence(raw: object, label: str) -> tuple[str, ...]:
    """Validate a sequence of repo-relative glob patterns without NUL or traversal."""
    if isinstance(raw, (str, bytes)) or not isinstance(raw, (list, tuple)):
        raise ValidationError("invalid_glob", f"{label} must be a list/tuple of glob strings.")
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            raise ValidationError("invalid_glob", f"{label} entries must be non-blank strings.")
        cleaned = item.strip()
        if "\x00" in cleaned or ".." in cleaned.replace("\\", "/").split("/"):
            raise ValidationError("invalid_glob", f"Traversal/NUL rejected in {label}: {item!r}")
        out.append(cleaned)
    return tuple(out)


class CompanyPolicy(BaseModel):
    """Deterministic server-enforced company policy and exact-integer ceilings."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True, allow_inf_nan=False)

    daily_budget_micros: int = Field(default=25_000_000, ge=0, le=_MAX_INT64)
    monthly_budget_micros: int = Field(default=500_000_000, ge=0, le=_MAX_INT64)
    financial_auto_approve_micros: int = Field(default=0, ge=0, le=_MAX_INT64)
    financial_monthly_limit_micros: int = Field(default=0, ge=0, le=_MAX_INT64)
    max_concurrent_sessions: int = Field(default=3, ge=1)
    session_timeout_seconds: int = Field(default=900, ge=10)
    max_submit_attempts_per_session: int = Field(default=5, ge=1)
    max_children_per_task: int = Field(default=8, ge=1)
    max_failure_retries: int = Field(default=1, ge=0)
    max_triggers_per_agent: int = Field(default=16, ge=1)
    min_trigger_interval_seconds: int = Field(default=300, ge=1)
    max_review_rounds_per_task: int = Field(default=2, ge=0, le=10)
    review_budget_cap_bps: int = Field(default=2500, ge=0, le=10_000)
    max_pending_decision_proposals: int = Field(default=6, ge=1, le=100)
    allow_agent_precheck_cmds: bool = False
    require_owner_approval_paths: tuple[str, ...] = ()
    require_non_author_review_paths: tuple[str, ...] = ()

    @field_validator(
        "require_owner_approval_paths", "require_non_author_review_paths", mode="before"
    )
    @classmethod
    def _coerce_globs(cls, value: object) -> tuple[str, ...]:
        try:
            return validate_glob_sequence(value, "policy_paths")
        except ValidationError as exc:
            raise ValueError(exc.message) from exc


@dataclass(frozen=True, slots=True)
class StandingCheckSpec:
    """One deterministic standing check parsed from pinned `main` `.sourdough/checks.json`."""

    name: str
    command: tuple[str, ...]
    timeout_seconds: int = 120


@dataclass(frozen=True, slots=True)
class ConnectorOperationRule:
    """Server-owned risk classification rule for one HTTP route or MCP tool."""

    action_risk: ActionRisk
    requires_approval: bool = False
    methods: tuple[str, ...] = ()
    path_globs: tuple[str, ...] = ()
    tool_names: tuple[str, ...] = ()
    amount_field: str | None = None


class ConnectorRateLimitPolicy(BaseModel):
    """Per-connector commons quota and P1 emergency capacity reservation policy."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True, allow_inf_nan=False)

    window_seconds: int = Field(ge=1, le=86_400)
    max_calls_total: int = Field(ge=1, le=1_000_000)
    per_agent_max_calls: int = Field(ge=1, le=1_000_000)
    p1_reserved_calls: int = Field(default=0, ge=0, le=1_000_000)

    @model_validator(mode="after")
    def _validate_bounds(self) -> ConnectorRateLimitPolicy:
        if self.per_agent_max_calls > self.max_calls_total:
            raise ValueError("per_agent_max_calls cannot exceed max_calls_total.")
        if self.p1_reserved_calls > self.max_calls_total:
            raise ValueError("p1_reserved_calls cannot exceed max_calls_total.")
        return self


@dataclass(frozen=True, slots=True)
class SessionLogChunk:
    """Bounded scrubbed chunk returned when reading one session JSONL log file."""

    session_id: str
    offset: int
    next_offset: int
    truncated: bool
    content: str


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
