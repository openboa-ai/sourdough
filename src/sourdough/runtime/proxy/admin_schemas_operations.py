"""Pydantic v2 wire schemas for :8080 repo, shifts, steer, work, briefings, inbox & outbox."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr, field_validator

SteerMode = Literal["follow_up", "interrupt_redirect"]
OutboxOutcome = Literal["succeeded", "failed"]


class RepoFileEntryResponse(BaseModel):
    """Single file or directory entry inside /repo."""

    path: str
    kind: str
    size_bytes: int


class RepoFilesResponse(BaseModel):
    """Repository tree listing (GET /v1/admin/repos/files)."""

    ref: str
    prefix: str
    files: list[RepoFileEntryResponse]


class RepoFileContentResponse(BaseModel):
    """Text file snapshot read from /repo (GET /v1/admin/repos/file)."""

    path: str
    ref: str
    content: str
    size_bytes: int
    truncated: bool
    blob_sha: str = ""


class RepoFileWriteRequest(BaseModel):
    """Direct Board file write payload for PUT /v1/admin/repos/file."""

    path: StrictStr
    content: StrictStr
    expected_blob_sha: StrictStr | None = None
    message: StrictStr = ""

    @field_validator("path")
    @classmethod
    def _non_blank_path(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Repo write requires a non-empty string 'path'.")
        return value


class RepoFileWriteResponse(BaseModel):
    """Commit receipt returned after PUT /v1/admin/repos/file."""

    path: str
    ref: str
    commit_sha: str
    blob_sha: str
    size_bytes: int


class RepoCommitEntryResponse(BaseModel):
    """Single Git commit entry in /repo history."""

    sha: str
    author_name: str
    author_email: str
    timestamp_ns: int
    subject: str
    shift_id: str | None = None
    agent_id: str | None = None


class RepoLogResponse(BaseModel):
    """Git commit log returned by GET /v1/admin/repos/log."""

    ref: str
    path: str
    commits: list[RepoCommitEntryResponse]


class RepoDiffResponse(BaseModel):
    """Unified Git diff returned by GET /v1/admin/repos/diff."""

    base: str
    head: str
    path: str
    diff: str
    truncated: bool


class RepoBranchResponse(BaseModel):
    """Single branch summary inside /repo."""

    name: str
    sha: str
    timestamp_ns: int
    subject: str
    kind: str
    merged: bool


class RepoBranchesResponse(BaseModel):
    """Branch list returned by GET /v1/admin/repos/branches."""

    prefix: str
    branches: list[RepoBranchResponse]


class RepoRollbackRequest(BaseModel):
    """Desk rollback request body for POST /v1/admin/repos/agents/{agent_id}/rollback."""

    target_sha: StrictStr
    reason: StrictStr | None = ""


class RepoRollbackResponse(BaseModel):
    """Desk rollback commit receipt."""

    agent_id: str
    path_prefix: str
    commit_sha: str
    target_sha: str


class ShiftActionTraceResponse(BaseModel):
    """Single action execution trace recorded inside a shift receipt."""

    action: str
    mutating: bool
    outcome: str
    error_code: str | None = None
    resource: str = ""


class ShiftReceiptResponse(BaseModel):
    """Scrubbed shift execution receipt summary."""

    model_config = ConfigDict(extra="allow")

    shift_id: str
    agent_id: str
    shift_kind: str = "standard"
    session_scope: str = ""
    status: str
    no_op: bool = False
    error_code: str | None = None
    mutating_action_count: int = 0
    total_actions: int = 0
    denied_actions: int = 0
    omitted_actions: int = 0
    actions: list[ShiftActionTraceResponse] = Field(default_factory=list)
    llm_requests: int = 0
    input_tokens: int = 0
    cached_tokens: int = 0
    peak_context_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0
    changed_files: list[str] = Field(default_factory=list)
    branches_pushed: list[str] = Field(default_factory=list)
    outcome_summary: str = ""


class ShiftItemResponse(BaseModel):
    """Shift execution record returned by GET /v1/admin/shifts."""

    model_config = ConfigDict(extra="allow")

    shift_id: str
    agent_id: str
    work_id: str | None = None
    session_scope: str = ""
    fencing_token: int
    status: str
    error_code: str | None = None
    no_op: bool = False
    sandbox_id: str | None = None
    repo_before_sha: str | None = None
    repo_after_sha: str | None = None
    started_at_ns: int
    finished_at_ns: int | None = None
    receipt: ShiftReceiptResponse | None = None


class ShiftListResponse(BaseModel):
    """Paginated shift list (GET /v1/admin/shifts)."""

    shifts: list[ShiftItemResponse]
    next_cursor: str | None = None


class SessionEntryResponse(BaseModel):
    """Single scrubbed session transcript record for one shift."""

    shift_id: str
    agent_id: str
    occurred_at_ns: int
    kind: str
    data: dict[str, Any]


class AuditEntryResponse(BaseModel):
    """Append-only audit log entry associated with a shift."""

    audit_id: str
    occurred_at_ns: int
    actor_id: str
    action: str
    resource: str
    outcome: str
    reason_code: str
    trace_id: str
    metadata: dict[str, Any] = Field(default_factory=dict)


class UsageRecordResponse(BaseModel):
    """Metered LLM usage summary associated with a shift."""

    model_config = ConfigDict(extra="allow")

    usage_id: str
    provider: str
    model: str
    billing_mode: str
    request_count: int = 0
    input_tokens: int
    output_tokens: int
    cached_tokens: int = 0
    peak_context_tokens: int = 0
    reasoning_tokens: int = 0
    cost_minor: int | None = None
    currency: str | None = None
    minor_exponent: int | None = None
    router_reason: str | None = None


class ShiftTranscriptResponse(BaseModel):
    """Full scrubbed transcript bundle (GET /v1/admin/shifts/{shift_id}/transcript)."""

    shift: ShiftItemResponse
    receipt: ShiftReceiptResponse | None = None
    session_entries: list[SessionEntryResponse]
    audit_entries: list[AuditEntryResponse]
    usage: list[UsageRecordResponse]


class AgentSteerRequest(BaseModel):
    """Operator steer payload for POST /v1/admin/agents/{agent_id}/steer."""

    mode: SteerMode
    message: StrictStr


class AgentSteerResponse(BaseModel):
    """Operator steer receipt."""

    agent_id: str
    mode: str
    inbox_item_id: str
    interrupted_shift_id: str | None = None
    interrupted: bool
    paused: bool
    pause_scope: str | None = None


class WorkApproveRequest(BaseModel):
    """CAS-guarded Board approval payload for POST /v1/admin/work/{work_id}/approve."""

    expected_version: StrictInt
    title: StrictStr | None = ""


class WorkApprovalResponse(BaseModel):
    """Work sign-off and branch merge result."""

    work_id: str
    status: str
    version: int
    merged_branch: str | None = None
    commit_sha: str | None = None
    changed_files: list[str]
    unblocked_work_ids: list[str]


class BriefingReplyResponse(BaseModel):
    """One threaded reply attached to an executive briefing."""

    entry_id: int
    author_id: str
    body: str
    created_at_ns: int


class BriefingItemResponse(BaseModel):
    """Single Board executive briefing projected from work_entries."""

    model_config = ConfigDict(extra="allow")

    entry_id: int
    work_id: str
    work_title: str
    work_kind: str
    work_status: str
    health: str | None = None
    outcome_status: str
    entry_kind: str
    author_id: str
    body: str
    links: list[str] = Field(default_factory=list)
    meta: dict[str, Any] = Field(default_factory=dict)
    created_at_ns: int
    reply_count: int
    replies: list[BriefingReplyResponse] = Field(default_factory=list)


class BriefingListResponse(BaseModel):
    """Paginated executive briefings list (GET /v1/admin/briefings)."""

    briefings: list[BriefingItemResponse]
    next_cursor: str | None = None


class InboxItemResponse(BaseModel):
    """Single durable agent inbox work-wake item."""

    item_id: str
    agent_id: str
    event_id: str
    topic: str
    priority: int
    state: str
    attempt_count: int
    next_attempt_at_ns: int
    shift_id: str | None = None
    last_error: str | None = None
    created_at_ns: int
    updated_at_ns: int


class InboxListResponse(BaseModel):
    """Filtered inbox queue list (GET /v1/admin/inbox)."""

    items: list[InboxItemResponse]


class InboxActionResponse(BaseModel):
    """Confirmation returned by POST /v1/admin/inbox/{item_id}/{retry,cancel}."""

    item_id: str
    agent_id: str
    state: str


class OutboxResolveRequest(BaseModel):
    """Manual resolution body for POST /v1/admin/outbox/{outbox_id}/resolve."""

    outcome: OutboxOutcome
    reason: StrictStr | None = ""


class OutboxResolveResponse(BaseModel):
    """Manual outbox resolution receipt."""

    outbox_id: str
    state: str
    resolved_by: str
