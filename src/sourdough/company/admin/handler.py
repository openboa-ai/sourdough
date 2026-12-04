"""Full CompanyAdminHandler implementing AdminHandler + bootstrap, export, pause & projections."""

from __future__ import annotations

import base64
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from sourdough.company.admin.bootstrap import BootstrapDeps, BootstrapRequest, run_bootstrap
from sourdough.company.admin.events import AdminEventHub
from sourdough.company.admin.export import build_portable_export
from sourdough.company.connectors import ConnectorService, RegisterConnectorInput
from sourdough.company.pause import OperationalPauseService
from sourdough.foundation.config import ConfigManager
from sourdough.foundation.contracts.proxy import AdminSseEvent
from sourdough.foundation.contracts.repos import RepoStore
from sourdough.foundation.contracts.state import StateStore
from sourdough.foundation.contracts.state_models import (
    ConnectorAuthKind,
    ConnectorEnv,
    ConnectorInboundMode,
)
from sourdough.foundation.errors import ValidationFailedError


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


class CompanyAdminHandler:
    """Complete :8080 admin_ingress handler (config CAS, bootstrap, export, pause, views, SSE)."""

    def __init__(self, deps: AdminHandlerDeps) -> None:
        self._deps = deps

    async def health(self) -> Mapping[str, Any]:
        return {"ok": True, "service": "sourdough-server"}

    async def status(self) -> Mapping[str, Any]:
        snap = self._deps.config_mgr.get()
        with self._deps.state.begin_read() as ro:
            agents = ro.agents.list()
        repo_ok, repo_err = self._deps.repo.is_available()
        return {
            "instance_id": snap.config.instance_id,
            "agent_count": len(agents),
            "active_pauses": sorted(self._deps.pause.list_active().keys()),
            "repo_backend": self._deps.repo.backend_name,
            "repo_available": repo_ok,
            "repo_error": repo_err,
        }

    async def get_config(self) -> Mapping[str, Any]:
        snap = self._deps.config_mgr.get()
        return {
            "config": snap.config.model_dump(mode="json"),
            "base_hash": snap.base_hash,
            "json_schema": snap.json_schema,
            "env_overrides": snap.env_overrides,
            "backend_health": snap.backend_health,
        }

    async def patch_config(
        self,
        patch: Mapping[str, Any],
        *,
        base_hash: str,
        replace_paths: Sequence[str] = (),
        actor_id: str = "board:owner",
    ) -> Mapping[str, Any]:
        del actor_id
        snap = self._deps.config_mgr.patch(patch, base_hash=base_hash, replace_paths=replace_paths)
        return {
            "config": snap.config.model_dump(mode="json"),
            "base_hash": snap.base_hash,
            "env_overrides": snap.env_overrides,
        }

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
        return await run_bootstrap(
            self._deps.bootstrap_deps,
            BootstrapRequest(
                template_spec=dict(team) if isinstance(team, Mapping) else {},
                repo_files=files,
                actor_id=actor_id,
                start=bool(payload.get("start", False)),
                kickoff_message=str(
                    payload.get(
                        "kickoff_message",
                        "Company initialized. Review /repo/CHARTER.md and coordinate kickoff.",
                    )
                ),
            ),
        )

    async def export_bundle(self) -> Mapping[str, Any]:
        return build_portable_export(state=self._deps.state, repo=self._deps.repo)

    async def engage_pause(
        self, scope: str, *, reason: str, actor_id: str = "board:owner"
    ) -> Mapping[str, Any]:
        st, revoked = self._deps.pause.engage(scope, reason=reason, actor_id=actor_id)
        return {"scope": st.scope, "reason": st.reason, "revoked_tokens": revoked}

    async def resume_pause(
        self, scope: str, *, reason: str = "", actor_id: str = "board:owner"
    ) -> Mapping[str, Any]:
        resumed = self._deps.pause.resume(scope, reason=reason, actor_id=actor_id)
        return {"scope": scope, "resumed": resumed}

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

    async def list_connector_catalog(self) -> Mapping[str, Any]:
        return {"adapters": self._deps.connectors.list_catalog()}

    async def list_connectors(self) -> Mapping[str, Any]:
        return {
            "connectors": [
                {
                    "connector_id": c.connector_id,
                    "name": c.name,
                    "adapter_type": c.adapter_type,
                    "environment": c.environment,
                    "auth_kind": c.auth_kind,
                    "inbound_mode": c.inbound_mode,
                    "status": c.status,
                    "views": self._deps.connectors.list_connector_views(c.adapter_type),
                }
                for c in self._deps.connectors.list_connectors()
            ]
        }

    async def register_connector(
        self, payload: Mapping[str, Any], *, actor_id: str = "board:owner"
    ) -> Mapping[str, Any]:
        name = str(payload.get("name") or "").strip()
        adapter_type = str(payload.get("adapter_type") or "").strip()
        env_raw = str(payload.get("environment") or "sandbox").strip()
        if not name or not adapter_type:
            raise ValidationFailedError(
                "Connector registration requires 'name' and 'adapter_type'."
            )
        if env_raw not in {"sandbox", "test", "live"}:
            raise ValidationFailedError(f"Invalid connector environment '{env_raw}'.")
        auth_raw = str(payload.get("auth_kind") or "none").strip()
        if auth_raw not in {"none", "bearer", "oauth2"}:
            raise ValidationFailedError(
                f"Invalid connector auth_kind '{auth_raw}'.",
                hint=(
                    "Use 'none', 'bearer', or 'oauth2' "
                    "(store HMAC signing keys in a 'bearer' JSON secret)."
                ),
            )
        in_raw = str(payload.get("inbound_mode") or "none").strip()
        if in_raw not in {"none", "webhook", "transport"}:
            raise ValidationFailedError(
                f"Invalid connector inbound_mode '{in_raw}'.",
                hint="Use 'none', 'webhook', or 'transport'.",
            )
        env: ConnectorEnv = env_raw  # type: ignore[assignment]
        auth_kind: ConnectorAuthKind = auth_raw  # type: ignore[assignment]
        inbound_mode: ConnectorInboundMode = in_raw  # type: ignore[assignment]
        rec = self._deps.connectors.register_connector(
            RegisterConnectorInput(
                name=name,
                adapter_type=adapter_type,
                environment=env,
                config=dict(payload.get("config") or {}),
                auth_kind=auth_kind,
                inbound_mode=inbound_mode,
                secret_ref=str(payload["secret_ref"]) if payload.get("secret_ref") else None,
                webhook_secret_ref=(
                    str(payload["webhook_secret_ref"])
                    if payload.get("webhook_secret_ref")
                    else None
                ),
                call_policy=dict(payload.get("call_policy") or {}),
            )
        )
        synced: list[str] = []
        if payload.get("auto_sync", True):
            specs = await self._deps.connectors.sync_actions(rec.name, actor_id=actor_id)
            synced = [f"connector.{rec.name}.{s.name}" for s in specs]
        return {
            "connector_id": rec.connector_id,
            "name": rec.name,
            "adapter_type": rec.adapter_type,
            "environment": rec.environment,
            "status": rec.status,
            "actions": synced,
        }

    async def sync_connector(
        self, name: str, *, actor_id: str = "board:owner"
    ) -> Mapping[str, Any]:
        specs = await self._deps.connectors.sync_actions(name, actor_id=actor_id)
        return {
            "name": name,
            "actions": [f"connector.{name}.{s.name}" for s in specs],
        }

    async def test_connector(self, name: str) -> Mapping[str, Any]:
        status = await self._deps.connectors.test_connector(name)
        return {"name": name, "ok": status.ok, "detail": status.detail}

    async def delete_connector(self, name: str) -> Mapping[str, Any]:
        return {"name": name, "deleted": self._deps.connectors.delete_connector(name)}

    async def reconcile_connector(
        self,
        name: str,
        *,
        idempotency_key: str,
        actor_id: str = "board:owner",
    ) -> Mapping[str, Any]:
        return await self._deps.connectors.reconcile_outbox(
            name, idempotency_key=idempotency_key, actor_id=actor_id
        )

    async def stream_events(
        self, *, last_event_id: str | None = None
    ) -> AsyncIterator[AdminSseEvent]:
        if self._deps.event_hub is None:
            return
        async for ev in self._deps.event_hub.subscribe(last_event_id=last_event_id):
            yield ev
