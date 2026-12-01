"""Typed cross-zone contracts (DTOs and Protocols) shared across Agent, Company, and External zones."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Protocol

from ..errors import DomainRefused

# ============================================================================
# SHARED VALUE TYPES
# ============================================================================

PrincipalKind = Literal["company", "board", "agent", "service"]

GatewayErrorCode = Literal[
    "ok",
    "unauthenticated",
    "run_fenced",
    "paused",
    "policy_denied",
    "conflict",
    "budget_exceeded",
    "invalid_args",
    "internal_error",
]


@dataclass(frozen=True)
class CallerPrincipal:
    company_id: str
    principal_id: str
    kind: PrincipalKind
    run_id: str | None = None
    fencing_token: int | None = None


@dataclass(frozen=True)
class ActionHints:
    read_only: bool = False
    destructive: bool = False
    idempotent: bool = False
    open_world: bool = False


@dataclass(frozen=True)
class CapabilitySpec:
    """Company-projected capability descriptor exposed to authorized callers."""

    action: str
    description: str
    hints: ActionHints
    input_schema: Mapping[str, Any]
    resource_patterns: tuple[str, ...] = ()


@dataclass(frozen=True)
class CapabilityCatalog:
    authorized: tuple[CapabilitySpec, ...]
    requestable_actions: tuple[str, ...]


@dataclass(frozen=True)
class GatewayResponse:
    ok: bool
    call_id: str
    code: GatewayErrorCode
    data: Mapping[str, Any] | None = None
    missing_action: str | None = None
    resource_ref: str | None = None
    requestable: bool = False
    error_message: str | None = None


class MaskedSecret:
    """Ephemeral one-call secret wrapper injected solely by Company Gateway + Vault.

    Masks __repr__ and __str__ to prevent accidental logging or Desk leakage.
    """

    __slots__ = ("_consumed", "_value")

    def __init__(self, value: str) -> None:
        if not isinstance(value, str) or not value:
            raise DomainRefused("MaskedSecret requires a non-empty secret value")
        self._value: str | None = value
        self._consumed = False

    def reveal_once(self) -> str:
        if self._consumed or self._value is None:
            raise DomainRefused("MaskedSecret has already been consumed")
        secret = self._value
        self._value = None
        self._consumed = True
        return secret

    def __repr__(self) -> str:
        return "MaskedSecret(***)"

    def __str__(self) -> str:
        return "***"


# ============================================================================
# 1. GATEWAY CONTRACT (Company Zone — Sole Internal & External Choke Point)
# ============================================================================


class Gateway(Protocol):
    """Single Company choke point: gateway.call(actor, action, args)."""

    def call(
        self,
        actor: CallerPrincipal,
        action: str,
        args: Mapping[str, Any],
        *,
        call_id: str,
        idempotency_key: str | None = None,
    ) -> GatewayResponse: ...

    def list_capabilities(self, actor: CallerPrincipal) -> CapabilityCatalog: ...

    def is_paused(self, company_id: str, scope_ref: str = "company:all") -> bool: ...


# ============================================================================
# 2. CONNECTOR CONTRACT (External Zone — Secret-Less Pure Protocol Adapter)
# ============================================================================


@dataclass(frozen=True)
class ConnectorOperationSpec:
    operation: str
    hints: ActionHints
    input_schema: Mapping[str, Any]


@dataclass(frozen=True)
class VerifiedCallContext:
    company_id: str
    actor_id: str
    connector_id: str
    environment: Literal["sandbox", "external_test", "live", "internal"]
    endpoint_allowlist: tuple[str, ...]
    correlation_id: str
    reconcile_payload: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ConnectorResult:
    status: Literal["settled", "failed", "outcome_unknown"]
    external_ref: str | None
    payload: Mapping[str, Any]
    fee_minor: int = 0
    currency: str = "USD"
    error_code: str | None = None


class Connector(Protocol):
    """Pure protocol adapter: 0% Vault ownership, 0% RBAC, 0% company.sqlite access."""

    plugin_name: str

    def describe_operations(self) -> Sequence[ConnectorOperationSpec]: ...

    def execute(
        self,
        ctx: VerifiedCallContext,
        operation: str,
        payload: Mapping[str, Any],
        secret: MaskedSecret | None,
        idempotency_key: str,
    ) -> ConnectorResult: ...

    def reconcile(
        self,
        ctx: VerifiedCallContext,
        idempotency_key: str,
        secret: MaskedSecret | None,
    ) -> ConnectorResult: ...


# ============================================================================
# 3. DOMAIN CONTRACT (External Zone — Pure Declarative Domain Plugin)
# ============================================================================


class DomainContext(Protocol):
    """Domain-scoped SQLite handle bound inside Company's BEGIN IMMEDIATE transaction."""

    company_id: str

    def execute(self, sql: str, params: Sequence[Any] = ()) -> Any: ...

    def query_all(
        self, sql: str, params: Sequence[Any] = ()
    ) -> Sequence[Mapping[str, Any]]: ...

    def outbox_state(self, idempotency_key: str) -> str | None: ...

    def account_balance(self, account: str, currency: str = "USD") -> int: ...


@dataclass(frozen=True)
class JournalIntent:
    entry_kind: Literal[
        "provider_cost", "connector_fee", "capital", "settlement", "adjustment"
    ]
    account: str
    currency: str
    amount_minor: int
    reference_id: str | None = None
    metadata: Mapping[str, Any] | None = None


@dataclass(frozen=True)
class EventIntent:
    topic: str
    resource_ref: str
    source_event_id: str | None
    payload: Mapping[str, Any]


@dataclass(frozen=True)
class PreparedExternalCall:
    resource_ref: str
    idempotency_key: str
    connector_payload: Mapping[str, Any]
    environment: Literal["sandbox", "external_test", "live", "internal"] = "sandbox"


