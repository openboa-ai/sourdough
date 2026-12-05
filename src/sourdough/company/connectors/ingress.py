"""Cohesive connector ingress, read-only action dispatch & view-fetch helpers (REQ-REF-16)."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel

from sourdough.company.connectors.auth import SecretStoreAuthContext
from sourdough.company.connectors.outbox import frame_untrusted_result
from sourdough.company.connectors.view_cache import BoundedViewCache
from sourdough.foundation.contracts.connector import (
    ActionInvokeRequest,
    AuthContext,
    ConnectorActionSpec,
    ConnectorAdapter,
    HttpClient,
    InvokeSucceeded,
    InvokeUnknown,
    RawWebhookRequest,
)
from sourdough.foundation.contracts.events import EventEnvelope, EventTransport
from sourdough.foundation.contracts.proxy import ActionCallRequest, WebhookDispatchResult
from sourdough.foundation.contracts.secrets import SecretStore
from sourdough.foundation.contracts.state_models import ConnectorRecord
from sourdough.foundation.contracts.types import IdGenerator
from sourdough.foundation.errors import (
    NotFoundError,
    OutcomeUnknownError,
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
    """Collaborators required to verify and publish inbound connector webhook events."""

    secrets: SecretStore
    transport: EventTransport
    ids: IdGenerator


def is_read_only_action(
    spec: ConnectorActionSpec | None,
    *,
    connector_name: str,
    action_name: str,
) -> bool:
    """Resolve read-only classification for a connector action, failing closed if unknown."""
    if spec is None:
        raise NotFoundError(
            f"Connector action 'connector.{connector_name}.{action_name}' is not registered.",
            hint=(
                f"Run sync on connector '{connector_name}' "
                "or inspect available actions via 'sd actions'."
            ),
        )
    return bool(spec.read_only_hint)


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


async def dispatch_webhook_ingress(
    target: ConnectorWebhookTarget,
    *,
    deps: WebhookIngressDeps,
    raw: RawWebhookRequest,
) -> WebhookDispatchResult:
    """Verify inbound webhook raw bytes & publish scrubbed untrusted events -> fast 202."""
    rec = target.rec
    if rec.status != "active":
        raise PreconditionFailedError(f"Connector '{rec.name}' is disabled.")
    wh_auth = (
        SecretStoreAuthContext(
            auth_kind="hmac", secret_store=deps.secrets, secret_ref=rec.webhook_secret_ref
        )
        if rec.webhook_secret_ref
        else None
    )
    events = await target.adapter.parse_webhook(target.cfg, raw, webhook_auth=wh_auth)
    accepted = 0
    deduped = 0
    for ev in events:
        receipt = await deps.transport.publish(
            EventEnvelope(
                event_id=deps.ids.new_id("ev"),
                topic=f"connector.{rec.name}.{ev.event_type}",
                source=f"connector.{rec.name}",
                actor_id="system",
                resource_ref=ev.resource_ref or f"connector:{rec.name}",
                dedupe_key=f"wh:{rec.name}:{ev.dedupe_key}",
                occurred_at_ns=ev.occurred_at_ns or raw.received_at_ns,
                payload={
                    "trust": "untrusted_external",
                    "source": f"connector:{rec.name}",
                    "data": scrub_value(dict(ev.payload)),
                },
            )
        )
        if receipt.duplicate:
            deduped += 1
        else:
            accepted += 1
    return WebhookDispatchResult(accepted_events=accepted, deduplicated_events=deduped)


async def fetch_connector_view(
    target: ConnectorHttpTarget,
    *,
    view_id: str,
    params: Mapping[str, Any],
    refresh: bool,
    view_cache: BoundedViewCache,
) -> Mapping[str, Any]:
    """Validate view_id against adapter contract and serve via BoundedViewCache."""
    spec = next((v for v in target.adapter.list_views() if v.view_id == view_id), None)
    if spec is None:
        raise NotFoundError(f"View '{view_id}' not found on connector '{target.rec.name}'.")

    async def _fetch() -> Mapping[str, Any]:
        return await target.adapter.fetch_view(
            target.cfg, view_id, params, http=target.http, auth=target.auth
        )

    return await view_cache.get_or_fetch(
        connector_name=target.rec.name,
        view_id=view_id,
        layout=spec.layout,
        params=params,
        fetcher=_fetch,
        refresh=refresh,
    )
