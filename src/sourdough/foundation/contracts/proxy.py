"""Dual-Listener Control Plane Proxy DIP contracts closing runtime/proxy/ and company/."""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, TypedDict, Unpack

from sourdough.foundation.contracts.admin import (
    AgentSteerDto,
    ApprovalDecideDto,
    ApprovalListDto,
    AppViewListDto,
    AppViewRenderDto,
    AssignReadinessFixDto,
    BoardAckDto,
    BoardDigestDto,
    BoardOverviewDto,
    BriefingListDto,
    CompanyReadinessDto,
    ConfigPatchResponseDto,
    ConfigResponseDto,
    ConnectorCatalogDto,
    ConnectorDeleteDto,
    ConnectorListDto,
    ConnectorPatchDto,
    ConnectorReconcileDto,
    ConnectorRegistrationDto,
    ConnectorSyncDto,
    ConnectorTestDto,
    HealthStatusDto,
    InboxActionDto,
    InboxListDto,
    OAuthCallbackDto,
    OAuthStartDto,
    OperationalSignalDto,
    OperationalSignalListDto,
    OutboxResolveDto,
    PauseEngageDto,
    PauseResumeDto,
    RepoBranchesDto,
    RepoDiffDto,
    RepoFileContentDto,
    RepoFilesDto,
    RepoFileWriteDto,
    RepoLogDto,
    RepoRollbackDto,
    SecretDeleteDto,
    SecretPutDto,
    ShiftListDto,
    ShiftTranscriptDto,
    SystemStatusDto,
    WorkApprovalDto,
    WorkValidationDto,
)
from sourdough.foundation.contracts.state_models import BillingMode


@dataclass(frozen=True, slots=True)
class ShiftPrincipal:
    """Verified short-lived identity minted for one active Shift."""

    instance_id: str
    agent_id: str
    shift_id: str
    fencing_token: int
    expires_at_ns: int
    repo_access: Literal["ro", "rw"] = "rw"
    agent_dir: str = ""
    is_consolidation: bool = False
    trigger_loop_depth: int = 0
    correlation_id: str = ""
    causation_id: str | None = None
    max_llm_requests: int = 0
    profile_ref: str = ""
    router_reason: str | None = None
    allow_oracle_access: bool = False


@dataclass(frozen=True, slots=True)
class RefreshedLlmCredential:
    """Rotated upstream LLM OAuth credential payload ready for SecretStore persistence."""

    raw_secret: str
    expires_at_ns: int | None = None


@dataclass(frozen=True, slots=True)
class LlmAuthAlert:
    """Deduplicated Plane 1 LLM OAuth permanent failure alert requiring Board re-login."""

    secret_key: str
    provider: str
    reason_code: str
    message: str
    occurred_at_ns: int


@dataclass(frozen=True, slots=True)
class ActionDescriptor:
    """Introspectable action specification served by GET /v1/actions and /v1/actions/{name}."""

    name: str
    namespace: str
    summary: str
    input_schema: Mapping[str, Any]
    mutating: bool = False
    supports_dry_run: bool = False


@dataclass(frozen=True, slots=True)
class ActionCallRequest:
    """Normalized action invocation entering ActionDispatcher."""

    actor_id: str
    action: str
    args: Mapping[str, Any] = field(default_factory=dict)
    shift_id: str | None = None
    fencing_token: int | None = None
    idempotency_key: str | None = None
    dry_run: bool = False
    trace_id: str = ""
    trigger_loop_depth: int = 0
    correlation_id: str = ""
    causation_id: str | None = None
    approval_id: str | None = None


@dataclass(frozen=True, slots=True)
class ActionCallResult:
    """Normalized action response returned by ActionDispatcher."""

    action: str
    data: Mapping[str, Any]
    trace_id: str = ""
    truncated: bool = False
    mutating: bool = False
    provenance: Mapping[str, Any] | None = None
    meta: Mapping[str, Any] = field(default_factory=dict)


class DeliveryBudgetEnforcer(Protocol):
    """DIP Port applying the non-refusing :8000 delivery byte budget & error packing."""

    def apply_success(
        self,
        envelope: Mapping[str, Any],
        *,
        mutating: bool,
        actor_id: str,
        shift_id: str | None,
        action: str,
    ) -> dict[str, Any]: ...

    def apply_error(self, envelope: Mapping[str, Any]) -> dict[str, Any]: ...


class ActionDispatcher(Protocol):
    """Unified 3-method action dispatch Protocol shared by :8000 sandbox_proxy and :8080 admin."""

    async def list_actions(
        self,
        actor_id: str,
        *,
        query: str | None = None,
        namespace: str | None = None,
    ) -> Sequence[ActionDescriptor]: ...

    async def describe_action(self, actor_id: str, action: str) -> ActionDescriptor: ...

    async def call_action(self, request: ActionCallRequest) -> ActionCallResult: ...


@dataclass(frozen=True, slots=True)
class PauseState:
    """Active Operational Pause (Kill Switch) entry outside IAM."""

    scope: str
    reason: str
    engaged_by: str
    engaged_at_ns: int
    auto_resume_at_ns: int | None = None


