"""Core-owned stateless ConnectorAdapter DIP contract (implemented strictly in external/)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from pydantic import BaseModel


@dataclass(frozen=True, slots=True)
class ConnectorCapabilities:
    supports_outbound: bool = True
    supports_webhook_inbound: bool = False
    supports_idempotency_key: bool = False
    supports_reconcile: bool = False
    supports_views: bool = False


@dataclass(frozen=True, slots=True)
class OAuthConfig:
    """Declarative OAuth 2.1 PKCE metadata owned by adapters requiring OAuth."""

    authorize_url: str
    token_url: str
    scopes: tuple[str, ...] = ()
    pkce_required: bool = True


@dataclass(frozen=True, slots=True)
class HttpResponse:
    status_code: int
    headers: Mapping[str, str]
    body: bytes


class HttpClient(Protocol):
    """SSRF-enforcing HTTP client injected by ConnectorService (atomic resolve-and-pin)."""

    async def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        json_body: Any = None,
        content: bytes | None = None,
        timeout_seconds: float = 30.0,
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
class ConnectorViewSpec:
    """Optional read-through dashboard view declaration (zero Core DB tables)."""

    view_id: str
    title: str
    layout: Literal["metrics", "table", "series", "json"]


class ConnectorAdapter(Protocol):
    """Unified stateless, secret-less adapter contract owned by Core (implemented in external/)."""

    adapter_type: str
    capabilities: ConnectorCapabilities

    def config_schema(self) -> type[BaseModel]: ...

    def oauth_config(self) -> OAuthConfig | None: ...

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
    ) -> Sequence[NormalizedInboundEvent]: ...

    def list_views(self) -> Sequence[ConnectorViewSpec]: ...

    async def fetch_view(
        self,
        config: BaseModel,
        view_id: str,
        params: Mapping[str, Any],
        *,
        http: HttpClient,
        auth: AuthContext | None,
    ) -> Mapping[str, Any]: ...
