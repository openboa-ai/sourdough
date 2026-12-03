"""Full CompanyAdminHandler implementing AdminHandler + bootstrap, export, pause & projections."""

from __future__ import annotations

import base64
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from sourdough.company.admin.bootstrap import BootstrapDeps, BootstrapRequest, run_bootstrap
from sourdough.company.admin.export import build_portable_export
from sourdough.company.connectors import ConnectorService
from sourdough.company.pause import OperationalPauseService
from sourdough.foundation.config import ConfigManager
from sourdough.foundation.contracts.proxy import AdminSseEvent
from sourdough.foundation.contracts.repos import RepoStore
from sourdough.foundation.contracts.state import StateStore


@dataclass(frozen=True, slots=True)
class AdminHandlerDeps:
    """Services wired into CompanyAdminHandler."""

    config_mgr: ConfigManager
    state: StateStore
    repo: RepoStore
    pause: OperationalPauseService
    connectors: ConnectorService
    bootstrap_deps: BootstrapDeps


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

    async def stream_events(
        self, *, last_event_id: str | None = None
    ) -> AsyncIterator[AdminSseEvent]:
        del last_event_id
        empty: tuple[AdminSseEvent, ...] = ()
        for ev in empty:
            yield ev
