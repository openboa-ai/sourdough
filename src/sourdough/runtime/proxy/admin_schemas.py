"""Pydantic v2 wire schemas for core :8080 Admin Ingress endpoints."""

from __future__ import annotations

from collections.abc import Callable
from typing import Annotated, Any

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    StrictStr,
    WithJsonSchema,
)


def _blank_query_to_none(value: object) -> object:
    if isinstance(value, str):
        stripped = value.strip()
        return stripped if stripped else None
    return value


def _blank_query_to_default(*, default: int | bool) -> Callable[[object], object]:
    def _coerce(value: object) -> object:
        if isinstance(value, str):
            stripped = value.strip()
            return stripped if stripped else default
        return value

    return _coerce


OptionalIntQuery = Annotated[
    int | None,
    BeforeValidator(_blank_query_to_none),
    WithJsonSchema({"anyOf": [{"type": "integer"}, {"type": "null"}]}),
]
Limit20Query = Annotated[
    int,
    BeforeValidator(_blank_query_to_default(default=20)),
    WithJsonSchema({"type": "integer", "default": 20}),
]
Limit30Query = Annotated[
    int,
    BeforeValidator(_blank_query_to_default(default=30)),
    WithJsonSchema({"type": "integer", "default": 30}),
]
Limit100Query = Annotated[
    int,
    BeforeValidator(_blank_query_to_default(default=100)),
    WithJsonSchema({"type": "integer", "default": 100}),
]
BoolFlagQuery = Annotated[
    bool,
    BeforeValidator(_blank_query_to_default(default=False)),
    WithJsonSchema({"type": "boolean", "default": False}),
]


class ProblemDetailsResponse(BaseModel):
    """RFC 9457 application/problem+json error envelope returned across :8080 routes."""

    type: str
    title: str
    status: int
    detail: str
    code: str
    retry_class: str | None = None
    retryable: bool
    trace_id: str
    instance: str | None = None
    hint: str | None = None
    recovery: list[dict[str, Any]] | None = None
    details: dict[str, Any] | None = None
    provenance: dict[str, Any] | None = None


class HealthStatusResponse(BaseModel):
    """Control Plane liveness probe response (GET /healthz)."""

    ok: bool
    service: str


class SystemStatusResponse(BaseModel):
    """Control Plane operational status summary (GET /v1/admin/status)."""

    instance_id: str
    agent_count: int
    active_pauses: list[str]
    repo_backend: str
    repo_available: bool
    repo_error: str | None = None


class BackendPortHealthResponse(BaseModel):
    """Health report for one injected Control Plane storage or runtime backend."""

    backend: str
    ok: bool
    detail: str | None = None


class ConfigResponse(BaseModel):
    """Redacted RuntimeConfig snapshot, CAS base_hash, JSON schema & backend health."""

    config: dict[str, Any]
    base_hash: str
    json_schema: dict[str, Any]
    env_overrides: dict[str, str]
    backend_health: dict[str, BackendPortHealthResponse]
    secret_presence: dict[str, bool] = Field(default_factory=dict)


class ConfigPatchRequest(BaseModel):
    """CAS-guarded RFC 7396 Merge Patch request for PATCH /v1/admin/config."""

    base_hash: StrictStr
    patch: dict[str, Any]
    replace_paths: list[StrictStr] | None = None
    override_readiness_gate: StrictBool = False
    override_reason: StrictStr | None = None


class ConfigPatchResponse(BaseModel):
    """Updated redacted RuntimeConfig snapshot after PATCH /v1/admin/config."""

    config: dict[str, Any]
    base_hash: str
    env_overrides: dict[str, str]


class BootstrapRequestBody(BaseModel):
    """Idempotent Day-0 company bootstrap payload for POST /v1/admin/bootstrap."""

    model_config = ConfigDict(extra="allow")

    team: dict[str, Any] | None = None
    repo_files_b64: dict[str, StrictStr] | None = None
    start: StrictBool = False
    kickoff_message: StrictStr | None = None


class BootstrapResponse(BaseModel):
    """Summary returned by idempotent Day-0 bootstrap (POST /v1/admin/bootstrap)."""

    model_config = ConfigDict(extra="allow")

    ok: bool = True
    accounts_created: int = 0
    policies_count: int = 0
    agents_created: int = 0
    agents: list[str] = Field(default_factory=list)
    repo_sha: str = ""
    kickoff_work_id: str | None = None


class ExportBundleResponse(BaseModel):
    """Secret-free portable company bundle returned by POST /v1/admin/export."""

    model_config = ConfigDict(extra="allow")

    team: dict[str, Any]
    repo_files_b64: dict[str, str]


