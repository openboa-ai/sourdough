"""ConnectorService: registration, sync, SSRF dispatch, Outbox, Webhooks & Views."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import httpx
from pydantic import BaseModel

from sourdough.company.audit import AuditEventInput, AuditService
from sourdough.company.connectors.auth import SecretStoreAuthContext
from sourdough.company.connectors.catalog import (
    build_patched_connector_record,
    connector_action_descriptor,
    connector_list_descriptor,
    describe_adapter_catalog,
    describe_adapter_views,
    validate_adapter_config,
)
from sourdough.company.connectors.http_client import (
    DnsResolver,
    PinnedSsrfHttpClient,
    SsrfPolicy,
    parse_call_policy,
)
from sourdough.company.connectors.ingress import (
    ConnectorHttpTarget,
    ConnectorWebhookTarget,
    WebhookIngressDeps,
    dispatch_webhook_ingress,
    fetch_connector_view,
    invoke_read_only_action,
    is_read_only_action,
)
from sourdough.company.connectors.outbox import (
    OutboxCallTarget,
    OutboxDispatchDeps,
    compute_request_hash,
    invoke_via_outbox,
    reconcile_outbox_record,
)
from sourdough.company.connectors.view_cache import BoundedViewCache
from sourdough.foundation.contracts.connector import (
    ConnectorActionSpec,
    ConnectorAdapter,
    HealthStatus,
    RawWebhookRequest,
)
from sourdough.foundation.contracts.events import EventEnvelope, EventTransport
from sourdough.foundation.contracts.proxy import (
    ActionCallRequest,
    ActionDescriptor,
    WebhookDispatchResult,
)
from sourdough.foundation.contracts.secrets import SecretStore
from sourdough.foundation.contracts.state import StateStore
from sourdough.foundation.contracts.state_models import (
    ConnectorAuthKind,
    ConnectorEnv,
    ConnectorInboundMode,
    ConnectorRecord,
)
from sourdough.foundation.contracts.types import Clock, IdGenerator, SystemClock, UuidIdGenerator
from sourdough.foundation.errors import (
    NotFoundError,
    SchemaDriftError,
)


@dataclass(frozen=True, slots=True)
class RegisterConnectorInput:
    """Configuration for registering or updating a named external connector."""

    name: str
    adapter_type: str
    environment: ConnectorEnv
    config: Mapping[str, Any]
    auth_kind: ConnectorAuthKind = "none"
    inbound_mode: ConnectorInboundMode = "none"
    secret_ref: str | None = None
    webhook_secret_ref: str | None = None
    call_policy: Mapping[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class ConnectorServiceHooks:
    """Optional hooks for testing, audit, DNS resolution, and custom HTTP transport."""

    audit: AuditService | None = None
    clock: Clock | None = None
    ids: IdGenerator | None = None
    dns_resolver: DnsResolver | None = None
    http_transport: httpx.AsyncBaseTransport | None = None


def _ssrf_policy_from_record(rec: ConnectorRecord) -> SsrfPolicy:
    raw = json.loads(rec.call_policy_json) if rec.call_policy_json else {}
    return parse_call_policy(raw).to_ssrf_policy()


class ConnectorService:
    """Plane 1 connector lifecycle, SSRF HttpClient, Outbox, Webhooks & Read-Through views."""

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
        self._audit = h.audit
        self._clock: Clock = h.clock or SystemClock()
        self._ids: IdGenerator = h.ids or UuidIdGenerator()
        self._resolver = h.dns_resolver
        self._http_transport = h.http_transport
        self._view_cache = BoundedViewCache(clock=self._clock)
        self._cached_actions: dict[str, list[ConnectorActionSpec]] = {}
        self._inflight_outbox_ids: set[str] = set()

    def _adapter_for(self, adapter_type: str) -> ConnectorAdapter:
        adapter = self._adapters.get(adapter_type)
        if adapter is None:
            raise NotFoundError(f"Connector adapter_type '{adapter_type}' is not installed.")
        return adapter

    def _parse_config(self, rec: ConnectorRecord, adapter: ConnectorAdapter) -> BaseModel:
        raw = json.loads(rec.config_json) if rec.config_json else {}
        return adapter.config_schema().model_validate(raw)

    def _build_http(self, rec: ConnectorRecord) -> PinnedSsrfHttpClient:
        return PinnedSsrfHttpClient(
            _ssrf_policy_from_record(rec),
            resolver=self._resolver,
            transport=self._http_transport,
        )

    def _build_auth(self, rec: ConnectorRecord) -> SecretStoreAuthContext | None:
        if rec.auth_kind == "none" and not rec.secret_ref:
            return None
        return SecretStoreAuthContext(
            auth_kind=rec.auth_kind, secret_store=self._secrets, secret_ref=rec.secret_ref
        )

    def register_connector(self, req: RegisterConnectorInput) -> ConnectorRecord:
        adapter = self._adapter_for(req.adapter_type)
        cfg_json = validate_adapter_config(adapter, req.config)
        pol_json = parse_call_policy(req.call_policy).model_dump_json()
        now_ns = self._clock.now_ns()
        with self._state.begin_write() as uow:
            existing = uow.connectors.get_connector(req.name)
            rec = ConnectorRecord(
                connector_id=existing.connector_id if existing else self._ids.new_id("conn"),
                name=req.name,
                adapter_type=req.adapter_type,
                environment=req.environment,
                config_json=cfg_json,
                auth_kind=req.auth_kind,
                inbound_mode=req.inbound_mode,
                call_policy_json=pol_json,
                status="active",
                created_at_ns=existing.created_at_ns if existing else now_ns,
                updated_at_ns=now_ns,
                secret_ref=req.secret_ref,
                webhook_secret_ref=req.webhook_secret_ref,
            )
            uow.connectors.upsert_connector(rec)
            uow.commit()
        self._cached_actions.pop(req.name, None)
        self._view_cache.invalidate(req.name)
        return rec

    def patch_connector(
        self,
        name: str,
        payload: Mapping[str, Any],
        *,
        actor_id: str | None = None,
    ) -> ConnectorRecord:
        """Atomically validate, update & audit a connector record inside a single UnitOfWork."""
        now_ns = self._clock.now_ns()
        with self._state.begin_write() as uow:
            existing = uow.connectors.get_connector(name)
            if existing is None:
                raise NotFoundError(f"Connector '{name}' not found.")
            adapter = self._adapter_for(existing.adapter_type)
            updated = build_patched_connector_record(
                existing, payload, adapter=adapter, now_ns=now_ns
            )
            uow.connectors.upsert_connector(updated)
            if self._audit is not None and actor_id is not None:
                self._audit.record_in_uow(
                    uow,
                    AuditEventInput(
                        actor_id=actor_id,
                        action="connector.patch",
                        resource=f"connector:{name}",
                        outcome="allowed",
                        reason_code="connector_updated",
                        metadata={"fields": sorted(str(k) for k in payload)},
                    ),
                    now_ns=now_ns,
                )
            uow.commit()
        self._cached_actions.pop(name, None)
        self._view_cache.invalidate(name)
        return updated

    def list_catalog(self) -> list[dict[str, Any]]:
        return describe_adapter_catalog(self._adapters)

    def list_connector_views(self, adapter_type: str) -> list[dict[str, str]]:
        adapter = self._adapters.get(adapter_type)
        return describe_adapter_views(adapter) if adapter is not None else []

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
        self._cached_actions.pop(name, None)
        with self._state.begin_write() as uow:
            removed = uow.connectors.delete_connector(name)
            uow.commit()
            return removed

    async def test_connector(self, name: str) -> HealthStatus:
        rec = self.get_connector(name)
        adapter = self._adapter_for(rec.adapter_type)
        cfg = self._parse_config(rec, adapter)
        return await adapter.health_check(
            cfg, http=self._build_http(rec), auth=self._build_auth(rec)
        )

    async def _record_schema_drift(self, rec: ConnectorRecord, actor_id: str, detail: str) -> None:
        now_ns = self._clock.now_ns()
        if self._audit is not None:
            self._audit.record(
                AuditEventInput(
                    actor_id=actor_id,
                    action=f"connector.{rec.name}.sync",
                    resource=f"connector:{rec.name}",
                    outcome="denied",
                    reason_code="schema_drift",
                    metadata={"detail": detail},
                )
            )
        digest = hashlib.sha256(detail.encode()).hexdigest()[:16]
        await self._transport.publish(
            EventEnvelope(
                event_id=self._ids.new_id("ev"),
                topic=f"connector.{rec.name}.schema_drift",
                source=f"connector.{rec.name}",
                actor_id="system",
                resource_ref=f"connector:{rec.name}",
                dedupe_key=f"schema-drift:{rec.name}:{digest}",
                occurred_at_ns=now_ns,
                payload={"connector": rec.name, "detail": detail},
            )
        )

    async def sync_actions(
        self, name: str, *, actor_id: str = "board:owner"
    ) -> list[ConnectorActionSpec]:
        """Discover and verify connector actions; fail closed & audit on schema_drift."""
        rec = self.get_connector(name)
        adapter = self._adapter_for(rec.adapter_type)
        cfg = self._parse_config(rec, adapter)
        try:
            specs = list(
                await adapter.list_actions(
                    cfg, http=self._build_http(rec), auth=self._build_auth(rec)
                )
            )
        except SchemaDriftError as exc:
            await self._record_schema_drift(rec, actor_id, exc.message)
            raise
        self._cached_actions[name] = specs
        return specs

    def _hydrate_static_actions(self, rec: ConnectorRecord) -> Sequence[ConnectorActionSpec]:
        cached = self._cached_actions.get(rec.name)
        if cached is not None:
            return cached
        adapter = self._adapters.get(rec.adapter_type)
        static_fn = getattr(adapter, "static_actions", None)
        if adapter is None or not callable(static_fn):
            return ()
        cfg = self._parse_config(rec, adapter)
        specs = list(static_fn(cfg))
        self._cached_actions[rec.name] = specs
        return specs

    def list_connector_descriptors(self) -> Sequence[ActionDescriptor]:
        descs: list[ActionDescriptor] = [connector_list_descriptor()]
        for rec in self.list_connectors():
            if rec.status != "active":
                continue
            descs.extend(
                connector_action_descriptor(rec.name, spec)
                for spec in self._hydrate_static_actions(rec)
            )
        return descs

    def resolve_connector_action(
        self, action: str
    ) -> tuple[ActionDescriptor, str, Mapping[str, Any]] | None:
        if action == "connector.list":
            return connector_list_descriptor(), "connector:*", {}
        if not action.startswith("connector."):
            return None
        parts = action.split(".", 2)
        if len(parts) != 3:
            return None
        _, conn_name, act_name = parts
        with self._state.begin_read() as ro:
            rec = ro.connectors.get_connector(conn_name)
        if rec is None or rec.status != "active":
            return None
        spec = next((s for s in self._hydrate_static_actions(rec) if s.name == act_name), None)
        if spec is None:
            return None
        return (
            connector_action_descriptor(rec.name, spec),
            f"connector:{rec.name}",
            {"env": rec.environment},
        )

    async def invoke_connector_action(self, request: ActionCallRequest) -> Mapping[str, Any]:
        if request.action == "connector.list":
            return {
                "connectors": [
                    {
                        "name": c.name,
                        "adapter_type": c.adapter_type,
                        "environment": c.environment,
                        "status": c.status,
                    }
                    for c in self.list_connectors()
                ]
            }
        _, conn_name, act_name = request.action.split(".", 2)
        rec = self.get_connector(conn_name)
        adapter = self._adapter_for(rec.adapter_type)
        cfg = self._parse_config(rec, adapter)
        spec = next((s for s in self._hydrate_static_actions(rec) if s.name == act_name), None)
        read_only = is_read_only_action(spec, connector_name=conn_name, action_name=act_name)
        if request.dry_run:
            return {
                "dry_run": True,
                "connector": conn_name,
                "action": act_name,
                "environment": rec.environment,
            }
        if read_only:
            return await invoke_read_only_action(
                ConnectorHttpTarget(
                    rec=rec,
                    adapter=adapter,
                    cfg=cfg,
                    http=self._build_http(rec),
                    auth=self._build_auth(rec),
                ),
                act_name=act_name,
                request=request,
                on_schema_drift=self._record_schema_drift,
            )

        return await invoke_via_outbox(
            deps=OutboxDispatchDeps(
                state=self._state,
                transport=self._transport,
                clock=self._clock,
                ids=self._ids,
                on_schema_drift=self._record_schema_drift,
            ),
            target=self._outbox_target(rec, adapter, cfg, act_name),
            request=request,
        )

    def _outbox_target(
        self, rec: ConnectorRecord, adapter: ConnectorAdapter, cfg: BaseModel, act_name: str
    ) -> OutboxCallTarget:
        return OutboxCallTarget(
            rec=rec,
            adapter=adapter,
            cfg=cfg,
            http=self._build_http(rec),
            auth=self._build_auth(rec),
            act_name=act_name,
            in_flight_ids=self._inflight_outbox_ids,
        )

    async def reconcile_outbox(
        self,
        name: str,
        *,
        idempotency_key: str,
        actor_id: str = "board:owner",
    ) -> dict[str, Any]:
        rec = self.get_connector(name)
        adapter = self._adapter_for(rec.adapter_type)
        cfg = self._parse_config(rec, adapter)
        return await reconcile_outbox_record(
            state=self._state,
            clock=self._clock,
            target=self._outbox_target(rec, adapter, cfg, "reconcile"),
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
        """Verify inbound webhook raw bytes & publish normalized events -> fast 202 Accepted."""
        rec = self.get_connector(connector_name)
        adapter = self._adapter_for(rec.adapter_type)
        cfg = self._parse_config(rec, adapter)
        return await dispatch_webhook_ingress(
            ConnectorWebhookTarget(rec=rec, adapter=adapter, cfg=cfg),
            deps=WebhookIngressDeps(
                secrets=self._secrets, transport=self._transport, ids=self._ids
            ),
            raw=RawWebhookRequest(
                headers=headers, raw_body=raw_body, received_at_ns=received_at_ns
            ),
        )

    async def fetch_view(
        self,
        connector_name: str,
        view_id: str,
        *,
        params: Mapping[str, Any],
        refresh: bool = False,
    ) -> Mapping[str, Any]:
        rec = self.get_connector(connector_name)
        adapter = self._adapter_for(rec.adapter_type)
        cfg = self._parse_config(rec, adapter)
        return await fetch_connector_view(
            ConnectorHttpTarget(
                rec=rec,
                adapter=adapter,
                cfg=cfg,
                http=self._build_http(rec),
                auth=self._build_auth(rec),
            ),
            view_id=view_id,
            params=params,
            refresh=refresh,
            view_cache=self._view_cache,
        )


__all__ = [
    "ConnectorService",
    "ConnectorServiceHooks",
    "RegisterConnectorInput",
    "compute_request_hash",
]