@dataclass(frozen=True, slots=True)
class BudgetCheckDecision:
    """Pre-turn daily USD + token budget evaluation decision."""

    allowed: bool
    scope: str = ""
    reason: str = ""
    resets_at_ns: int | None = None


class BudgetGuard(Protocol):
    """DIP Port evaluating daily USD + token ceilings before an LLM proxy turn."""

    async def check_turn(
        self,
        agent_id: str,
        *,
        inflight_usage: Sequence[UsageRecordInput],
    ) -> BudgetCheckDecision: ...


class PauseGuard(Protocol):
    """External kill-switch check invoked by proxy routes before policy or dispatch."""

    def is_paused(
        self,
        *,
        agent_id: str | None = None,
        connector_name: str | None = None,
    ) -> PauseState | None: ...


@dataclass(frozen=True, slots=True)
class UsageRecordInput:
    """LLM Proxy shift-level usage summary persisted on shift settlement."""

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
    router_reason: str | None = None
    recorded_at_ns: int = 0


class UsageSink(Protocol):
    """Sink receiving shift-level LLM Proxy token summaries."""

    def record_shift_usage(self, usage: UsageRecordInput) -> None: ...


@dataclass(frozen=True, slots=True)
class WebhookDispatchResult:
    """Result returned by WebhookIngress to :8080 POST /v1/webhooks/{name}."""

    accepted_events: int
    deduplicated_events: int = 0
    challenge_response: Mapping[str, Any] | None = None


class WebhookIngress(Protocol):
    """Inbound signed webhook bridge from :8080 admin_ingress to ConnectorService."""

    async def handle_webhook(
        self,
        connector_name: str,
        *,
        headers: Mapping[str, str],
        raw_body: bytes,
        received_at_ns: int,
    ) -> WebhookDispatchResult: ...


@dataclass(frozen=True, slots=True)
class AdminSseEvent:
    """Server-Sent Event emitted on :8080 GET /v1/admin/events/stream."""

    event_id: str
    event_type: str
    data: Mapping[str, Any]


class ConfigPatchOptions(TypedDict, total=False):
    """Optional authority and readiness-override options for Board config patching."""

    replace_paths: Sequence[str]
    actor_id: str
    override_readiness_gate: bool
    override_reason: str | None


class AdminHandler(Protocol):
    """DIP boundary implemented by company/admin/ and exposed by :8080 admin_ingress."""

    async def health(self) -> HealthStatusDto: ...

    async def status(self) -> SystemStatusDto: ...

    async def get_config(self) -> ConfigResponseDto: ...

    async def patch_config(
        self,
        patch: Mapping[str, Any],
        *,
        base_hash: str,
        **opts: Unpack[ConfigPatchOptions],
    ) -> ConfigPatchResponseDto: ...

    async def fetch_connector_view(
        self,
        connector_name: str,
        view_id: str,
        *,
        params: Mapping[str, Any],
        refresh: bool = False,
    ) -> Mapping[str, Any]: ...

    def stream_events(
        self, *, last_event_id: str | None = None
    ) -> AsyncIterator[AdminSseEvent]: ...


class AdminOpsHandler(Protocol):
    """Operational admin lifecycle routes (bootstrap, export, pause/resume)."""

    async def bootstrap(
        self, payload: Mapping[str, Any], *, actor_id: str = "board:owner"
    ) -> Mapping[str, Any]: ...

    async def export_bundle(self) -> Mapping[str, Any]: ...

    async def engage_pause(
        self, scope: str, *, reason: str, actor_id: str = "board:owner"
    ) -> PauseEngageDto: ...

    async def resume_pause(
        self, scope: str, *, reason: str = "", actor_id: str = "board:owner"
    ) -> PauseResumeDto: ...


class ConnectorAdminHandler(Protocol):
    """Board connector lifecycle routes (:8080 /v1/admin/connectors*)."""

    async def list_connector_catalog(self) -> ConnectorCatalogDto: ...

    async def list_connectors(self) -> ConnectorListDto: ...

    async def register_connector(
        self, payload: Mapping[str, Any], *, actor_id: str = "board:owner"
    ) -> ConnectorRegistrationDto: ...

    async def sync_connector(
        self,
        name: str,
        *,
        actor_id: str = "board:owner",
        preview: bool = False,
        approve: bool = False,
        expected_pins: Mapping[str, str] | None = None,
    ) -> ConnectorSyncDto: ...

    async def test_connector(self, name: str) -> ConnectorTestDto: ...

    async def delete_connector(self, name: str) -> ConnectorDeleteDto: ...

    async def reconcile_connector(
        self, name: str, *, idempotency_key: str, actor_id: str = "board:owner"
    ) -> ConnectorReconcileDto: ...

    async def put_secret(
        self,
        key: str,
        value: str,
        *,
        allow_ephemeral: bool = False,
        actor_id: str = "board:owner",
    ) -> SecretPutDto: ...

    async def delete_secret(
        self, key: str, *, actor_id: str = "board:owner"
    ) -> SecretDeleteDto: ...


