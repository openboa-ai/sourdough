"""L5 closed Pydantic v2 request/response DTOs for `/api/v1` and generated OpenAPI 3.1."""

from __future__ import annotations

from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from sourdough.foundation.types import (
    AgentPolicy,
    CompanyPolicy,
    CompanyStatus,
    ConnectorKind,
    ConnectorStatus,
    DeviceKind,
    FindingKind,
    JsonObject,
    MemberRole,
    PresenceState,
    PriorityLane,
    StepUpCredentialKind,
    TriggerKind,
)


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ErrorBody(_StrictModel):
    """Structured actionable error body (`PRINCIPLES.md` #6)."""

    code: str
    message: str
    retryable: bool
    remediation: str | None = None
    trace_id: str
    details: dict[str, object] = Field(default_factory=dict)


class ErrorEnvelope(_StrictModel):
    """Canonical error response envelope."""

    error: ErrorBody


class HealthResponse(_StrictModel):
    """Process liveness status (`GET /healthz`)."""

    status: str
    version: str


class ReadinessResponse(_StrictModel):
    """Fail-closed dependency & schema readiness status (`GET /readyz`)."""

    ready: bool
    checks: dict[str, str]


class BootstrapPairRequest(_StrictModel):
    """Loopback single-use `#fragment` token redemption enrolling browser WebCrypto key."""

    token: str
    device_name: str = "Local Browser"
    device_public_key_ed25519: str
    step_up_credential_kind: StepUpCredentialKind = "none"
    step_up_credential_id: str | None = None
    step_up_public_key_cose: str | None = None


class BootstrapPairResponse(_StrictModel):
    """Enrolled host & company summary returned after loopback bootstrap pairing."""

    enrolled_company_ids: list[str]
    device_public_key_ed25519: str
    key_fingerprint_sha256: str


class CreateCompanyRequest(_StrictModel):
    """Create a physically isolated sovereign company (`POST /api/v1/companies`)."""

    slug: str
    name: str
    owner_display_name: str = "Founder"
    owner_device_name: str = "Primary Device"
    owner_device_kind: DeviceKind = "cli"
    step_up_credential_kind: StepUpCredentialKind = "none"
    step_up_credential_id: str | None = None
    step_up_public_key_cose: str | None = None
    policy: CompanyPolicy | None = None


class CompanySummaryDto(_StrictModel):
    """Sovereign company summary + live 3-state Presence."""

    company_id: str
    slug: str
    name: str
    status: CompanyStatus
    paused: bool
    node_public_key_ed25519: str
    node_id: str
    relay_url: str | None
    presence: PresenceState
    presence_reasons: list[str]
    version: int
    created_at: str
    updated_at: str


class CreateCompanyResponse(_StrictModel):
    """Created company + one-time offline Owner Recovery Key (displayed once)."""

    company: CompanySummaryDto
    owner_member_id: str
    owner_device_id: str
    owner_recovery_private_key_ed25519: str
    owner_recovery_public_key_ed25519: str


class CompanyListResponse(_StrictModel):
    """Bounded list of companies accessible to caller's verified device key."""

    items: list[CompanySummaryDto]
    next_cursor: str | None = None
    has_more: bool = False


class PauseCompanyRequest(_StrictModel):
    """Activate 0ms Company Pause kill switch."""

    reason: str = "Operator pause"


class ResumeCompanyRequest(_StrictModel):
    """Resume a paused company (owner signed step-up required)."""

    reason: str


class BriefingAckRequest(_StrictModel):
    """Advance caller's `members.last_visited_at` clamped <= now()."""

    ack_at: str | None = None


class BriefingAckResponse(_StrictModel):
    """Confirmed briefing acknowledgement timestamp."""

    last_visited_at: str


class StepUpChallengeRequest(_StrictModel):
    """Mint a 60s single-use step-up challenge bound to an exact target mutation."""

    method: str
    path_and_query: str
    body_sha256: str
    confirm_slug_header: str = ""


class StepUpChallengeResponse(_StrictModel):
    """Issued step-up challenge payload."""

    challenge_id: str
    nonce: str
    canonical_digest_sha256: str
    expires_at: str


