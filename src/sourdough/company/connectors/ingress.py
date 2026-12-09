"""Cohesive connector ingress, read-only action dispatch, stream sink & view helpers."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass

from pydantic import BaseModel

from sourdough.company.connectors.auth import SecretStoreAuthContext
from sourdough.company.connectors.catalog import (
    action_accepts_idempotency_key,
    resolve_effective_effect_class,
    resolve_effective_read_only,
)
from sourdough.company.connectors.composite import CompositeConnectorAdapter
from sourdough.company.connectors.http_client import (
    ConnectorCallPolicyConfig,
    parse_call_policy,
)
from sourdough.company.connectors.outbox import (
    OutboxCallTarget,
    OutboxDispatchDeps,
    connector_provenance,
    frame_untrusted_result,
    invoke_via_outbox,
)
from sourdough.company.connectors.view_cache import BoundedViewCache
from sourdough.foundation.contracts.connector import (
    ActionInvokeRequest,
    AuthContext,
    ConnectorActionSpec,
    ConnectorAdapter,
    ConnectorViewSpec,
    HttpClient,
    InvokeSucceeded,
    InvokeUnknown,
    NormalizedInboundEvent,
    OutboundSessionContext,
    RawWebhookRequest,
    SessionAwareConnectorAdapter,
    WebhookParseResult,
)
from sourdough.foundation.contracts.connector_manifest import parse_target_binding
from sourdough.foundation.contracts.events import EventEnvelope, EventTransport
from sourdough.foundation.contracts.proxy import (
    ActionCallRequest,
    PauseGuard,
    WebhookDispatchResult,
)
from sourdough.foundation.contracts.secrets import SecretStore
from sourdough.foundation.contracts.state_models import ConnectorRecord
from sourdough.foundation.contracts.types import IdGenerator
from sourdough.foundation.errors import (
    NotFoundError,
    OutcomeUnknownError,
    PausedError,
    PreconditionFailedError,
    RateLimitedError,
    SchemaDriftError,
    SourdoughError,
)
from sourdough.foundation.json_codec import JsonMapping, JsonObject, parse_json_object
from sourdough.foundation.scrubbing import scrub_value


@dataclass(frozen=True, slots=True)
class ConnectorHttpTarget:
    """Resolved connector record, adapter, validated config, and required SSRF HTTP handle."""

    rec: ConnectorRecord
    adapter: ConnectorAdapter
    cfg: BaseModel
    http: HttpClient
    auth: AuthContext | None = None
    session_ctx: OutboundSessionContext | None = None
    on_session_update: Callable[[str | None], None] | None = None


@dataclass(frozen=True, slots=True)
class OutboundSessionRequest:
    """Resolved connector context needed to construct an OutboundSessionContext."""

    rec: ConnectorRecord
    adapter: ConnectorAdapter
    cfg: BaseModel
    action_name: str
    accepts_idempotency_key: bool


@dataclass(frozen=True, slots=True)
class OutboundSessionCallbacks:
    """Runtime session_id & TTL pin-verification hooks supplied by ConnectorService."""

    build_context: Callable[[OutboundSessionRequest], OutboundSessionContext]
    record_update: Callable[[str, str | None], None]


@dataclass(frozen=True, slots=True)
class OutboundDispatchDeps:
    """Collaborators required to resolve, authorize, and dispatch outbound connector actions."""

    resolve_target: Callable[[str], tuple[ConnectorRecord, ConnectorAdapter, BaseModel]]
    hydrate_actions: Callable[[ConnectorRecord], Sequence[ConnectorActionSpec]]
    prepare_http_auth: Callable[
        [ConnectorRecord, ConnectorAdapter, BaseModel],
        Awaitable[tuple[HttpClient, AuthContext | None]],
    ]
    outbox_deps: OutboxDispatchDeps
    in_flight_ids: set[str]
    session_callbacks: OutboundSessionCallbacks | None = None


@dataclass(frozen=True, slots=True)
class ConnectorWebhookTarget:
    """Resolved connector record, adapter, and validated config for inbound webhook ingress."""

    rec: ConnectorRecord
    adapter: ConnectorAdapter
    cfg: BaseModel


@dataclass(frozen=True, slots=True)
class WebhookIngressDeps:
    """Collaborators required to verify and publish inbound connector webhook/stream events."""

    secrets: SecretStore
    transport: EventTransport
    ids: IdGenerator
    pause_guard: PauseGuard | None = None


def is_read_only_action(
    spec: ConnectorActionSpec | None,
    *,
    connector_name: str,
    action_name: str,
    requires_explicit_read_only: bool = False,
    call_policy: ConnectorCallPolicyConfig | None = None,
) -> bool:
    """Resolve OS-owned read-only classification, failing closed if unknown or policy-required."""
    if spec is None:
        raise NotFoundError(
            f"Connector action 'connector.{connector_name}.{action_name}' is not registered.",
            hint=(
                f"Run sync on connector '{connector_name}' "
                "or inspect available actions via 'sd actions'."
            ),
        )
    return resolve_effective_read_only(
        spec,
        requires_explicit_read_only=requires_explicit_read_only,
        call_policy=call_policy,
    )


async def invoke_read_only_action(
    target: ConnectorHttpTarget,
    *,
    act_name: str,
    request: ActionCallRequest,
    on_schema_drift: Callable[[ConnectorRecord, str, str], Awaitable[None]],
) -> JsonObject:
    """Execute a verified read-only connector action outside the outbox with untrusted framing."""
    invoke_req = ActionInvokeRequest(action_name=act_name, args=request.args)
    try:
        if isinstance(target.adapter, SessionAwareConnectorAdapter):
            outcome, next_sid = await target.adapter.invoke_with_session(
                target.cfg,
                invoke_req,
                http=target.http,
                auth=target.auth,
                session_ctx=target.session_ctx,
            )
            if target.on_session_update is not None:
                target.on_session_update(next_sid)
        else:
            outcome = await target.adapter.invoke(
                target.cfg, invoke_req, http=target.http, auth=target.auth
            )
    except SchemaDriftError as exc:
        await on_schema_drift(target.rec, request.actor_id, exc.message)
        exc.with_provenance(connector_provenance(target.rec.name))
        raise
    except SourdoughError as exc:
        exc.with_provenance(connector_provenance(target.rec.name))
        raise
    prov = connector_provenance(target.rec.name)
    if isinstance(outcome, InvokeSucceeded):
        return frame_untrusted_result(target.rec.name, outcome.data)
    if isinstance(outcome, InvokeUnknown):
        raise OutcomeUnknownError(
            outcome.message or "External read outcome unknown.",
            provenance=prov,
        )
    if outcome.error_code in {"rate_limited", "http_429"}:
        raise RateLimitedError(
            outcome.message or f"{outcome.error_code}: rate limited",
            provenance=prov,
        )
    raise PreconditionFailedError(f"{outcome.error_code}: {outcome.message}", provenance=prov)


async def dispatch_connector_action(
    target: ConnectorHttpTarget,
    *,
    act_name: str,
    read_only: bool,
    request: ActionCallRequest,
    deps: OutboundDispatchDeps,
) -> JsonMapping:
    """Dispatch a resolved connector.<name>.<action> via read-only path or transactional outbox."""
    if request.dry_run:
        return {
            "dry_run": True,
            "connector": target.rec.name,
            "action": act_name,
            "ledger_authority": target.rec.ledger_authority,
            "target_binding": parse_target_binding(target.rec.target_binding_json).model_dump(
                mode="json"
            ),
        }
    if read_only:
        return await invoke_read_only_action(
            target,
            act_name=act_name,
            request=request,
            on_schema_drift=deps.outbox_deps.on_schema_drift,
        )
    outbox_target = OutboxCallTarget(
        target.rec,
        target.adapter,
        target.cfg,
        target.http,
        target.auth,
        act_name,
        deps.in_flight_ids,
        session_ctx=target.session_ctx,
        on_session_update=target.on_session_update,
    )
    return await invoke_via_outbox(deps=deps.outbox_deps, target=outbox_target, request=request)


async def invoke_outbound_connector_action(
    *,
    request: ActionCallRequest,
    deps: OutboundDispatchDeps,
) -> JsonMapping:
    """Resolve, classify read-only/dry-run, prepare auth, and dispatch connector.<name>.<act>."""
    _, conn_name, act_name = request.action.split(".", 2)
    rec, adapter, cfg = deps.resolve_target(conn_name)
    spec = next((s for s in deps.hydrate_actions(rec) if s.name == act_name), None)
    if spec is None:
        raise NotFoundError(
            f"Connector action 'connector.{conn_name}.{act_name}' is not registered.",
            hint=(
                f"Run sync on connector '{conn_name}' "
                "or inspect available actions via 'sd actions'."
            ),
        )
    req_explicit_ro = (
        adapter.requires_explicit_read_only_for_config(cfg)
        if isinstance(adapter, CompositeConnectorAdapter)
        else adapter.capabilities.requires_explicit_read_only_policy
    )
    call_policy = parse_call_policy(parse_json_object(rec.call_policy_json))
    read_only = is_read_only_action(
        spec,
        connector_name=conn_name,
        action_name=act_name,
        requires_explicit_read_only=req_explicit_ro,
        call_policy=call_policy,
    )
    if request.dry_run:
        eff_class = resolve_effective_effect_class(
            spec,
            requires_explicit_read_only=req_explicit_ro,
            call_policy=call_policy,
        )
        return {
            "dry_run": True,
            "connector": conn_name,
            "action": act_name,
            "effect_class": eff_class,
            "ledger_authority": rec.ledger_authority,
            "target_binding": parse_target_binding(rec.target_binding_json).model_dump(mode="json"),
        }
    http, auth = await deps.prepare_http_auth(rec, adapter, cfg)
    accepts_idem = action_accepts_idempotency_key(spec)
    session_callbacks = deps.session_callbacks
    session_ctx = (
        session_callbacks.build_context(
            OutboundSessionRequest(
                rec=rec,
                adapter=adapter,
                cfg=cfg,
                action_name=act_name,
                accepts_idempotency_key=accepts_idem,
            )
        )
        if session_callbacks is not None
        else OutboundSessionContext(accepts_idempotency_key=accepts_idem)
    )
    on_update: Callable[[str | None], None] | None = (
        (lambda sid: session_callbacks.record_update(rec.name, sid))
        if session_callbacks is not None
        else None
    )
    return await dispatch_connector_action(
        ConnectorHttpTarget(
            rec=rec,
            adapter=adapter,
            cfg=cfg,
            http=http,
            auth=auth,
            session_ctx=session_ctx,
            on_session_update=on_update,
        ),
        act_name=act_name,
        read_only=read_only,
        request=request,
        deps=deps,
    )


async def publish_normalized_inbound_event(
    rec: ConnectorRecord,
    ev: NormalizedInboundEvent,
    *,
    deps: WebhookIngressDeps,
    fallback_ns: int,
    dedupe_prefix: str = "wh",
) -> bool:
    """Publish one inbound event with PauseGuard, ledger_authority stamping & settlement guard."""
    if rec.status != "active":
        raise PreconditionFailedError(f"Connector '{rec.name}' is disabled.")
    if deps.pause_guard is not None and deps.pause_guard.is_paused(connector_name=rec.name):
        raise PausedError(
            f"Connector '{rec.name}' is paused; inbound events are blocked.",
            hint="Resume the connector pause scope before delivering inbound events.",
        )
    ev_type = ev.event_type
    # Explicit ledger_authority isolation: block authoritative financial.settled unless authorized.
    if ev_type == "financial.settled":
        if rec.ledger_authority == "simulated":
            ev_type = "simulated_settlement"
        elif rec.ledger_authority != "authoritative":
            ev_type = "non_ledger_settlement"
    binding = parse_target_binding(rec.target_binding_json)
    receipt = await deps.transport.publish(
        EventEnvelope(
            event_id=deps.ids.new_id("ev"),
            topic=f"connector.{rec.name}.{ev_type}",
            source=f"connector.{rec.name}",
            actor_id="system",
            resource_ref=ev.resource_ref or f"connector:{rec.name}",
            dedupe_key=f"{dedupe_prefix}:{rec.name}:{ev.dedupe_key}",
            occurred_at_ns=ev.occurred_at_ns or fallback_ns,
            payload={
                "trust": "untrusted_external",
                "source": f"connector:{rec.name}",
                "ledger_authority": rec.ledger_authority,
                "target_account": scrub_value(binding.account_label),
                "data": scrub_value(dict(ev.payload)),
            },
        )
    )
    return not receipt.duplicate


async def dispatch_webhook_ingress(
    target: ConnectorWebhookTarget,
    *,
    deps: WebhookIngressDeps,
    raw: RawWebhookRequest,
) -> WebhookDispatchResult:
    """Verify inbound webhook raw bytes, handle verified challenges & publish scrubbed events."""
    rec = target.rec
    if rec.status != "active":
        raise PreconditionFailedError(f"Connector '{rec.name}' is disabled.")
    if deps.pause_guard is not None and deps.pause_guard.is_paused(connector_name=rec.name):
        raise PausedError(
            f"Connector '{rec.name}' is paused; inbound webhooks are blocked.",
            hint="Resume the connector pause scope before delivering webhooks.",
        )
    wh_auth = (
        SecretStoreAuthContext(
            auth_kind="hmac", secret_store=deps.secrets, secret_ref=rec.webhook_secret_ref
        )
        if rec.webhook_secret_ref
        else None
    )
    parsed = await target.adapter.parse_webhook(target.cfg, raw, webhook_auth=wh_auth)
    if isinstance(parsed, WebhookParseResult):
        events = parsed.events
        challenge = parsed.challenge_response
    else:
        events = parsed
        challenge = None
    accepted = 0
    deduped = 0
    for ev in events:
        is_new = await publish_normalized_inbound_event(
            rec, ev, deps=deps, fallback_ns=raw.received_at_ns, dedupe_prefix="wh"
        )
        if is_new:
            accepted += 1
        else:
            deduped += 1
    return WebhookDispatchResult(
        accepted_events=accepted,
        deduplicated_events=deduped,
        challenge_response=challenge,
    )


def resolve_connector_view_spec(
    adapter: ConnectorAdapter, cfg: BaseModel, *, connector_name: str, view_id: str
) -> ConnectorViewSpec:
    """Resolve declared ConnectorViewSpec for connector_name/view_id or raise NotFoundError."""
    try:
        views = adapter.list_views(cfg)
    except TypeError:
        views = adapter.list_views()
    spec = next((v for v in views if v.view_id == view_id), None)
    if spec is None:
        raise NotFoundError(f"View '{view_id}' not found on connector '{connector_name}'.")
    return spec


async def fetch_connector_view(
    target: ConnectorHttpTarget,
    *,
    view_id: str,
    params: JsonMapping,
    refresh: bool,
    view_cache: BoundedViewCache,
) -> JsonMapping:
    """Validate status & view_id, enforce auth_mode on Plane 1, and serve via BoundedViewCache."""
    if target.rec.status != "active":
        raise PreconditionFailedError(f"Connector '{target.rec.name}' is disabled.")
    spec = resolve_connector_view_spec(
        target.adapter, target.cfg, connector_name=target.rec.name, view_id=view_id
    )
    eff_auth = target.auth if spec.auth_mode == "shared" else None

    async def _fetch() -> JsonMapping:
        return await target.adapter.fetch_view(
            target.cfg, view_id, params, http=target.http, auth=eff_auth
        )

    return await view_cache.get_or_fetch_with_ttl(
        connector_name=target.rec.name,
        view_id=view_id,
        layout=spec.layout,
        params=params,
        fetcher=_fetch,
        opts=(refresh, spec.ttl_seconds),
    )
