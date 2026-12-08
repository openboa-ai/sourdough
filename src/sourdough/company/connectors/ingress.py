"""Cohesive connector ingress, read-only action dispatch, stream sink & view helpers."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel

from sourdough.company.connectors.auth import SecretStoreAuthContext
from sourdough.company.connectors.catalog import resolve_effective_read_only
from sourdough.company.connectors.http_client import (
    ConnectorCallPolicyConfig,
    PinnedSsrfHttpClient,
    parse_call_policy,
)
from sourdough.company.connectors.outbox import (
    OutboxCallTarget,
    OutboxDispatchDeps,
    frame_untrusted_result,
    invoke_via_outbox,
)
from sourdough.company.connectors.view_cache import BoundedViewCache
from sourdough.foundation.contracts.connector import (
    ActionInvokeRequest,
    AuthContext,
    ConnectorActionSpec,
    ConnectorAdapter,
    HttpClient,
    InvokeSucceeded,
    InvokeUnknown,
    NormalizedInboundEvent,
    RawWebhookRequest,
    WebhookParseResult,
)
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
    SchemaDriftError,
)
from sourdough.foundation.scrubbing import scrub_value


@dataclass(frozen=True, slots=True)
class ConnectorHttpTarget:
    """Resolved connector record, adapter, validated config, and required SSRF HTTP handle."""

    rec: ConnectorRecord
    adapter: ConnectorAdapter
    cfg: BaseModel
    http: HttpClient
    auth: AuthContext | None = None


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
) -> dict[str, Any]:
    """Execute a verified read-only connector action outside the outbox with untrusted framing."""
    try:
        outcome = await target.adapter.invoke(
            target.cfg,
            ActionInvokeRequest(action_name=act_name, args=request.args),
            http=target.http,
            auth=target.auth,
        )
    except SchemaDriftError as exc:
        await on_schema_drift(target.rec, request.actor_id, exc.message)
        raise
    if isinstance(outcome, InvokeSucceeded):
        return frame_untrusted_result(target.rec.name, outcome.data)
    if isinstance(outcome, InvokeUnknown):
        raise OutcomeUnknownError(outcome.message or "External read outcome unknown.")
    raise PreconditionFailedError(f"{outcome.error_code}: {outcome.message}")


async def dispatch_connector_action(
    target: ConnectorHttpTarget,
    *,
    act_name: str,
    read_only: bool,
    request: ActionCallRequest,
    outbox_deps: OutboxDispatchDeps,
    in_flight_ids: set[str],
) -> Mapping[str, Any]:
    """Dispatch a resolved connector.<name>.<action> via read-only path or transactional outbox."""
    if request.dry_run:
        return {
            "dry_run": True,
            "connector": target.rec.name,
            "action": act_name,
            "environment": target.rec.environment,
        }
    if read_only:
        return await invoke_read_only_action(
            target,
            act_name=act_name,
            request=request,
            on_schema_drift=outbox_deps.on_schema_drift,
        )
    outbox_target = OutboxCallTarget(
        target.rec,
        target.adapter,
        target.cfg,
        target.http,
        target.auth,
        act_name,
        in_flight_ids,
    )
    return await invoke_via_outbox(deps=outbox_deps, target=outbox_target, request=request)


async def invoke_outbound_connector_action(
    *,
    request: ActionCallRequest,
    resolve_target: Callable[[str], tuple[ConnectorRecord, ConnectorAdapter, BaseModel]],
    hydrate_actions: Callable[[ConnectorRecord], Sequence[ConnectorActionSpec]],
    prepare_http_auth: Callable[
        [ConnectorRecord, ConnectorAdapter, BaseModel],
        Awaitable[tuple[PinnedSsrfHttpClient, AuthContext | None]],
    ],
    outbox_deps: OutboxDispatchDeps,
    in_flight_ids: set[str],
) -> Mapping[str, Any]:
    """Resolve, classify read-only/dry-run, prepare auth, and dispatch connector.<name>.<act>."""
    _, conn_name, act_name = request.action.split(".", 2)
    rec, adapter, cfg = resolve_target(conn_name)
    spec = next((s for s in hydrate_actions(rec) if s.name == act_name), None)
    read_only = is_read_only_action(
        spec,
        connector_name=conn_name,
        action_name=act_name,
        requires_explicit_read_only=adapter.capabilities.requires_explicit_read_only_policy,
        call_policy=parse_call_policy(json.loads(rec.call_policy_json or "{}")),
    )
    if request.dry_run:
        return {
            "dry_run": True,
            "connector": conn_name,
            "action": act_name,
            "environment": rec.environment,
        }
    http, auth = await prepare_http_auth(rec, adapter, cfg)
    return await dispatch_connector_action(
        ConnectorHttpTarget(rec=rec, adapter=adapter, cfg=cfg, http=http, auth=auth),
        act_name=act_name,
        read_only=read_only,
        request=request,
        outbox_deps=outbox_deps,
        in_flight_ids=in_flight_ids,
    )


async def publish_normalized_inbound_event(
    rec: ConnectorRecord,
    ev: NormalizedInboundEvent,
    *,
    deps: WebhookIngressDeps,
    fallback_ns: int,
    dedupe_prefix: str = "wh",
) -> bool:
    """Publish one inbound event with PauseGuard, environment stamping & non-live finance guard."""
    if rec.status != "active":
        raise PreconditionFailedError(f"Connector '{rec.name}' is disabled.")
    if deps.pause_guard is not None and deps.pause_guard.is_paused(connector_name=rec.name):
        raise PausedError(
            f"Connector '{rec.name}' is paused; inbound events are blocked.",
            hint="Resume the connector pause scope before delivering inbound events.",
        )
    ev_type = ev.event_type
    # Layer 1 Paper/Sandbox vs Live Finance isolation: never wake finance on non-live settlements.
    if rec.environment != "live" and ev_type == "financial.settled":
        ev_type = "sandbox_settlement"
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
                "environment": rec.environment,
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


async def fetch_connector_view(
    target: ConnectorHttpTarget,
    *,
    view_id: str,
    params: Mapping[str, Any],
    refresh: bool,
    view_cache: BoundedViewCache,
) -> Mapping[str, Any]:
    """Validate view_id against instance-aware adapter contract and serve via BoundedViewCache."""
    try:
        views = target.adapter.list_views(target.cfg)
    except TypeError:
        views = target.adapter.list_views()
    spec = next((v for v in views if v.view_id == view_id), None)
    if spec is None:
        raise NotFoundError(f"View '{view_id}' not found on connector '{target.rec.name}'.")

    async def _fetch() -> Mapping[str, Any]:
        return await target.adapter.fetch_view(
            target.cfg, view_id, params, http=target.http, auth=target.auth
        )

    return await view_cache.get_or_fetch_with_ttl(
        connector_name=target.rec.name,
        view_id=view_id,
        layout=spec.layout,
        params=params,
        fetcher=_fetch,
        opts=(refresh, spec.ttl_seconds),
    )
