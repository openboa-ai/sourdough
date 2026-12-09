"""Core-owned stateless ConnectorAdapter DIP contract (implemented strictly in external/)."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, TypedDict, Unpack, runtime_checkable

from pydantic import BaseModel

ViewLayout = Literal["metrics", "table", "series", "json", "markdown", "progress"]
ViewAuthMode = Literal["shared", "none"]
InboundDriverMode = Literal["webhook", "stream"]


MAX_AGENT_GUIDE_BYTES = 4096


@dataclass(frozen=True, slots=True)
class ConnectorCapabilityGuide:
    """Self-describing external capability metadata returned by adapters for agent discovery."""

    event_topics: tuple[str, ...] = ()
    agent_guide: str = ""


@dataclass(frozen=True, slots=True)
class ConnectorCapabilities:
    supports_outbound: bool = True
    supports_webhook_inbound: bool = False
    supports_stream_inbound: bool = False
    supports_idempotency_key: bool = False
    supports_reconcile: bool = False
    supports_views: bool = False
    supports_pinning: bool = False
    requires_explicit_read_only_policy: bool = False
    supports_oauth_discovery: bool = False
    event_topics: tuple[str, ...] = ()
    agent_guide: str = ""


@dataclass(frozen=True, slots=True)
class OAuthConfig:
    """Declarative OAuth 2.1 PKCE metadata owned by adapters requiring OAuth."""

    authorize_url: str
    token_url: str
    scopes: tuple[str, ...] = ()
    pkce_required: bool = True
    client_id: str | None = None
    resource: str | None = None
    discovery_url: str | None = None


@dataclass(frozen=True, slots=True)
class CredentialFieldSpec:
    """Declarative write-only credential slot exposed by a prebuilt connector preset."""

    field_id: str
    label: str
    kind: Literal["token", "json_secret", "oauth2", "webhook_secret"]
    required: bool = False
    description: str = ""
    target: Literal["secret_ref", "webhook_secret_ref"] = "secret_ref"
    suggested_key: str = ""


@dataclass(frozen=True, slots=True)
class PermissionPresetSpec:
    """Named least-privilege employee access template for one connector preset."""

    preset_id: str
    label: str
    description: str
    action_patterns: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ConnectorPresetManifest:
    """Static prebuilt connector manifest rendered by Board Client with zero code execution."""

    preset_id: str
    adapter_type: str
    display_name: str
    category: str
    description: str
    default_ledger_authority: Literal["none", "simulated", "authoritative"] = "none"
    default_target_binding: Mapping[str, Any] = field(default_factory=dict)
    default_auth_kind: Literal["none", "bearer", "oauth2"] = "none"
    default_inbound_mode: Literal["none", "webhook", "transport", "stream"] = "none"
    default_config: Mapping[str, Any] = field(default_factory=dict)
    default_call_policy: Mapping[str, Any] = field(default_factory=dict)
    auth_fields: tuple[CredentialFieldSpec, ...] = ()
    permission_presets: tuple[PermissionPresetSpec, ...] = ()
    default_views_hint: tuple[str, ...] = ()
    event_topics: tuple[str, ...] = ()
    agent_guide: str = ""


@dataclass(frozen=True, slots=True)
class HttpResponse:
    status_code: int
    headers: Mapping[str, str]
    body: bytes


class HttpRequestOptions(TypedDict, total=False):
    """Optional headers, payload, and timeout parameters for outbound connector HTTP calls."""

    headers: Mapping[str, str] | None
    json_body: object
    content: bytes | None
    timeout_seconds: float


class HttpClient(Protocol):
    """SSRF-enforcing HTTP client injected by ConnectorService (atomic resolve-and-pin)."""

    async def request(
        self,
        method: str,
        url: str,
        **opts: Unpack[HttpRequestOptions],
    ) -> HttpResponse: ...


class AuthContext(Protocol):
    """Opaque per-request credential injector hiding SecretStore internals from external/."""

    auth_kind: Literal["none", "bearer", "oauth2", "hmac"]

    def apply_outbound_headers(
        self,
        headers: dict[str, str],
        *,
        header_map: Mapping[str, str] | None = None,
    ) -> None: ...

    def verify_hmac_sha256(self, payload: bytes, expected_hex_digest: str) -> bool: ...

    def sign_hmac_sha256(
        self,
        payload: bytes,
        *,
        secret_field: str | None = None,
    ) -> str: ...


@dataclass(frozen=True, slots=True)
class HealthStatus:
    ok: bool
    detail: str = ""


@dataclass(frozen=True, slots=True)
class ConnectorActionSpec:
    name: str
    summary: str
    input_schema: Mapping[str, Any]
    read_only_hint: bool = False
    destructive_hint: bool = True
    idempotent_hint: bool = False


@dataclass(frozen=True, slots=True)
class OutboundSessionContext:
    """Per-connector runtime session & pin-verification metadata injected by Plane 1."""

    session_id: str | None = None
    pin_verified_fresh: bool = False
    accepts_idempotency_key: bool | None = None
    on_pins_verified: Callable[[Sequence[str]], None] | None = None


@dataclass(frozen=True, slots=True)
class ActionInvokeRequest:
    action_name: str
    args: Mapping[str, Any] = field(default_factory=dict)
    idempotency_key: str | None = None
    timeout_seconds: float = 30.0


@dataclass(frozen=True, slots=True)
class InvokeSucceeded:
    kind: Literal["succeeded"] = "succeeded"
    data: Mapping[str, Any] = field(default_factory=dict)
    external_ref_id: str | None = None


@dataclass(frozen=True, slots=True)
class InvokeFailed:
    kind: Literal["failed"] = "failed"
    error_code: str = "external_error"
    message: str = ""
    retryable: bool = False


@dataclass(frozen=True, slots=True)
class InvokeUnknown:
    """Ambiguous transport outcome requiring query-first reconcile() rather than blind retry."""

    kind: Literal["unknown"] = "unknown"
    message: str = ""


InvokeOutcome = InvokeSucceeded | InvokeFailed | InvokeUnknown


@dataclass(frozen=True, slots=True)
class ReconcileConfirmedSucceeded:
    kind: Literal["confirmed_succeeded"] = "confirmed_succeeded"
    data: Mapping[str, Any] = field(default_factory=dict)
    external_ref_id: str | None = None


@dataclass(frozen=True, slots=True)
class ReconcileConfirmedFailed:
    kind: Literal["confirmed_failed"] = "confirmed_failed"
    error_code: str = "external_error"
    message: str = ""


@dataclass(frozen=True, slots=True)
class ReconcileNotFound:
    kind: Literal["not_found"] = "not_found"


@dataclass(frozen=True, slots=True)
class ReconcileStillPending:
    kind: Literal["still_pending"] = "still_pending"


@dataclass(frozen=True, slots=True)
class ReconcileUnsupported:
    kind: Literal["unsupported"] = "unsupported"
    reason: str = ""


ReconcileOutcome = (
    ReconcileConfirmedSucceeded
    | ReconcileConfirmedFailed
    | ReconcileNotFound
    | ReconcileStillPending
    | ReconcileUnsupported
)


@dataclass(frozen=True, slots=True)
class RawWebhookRequest:
    headers: Mapping[str, str]
    raw_body: bytes
    received_at_ns: int


@dataclass(frozen=True, slots=True)
class NormalizedInboundEvent:
    event_type: str
    dedupe_key: str
    resource_ref: str = ""
    payload: Mapping[str, Any] = field(default_factory=dict)
    occurred_at_ns: int | None = None


@dataclass(frozen=True, slots=True)
class WebhookParseResult:
    """Parsed webhook result allowing verified challenge handshakes (e.g. url_verification)."""

    events: Sequence[NormalizedInboundEvent] = ()
    challenge_response: Mapping[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class ConnectorViewSpec:
    """Optional read-through dashboard view declaration (zero Core DB tables)."""

    view_id: str
    title: str
    layout: ViewLayout
    ttl_seconds: int | None = None
    auth_mode: ViewAuthMode = "shared"


@dataclass(frozen=True, slots=True)
class StreamOpenSpec:
    """Adapter-prepared outbound stream connection specification (URL + headers)."""

    url: str
    headers: Mapping[str, str] = field(default_factory=dict)


@runtime_checkable
class ConnectorAdapter(Protocol):
    """Unified stateless, secret-less adapter contract owned by Core (implemented in external/)."""

    adapter_type: str
    capabilities: ConnectorCapabilities

    def config_schema(self) -> type[BaseModel]: ...

    def oauth_config(self, config: BaseModel | None = None) -> OAuthConfig | None: ...

    async def health_check(
        self,
        config: BaseModel,
        *,
        http: HttpClient,
        auth: AuthContext | None,
    ) -> HealthStatus: ...

    async def list_actions(
        self,
        config: BaseModel,
        *,
        http: HttpClient,
        auth: AuthContext | None,
    ) -> Sequence[ConnectorActionSpec]: ...

    async def invoke(
        self,
        config: BaseModel,
        request: ActionInvokeRequest,
        *,
        http: HttpClient,
        auth: AuthContext | None,
    ) -> InvokeOutcome: ...

    async def reconcile(
        self,
        config: BaseModel,
        idempotency_key: str,
        *,
        http: HttpClient,
        auth: AuthContext | None,
    ) -> ReconcileOutcome: ...

    async def parse_webhook(
        self,
        config: BaseModel,
        raw_request: RawWebhookRequest,
        *,
        webhook_auth: AuthContext | None,
    ) -> Sequence[NormalizedInboundEvent] | WebhookParseResult: ...

    def list_views(self, config: BaseModel | None = None) -> Sequence[ConnectorViewSpec]: ...

    async def fetch_view(
        self,
        config: BaseModel,
        view_id: str,
        params: Mapping[str, Any],
        *,
        http: HttpClient,
        auth: AuthContext | None,
    ) -> Mapping[str, Any]: ...


@runtime_checkable
class StaticActionAdapter(Protocol):
    """Optional SPI Protocol for adapters whose actions can be derived statically from config."""

    def static_actions(self, config: BaseModel) -> Sequence[ConnectorActionSpec]: ...


@runtime_checkable
class PinnableConnectorAdapter(Protocol):
    """Optional SPI Protocol for adapters supporting 2-step SHA-256 schema preview & pinning."""

    async def preview_tools(
        self,
        config: BaseModel,
        *,
        http: HttpClient,
        auth: AuthContext | None,
    ) -> Sequence[tuple[ConnectorActionSpec, str]]: ...

    def apply_approved_pins(
        self,
        raw_config: Mapping[str, Any],
        approved_pins: Mapping[str, str],
    ) -> Mapping[str, Any]: ...

    def extract_pinned_hashes(self, raw_config: Mapping[str, Any]) -> Mapping[str, str]: ...


@runtime_checkable
class StreamableConnectorAdapter(Protocol):
    """Optional SPI Protocol for adapters supporting Plane 1 supervised SSE inbound streams."""

    async def prepare_stream(
        self,
        config: BaseModel,
        *,
        http: HttpClient,
        auth: AuthContext | None,
        last_event_id: str | None = None,
    ) -> StreamOpenSpec | None: ...

    def parse_stream_event(
        self,
        config: BaseModel,
        *,
        event_id: str | None,
        event_type: str,
        data: str,
        now_ns: int,
    ) -> NormalizedInboundEvent | None: ...


@runtime_checkable
class OAuthDiscoverableAdapter(Protocol):
    """Optional SPI Protocol for adapters supporting RFC 9728 OAuth 2.1 endpoint discovery."""

    def discovery_url(self, config: BaseModel) -> str | None: ...

    def apply_discovered_oauth(
        self,
        raw_config: Mapping[str, Any],
        oauth: OAuthConfig,
    ) -> Mapping[str, Any]: ...


@runtime_checkable
class SelfDescribingConnectorAdapter(Protocol):
    """Optional SPI Protocol exposing event_topics and bounded agent_guide for discovery."""

    def describe_capabilities(
        self, config: BaseModel | None = None
    ) -> ConnectorCapabilityGuide: ...


@runtime_checkable
class OutboundDriver(Protocol):
    """Composable stateless outbound action channel driver (e.g. 'mcp', 'http_json')."""

    driver_type: str
    capabilities: ConnectorCapabilities

    def config_schema(self) -> type[BaseModel]: ...

    def oauth_config(self, config: BaseModel | None = None) -> OAuthConfig | None: ...

    async def health_check(
        self,
        config: BaseModel,
        *,
        http: HttpClient,
        auth: AuthContext | None,
    ) -> HealthStatus: ...

    async def list_actions(
        self,
        config: BaseModel,
        *,
        http: HttpClient,
        auth: AuthContext | None,
    ) -> Sequence[ConnectorActionSpec]: ...

    async def invoke(
        self,
        request: ActionInvokeRequest,
        config: BaseModel,
        *,
        http: HttpClient,
        auth: AuthContext | None,
        session_ctx: OutboundSessionContext | None = None,
    ) -> tuple[InvokeOutcome, str | None]: ...

    async def reconcile(
        self,
        config: BaseModel,
        idempotency_key: str,
        *,
        http: HttpClient,
        auth: AuthContext | None,
    ) -> ReconcileOutcome: ...


@runtime_checkable
class InboundDriver(Protocol):
    """Composable stateless inbound event channel driver ('webhook', 'sse_generic', 'mcp_sse')."""

    driver_type: str
    mode: InboundDriverMode

    def config_schema(self) -> type[BaseModel]: ...

    async def parse_webhook(
        self,
        config: BaseModel,
        raw_request: RawWebhookRequest,
        *,
        webhook_auth: AuthContext | None,
    ) -> Sequence[NormalizedInboundEvent] | WebhookParseResult: ...

    async def prepare_stream(
        self,
        config: BaseModel,
        *,
        http: HttpClient,
        auth: AuthContext | None,
        last_event_id: str | None = None,
    ) -> StreamOpenSpec | None: ...

    def parse_stream_event(
        self,
        config: BaseModel,
        *,
        event_id: str | None,
        event_type: str,
        data: str,
        now_ns: int,
    ) -> NormalizedInboundEvent | None: ...


@runtime_checkable
class ViewDriver(Protocol):
    """Composable stateless read-through view channel driver ('http_view', 'mcp_resource_view')."""

    driver_type: str

    def config_schema(self) -> type[BaseModel]: ...

    def list_views(self, config: BaseModel | None = None) -> Sequence[ConnectorViewSpec]: ...

    async def fetch_view(
        self,
        config: BaseModel,
        view_id: str,
        params: Mapping[str, Any],
        *,
        http: HttpClient,
        auth: AuthContext | None,
    ) -> Mapping[str, Any]: ...


@runtime_checkable
class SessionAwareConnectorAdapter(Protocol):
    """Optional SPI Protocol for adapters accepting Plane 1 OutboundSessionContext on invoke."""

    async def invoke_with_session(
        self,
        config: BaseModel,
        request: ActionInvokeRequest,
        *,
        http: HttpClient,
        auth: AuthContext | None,
        session_ctx: OutboundSessionContext | None = None,
    ) -> tuple[InvokeOutcome, str | None]: ...


@runtime_checkable
class ChannelDriverPlugin(Protocol):
    """Optional SPI Protocol for entry-point plugins exporting 3-channel composable drivers."""

    def get_outbound_drivers(self) -> Sequence[OutboundDriver]: ...

    def get_inbound_drivers(self) -> Sequence[InboundDriver]: ...

    def get_view_drivers(self) -> Sequence[ViewDriver]: ...


@runtime_checkable
class ConnectorPlugin(Protocol):
    """Entry-point plugin contract registered under entry_points(group='sourdough.connectors')."""

    def get_adapters(self) -> Sequence[ConnectorAdapter]: ...

    def get_presets(self) -> Sequence[ConnectorPresetManifest]: ...
