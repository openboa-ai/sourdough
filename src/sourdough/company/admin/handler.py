"""Full CompanyAdminHandler implementing AdminHandler + bootstrap, export, pause & projections."""

from __future__ import annotations

import base64
import json
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from sourdough.company.admin.bootstrap import (
    BootstrapDeps,
    BootstrapRequest,
    build_portable_export,
    run_bootstrap,
)
from sourdough.company.admin.overview import AdminEventHub
from sourdough.company.connectors import ConnectorService
from sourdough.company.connectors.sync import parse_register_connector_payload
from sourdough.company.governance import (
    AuditEventInput,
    AuditService,
    OperationalPauseService,
    resolve_active_executive_targets,
)
from sourdough.foundation.config import ConfigManager
from sourdough.foundation.config_patch import apply_rfc7396_patch
from sourdough.foundation.contracts.admin import (
    BackendPortHealthDto,
    ConfigPatchResponseDto,
    ConfigResponseDto,
    ConnectorCatalogDto,
    ConnectorDeleteDto,
    ConnectorListDto,
    ConnectorReconcileDto,
    ConnectorRegistrationDto,
    ConnectorSummaryDto,
    ConnectorSyncDto,
    ConnectorTestDto,
    HealthStatusDto,
    PauseEngageDto,
    PauseResumeDto,
    SecretDeleteDto,
    SecretPutDto,
    SystemStatusDto,
)
from sourdough.foundation.contracts.connector_manifest import parse_target_binding
from sourdough.foundation.contracts.events import EventEnvelope, EventTransport
from sourdough.foundation.contracts.proxy import AdminSseEvent
from sourdough.foundation.contracts.repos import RepoStore
from sourdough.foundation.contracts.state import StateStore
from sourdough.foundation.contracts.types import Clock, IdGenerator, SystemClock, UuidIdGenerator
from sourdough.foundation.errors import (
    PreconditionFailedError,
    ValidationFailedError,
    VersionConflictError,
)
from sourdough.foundation.telemetry import get_logger

_log = get_logger("sourdough.admin.handler")


@dataclass(frozen=True, slots=True)
class AdminHandlerDeps:
    """Services wired into CompanyAdminHandler."""

    config_mgr: ConfigManager
    state: StateStore
    repo: RepoStore
    pause: OperationalPauseService
    connectors: ConnectorService
    bootstrap_deps: BootstrapDeps
    event_hub: AdminEventHub | None = None
    transport: EventTransport | None = None
    sandbox_health_fn: Callable[[], tuple[bool, str | None]] | None = None
    events_backend_name: str = "sqlite_polling"
    sandbox_backend_name: str = "docker"
    plugin_health: BackendPortHealthDto | None = None
    on_secret_mutated: Callable[[str], None] | None = None
    has_secret_fn: Callable[[str], bool] | None = None
    audit: AuditService | None = None
    autonomous_effect_policy_gate: Callable[..., None] | None = None
    clock: Clock | None = None
    ids: IdGenerator | None = None