class PairRedeemRequest(_StrictModel):
    """Redeem a single-use pairing invite token with `sourdough-pair-v1` Ed25519 PoP."""

    token: str
    device_name: str
    device_kind: DeviceKind = "browser"
    new_device_public_key_ed25519: str
    proof_of_possession_ed25519: str
    noise_handshake_hash: str = ""
    step_up_credential_kind: StepUpCredentialKind = "none"
    step_up_credential_id: str | None = None
    step_up_public_key_cose: str | None = None


class RecoverOwnerRequest(_StrictModel):
    """Offline Owner Recovery Key redemption (`sourdough-recover-v1`)."""

    recovery_public_key_ed25519: str
    target_owner_member_id: str
    new_device_public_key_ed25519: str
    device_name: str = "Recovered Owner Device"
    device_kind: DeviceKind = "cli"
    revoke_device_ids: list[str] = Field(default_factory=list)
    revoke_all_other_devices: bool = False
    new_owner_recovery_key_sha256: str | None = None
    step_up_credential_kind: StepUpCredentialKind = "none"
    step_up_credential_id: str | None = None
    step_up_public_key_cose: str | None = None


class RotateRecoveryKeyRequest(_StrictModel):
    """Rotate `company.owner_recovery_key_sha256` (owner step-up)."""

    new_owner_recovery_key_sha256: str


class RelayConfigRequest(_StrictModel):
    """Configure outbound E2EE Relay URL (owner step-up)."""

    relay_url: str


class RelayClaimProofRequest(_StrictModel):
    """Request `"sourdough-relay-claim-v1"` Ed25519 PoP signed by server-only `node.key`."""

    relay_host: str
    nonce: str
    expires_at: str


class RelayClaimProofResponse(_StrictModel):
    """Signed node claim proof for blind E2EE Relay registration."""

    company_id: str
    node_id: str
    node_public_key_ed25519: str
    relay_host: str
    nonce: str
    expires_at: str
    signature_ed25519: str


class UpdateMemberRequest(_StrictModel):
    """Update member display name or role (owner step-up)."""

    display_name: str | None = None
    role: MemberRole | None = None


class CreatePairingInviteRequest(_StrictModel):
    """Create a short-TTL single-use device or team member pairing invite."""

    target_member_id: str | None = None
    invited_role: MemberRole | None = None
    invited_display_name: str | None = None
    ttl_seconds: int = Field(default=600, ge=60, le=3600)

    @model_validator(mode="after")
    def _validate_invite_shape(self) -> Self:
        has_target = self.target_member_id is not None and bool(self.target_member_id.strip())
        has_role = self.invited_role is not None
        has_name = self.invited_display_name is not None and bool(self.invited_display_name.strip())
        if has_target:
            if has_role or self.invited_display_name is not None:
                raise ValueError(
                    "Device pairing invites with target_member_id must omit "
                    "invited_role and invited_display_name."
                )
            return self
        if self.target_member_id is not None:
            raise ValueError("target_member_id must be non-blank when provided.")
        if not (has_role and has_name):
            raise ValueError(
                "Pairing invite requires either target_member_id or both "
                "invited_role and non-blank invited_display_name."
            )
        return self


class CreateAgentRequest(_StrictModel):
    """Create a persistent Agent and its default P3 learning Trigger (owner step-up)."""

    slug: str
    name: str
    role_summary: str = ""
    model_preference: str
    sandbox_image: str | None = None
    policy: AgentPolicy | None = None


class UpdateAgentRequest(_StrictModel):
    """Update persistent Agent metadata or policy with optimistic version CAS."""

    name: str | None = None
    role_summary: str | None = None
    model_preference: str | None = None
    sandbox_image: str | None = None
    policy: AgentPolicy | None = None
    version: int | None = None


class CreateTaskRequest(_StrictModel):
    """Create a top-level or child Task and enqueue its initial Session."""

    title: str
    description: str = ""
    owner_agent_id: str | None = None
    priority_lane: PriorityLane = 1
    parent_task_id: str | None = None
    acceptance_criteria: str | None = None
    review_branch: str | None = None


