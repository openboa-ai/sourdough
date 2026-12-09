"""Pydantic v2 wire schemas for :8080 connectors, OAuth 2.1, secrets & views endpoints."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictStr, field_validator

ConnectorLedgerAuthority = Literal["none", "simulated", "authoritative"]
ConnectorAuthKind = Literal["none", "bearer", "oauth2"]
ConnectorInboundMode = Literal["none", "webhook", "transport", "stream"]
ConnectorStatus = Literal["active", "disabled"]
ViewLayout = Literal["metrics", "table", "series", "json", "markdown", "progress"]


class ConnectorTargetBindingSchema(BaseModel):
    """Explicit external account, workspace, and scope binding for a connector."""

    model_config = ConfigDict(extra="forbid")

    account_label: str = ""
    aud_tenant: str | None = None
    installation_id: str | None = None
    resource_scopes: list[str] = Field(default_factory=list)
    allowed_auth_hosts: list[str] = Field(default_factory=list)


class ConnectorViewSpecResponse(BaseModel):
    """Declared read-through view metadata exposed by a connector adapter."""

    view_id: str
    title: str
    layout: str


class ConnectorCapabilitiesResponse(BaseModel):
    """Feature capability flags declared by an installed connector adapter."""

    model_config = ConfigDict(extra="allow")

    supports_outbound: bool = True
    supports_webhook_inbound: bool = False
    supports_stream_inbound: bool = False
    supports_idempotency_key: bool = False
    supports_reconcile: bool = False
    supports_views: bool = False
    supports_pinning: bool = False
    requires_explicit_read_only_policy: bool = False
    supports_oauth_discovery: bool = False
    event_topics: list[str] = Field(default_factory=list)
    agent_guide: str = ""


class ConnectorOAuthConfigResponse(BaseModel):
    """OAuth 2.1 PKCE metadata advertised by a connector adapter."""

    authorize_url: str
    token_url: str
    scopes: list[str] = Field(default_factory=list)
    pkce_required: bool = True
    client_id: str | None = None
    resource: str | None = None
    discovery_url: str | None = None


class ConnectorCatalogEntryResponse(BaseModel):
    """Discovery descriptor for one installed connector adapter."""

    adapter_type: str
    capabilities: ConnectorCapabilitiesResponse
    config_schema: dict[str, Any]
    oauth_config: ConnectorOAuthConfigResponse | None = None
    views: list[ConnectorViewSpecResponse] = Field(default_factory=list)


class CredentialFieldSpecResponse(BaseModel):
    """Write-only credential field specification declared by a connector preset."""

    field_id: str
    label: str
    kind: str
    required: bool = False
    description: str = ""
    target: str = "secret_ref"
    suggested_key: str = ""


class PermissionPresetSpecResponse(BaseModel):
    """Least-privilege employee action pattern preset for a connector."""

    preset_id: str
    label: str
    description: str
    action_patterns: list[str]


class ConnectorPresetManifestResponse(BaseModel):
    """Declarative connector preset manifest surfaced in the catalog."""

    model_config = ConfigDict(extra="allow")

    preset_id: str
    adapter_type: str
    display_name: str
    category: str
    description: str
    default_ledger_authority: ConnectorLedgerAuthority = "none"
    default_target_binding: ConnectorTargetBindingSchema = Field(
        default_factory=ConnectorTargetBindingSchema
    )
    default_auth_kind: ConnectorAuthKind = "none"
    default_inbound_mode: ConnectorInboundMode = "none"
    default_config: dict[str, Any] = Field(default_factory=dict)
    default_call_policy: dict[str, Any] = Field(default_factory=dict)
    auth_fields: list[CredentialFieldSpecResponse] = Field(default_factory=list)
    permission_presets: list[PermissionPresetSpecResponse] = Field(default_factory=list)
    default_views_hint: list[str] = Field(default_factory=list)
    event_topics: list[str] = Field(default_factory=list)
    agent_guide: str = ""


class ConnectorCatalogResponse(BaseModel):
    """Installed connector adapters and declarative presets (GET /v1/admin/connectors/catalog)."""

    adapters: list[ConnectorCatalogEntryResponse]
    presets: list[ConnectorPresetManifestResponse] = Field(default_factory=list)


class ConnectorSummaryResponse(BaseModel):
    """Registered company connector summary returned by GET /v1/admin/connectors."""

    connector_id: str
    name: str
    adapter_type: str
    ledger_authority: ConnectorLedgerAuthority
    target_binding: ConnectorTargetBindingSchema = Field(
        default_factory=ConnectorTargetBindingSchema
    )
    auth_kind: str
    inbound_mode: str
    status: str
    config: dict[str, Any]
    call_policy: dict[str, Any]
    secret_ref: str | None = None
    webhook_secret_ref: str | None = None
    views: list[ConnectorViewSpecResponse] = Field(default_factory=list)
    secret_present: bool = False
    webhook_secret_present: bool = False
    stream_status: str | None = None
    actions: list[str] = Field(default_factory=list)
    action_effect_classes: dict[
        str, Literal["read", "internal_write", "external_commit", "financial_commit"]
    ] = Field(default_factory=dict)
    preset_id: str | None = None


class ConnectorListResponse(BaseModel):
    """Registered company connectors list (GET /v1/admin/connectors)."""

    connectors: list[ConnectorSummaryResponse]


class RegisterConnectorRequest(BaseModel):
    """Request body for registering a connector instance (POST /v1/admin/connectors)."""

    name: StrictStr
    adapter_type: StrictStr
    ledger_authority: ConnectorLedgerAuthority = "none"
    target_binding: ConnectorTargetBindingSchema | None = None
    auth_kind: ConnectorAuthKind = "none"
    inbound_mode: ConnectorInboundMode = "none"
    config: dict[str, Any] | None = None
    call_policy: dict[str, Any] | None = None
    secret_ref: StrictStr | None = None
    webhook_secret_ref: StrictStr | None = None
    preset_id: StrictStr | None = None
    auto_sync: StrictBool | None = None
    override_readiness_gate: StrictBool = False
    override_reason: StrictStr | None = None


class ConnectorRegistrationResponse(BaseModel):
    """201 Created response for POST /v1/admin/connectors."""

    connector_id: str
    name: str
    adapter_type: str
    ledger_authority: ConnectorLedgerAuthority
    target_binding: ConnectorTargetBindingSchema = Field(
        default_factory=ConnectorTargetBindingSchema
    )
    status: str
    actions: list[str]
    preset_id: str | None = None


class ConnectorPatchRequest(BaseModel):
    """Partial deep-merge update body for PATCH /v1/admin/connectors/{name}."""

    model_config = ConfigDict(extra="forbid")

    ledger_authority: ConnectorLedgerAuthority | None = None
    target_binding: dict[str, Any] | None = None
    auth_kind: ConnectorAuthKind | None = None
    inbound_mode: ConnectorInboundMode | None = None
    status: ConnectorStatus | None = None
    config: dict[str, Any] | None = None
    call_policy: dict[str, Any] | None = None
    secret_ref: StrictStr | None = None
    webhook_secret_ref: StrictStr | None = None
    preset_id: StrictStr | None = None
    override_readiness_gate: StrictBool = False
    override_reason: StrictStr | None = None


class ConnectorPatchResponse(BaseModel):
    """Updated connector metadata returned by PATCH /v1/admin/connectors/{name}."""

    connector_id: str
    name: str
    adapter_type: str
    ledger_authority: ConnectorLedgerAuthority
    target_binding: ConnectorTargetBindingSchema = Field(
        default_factory=ConnectorTargetBindingSchema
    )
    auth_kind: str
    inbound_mode: str
    status: str


class ConnectorSyncRequest(BaseModel):
    """Optional JSON body for POST /v1/admin/connectors/{name}/sync."""

    preview: StrictBool | None = None
    approve: StrictBool | None = None
    expected_pins: dict[StrictStr, StrictStr] | None = None

    @field_validator("expected_pins")
    @classmethod
    def _validate_expected_pins(cls, pins: dict[str, str] | None) -> dict[str, str] | None:
        if pins is None:
            return None
        for key, digest in pins.items():
            if not key.strip() or not digest.strip():
                raise ValueError(
                    "Field 'expected_pins' must map non-empty tool names to hash strings."
                )
        return pins


class PendingPinResponse(BaseModel):
    """Discovered connector tool schema awaiting SHA-256 pin approval."""

    model_config = ConfigDict(extra="allow")

    name: str
    summary: str = ""
    sha256: str
    input_schema: dict[str, Any] | None = None


class ConnectorSyncResponse(BaseModel):
    """Schema sync and pin-approval summary for POST /v1/admin/connectors/{name}/sync."""

    name: str
    actions: list[str]
    pending_pins: list[PendingPinResponse] = Field(default_factory=list)
    approved: bool = False


class ConnectorTestResponse(BaseModel):
    """Connector health probe result (POST /v1/admin/connectors/{name}/test)."""

    name: str
    ok: bool
    detail: str


class ConnectorDeleteResponse(BaseModel):
    """Connector deletion confirmation (DELETE /v1/admin/connectors/{name})."""

    name: str
    deleted: bool


class ConnectorReconcileRequest(BaseModel):
    """Request body for POST /v1/admin/connectors/{name}/reconcile."""

    idempotency_key: StrictStr


class ConnectorReconcileResponse(BaseModel):
    """Outcome of reconciling an outcome_unknown connector outbox entry."""

    outbox_id: str
    connector: str
    idempotency_key: str
    outcome: str
    state: str
    external_ref_id: str | None = None
    detail: str = ""


class OAuthStartRequest(BaseModel):
    """Optional request body for POST /v1/admin/connectors/{name}/oauth/start."""

    redirect_uri: StrictStr | None = None


class OAuthStartResponse(BaseModel):
    """PKCE S256 authorization URL and one-time state returned by oauth/start."""

    name: str
    state: str
    authorize_url: str
    token_url: str
    scopes: list[str]
    pkce_required: bool


class OAuthCallbackRequest(BaseModel):
    """JSON body accepted by POST OAuth callback endpoints."""

    code: StrictStr = ""
    state: StrictStr = ""
    redirect_uri: StrictStr | None = None


class OAuthCallbackResponse(BaseModel):
    """Completion receipt returned by OAuth callback endpoints."""

    name: str
    connected: bool
    adapter_type: str


class SecretPutRequest(BaseModel):
    """Write-only secret storage payload for PUT /v1/admin/secrets/{key}."""

    value: StrictStr
    allow_ephemeral: StrictBool | None = False

    @field_validator("value")
    @classmethod
    def _non_blank_value(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Secret value must be non-empty and non-whitespace.")
        return value


class SecretPutResponse(BaseModel):
    """Secret storage confirmation (never echoes secret material)."""

    key: str
    secret_ref: str
    stored: bool
    persistent: bool


class SecretDeleteResponse(BaseModel):
    """Secret deletion confirmation (DELETE /v1/admin/secrets/{key})."""

    key: str
    deleted: bool


class AppViewSummaryResponse(BaseModel):
    """Plane 1 parsed metadata for one Company App View manifest."""

    id: str
    path: str
    title: str
    description: str = ""
    refresh_seconds: int | None = None
    blocks: list[dict[str, Any]] = Field(default_factory=list)
    parse_error: str | None = None


class AppViewListResponse(BaseModel):
    """Company App Views discovered on default_branch (GET /v1/admin/views)."""

    branch: str
    views: list[AppViewSummaryResponse]


class AppViewRenderedBlockResponse(BaseModel):
    """One rendered block inside a Plane 1 Company App View."""

    id: str
    title: str
    layout: str
    source_kind: str
    source_label: str
    cached_at_ns: int
    stale: bool
    data: dict[str, Any] | None = None
    span: int | None = None
    connector: str | None = None
    view_id: str | None = None
    error: str | None = None
    error_code: str | None = None
    error_hint: str | None = None


class AppViewRenderResponse(BaseModel):
    """Rendered Plane 1 Company App View payload (GET /v1/admin/views/{view_id}/render)."""

    id: str
    path: str
    title: str
    rendered_at_ns: int
    description: str = ""
    refresh_seconds: int | None = None
    parse_error: str | None = None
    blocks: list[AppViewRenderedBlockResponse] = Field(default_factory=list)


class ConnectorViewResponse(BaseModel):
    """Cached read-through connector view snapshot (GET /v1/connectors/{name}/views/{view_id})."""

    model_config = ConfigDict(extra="allow")

    view_id: str = ""
    layout: str
    data: dict[str, Any]
    cached_at_ns: int | None = None
    stale: bool = False
    error_hint: str | None = None
