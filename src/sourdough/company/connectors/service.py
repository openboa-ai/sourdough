"""ConnectorService: registration, sync, pooled SSRF dispatch, OAuth, Streams & Views."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel

from sourdough.company.connectors.app_views import AppViewRegistry, AppViewRegistryDeps
from sourdough.company.connectors.auth import SecretStoreAuthContext
from sourdough.company.connectors.catalog import (
    build_all_connector_descriptors,
    describe_adapter_catalog,
    describe_adapter_views,
    describe_preset_catalog,
    deserialize_action_specs,
    resolve_connector_action_spec,
    resolve_effective_adapter,
)
from sourdough.company.connectors.composite import CompositeConnectorAdapter
from sourdough.company.connectors.discovery import (
    ConnectorDiscoveryDeps,
    build_connector_action_candidates,
    invoke_app_view_action,
    invoke_connector_list_action,
    invoke_connector_view_action,
)
from sourdough.company.connectors.http_client import PinnedSsrfHttpClient
from sourdough.company.connectors.ingress import (
    ConnectorHttpTarget,
    ConnectorWebhookTarget,
    OutboundSessionCallbacks,
    WebhookIngressDeps,
    dispatch_webhook_ingress,
    fetch_connector_view,
    invoke_outbound_connector_action,
    publish_normalized_inbound_event,
    resolve_connector_view_spec,
)
from sourdough.company.connectors.oauth_tokens import OAuthTokenManager
from sourdough.company.connectors.outbox import (
    OutboxCallTarget,
    OutboxDispatchDeps,
    compute_request_hash,
    connector_provenance,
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
from sourdough.company.connectors.sync import (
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
from sourdough.company.connectors.transport import ConnectorResilienceGuard, ResilientHttpClient
from sourdough.company.connectors.view_cache import BoundedViewCache
from sourdough.foundation.contracts.connector import (
    ConnectorActionSpec,
    ConnectorAdapter,
    HealthStatus,
    NormalizedInboundEvent,
    OAuthConfig,
    OAuthDiscoverableAdapter,
    OutboundSessionContext,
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
from sourdough.foundation.errors import NotFoundError, PreconditionFailedError, SourdoughError


@dataclass(slots=True)
class _RuntimeSessionState:
    session_id: str | None = None
    pin_verified_by_action: dict[str, int] = field(default_factory=dict)


class ConnectorService:
    """Plane 1 connector lifecycle, pooled SSRF HttpClient, Outbox, OAuth, Streams & Views."""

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
        if "composite" not in self._adapters and (
            h.outbound_drivers or h.inbound_drivers or h.view_drivers
        ):
            self._adapters["composite"] = CompositeConnectorAdapter(
                outbound_drivers=h.outbound_drivers or {},
                inbound_drivers=h.inbound_drivers or {},
                view_drivers=h.view_drivers or {},
            )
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
        self._http_pools: dict[str, tuple[str, PinnedSsrfHttpClient, ResilientHttpClient]] = {}
        self._orphaned_clients: list[PinnedSsrfHttpClient] = []
        self._closing_tasks: set[asyncio.Task[None]] = set()
        self._sessions: dict[str, _RuntimeSessionState] = {}
        self._app_views: AppViewRegistry | None = (
            AppViewRegistry(
                AppViewRegistryDeps(
                    repo=h.repo,
                    state=self._state,
                    config_provider=h.config_provider,
                    get_connector=self.get_connector,
                    fetch_connector_view=self.fetch_view,
                    policies=self._policies,
                    pause_guard=self._pause_guard,
                    budget_status_provider=h.budget_status_provider,
                    clock=self._clock,
                )
            )
            if h.repo is not None and h.config_provider is not None
            else None
        )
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

    @property
    def app_views(self) -> AppViewRegistry | None:
        return self._app_views

    def stream_status(self, name: str) -> str | None:
        return self._stream_manager.get_status(name)

    def adapter_supports_pinning(
        self, adapter_type: str, raw_config: Mapping[str, Any] | None = None
    ) -> bool:
        adapter = resolve_effective_adapter(self._adapters, adapter_type, raw_config)
        if adapter is None:
            return False
        if isinstance(adapter, CompositeConnectorAdapter):
            return adapter.supports_pinning_for_raw(raw_config)
        return bool(
            adapter.capabilities.supports_pinning or isinstance(adapter, PinnableConnectorAdapter)
        )

    def secret_presence(self, rec: ConnectorRecord) -> tuple[bool, bool]:
        sec_ok = bool(rec.secret_ref and self._secrets.has_secret(rec.secret_ref))
        wh_ok = bool(rec.webhook_secret_ref and self._secrets.has_secret(rec.webhook_secret_ref))
        return sec_ok, wh_ok

    def _adapter_for(
        self, adapter_type: str, raw_config: Mapping[str, Any] | None = None
    ) -> ConnectorAdapter:
        adapter = resolve_effective_adapter(self._adapters, adapter_type, raw_config)
        if adapter is None:
            raise NotFoundError(f"Connector adapter_type '{adapter_type}' is not installed.")
        return adapter

    def _adapter_for_record_optional(self, rec: ConnectorRecord) -> ConnectorAdapter | None:
        raw: Any = json.loads(rec.config_json) if rec.config_json else {}
        return resolve_effective_adapter(
            self._adapters, rec.adapter_type, raw if isinstance(raw, Mapping) else None
        )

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

    def _schedule_client_close(self, client: PinnedSsrfHttpClient) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self._orphaned_clients.append(client)
            return
        task = loop.create_task(client.aclose())
        self._closing_tasks.add(task)
        task.add_done_callback(self._closing_tasks.discard)

    def _evict_connector_runtime(self, name: str) -> None:
        entry = self._http_pools.pop(name, None)
        if entry is not None:
            self._schedule_client_close(entry[1])
        self._sessions.pop(name, None)

    async def aclose(self) -> None:
        """Close all pooled SSRF HTTP clients cleanly on Control Plane shutdown."""
        clients = [entry[1] for entry in self._http_pools.values()]
        self._http_pools.clear()
        clients.extend(self._orphaned_clients)
        self._orphaned_clients.clear()
        self._sessions.clear()
        for client in clients:
            await client.aclose()
        if self._closing_tasks:
            pending = list(self._closing_tasks)
            await asyncio.gather(*pending, return_exceptions=True)

    def _get_or_create_http(self, rec: ConnectorRecord) -> ResilientHttpClient:
        existing = self._http_pools.get(rec.name)
        if existing is not None and existing[0] == rec.call_policy_json:
            return existing[2]
        if existing is not None:
            self._schedule_client_close(existing[1])
        pol = call_policy_from_record(rec)
        raw_client = PinnedSsrfHttpClient(
            pol.to_ssrf_policy(),
            resolver=self._resolver,
            transport=self._http_transport,
        )
        guard = ConnectorResilienceGuard(
            connector_name=rec.name,
            max_concurrency=pol.max_concurrency,
            rate_limit_rpm=pol.rate_limit_rpm,
            failure_threshold=pol.circuit_breaker_failure_threshold,
            recovery_seconds=pol.circuit_breaker_recovery_seconds,
            clock=self._clock,
        )
        wrapped = ResilientHttpClient(raw_client, guard)
        self._http_pools[rec.name] = (rec.call_policy_json, raw_client, wrapped)
        return wrapped

    def build_http_client(self, name: str) -> PinnedSsrfHttpClient:
        rec = self.get_connector(name)
        wrapped = self._get_or_create_http(rec)
        inner: PinnedSsrfHttpClient = wrapped.inner
        return inner

    def _pin_verify_ttl_seconds(self, adapter: ConnectorAdapter, cfg: BaseModel) -> int:
        if isinstance(adapter, CompositeConnectorAdapter):
            ttl = adapter.pin_verify_ttl_for_config(cfg)
            return 0 if ttl is None else ttl
        val = getattr(cfg, "pin_verify_ttl_seconds", None)
        return int(val) if isinstance(val, int) and not isinstance(val, bool) else 0

    def _build_session_context(
        self,
        rec: ConnectorRecord,
        adapter: ConnectorAdapter,
        cfg: BaseModel,
        action_name: str,
        accepts_idempotency_key: bool,
    ) -> OutboundSessionContext:
        st = self._sessions.get(rec.name)
        ttl_s = self._pin_verify_ttl_seconds(adapter, cfg)
        verified_at = st.pin_verified_by_action.get(action_name) if st is not None else None
        pin_fresh = (
            ttl_s > 0
            and verified_at is not None
            and (self._clock.now_ns() - verified_at) < (ttl_s * 1_000_000_000)
        )
        return OutboundSessionContext(
            session_id=st.session_id if st is not None else None,
            pin_verified_fresh=pin_fresh,
            accepts_idempotency_key=accepts_idempotency_key,
            on_pins_verified=lambda names: self._record_verified_pins(rec.name, names),
        )

    def _record_verified_pins(self, name: str, action_names: Sequence[str]) -> None:
        now_ns = self._clock.now_ns()
        st = self._sessions.setdefault(name, _RuntimeSessionState())
        for act in action_names:
            st.pin_verified_by_action[act] = now_ns

    def _record_session_update(self, name: str, next_sid: str | None) -> None:
        st = self._sessions.setdefault(name, _RuntimeSessionState())
        st.session_id = next_sid

    def invalidate_pin_cache(self, name: str) -> None:
        """Immediately expire cached pin-verification TTL for connector `name`."""
        st = self._sessions.get(name)
        if st is not None:
            st.pin_verified_by_action.clear()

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
    ) -> tuple[ResilientHttpClient, SecretStoreAuthContext | None]:
        http = self._get_or_create_http(rec)
        if rec.auth_kind == "oauth2" and rec.secret_ref:
            await self._oauth_tokens.ensure_fresh_token(
                secret_ref=rec.secret_ref, oauth=self._adapter_oauth_config(adapter, cfg), http=http
            )
        return http, self._build_auth(rec)

    async def _resolve_stream_target(self, rec: ConnectorRecord) -> StreamTarget:
        raw_cfg: Any = json.loads(rec.config_json) if rec.config_json else {}
        adapter = self._adapter_for(
            rec.adapter_type, raw_cfg if isinstance(raw_cfg, Mapping) else None
        )
        cfg = self._parse_config(rec, adapter)
        http, auth = await self._prepare_http_and_auth(rec, adapter, cfg)
        return StreamTarget(rec=rec, adapter=adapter, cfg=cfg, http=http, auth=auth)

    async def _publish_stream_event(self, rec: ConnectorRecord, ev: NormalizedInboundEvent) -> bool:
        if ev.event_type == "mcp.notifications.tools.list_changed":
            self.invalidate_pin_cache(rec.name)
        deps = WebhookIngressDeps(self._secrets, self._transport, self._ids, self._pause_guard)
        return await publish_normalized_inbound_event(
            rec, ev, deps=deps, fallback_ns=self._clock.now_ns(), dedupe_prefix="stream"
        )

    def _refresh_caches(self, name: str, *, forget_stream: bool = False) -> None:
        self._cached_actions.pop(name, None)
        self._view_cache.invalidate(name)
        self._evict_connector_runtime(name)
        if forget_stream:
            self._stream_manager.forget_connector(name)
        self._stream_manager.reconcile()

    def register_connector(self, req: RegisterConnectorInput) -> ConnectorRecord:
        adapter = self._adapter_for(req.adapter_type, req.config)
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
            ad = self._adapter_for_record_optional(target)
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
        raw: Any = json.loads(rec.config_json) if rec.config_json else {}
        adapter = self._adapter_for(rec.adapter_type, raw if isinstance(raw, Mapping) else None)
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
        self.invalidate_pin_cache(name)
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
            self.invalidate_pin_cache(name)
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
        adapter = self._adapter_for_record_optional(rec)
        if adapter is None:
            return ()
        cfg = self._parse_config(rec, adapter)
        if isinstance(adapter, CompositeConnectorAdapter):
            if not adapter.has_static_outbound(cfg):
                return ()
        elif not isinstance(adapter, StaticActionAdapter):
            return ()
        specs = list(adapter.static_actions(cfg))
        self._cached_actions[rec.name] = specs
        return specs

    def list_action_names(self, rec: ConnectorRecord) -> tuple[str, ...]:
        return tuple(f"connector.{rec.name}.{s.name}" for s in self._hydrate_static_actions(rec))

    def list_connector_descriptors(self) -> Sequence[ActionDescriptor]:
        return build_all_connector_descriptors(
            self.list_connectors(),
            hydrate_actions=self._hydrate_static_actions,
            adapters=self._adapters,
            app_views_enabled=self._app_views is not None,
        )

    def list_connector_candidates(
        self,
    ) -> Sequence[tuple[ActionDescriptor, str | None, Mapping[str, Any]]]:
        return build_connector_action_candidates(
            self.list_connectors(),
            hydrate_actions=self._hydrate_static_actions,
            adapters=self._adapters,
            app_views_enabled=self._app_views is not None,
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
            app_views_enabled=self._app_views is not None,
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
        if request.action in {"view.list", "view.render"}:
            return await invoke_app_view_action(request, app_views=self._app_views)
        if request.action == "connector.list":
            deps = ConnectorDiscoveryDeps(
                self._adapters, self._presets, self._hydrate_static_actions, self._parse_config
            )
            return invoke_connector_list_action(
                request, connectors=self.list_connectors(), policies=self._policies, deps=deps
            )
        if request.action == "connector.view":
            raw_name = request.args.get("connector_name")
            cname = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else None
            try:
                return await invoke_connector_view_action(
                    request, get_connector=self.get_connector, fetch_view=self.fetch_view
                )
            except SourdoughError as exc:
                if cname is not None:
                    exc.with_provenance(connector_provenance(cname))
                raise
        parts = request.action.split(".", 2)
        conn_name = parts[1] if len(parts) == 3 and parts[0] == "connector" else None
        try:
            return await invoke_outbound_connector_action(
                request=request,
                resolve_target=self._resolve_target,
                hydrate_actions=self._hydrate_static_actions,
                prepare_http_auth=self._prepare_http_and_auth,
                outbox_deps=OutboxDispatchDeps(
                    self._state, self._transport, self._clock, self._ids, self._record_schema_drift
                ),
                in_flight_ids=self._inflight_outbox_ids,
                session_callbacks=OutboundSessionCallbacks(
                    build_context=self._build_session_context,
                    record_update=self._record_session_update,
                ),
            )
        except SourdoughError as exc:
            if conn_name is not None:
                exc.with_provenance(connector_provenance(conn_name))
            raise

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
        self, connector_name: str, view_id: str, *, params: Mapping[str, Any], refresh: bool = False
    ) -> Mapping[str, Any]:
        rec, adapter, cfg = self._resolve_target(connector_name)
        if rec.status != "active":
            raise PreconditionFailedError(f"Connector '{rec.name}' is disabled.")
        spec = resolve_connector_view_spec(adapter, cfg, connector_name=rec.name, view_id=view_id)
        http, auth = (
            (self._get_or_create_http(rec), None)
            if spec.auth_mode == "none"
            else await self._prepare_http_and_auth(rec, adapter, cfg)
        )
        target = ConnectorHttpTarget(rec=rec, adapter=adapter, cfg=cfg, http=http, auth=auth)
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