class PauseEngageRequest(BaseModel):
    """Operational Pause (Kill Switch) request body for POST /v1/admin/pause."""

    scope: StrictStr
    reason: StrictStr | None = ""


class PauseEngageResponse(BaseModel):
    """Confirmation returned after engaging an Operational Pause scope."""

    scope: str
    reason: str
    revoked_tokens: int


class PauseResumeResponse(BaseModel):
    """Confirmation returned after resuming an Operational Pause scope."""

    scope: str
    resumed: bool


class AdminActionCallRequest(BaseModel):
    """Board ActionGateway invocation request body for POST /v1/admin/actions/call."""

    action: StrictStr
    args: dict[str, Any] | None = None
    idempotency_key: StrictStr | None = None
    dry_run: StrictBool = False


class ActionMetaResponse(BaseModel):
    """Trace correlation metadata attached to Board action envelopes."""

    trace_id: str


class AdminActionCallResponse(BaseModel):
    """Structured response envelope returned by POST /v1/admin/actions/call."""

    ok: bool
    action: str
    data: dict[str, Any]
    meta: ActionMetaResponse


class WebhookAcceptedResponse(BaseModel):
    """202 Accepted acknowledgement returned by POST /v1/webhooks/{name}."""

    accepted: int
    deduplicated: int


class ActiveAlertResponse(BaseModel):
    """Active operational alert surfaced on the Board overview."""

    model_config = ConfigDict(extra="allow")

    kind: str
    severity: str = "warning"
    resource_ref: str
    summary: str
    details: dict[str, Any] = Field(default_factory=dict)


class BudgetTotalsResponse(BaseModel):
    """Company-wide daily USD and token utilization vs configured ceilings."""

    usd_used_minor: int
    usd_limit_minor: int
    tokens_used: int
    tokens_limit: int


class BudgetDefaultsResponse(BaseModel):
    """Default per-agent daily budget limits."""

    agent_daily_usd_minor: int
    agent_daily_tokens: int


class BudgetAgentStatusResponse(BaseModel):
    """Daily budget consumption and active override status for one employee."""

    agent_id: str
    usd_used_minor: int
    usd_limit_minor: int
    tokens_used: int
    tokens_limit: int
    has_override: bool
    override_reason: str
    override_by: str
    override_work_id: str | None = None
    paused_until_ns: int | None = None


class BudgetStatusResponse(BaseModel):
    """Authoritative daily budget status snapshot returned inside GET /v1/admin/overview."""

    model_config = ConfigDict(extra="allow")

    enabled: bool
    day_start_ns: int
    resets_at_ns: int
    company: BudgetTotalsResponse
    defaults: BudgetDefaultsResponse
    by_agent: list[BudgetAgentStatusResponse] = Field(default_factory=list)


class BoardOverviewResponse(BaseModel):
    """Board supervision tower overview projection (GET /v1/admin/overview)."""

    instance_id: str
    company_name: str
    agent_count: int
    retired_agent_count: int
    active_pauses: list[str]
    active_shifts: int
    board_decision_count: int
    board_elicitation_count: int
    triage_count: int
    pending_outcomes_count: int
    exception_count: int
    outcome_unknown_count: int
    dead_letter_count: int
    pending_branch_count: int
    next_scheduled_wake_ns: int | None = None
    board_ack_at_ns: int | None = None
    active_alerts: list[ActiveAlertResponse] = Field(default_factory=list)
    budget_status: BudgetStatusResponse | None = None


class DigestHighlightResponse(BaseModel):
    """One highlighted item inside GET /v1/admin/digest."""

    kind: str
    title: str
    ref: str
    at_ns: int


class BoardDigestResponse(BaseModel):
    """Executive delta digest since last Board acknowledgement (GET /v1/admin/digest)."""

    since_ns: int
    ack_at_ns: int | None = None
    ack_actor_id: str | None = None
    now_ns: int
    shifts_completed: int
    shifts_failed: int
    work_completed: int
    decisions_pending: int
    exceptions_count: int
    commits_count: int
    api_cost_delta_minor: int
    tokens_delta: int
    last_run_at_ns: int | None = None
    next_wake_at_ns: int | None = None
    highlights: list[DigestHighlightResponse]


class BoardAckRequest(BaseModel):
    """Optional timestamp override for POST /v1/admin/board/ack."""

    ack_at_ns: StrictInt | None = None


class BoardAckResponse(BaseModel):
    """Persisted Board acknowledgement receipt (POST /v1/admin/board/ack)."""

    ack_at_ns: int
    actor_id: str