class UpdateTaskRequest(_StrictModel):
    """Update Task metadata or execute atomic single-step owner handoff."""

    title: str | None = None
    description: str | None = None
    priority_lane: PriorityLane | None = None
    owner_agent_id: str | None = None
    version: int | None = None


class SteerTaskRequest(_StrictModel):
    """Human steering direction on an active or blocked Task."""

    message: str


class UndoTaskRequest(_StrictModel):
    """Optional audit reason for 1-click non-destructive `[Undo]`."""

    reason: str | None = None


class CreateTriggerRequest(_StrictModel):
    """Create a cron, timer, or connector event Trigger."""

    owner_agent_id: str
    kind: TriggerKind
    priority_lane: PriorityLane = 2
    connector_id: str | None = None
    spec: dict[str, object] = Field(default_factory=dict)
    pace_limits: dict[str, object] = Field(default_factory=dict)
    next_fire_at: str | None = None

    @model_validator(mode="after")
    def _validate_event_connector(self) -> Self:
        if self.kind == "event" and (self.connector_id is None or not self.connector_id.strip()):
            raise ValueError("Event triggers require a non-blank connector_id.")
        return self


class UpdateTriggerRequest(_StrictModel):
    """Update Trigger spec or pace limits with optimistic version CAS."""

    spec: dict[str, object] | None = None
    pace_limits: dict[str, object] | None = None
    next_fire_at: str | None = None
    version: int | None = None


class ResolveProposalRequest(_StrictModel):
    """Human decision (`approve | steer | reject`) bound to `payload_sha256`."""

    decision: Literal["approve", "steer", "reject"]
    payload_sha256: str
    resolution_note: str | None = None
    cancel_task: bool = False


class ReconcileExternalActionRequest(_StrictModel):
    """Manual reconciliation or upstream status lookup for an `unknown` External Action."""

    manual_outcome: Literal["confirmed", "failed"] | None = None
    upstream_ref: str | None = None
    evidence_note: str | None = None


class UpdateFindingRequest(_StrictModel):
    """Acknowledge or dismiss a Finding."""

    status: Literal["acknowledged", "dismissed"]
    resolution_note: str | None = None


class PromoteFindingRequest(_StrictModel):
    """Promote an open Finding directly into a P1 Task."""

    owner_agent_id: str | None = None


class WorkspaceFilePutRequest(_StrictModel):
    """Owner direct commit of one workspace file with Git CAS."""

    path: str
    content: str
    expected_head_sha: str
    message: str = "Owner workspace update"


class WorkspaceRestoreRequest(_StrictModel):
    """Owner non-force atomic workspace restore commit."""

    target_commit_sha: str
    expected_head_sha: str
    reason: str


class PolicyUpdateRequest(_StrictModel):
    """Replace 5-axis CompanyPolicy with optimistic version CAS (owner step-up)."""

    policy: CompanyPolicy
    version: int | None = None


class CreateConnectorRequest(_StrictModel):
    """Register an external MCP, HTTP, HTTPS Git, or Channel Connector (owner step-up)."""

    slug: str
    kind: ConnectorKind
    config: dict[str, object] = Field(default_factory=dict)


class UpdateConnectorRequest(_StrictModel):
    """Update Connector config/status with optimistic version CAS."""

    config: dict[str, object] | None = None
    status: ConnectorStatus | None = None
    version: int | None = None


class CreateSecretRequest(_StrictModel):
    """Write-only Secret creation (owner step-up; plaintext never returned)."""

    name: str
    value: str
    connector_id: str | None = None


class RotateSecretRequest(_StrictModel):
    """Write-only Secret rotation or rebind from `awaiting_rebind` (owner step-up)."""

    value: str
    version: int | None = None


class PagedListResponse(_StrictModel):
    """Canonical bounded honest pagination response envelope."""

    items: list[dict[str, object]]
    next_cursor: str | None = None
    has_more: bool = False


class CreateFindingRequest(_StrictModel):
    """Optional API finding DTO shape for OpenAPI completeness."""

    kind: FindingKind
    title: str
    summary: str
    evidence_refs: list[str]
    details: JsonObject | None = None