class CompanyAdminHandler:
    """Complete :8080 admin_ingress handler (config CAS, bootstrap, export, pause, views, SSE)."""

    def __init__(self, deps: AdminHandlerDeps) -> None:
        self._deps = deps
        self._clock: Clock = deps.clock or SystemClock()
        self._ids: IdGenerator = deps.ids or UuidIdGenerator()

    async def _publish_admin_event(
        self,
        *,
        topic: str,
        actor_id: str,
        resource_ref: str,
        payload: Mapping[str, Any],
        target_ids: tuple[str, ...] = (),
    ) -> None:
        if self._deps.transport is None:
            return
        ev_id = self._ids.new_id("ev")
        try:
            await self._deps.transport.publish(
                EventEnvelope(
                    event_id=ev_id,
                    topic=topic,
                    source="admin",
                    actor_id=actor_id,
                    resource_ref=resource_ref,
                    target_ids=target_ids,
                    dedupe_key=f"{topic}:{ev_id}",
                    occurred_at_ns=self._clock.now_ns(),
                    payload=dict(payload),
                )
            )
        except Exception as exc:
            _log.warning("admin_event_publish_failed", topic=topic, error=str(exc))

    async def health(self) -> HealthStatusDto:
        return HealthStatusDto(ok=True, service="sourdough-server")

    async def status(self) -> SystemStatusDto:
        snap = self._deps.config_mgr.get()
        with self._deps.state.begin_read() as ro:
            agents = ro.agents.list()
        repo_ok, repo_err = self._deps.repo.is_available()
        return SystemStatusDto(
            instance_id=snap.config.instance_id,
            agent_count=len(agents),
            active_pauses=tuple(sorted(self._deps.pause.list_active().keys())),
            repo_backend=self._deps.repo.backend_name,
            repo_available=repo_ok,
            repo_error=repo_err,
        )

    async def get_config(self) -> ConfigResponseDto:
        snap = self._deps.config_mgr.get()
        repo_ok, repo_err = self._deps.repo.is_available()
        if self._deps.sandbox_health_fn is not None:
            sbx_ok, sbx_err = self._deps.sandbox_health_fn()
        else:
            sbx_ok, sbx_err = True, None
        backend_health = {
            "state_store": BackendPortHealthDto(
                backend=self._deps.state.backend_name, ok=True, detail=None
            ),
            "repo_store": BackendPortHealthDto(
                backend=self._deps.repo.backend_name, ok=repo_ok, detail=repo_err
            ),
            "event_transport": BackendPortHealthDto(
                backend=self._deps.events_backend_name,
                ok=self._deps.transport is not None or self._deps.event_hub is not None,
                detail=None,
            ),
            "sandbox_runtime": BackendPortHealthDto(
                backend=self._deps.sandbox_backend_name, ok=sbx_ok, detail=sbx_err
            ),
        }
        if self._deps.plugin_health is not None:
            backend_health["connector_plugins"] = self._deps.plugin_health
        secret_presence: dict[str, bool] = {}
        if self._deps.has_secret_fn is not None:
            refs = {
                *(p.secret_ref for p in snap.config.execution_profiles.values() if p.secret_ref),
                *(p.secret_ref for p in snap.config.llm.providers.values() if p.secret_ref),
            }
            for ref in sorted(refs):
                try:
                    secret_presence[ref] = bool(self._deps.has_secret_fn(ref))
                except Exception:
                    secret_presence[ref] = False
        return ConfigResponseDto(
            config=snap.config.model_dump(mode="json"),
            base_hash=snap.base_hash,
            json_schema=snap.json_schema,
            env_overrides=snap.env_overrides,
            backend_health=backend_health,
            secret_presence=secret_presence,
        )

    async def patch_config(
        self,
        patch: Mapping[str, Any],
        *,
        base_hash: str,
        replace_paths: Sequence[str] = (),
        actor_id: str = "board:owner",
        override_readiness_gate: bool = False,
        override_reason: str | None = None,
    ) -> ConfigPatchResponseDto:
        if self._deps.autonomous_effect_policy_gate is not None:
            cur_snap = self._deps.config_mgr.get()
            if base_hash != cur_snap.base_hash:
                raise VersionConflictError(
                    "Configuration changed concurrently (stale base_hash).",
                    hint="Call GET /v1/admin/config to refresh base_hash before retrying.",
                )
            merged = apply_rfc7396_patch(
                cur_snap.config.model_dump(mode="json"), patch, replace_paths=replace_paths
            )
            prop_comp = merged.get("company")
            prop_eff = (
                prop_comp.get("external_effect_policy") if isinstance(prop_comp, Mapping) else None
            )
            if isinstance(prop_eff, Mapping):
                self._deps.autonomous_effect_policy_gate(
                    previous_policy=cur_snap.config.company.external_effect_policy.model_dump(),
                    proposed_policy=prop_eff,
                    override_readiness_gate=override_readiness_gate,
                    override_reason=override_reason,
                    actor_id=actor_id,
                )
        snap = self._deps.config_mgr.patch(patch, base_hash=base_hash, replace_paths=replace_paths)
        audit = self._deps.audit or self._deps.bootstrap_deps.audit
        if audit is not None:
            audit.record(
                AuditEventInput(
                    actor_id=actor_id,
                    action="config.patch",
                    resource="config:runtime",
                    outcome="allowed",
                    reason_code="board_updated",
                    metadata={
                        "patched_keys": sorted(str(k) for k in patch),
                        "replace_paths": list(replace_paths),
                        "new_hash": snap.base_hash,
                    },
                )
            )
        return ConfigPatchResponseDto(
            config=snap.config.model_dump(mode="json"),
            base_hash=snap.base_hash,
            env_overrides=snap.env_overrides,
        )

    async def bootstrap(
        self,
        payload: Mapping[str, Any],
        *,
        actor_id: str = "board:owner",
    ) -> Mapping[str, Any]:
        team = payload.get("team")
        raw_files = payload.get("repo_files_b64") or {}
        files = {
            str(k): base64.b64decode(str(v).encode("ascii")) for k, v in dict(raw_files).items()
        }
        start_val = payload.get("start", False)
        if not isinstance(start_val, bool):
            raise ValidationFailedError("Bootstrap 'start' field must be a boolean.")
        return await run_bootstrap(
            self._deps.bootstrap_deps,
            BootstrapRequest(
                template_spec=dict(team) if isinstance(team, Mapping) else {},
                repo_files=files,
                actor_id=actor_id,
                start=start_val,
                kickoff_message=str(
                    payload.get(
                        "kickoff_message",
                        "Company initialized. Review /repo/CHARTER.md and coordinate kickoff.",
                    )
                ),
            ),
        )

    async def export_bundle(self) -> Mapping[str, Any]:
        return build_portable_export(
            state=self._deps.state, repo=self._deps.repo, clock=self._clock
        )

    async def engage_pause(
        self, scope: str, *, reason: str, actor_id: str = "board:owner"
    ) -> PauseEngageDto:
        st, revoked = self._deps.pause.engage(scope, reason=reason, actor_id=actor_id)
        self._deps.connectors.stream_manager.reconcile()
        await self._publish_admin_event(
            topic="company.paused",
            actor_id=actor_id,
            resource_ref=f"pause:{st.scope}",
            payload={"scope": st.scope, "reason": st.reason, "revoked_tokens": revoked},
        )
        return PauseEngageDto(scope=st.scope, reason=st.reason, revoked_tokens=revoked)

    async def resume_pause(
        self, scope: str, *, reason: str = "", actor_id: str = "board:owner"
    ) -> PauseResumeDto:
        resumed = self._deps.pause.resume(scope, reason=reason, actor_id=actor_id)
        self._deps.connectors.stream_manager.reconcile()
        await self._publish_admin_event(
            topic="company.resumed",
            actor_id=actor_id,
            resource_ref=f"pause:{scope}",
            payload={"scope": scope, "reason": reason, "resumed": resumed},
        )
        return PauseResumeDto(scope=scope, resumed=resumed)

    async def fetch_connector_view(
        self,
        connector_name: str,
        view_id: str,
        *,
        params: Mapping[str, Any],
        refresh: bool = False,
    ) -> Mapping[str, Any]:
        return await self._deps.connectors.fetch_view(
            connector_name, view_id, params=params, refresh=refresh
        )

    async def list_connector_catalog(self) -> ConnectorCatalogDto:
        return ConnectorCatalogDto(
            adapters=tuple(self._deps.connectors.list_catalog()),
            presets=tuple(self._deps.connectors.list_presets()),
        )

    async def list_connectors(self) -> ConnectorListDto:
        items: list[ConnectorSummaryDto] = []
        for c in self._deps.connectors.list_connectors():
            sec_ok, wh_ok = self._deps.connectors.secret_presence(c)
            items.append(
                ConnectorSummaryDto(
                    connector_id=c.connector_id,
                    name=c.name,
                    adapter_type=c.adapter_type,
                    ledger_authority=c.ledger_authority,
                    target_binding=parse_target_binding(c.target_binding_json).model_dump(
                        mode="json"
                    ),
                    auth_kind=c.auth_kind,
                    inbound_mode=c.inbound_mode,
                    status=c.status,
                    config=json.loads(c.config_json or "{}"),
                    call_policy=json.loads(c.call_policy_json or "{}"),
                    secret_ref=c.secret_ref,
                    webhook_secret_ref=c.webhook_secret_ref,
                    views=tuple(self._deps.connectors.list_connector_views(c)),
                    secret_present=sec_ok,
                    webhook_secret_present=wh_ok,
                    stream_status=self._deps.connectors.stream_status(c.name),
                    actions=self._deps.connectors.list_action_names(c),
                    action_effect_classes=self._deps.connectors.list_action_effect_classes(c),
                    preset_id=c.preset_id,
                )
            )
        return ConnectorListDto(connectors=tuple(items))

    async def register_connector(
        self, payload: Mapping[str, Any], *, actor_id: str = "board:owner"
    ) -> ConnectorRegistrationDto:
        req, auto_sync = parse_register_connector_payload(
            payload, supports_pinning=self._deps.connectors.adapter_supports_pinning
        )
        rec = self._deps.connectors.register_connector(replace(req, actor_id=actor_id))
        synced: list[str] = []
        if auto_sync:
            specs = await self._deps.connectors.sync_actions(rec.name, actor_id=actor_id)
            synced = [f"connector.{rec.name}.{s.name}" for s in specs]
        if rec.status == "active" and (
            auto_sync
            or not self._deps.connectors.adapter_supports_pinning(rec.adapter_type, req.config)
        ):
            cfg = self._deps.config_mgr.current_config()
            await self._publish_admin_event(
                topic="connector.ready",
                actor_id=actor_id,
                resource_ref=f"connector:{rec.name}",
                target_ids=resolve_active_executive_targets(self._deps.state, cfg),
                payload={
                    "name": rec.name,
                    "adapter_type": rec.adapter_type,
                    "ledger_authority": rec.ledger_authority,
                    "target_binding": parse_target_binding(rec.target_binding_json).model_dump(
                        mode="json"
                    ),
                    "actions": synced,
                    "preset_id": rec.preset_id,
                },
            )
        return ConnectorRegistrationDto(
            connector_id=rec.connector_id,
            name=rec.name,
            adapter_type=rec.adapter_type,
            ledger_authority=rec.ledger_authority,
            target_binding=parse_target_binding(rec.target_binding_json).model_dump(mode="json"),
            status=rec.status,
            actions=tuple(synced),
            preset_id=rec.preset_id,
        )

    async def sync_connector(
        self,
        name: str,
        *,
        actor_id: str = "board:owner",
        preview: bool = False,
        approve: bool = False,
        expected_pins: Mapping[str, str] | None = None,
    ) -> ConnectorSyncDto:
        res = await self._deps.connectors.sync_actions_with_pins(
            name,
            actor_id=actor_id,
            preview=preview,
            approve=approve,
            expected_pins=expected_pins,
        )
        actions_out = tuple(f"connector.{name}.{s.name}" for s in res.actions)
        if res.approved or (not preview and actions_out):
            cfg = self._deps.config_mgr.current_config()
            await self._publish_admin_event(
                topic="connector.ready",
                actor_id=actor_id,
                resource_ref=f"connector:{name}",
                target_ids=resolve_active_executive_targets(self._deps.state, cfg),
                payload={"name": name, "actions": list(actions_out), "approved": res.approved},
            )
        return ConnectorSyncDto(
            name=name,
            actions=actions_out,
            pending_pins=tuple(res.pending_pins),
            approved=res.approved,
        )

    async def put_secret(
        self,
        key: str,
        value: str,
        *,
        allow_ephemeral: bool = False,
        actor_id: str = "board:owner",
    ) -> SecretPutDto:
        clean_key = key.strip()
        if not clean_key:
            raise ValidationFailedError("Secret key must be non-empty.")
        if not value.strip():
            raise ValidationFailedError("Secret value must not be empty or whitespace-only.")
        store = self._deps.connectors.secret_store
        is_persistent = store.store_name != "env"
        if not is_persistent and not allow_ephemeral:
            raise PreconditionFailedError(
                "Configured SecretStore backend ('env') is ephemeral and resets on restart.",
                hint=(
                    "Switch secrets.backend to 'file' or 'keychain' for persistent Board storage, "
                    "or pass allow_ephemeral=true explicitly."
                ),
            )
        secret_ref = store.put_secret(clean_key, value)
        if self._deps.on_secret_mutated is not None:
            self._deps.on_secret_mutated(clean_key)
        audit = self._deps.audit or self._deps.bootstrap_deps.audit
        if audit is not None:
            audit.record(
                AuditEventInput(
                    actor_id=actor_id,
                    action="secret.put",
                    resource=f"secret:{clean_key}",
                    outcome="allowed",
                    reason_code="secret_stored",
                    metadata={"secret_ref": secret_ref, "persistent": is_persistent},
                )
            )
        return SecretPutDto(
            key=clean_key, secret_ref=secret_ref, stored=True, persistent=is_persistent
        )

    async def delete_secret(self, key: str, *, actor_id: str = "board:owner") -> SecretDeleteDto:
        clean_key = key.strip()
        if not clean_key:
            raise ValidationFailedError("Secret key must be non-empty.")
        deleted = self._deps.connectors.secret_store.delete_secret(clean_key)
        if self._deps.on_secret_mutated is not None:
            self._deps.on_secret_mutated(clean_key)
        audit = self._deps.audit or self._deps.bootstrap_deps.audit
        if audit is not None:
            audit.record(
                AuditEventInput(
                    actor_id=actor_id,
                    action="secret.delete",
                    resource=f"secret:{clean_key}",
                    outcome="allowed",
                    reason_code="secret_deleted" if deleted else "secret_not_found",
                )
            )
        return SecretDeleteDto(key=clean_key, deleted=deleted)

    async def test_connector(self, name: str) -> ConnectorTestDto:
        status = await self._deps.connectors.test_connector(name)
        return ConnectorTestDto(name=name, ok=status.ok, detail=status.detail)

    async def delete_connector(self, name: str) -> ConnectorDeleteDto:
        return ConnectorDeleteDto(name=name, deleted=self._deps.connectors.delete_connector(name))

    async def reconcile_connector(
        self,
        name: str,
        *,
        idempotency_key: str,
        actor_id: str = "board:owner",
    ) -> ConnectorReconcileDto:
        res = await self._deps.connectors.reconcile_outbox(
            name, idempotency_key=idempotency_key, actor_id=actor_id
        )
        return ConnectorReconcileDto(
            outbox_id=str(res["outbox_id"]),
            connector=str(res["connector"]),
            idempotency_key=str(res["idempotency_key"]),
            outcome=str(res["outcome"]),
            state=str(res["state"]),
            external_ref_id=res.get("external_ref_id"),
            detail=str(res.get("detail", "")),
        )

    def stream_events(self, *, last_event_id: str | None = None) -> AsyncIterator[AdminSseEvent]:
        if self._deps.event_hub is None:

            async def _empty() -> AsyncIterator[AdminSseEvent]:
                empty: tuple[AdminSseEvent, ...] = ()
                for item in empty:
                    yield item

            return _empty()
        return self._deps.event_hub.subscribe(last_event_id=last_event_id)