class AdminAuditHandler(Protocol):
    """Board repo audit/rollback, shift transcript & operator steer routes (:8080)."""

    async def list_repo_files(self, *, ref: str = "main", prefix: str = "") -> RepoFilesDto: ...

    async def read_repo_file(self, path: str, *, ref: str = "main") -> RepoFileContentDto: ...

    async def write_repo_file(
        self,
        path: str,
        content: str,
        *,
        expected_blob_sha: str | None = None,
        message: str = "",
        actor_id: str = "board:owner",
    ) -> RepoFileWriteDto: ...

    async def list_repo_log(
        self, *, ref: str = "main", path: str = "", limit: int = 20
    ) -> RepoLogDto: ...

    async def diff_repo(self, base: str, head: str, *, path: str = "") -> RepoDiffDto: ...

    async def rollback_agent_repo(
        self,
        agent_id: str,
        *,
        target_sha: str,
        reason: str = "",
        actor_id: str = "board:owner",
    ) -> RepoRollbackDto: ...

    async def list_shifts(
        self,
        *,
        agent_id: str | None = None,
        status: str | None = None,
        cursor: str | None = None,
        limit: int = 30,
    ) -> ShiftListDto: ...

    async def get_shift_transcript(self, shift_id: str) -> ShiftTranscriptDto: ...

    async def steer_agent(
        self,
        agent_id: str,
        *,
        mode: str,
        message: str,
        actor_id: str = "board:owner",
    ) -> AgentSteerDto: ...


class AdminProductionHandler(Protocol):
    """Additive :8080 production oversight routes (overview, digest, ack, approve, recovery)."""

    async def get_overview(self) -> BoardOverviewDto: ...

    async def get_digest(self, *, since_ns: int | None = None) -> BoardDigestDto: ...

    async def ack_board_visit(
        self, *, ack_at_ns: int | None = None, actor_id: str = "board:owner"
    ) -> BoardAckDto: ...

    async def approve_work(
        self,
        work_id: str,
        *,
        expected_version: int,
        title: str = "",
        actor_id: str = "board:owner",
    ) -> WorkApprovalDto: ...

    async def list_repo_branches(self, *, prefix: str = "") -> RepoBranchesDto: ...

    async def list_briefings(
        self,
        *,
        cursor: str | None = None,
        limit: int = 20,
        since_ns: int | None = None,
    ) -> BriefingListDto: ...

    async def list_inbox(
        self,
        *,
        agent_id: str | None = None,
        state: str | None = None,
        limit: int = 100,
    ) -> InboxListDto: ...

    async def retry_inbox(
        self, item_id: str, *, actor_id: str = "board:owner"
    ) -> InboxActionDto: ...

    async def cancel_inbox(
        self, item_id: str, *, actor_id: str = "board:owner"
    ) -> InboxActionDto: ...

    async def resolve_outbox(
        self,
        outbox_id: str,
        *,
        outcome: str,
        reason: str = "",
        actor_id: str = "board:owner",
    ) -> OutboxResolveDto: ...

    async def patch_connector(
        self,
        name: str,
        payload: Mapping[str, Any],
        *,
        actor_id: str = "board:owner",
    ) -> ConnectorPatchDto: ...

    async def start_connector_oauth(
        self, name: str, *, redirect_uri: str | None = None
    ) -> OAuthStartDto: ...

    async def callback_connector_oauth(
        self,
        name: str | None,
        *,
        code: str,
        state: str,
        redirect_uri: str | None = None,
        actor_id: str = "board:owner",
    ) -> OAuthCallbackDto: ...

    async def list_app_views(self) -> AppViewListDto: ...

    async def render_app_view(
        self,
        view_id: str,
        *,
        actor_id: str = "board:owner",
        refresh: bool = False,
    ) -> AppViewRenderDto: ...

    async def list_approvals(
        self,
        *,
        status: str | None = None,
        requester_id: str | None = None,
        work_id: str | None = None,
        limit: int = 100,
        actor_id: str = "board:owner",
    ) -> ApprovalListDto: ...

    async def decide_approval(
        self,
        approval_id: str,
        *,
        decision: str,
        note: str = "",
        actor_id: str = "board:owner",
    ) -> ApprovalDecideDto: ...

    async def validate_work(
        self,
        work_id: str,
        *,
        dry_run: bool = False,
        actor_id: str = "board:owner",
    ) -> WorkValidationDto: ...

    async def get_readiness(
        self,
        *,
        include_custom: bool = True,
        persist_report: bool = False,
        actor_id: str = "board:owner",
    ) -> CompanyReadinessDto: ...

    async def assign_readiness_fix(
        self,
        *,
        check_id: str,
        assignee_id: str | None = None,
        actor_id: str = "board:owner",
    ) -> AssignReadinessFixDto: ...

    async def list_signals(
        self,
        *,
        status: str | None = None,
        category: str | None = None,
        severity: str | None = None,
        limit: int = 100,
    ) -> OperationalSignalListDto: ...

    async def ack_signal(
        self, signal_id: str, *, actor_id: str = "board:owner"
    ) -> OperationalSignalDto: ...

    async def resolve_signal(
        self, signal_id: str, *, note: str = "", actor_id: str = "board:owner"
    ) -> OperationalSignalDto: ...
