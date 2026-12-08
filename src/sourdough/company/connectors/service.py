"""ConnectorService: registration, sync, SSRF dispatch, OAuth refresh, Streams & Views."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

from pydantic import BaseModel

from sourdough.company.connectors.auth import SecretStoreAuthContext
from sourdough.company.connectors.catalog import (
    build_all_connector_descriptors,
    describe_adapter_catalog,
    describe_adapter_views,
    describe_preset_catalog,
    deserialize_action_specs,
    resolve_connector_action_spec,
)
from sourdough.company.connectors.discovery import (
    ConnectorDiscoveryDeps,
    build_connector_action_candidates,
    invoke_connector_list_action,
    invoke_connector_view_action,
)
from sourdough.company.connectors.http_client import PinnedSsrfHttpClient
from sourdough.company.connectors.ingress import (
    ConnectorHttpTarget,
    ConnectorWebhookTarget,
    WebhookIngressDeps,
    dispatch_webhook_ingress,
    fetch_connector_view,
    invoke_outbound_connector_action,
    publish_normalized_inbound_event,
)
from sourdough.company.connectors.oauth_tokens import OAuthTokenManager
from sourdough.company.connectors.outbox import (
    OutboxCallTarget,
    OutboxDispatchDeps,
    compute_request_hash,
    reconcile_outbox_record,
)
from sourdough.company.connectors.startup_reconcile import (
    StartupOutboxReconcileReport,
    StartupReconcileDeps,
    reconcile_due_outbox_batch,
    reconcile_pending_outbox_on_startup,
)
from sourdough.company.connectors.stream_runner import (
    ConnectorStreamManager,
    StreamManagerDeps,
    StreamTarget,
)
from sourdough.company.connectors.sync_ops import (
    ConnectorServiceHooks,
    ConnectorSyncContext,
    DriftAuditDeps,
    RegisterConnectorInput,
    SyncResult,
    call_policy_from_record,
    persist_patched_connector,
    persist_registered_connector,
    record_schema_drift_event,
    run_connector_sync,
)
from sourdough.company.connectors.view_cache import BoundedViewCache
from sourdough.foundation.contracts.connector import (
    ConnectorActionSpec,
    ConnectorAdapter,
    HealthStatus,
    NormalizedInboundEvent,
    OAuthConfig,
    OAuthDiscoverableAdapter,
    PinnableConnectorAdapter,
    RawWebhookRequest,
    StaticActionAdapter,
)
from sourdough.foundation.contracts.events import EventTransport
from sourdough.foundation.contracts.proxy import (
    ActionCallRequest,
    ActionDescriptor,
    WebhookDispatchResult,
)
from sourdough.foundation.contracts.secrets import SecretStore
from sourdough.foundation.contracts.state import StateStore
from sourdough.foundation.contracts.state_models import ConnectorRecord
from sourdough.foundation.contracts.types import Clock, IdGenerator, SystemClock, UuidIdGenerator
from sourdough.foundation.errors import NotFoundError


class ConnectorService:
    """Plane 1 connector lifecycle, SSRF HttpClient, Outbox, OAuth, Streams & Views."""

    def __init__(
        self,
        *,
        state: StateStore,
        secrets: SecretStore,
        transport: EventTransport,
        adapters: Mapping[str, ConnectorAdapter],
        hooks: ConnectorServiceHooks | None = None,
    ) -> None:
        h = hooks or ConnectorServiceHooks()
        self._state = state
        self._secrets = secrets
        self._transport = transport
        self._adapters = dict(adapters)
        self._presets = tuple(h.presets)
        self._audit = h.audit
        self._pause_guard = h.pause_guard
        self._policies = h.policies
        self._clock: Clock = h.clock or SystemClock()
        self._ids: IdGenerator = h.ids or UuidIdGenerator()
        self._resolver = h.dns_resolver
        self._http_transport = h.http_transport
        self._view_cache = BoundedViewCache(clock=self._clock)
        self._oauth_tokens = OAuthTokenManager(self._secrets, clock=self._clock)
        self._cached_actions: dict[str, list[ConnectorActionSpec]] = {}
        self._inflight_outbox_ids: set[str] = set()
        self._stream_manager = ConnectorStreamManager(
            StreamManagerDeps(
                list_connectors=lambda: list(self.list_connectors()),
                resolve_stream_target=self._resolve_stream_target,
                on_event=self._publish_stream_event,
                pause_guard=self._pause_guard,
                persist_cursor=self._persist_stream_cursor,
                clock=self._clock,
            )
        )

    def _persist_stream_cursor(self, name: str, cursor: str, updated_at_ns: int) -> None:
        with self._state.begin_write() as uow:
            uow.connectors.update_stream_cursor(
                name, stream_cursor=cursor, updated_at_ns=updated_at_ns
            )
            uow.commit()

    @property
    def secret_store(self) -> SecretStore:
        return self._secrets

    @property
    def stream_manager(self) -> ConnectorStreamManager:
        return self._stream_manager

    def stream_status(self, name: str) -> str | None:
        return self._stream_manager.get_status(name)

    def adapter_supports_pinning(self, adapter_type: str) -> bool:
        adapter = self._adapters.get(adapter_type)
        if adapter is None:
            return False
        return bool(
            adapter.capabilities.supports_pinning or isinstance(adapter, PinnableConnectorAdapter)
        )

    def secret_presence(self, rec: ConnectorRecord) -> tuple[bool, bool]:
        sec_ok = bool(rec.secret_ref and self._secrets.has_secret(rec.secret_ref))
        wh_ok = bool(rec.webhook_secret_ref and self._secrets.has_secret(rec.webhook_secret_ref))
        return sec_ok, wh_ok

    def _adapter_for(self, adapter_type: str) -> ConnectorAdapter:
        adapter = self._adapters.get(adapter_type)
        if adapter is None:
            raise NotFoundError(f"Connector adapter_type '{adapter_type}' is not installed.")
        return adapter

    def _parse_config(self, rec: ConnectorRecord, adapter: ConnectorAdapter) -> BaseModel:
        raw = json.loads(rec.config_json) if rec.config_json else {}
        return adapter.config_schema().model_validate(raw)

    def _adapter_oauth_config(
        self, adapter: ConnectorAdapter, cfg: BaseModel
    ) -> OAuthConfig | None:
        try:
            return adapter.oauth_config(cfg)
        except TypeError:
            return adapter.oauth_config()

    def _build_http(self, rec: ConnectorRecord) -> PinnedSsrfHttpClient:
        return PinnedSsrfHttpClient(
            call_policy_from_record(rec).to_ssrf_policy(),
            resolver=self._resolver,
            transport=self._http_transport,
        )

    def build_http_client(self, name: str) -> PinnedSsrfHttpClient:
        return self._build_http(self.get_connector(name))

    def resolve_oauth_config(self, name: str) -> OAuthConfig | None:
        _, adapter, cfg = self._resolve_target(name)
        return self._adapter_oauth_config(adapter, cfg)

    def extract_discovery_url(self, name: str) -> str | None:
        _, adapter, cfg = self._resolve_target(name)
        return adapter.discovery_url(cfg) if isinstance(adapter, OAuthDiscoverableAdapter) else None

    def persist_discovered_oauth(
        self, name: str, oauth: OAuthConfig, *, actor_id: str | None = None
    ) -> ConnectorRecord | None:
        rec, adapter, _ = self._resolve_target(name)
        if not isinstance(adapter, OAuthDiscoverableAdapter):
            return None
        merged = adapter.apply_discovered_oauth(json.loads(rec.config_json or "{}"), oauth)
        return self.patch_connector(name, {"config": merged}, actor_id=actor_id)

    def _build_auth(self, rec: ConnectorRecord) -> SecretStoreAuthContext | None:
        if rec.auth_kind == "none" and not rec.secret_ref:
            return None
        return SecretStoreAuthContext(
            auth_kind=rec.auth_kind, secret_store=self._secrets, secret_ref=rec.secret_ref
        )

    async def _prepare_http_and_auth(
        self, rec: ConnectorRecord, adapter: ConnectorAdapter, cfg: BaseModel
    ) -> tuple[PinnedSsrfHttpClient, SecretStoreAuthContext | None]:
        http = self._build_http(rec)
        if rec.auth_kind == "oauth2" and rec.secret_ref:
            await self._oauth_tokens.ensure_fresh_token(
                secret_ref=rec.secret_ref, oauth=self._adapter_oauth_config(adapter, cfg), http=http
            )
        return http, self._build_auth(rec)

    async def _resolve_stream_target(self, rec: ConnectorRecord) -> StreamTarget:
        adapter = self._adapter_for(rec.adapter_type)
        cfg = self._parse_config(rec, adapter)
        http, auth = await self._prepare_http_and_auth(rec, adapter, cfg)
        return StreamTarget(rec=rec, adapter=adapter, cfg=cfg, http=http, auth=auth)

    async def _publish_stream_event(self, rec: ConnectorRecord, ev: NormalizedInboundEvent) -> bool:
        deps = WebhookIngressDeps(self._secrets, self._transport, self._ids, self._pause_guard)
        return await publish_normalized_inbound_event(
            rec, ev, deps=deps, fallback_ns=self._clock.now_ns(), dedupe_prefix="stream"
        )

    def _refresh_caches(self, name: str, *, forget_stream: bool = False) -> None:
        self._cached_actions.pop(name, None)
        self._view_cache.invalidate(name)
        if forget_stream:
            self._stream_manager.forget_connector(name)
        self._stream_manager.reconcile()

    def register_connector(self, req: RegisterConnectorInput) -> ConnectorRecord:
        adapter = self._adapter_for(req.adapter_type)
        rec = persist_registered_connector(
            self._state, req, adapter=adapter, ids=self._ids, now_ns=self._clock.now_ns()
        )
        self._refresh_caches(req.name)
        return rec

    def patch_connector(
        self, name: str, payload: Mapping[str, Any], *, actor_id: str | None = None
    ) -> ConnectorRecord:
        updated = persist_patched_connector(
            self._state,
            name,
            payload,
            adapter_lookup=self._adapter_for,
            now_ns=self._clock.now_ns(),
            audit_actor=(self._audit, actor_id),
        )
        self._refresh_caches(name)
        return updated

    def list_catalog(self) -> list[dict[str, Any]]:
        return describe_adapter_catalog(self._adapters)

    def list_presets(self) -> list[dict[str, Any]]:
        return describe_preset_catalog(self._presets)

    def list_connector_views(self, target: ConnectorRecord | str) -> list[dict[str, str]]:
        if isinstance(target, ConnectorRecord):
            ad = self._adapters.get(target.adapter_type)
            return describe_adapter_views(ad, self._parse_config(target, ad)) if ad else []
        ad = self._adapters.get(target)
        return describe_adapter_views(ad) if ad else []

    def list_connectors(self) -> Sequence[ConnectorRecord]:
        with self._state.begin_read() as ro:
            return ro.connectors.list_connectors()

    def get_connector(self, name: str) -> ConnectorRecord:
        with self._state.begin_read() as ro:
            rec = ro.connectors.get_connector(name)
        if rec is None:
            raise NotFoundError(f"Connector '{name}' not found.")
        return rec

    def delete_connector(self, name: str) -> bool:
        with self._state.begin_write() as uow:
            removed = uow.connectors.delete_connector(name)
            uow.commit()
        if removed:
            self._refresh_caches(name, forget_stream=True)
        return removed

    def _resolve_target(self, name: str) -> tuple[ConnectorRecord, ConnectorAdapter, BaseModel]:
        rec = self.get_connector(name)
        adapter = self._adapter_for(rec.adapter_type)
        return rec, adapter, self._parse_config(rec, adapter)

    async def test_connector(self, name: str) -> HealthStatus:
        t = await self._prepare_target(name)
        return await t.adapter.health_check(t.cfg, http=t.http, auth=t.auth)

    async def _record_schema_drift(self, rec: ConnectorRecord, actor_id: str, detail: str) -> None:
        deps = DriftAuditDeps(self._clock.now_ns(), self._ids, self._transport, self._audit)
        await record_schema_drift_event(rec, actor_id=actor_id, detail=detail, deps=deps)

    async def sync_actions_with_pins(
        self,
        name: str,
        *,
        actor_id: str = "board:owner",
        preview: bool = False,
        approve: bool = False,
        expected_pins: Mapping[str, str] | None = None,
    ) -> SyncResult:
        t = await self._prepare_target(name)
        ctx = ConnectorSyncContext(
            t.rec,
            t.adapter,
            t.cfg,
            t.http,
            t.auth,
            self._state,
            self._clock.now_ns(),
            actor_id,
            self._audit,
            self._record_schema_drift,
        )
        res = await run_connector_sync(
            ctx, preview=preview, approve=approve, expected_pins=expected_pins
        )
        if not preview or approve:
            self._cached_actions[name] = list(res.actions)
        return res

    async def sync_actions(
        self, name: str, *, actor_id: str = "board:owner"
    ) -> list[ConnectorActionSpec]:
        return (await self.sync_actions_with_pins(name, actor_id=actor_id)).actions

    def _hydrate_static_actions(self, rec: ConnectorRecord) -> Sequence[ConnectorActionSpec]:
        cached = self._cached_actions.get(rec.name)
        if cached is not None:
            return cached
        persisted = deserialize_action_specs(rec.cached_actions_json)
        if persisted:
            self._cached_actions[rec.name] = persisted
            return persisted
        adapter = self._adapters.get(rec.adapter_type)
        if adapter is None or not isinstance(adapter, StaticActionAdapter):
            return ()
        specs = list(adapter.static_actions(self._parse_config(rec, adapter)))
        self._cached_actions[rec.name] = specs
        return specs

    def list_action_names(self, rec: ConnectorRecord) -> tuple[str, ...]:
        return tuple(f"connector.{rec.name}.{s.name}" for s in self._hydrate_static_actions(rec))

    def list_connector_descriptors(self) -> Sequence[ActionDescriptor]:
        return build_all_connector_descriptors(
            self.list_connectors(),
            hydrate_actions=self._hydrate_static_actions,
            adapters=self._adapters,
        )

    def list_connector_candidates(
        self,
    ) -> Sequence[tuple[ActionDescriptor, str | None, Mapping[str, Any]]]:
        return build_connector_action_candidates(
            self.list_connectors(),
            hydrate_actions=self._hydrate_static_actions,
            adapters=self._adapters,
        )

    def resolve_connector_action(
        self, action: str, *, args: Mapping[str, Any] | None = None
    ) -> tuple[ActionDescriptor, str, Mapping[str, Any]] | None:
        return resolve_connector_action_spec(
            self.list_connectors(),
            hydrate_actions=self._hydrate_static_actions,
            action=action,
            adapters=self._adapters,
            args=args,
        )

    def _outbox_target(self, target: ConnectorHttpTarget, act_name: str) -> OutboxCallTarget:
        return OutboxCallTarget(
            target.rec,
            target.adapter,
            target.cfg,
            target.http,
            target.auth,
            act_name,
            self._inflight_outbox_ids,
        )

    async def _prepare_target(self, name: str) -> ConnectorHttpTarget:
        rec, adapter, cfg = self._resolve_target(name)
        http, auth = await self._prepare_http_and_auth(rec, adapter, cfg)
        return ConnectorHttpTarget(rec=rec, adapter=adapter, cfg=cfg, http=http, auth=auth)

    async def invoke_connector_action(self, request: ActionCallRequest) -> Mapping[str, Any]:
        if request.action == "connector.list":
            deps = ConnectorDiscoveryDeps(
                self._adapters, self._presets, self._hydrate_static_actions, self._parse_config
            )
            return invoke_connector_list_action(
                request, connectors=self.list_connectors(), policies=self._policies, deps=deps
            )
        if request.action == "connector.view":
            return await invoke_connector_view_action(
                request, get_connector=self.get_connector, fetch_view=self.fetch_view
            )
        return await invoke_outbound_connector_action(
            request=request,
            resolve_target=self._resolve_target,
            hydrate_actions=self._hydrate_static_actions,
            prepare_http_auth=self._prepare_http_and_auth,
            outbox_deps=OutboxDispatchDeps(
                self._state, self._transport, self._clock, self._ids, self._record_schema_drift
            ),
            in_flight_ids=self._inflight_outbox_ids,
        )

    async def reconcile_outbox(
        self, name: str, *, idempotency_key: str, actor_id: str = "board:owner"
    ) -> dict[str, Any]:
        target = await self._prepare_target(name)
        return await reconcile_outbox_record(
            state=self._state,
            clock=self._clock,
            target=self._outbox_target(target, "reconcile"),
            idempotency_key=idempotency_key,
            actor_id=actor_id,
            audit=self._audit,
        )

    async def handle_webhook(
        self,
        connector_name: str,
        *,
        headers: Mapping[str, str],
        raw_body: bytes,
        received_at_ns: int,
    ) -> WebhookDispatchResult:
        rec, adapter, cfg = self._resolve_target(connector_name)
        deps = WebhookIngressDeps(self._secrets, self._transport, self._ids, self._pause_guard)
        raw = RawWebhookRequest(headers=headers, raw_body=raw_body, received_at_ns=received_at_ns)
        return await dispatch_webhook_ingress(
            ConnectorWebhookTarget(rec=rec, adapter=adapter, cfg=cfg), deps=deps, raw=raw
        )

    async def fetch_view(
        self,
        connector_name: str,
        view_id: str,
        *,
        params: Mapping[str, Any],
        refresh: bool = False,
    ) -> Mapping[str, Any]:
        target = await self._prepare_target(connector_name)
        return await fetch_connector_view(
            target, view_id=view_id, params=params, refresh=refresh, view_cache=self._view_cache
        )

    def _reconcile_deps(self) -> StartupReconcileDeps:
        async def _prep(conn_name: str) -> OutboxCallTarget:
            return self._outbox_target(await self._prepare_target(conn_name), "reconcile")

        return StartupReconcileDeps(
            self._state,
            self._transport,
            self._clock,
            self._ids,
            _prep,
            self._audit,
            self._pause_guard,
        )

    async def reconcile_pending_on_startup(self) -> StartupOutboxReconcileReport:
        return await reconcile_pending_outbox_on_startup(self._reconcile_deps())

    async def reconcile_due_outbox(self, *, limit: int = 20) -> int:
        return await reconcile_due_outbox_batch(self._reconcile_deps(), limit=limit)


__all__ = [
    "ConnectorService",
    "ConnectorServiceHooks",
    "RegisterConnectorInput",
    "compute_request_hash",
]