@dataclass(frozen=True)
class DomainSettlement:
    output: Mapping[str, Any]
    journal_intents: tuple[JournalIntent, ...] = ()
    event_intents: tuple[EventIntent, ...] = ()


class DomainActionHandler(Protocol):
    def __call__(
        self,
        ctx: DomainContext,
        actor: CallerPrincipal,
        args: Mapping[str, Any],
    ) -> DomainSettlement: ...


class DomainPrepareHandler(Protocol):
    def __call__(
        self,
        ctx: DomainContext,
        actor: CallerPrincipal,
        args: Mapping[str, Any],
    ) -> PreparedExternalCall: ...


class DomainSettleHandler(Protocol):
    def __call__(
        self,
        ctx: DomainContext,
        result: ConnectorResult,
    ) -> DomainSettlement: ...


class DomainProjectionReader(Protocol):
    def __call__(
        self,
        company_id: str,
        params: Mapping[str, Any],
    ) -> Mapping[str, Any]: ...


class DomainResourceResolver(Protocol):
    def __call__(
        self,
        ctx: DomainContext,
        actor: CallerPrincipal,
        args: Mapping[str, Any],
    ) -> str: ...


class DomainObserveHandler(Protocol):
    """Read-only observation hook invoked strictly outside SQLite write transactions and Gateway locks."""

    def __call__(
        self,
        actor: CallerPrincipal,
        args: Mapping[str, Any],
    ) -> Mapping[str, Any]: ...


@dataclass(frozen=True)
class DomainActionSpec:
    """Declarative Domain action specification (local or two-phase prepare/settle)."""

    action: str
    description: str
    hints: ActionHints
    is_external_write_sink: bool
    input_schema: Mapping[str, Any]
    handler: DomainActionHandler | None = None
    connector_plugin: str | None = None
    connector_operation: str | None = None
    prepare: DomainPrepareHandler | None = None
    settle: DomainSettleHandler | None = None
    resolve_resource: DomainResourceResolver | None = None
    observe: DomainObserveHandler | None = None


@dataclass(frozen=True)
class DomainProjectionSpec:
    projection_id: str
    title: str
    reader: DomainProjectionReader


class Domain(Protocol):
    """Pure declarative domain pack: 0% permissions/RBAC, 0% LLM loop, 0% scheduler/timers."""

    domain_name: str
    version: str

    def schema_pack(self) -> Sequence[str]: ...

    def actions(self) -> Sequence[DomainActionSpec]: ...

    def skills(self) -> Mapping[str, str]: ...

    def event_topics(self) -> Sequence[str]: ...

    def projections(self) -> Sequence[DomainProjectionSpec]: ...


# ============================================================================
# 4. RUNNER CONTRACT (Agent Zone — Stateless Single-Shift Executor)
# ============================================================================


@dataclass(frozen=True)
class RuntimeBinding:
    provider: str
    model: str
    adapter: str
    profile_id: str


@dataclass(frozen=True)
class InboxItem:
    item_id: str
    company_id: str
    agent_id: str
    event_id: str
    topic: str
    priority_tier: int
    resource_ref: str
    payload: Mapping[str, Any]
    correlation_id: str
    causation_id: str | None
    loop_depth: int
    run_id: str
    fencing_token: int
    bundled_events: tuple[Mapping[str, Any], ...] = ()


@dataclass(frozen=True)
class RunOutcome:
    status: Literal[
        "completed", "waiting", "transient_error", "fatal_error", "interrupted"
    ]
    input_tokens: int
    cached_input_tokens: int
    output_tokens: int
    cost_minor: int
    currency: str = "USD"
    error_code: str | None = None
    final_text: str = ""
    tool_calls_made: int = 0
    stable_prefix_sha256: str = ""
    actual_model: str | None = None
    actual_provider: str | None = None


class GatewayClient(Protocol):
    """Agent-zone IPC (0o600 UDS) or in-process bridge forwarding solely to Company Gateway."""

    def list_capabilities(self) -> CapabilityCatalog: ...

    def call(
        self,
        action: str,
        args: Mapping[str, Any],
        *,
        call_id: str,
        idempotency_key: str | None = None,
    ) -> GatewayResponse: ...


class DeskHandle(Protocol):
    """Sandboxed local Desk operations."""

    desk_root: Path
    scratch_dir: Path

    def read_skill(self, skill_name: str) -> str: ...

    def materialize_prefix(self) -> tuple[str, str]: ...


class Runner(Protocol):
    """Stateless shift runner: 0% direct SQLite DB, 0% Vault/secrets, 0% tool network egress."""

    def run_item(
        self,
        item: InboxItem,
        gateway: GatewayClient,
        desk: DeskHandle,
        binding: RuntimeBinding,
    ) -> RunOutcome: ...


__all__ = [
    "ActionHints",
    "CallerPrincipal",
    "CapabilityCatalog",
    "CapabilitySpec",
    "Connector",
    "ConnectorOperationSpec",
    "ConnectorResult",
    "DeskHandle",
    "Domain",
    "DomainActionHandler",
    "DomainActionSpec",
    "DomainContext",
    "DomainObserveHandler",
    "DomainPrepareHandler",
    "DomainProjectionReader",
    "DomainProjectionSpec",
    "DomainResourceResolver",
    "DomainSettleHandler",
    "DomainSettlement",
    "EventIntent",
    "Gateway",
    "GatewayClient",
    "GatewayErrorCode",
    "GatewayResponse",
    "InboxItem",
    "JournalIntent",
    "MaskedSecret",
    "PreparedExternalCall",
    "PrincipalKind",
    "RunOutcome",
    "Runner",
    "RuntimeBinding",
    "VerifiedCallContext",
]
