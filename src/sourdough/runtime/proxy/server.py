"""Dual-Listener ASGI apps (:8000 sandbox_proxy vs :8080 admin_ingress) & DualListenerServer."""

from __future__ import annotations

import asyncio
import functools
import ipaddress
import pathlib
import socket
import threading
from dataclasses import dataclass
from typing import Protocol

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from sourdough.foundation.contracts.proxy import (
    ActionDispatcher,
    DeliveryBudgetEnforcer,
    PauseGuard,
)
from sourdough.foundation.errors import NotFoundError
from sourdough.runtime.proxy.actions import (
    handle_call_action,
    handle_describe_action,
    handle_list_actions,
)
from sourdough.runtime.proxy.admin import (
    AdminIngressDeps,
    handle_admin_action_call,
    handle_bootstrap,
    handle_connector_view,
    handle_export,
    handle_get_config,
    handle_healthz,
    handle_patch_config,
    handle_pause_engage,
    handle_pause_resume,
    handle_sse_stream,
    handle_status,
    handle_webhook,
)
from sourdough.runtime.proxy.admin_audit import (
    handle_agent_steer,
    handle_list_shifts,
    handle_repo_agent_rollback,
    handle_repo_diff,
    handle_repo_file,
    handle_repo_file_write,
    handle_repo_files,
    handle_repo_log,
    handle_shift_transcript,
)
from sourdough.runtime.proxy.admin_connectors import (
    handle_delete_connector,
    handle_delete_secret,
    handle_list_connector_catalog,
    handle_list_connectors,
    handle_put_secret,
    handle_reconcile_connector,
    handle_register_connector,
    handle_sync_connector,
    handle_test_connector,
)
from sourdough.runtime.proxy.admin_production import (
    handle_approve_work,
    handle_board_ack,
    handle_callback_connector_oauth,
    handle_cancel_inbox,
    handle_digest,
    handle_list_app_views,
    handle_list_briefings,
    handle_list_inbox,
    handle_overview,
    handle_patch_connector,
    handle_render_app_view,
    handle_repo_branches,
    handle_resolve_outbox,
    handle_retry_inbox,
    handle_start_connector_oauth,
)
from sourdough.runtime.proxy.admin_security import (
    AdminSecurityConfig,
    build_admin_middleware,
    build_spa_route,
)
from sourdough.runtime.proxy.body import build_problem_exception_handlers, problem_json
from sourdough.runtime.proxy.git import GitProxyDeps, GitPushTracker, handle_git_proxy
from sourdough.runtime.proxy.llm import LlmProxyService
from sourdough.runtime.proxy.tokens import ShiftTokenRegistry


class _AdminHandlerFn(Protocol):
    async def __call__(self, request: Request, deps: AdminIngressDeps) -> Response: ...


@dataclass(frozen=True, slots=True)
class SandboxProxyDeps:
    """Dependencies injected into the :8000 sandbox_proxy Starlette application."""

    tokens: ShiftTokenRegistry
    dispatcher: ActionDispatcher
    bare_repo_path: pathlib.Path
    repo_write_lock: threading.Lock | threading.RLock
    pause_guard: PauseGuard | None = None
    llm_proxy: LlmProxyService | None = None
    default_branch: str = "main"
    git_push_tracker: GitPushTracker | None = None
    delivery_budget: DeliveryBudgetEnforcer | None = None


def create_sandbox_proxy_app(deps: SandboxProxyDeps) -> Starlette:
    """Build :8000 sandbox_proxy ASGI app (Plane 2 ONLY; zero admin/webhook routes)."""

    async def _list(request: Request) -> JSONResponse:
        return await handle_list_actions(
            request,
            tokens=deps.tokens,
            pause_guard=deps.pause_guard,
            dispatcher=deps.dispatcher,
            delivery_budget=deps.delivery_budget,
        )

    async def _describe(request: Request) -> JSONResponse:
        return await handle_describe_action(
            request,
            tokens=deps.tokens,
            pause_guard=deps.pause_guard,
            dispatcher=deps.dispatcher,
            delivery_budget=deps.delivery_budget,
        )

    async def _call(request: Request) -> JSONResponse:
        return await handle_call_action(
            request,
            tokens=deps.tokens,
            pause_guard=deps.pause_guard,
            dispatcher=deps.dispatcher,
            delivery_budget=deps.delivery_budget,
        )

    async def _llm(request: Request) -> Response:
        if deps.llm_proxy is None:
            return problem_json(NotFoundError("LLM proxy is not enabled."), request)
        return await deps.llm_proxy.handle_proxy_request(
            request, tokens=deps.tokens, pause_guard=deps.pause_guard
        )

    git_deps = GitProxyDeps(
        bare_repo_path=deps.bare_repo_path,
        repo_write_lock=deps.repo_write_lock,
        tokens=deps.tokens,
        pause_guard=deps.pause_guard,
        default_branch=deps.default_branch,
        push_tracker=deps.git_push_tracker,
    )

    async def _git(request: Request) -> Response:
        return await handle_git_proxy(request, deps=git_deps)

    routes = [
        Route("/v1/actions", _list, methods=["GET"]),
        Route("/v1/actions/call", _call, methods=["POST"]),
        Route("/v1/actions/{action:str}", _describe, methods=["GET"]),
        Route("/v1/llm/{provider:str}/{path:path}", _llm, methods=["GET", "POST", "PUT", "DELETE"]),
        Route("/v1/git/repo.git/{path:path}", _git, methods=["GET", "POST"]),
    ]
    return Starlette(routes=routes, exception_handlers=build_problem_exception_handlers())


_ADMIN_ROUTE_SPECS: tuple[tuple[str, _AdminHandlerFn, str], ...] = (
    ("/healthz", handle_healthz, "GET"),
    ("/v1/admin/status", handle_status, "GET"),
    ("/v1/admin/overview", handle_overview, "GET"),
    ("/v1/admin/digest", handle_digest, "GET"),
    ("/v1/admin/board/ack", handle_board_ack, "POST"),
    ("/v1/admin/config", handle_get_config, "GET"),
    ("/v1/admin/config", handle_patch_config, "PATCH"),
    ("/v1/admin/bootstrap", handle_bootstrap, "POST"),
    ("/v1/admin/export", handle_export, "POST"),
    ("/v1/admin/pause", handle_pause_engage, "POST"),
    ("/v1/admin/pause/{scope:path}", handle_pause_resume, "DELETE"),
    ("/v1/admin/connectors/catalog", handle_list_connector_catalog, "GET"),
    ("/v1/admin/connectors/oauth/callback", handle_callback_connector_oauth, "GET"),
    ("/v1/admin/connectors/oauth/callback", handle_callback_connector_oauth, "POST"),
    ("/v1/admin/connectors", handle_list_connectors, "GET"),
    ("/v1/admin/connectors", handle_register_connector, "POST"),
    ("/v1/admin/connectors/{name:str}/sync", handle_sync_connector, "POST"),
    ("/v1/admin/connectors/{name:str}/test", handle_test_connector, "POST"),
    ("/v1/admin/connectors/{name:str}/reconcile", handle_reconcile_connector, "POST"),
    ("/v1/admin/connectors/{name:str}/oauth/start", handle_start_connector_oauth, "POST"),
    ("/v1/admin/connectors/{name:str}/oauth/callback", handle_callback_connector_oauth, "GET"),
    ("/v1/admin/connectors/{name:str}/oauth/callback", handle_callback_connector_oauth, "POST"),
    ("/v1/admin/connectors/{name:str}", handle_patch_connector, "PATCH"),
    ("/v1/admin/connectors/{name:str}", handle_delete_connector, "DELETE"),
    ("/v1/admin/secrets/{key:str}", handle_put_secret, "PUT"),
    ("/v1/admin/secrets/{key:str}", handle_delete_secret, "DELETE"),
    ("/v1/admin/repos/files", handle_repo_files, "GET"),
    ("/v1/admin/repos/file", handle_repo_file, "GET"),
    ("/v1/admin/repos/file", handle_repo_file_write, "PUT"),
    ("/v1/admin/repos/log", handle_repo_log, "GET"),
    ("/v1/admin/repos/diff", handle_repo_diff, "GET"),
    ("/v1/admin/repos/branches", handle_repo_branches, "GET"),
    ("/v1/admin/repos/agents/{agent_id:str}/rollback", handle_repo_agent_rollback, "POST"),
    ("/v1/admin/shifts", handle_list_shifts, "GET"),
    ("/v1/admin/shifts/{shift_id:str}/transcript", handle_shift_transcript, "GET"),
    ("/v1/admin/agents/{agent_id:str}/steer", handle_agent_steer, "POST"),
    ("/v1/admin/work/{work_id:str}/approve", handle_approve_work, "POST"),
    ("/v1/admin/briefings", handle_list_briefings, "GET"),
    ("/v1/admin/inbox", handle_list_inbox, "GET"),
    ("/v1/admin/inbox/{item_id:str}/retry", handle_retry_inbox, "POST"),
    ("/v1/admin/inbox/{item_id:str}/cancel", handle_cancel_inbox, "POST"),
    ("/v1/admin/outbox/{outbox_id:str}/resolve", handle_resolve_outbox, "POST"),
    ("/v1/admin/views", handle_list_app_views, "GET"),
    ("/v1/admin/views/{view_id:path}/render", handle_render_app_view, "GET"),
    ("/v1/admin/actions/call", handle_admin_action_call, "POST"),
    ("/v1/admin/events/stream", handle_sse_stream, "GET"),
    ("/v1/connectors/{name:str}/views/{view_id:str}", handle_connector_view, "GET"),
    ("/v1/webhooks/{name:str}", handle_webhook, "POST"),
)


def create_admin_ingress_app(deps: AdminIngressDeps) -> Starlette:
    """Build :8080 admin_ingress ASGI app (Board/CLI, SSE, Audit, Webhooks, Views & SPA)."""
    routes = [
        Route(path, functools.partial(fn, deps=deps), methods=[method])
        for path, fn, method in _ADMIN_ROUTE_SPECS
    ]
    sec = deps.security or AdminSecurityConfig()
    if sec.client_dist_dir is not None:
        routes.append(build_spa_route(sec.client_dist_dir))
    return Starlette(
        routes=routes,
        middleware=build_admin_middleware(sec),
        exception_handlers=build_problem_exception_handlers(),
    )


def _resolve_bind_host(host: str) -> str:
    """Resolve Compose network alias (e.g. control-plane-admin) to its exact interface IP."""
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return socket.gethostbyname(host)
    else:
        return host


class DualListenerServer:
    """Runs :8000 sandbox_proxy and :8080 admin_ingress inside one Control Plane process."""

    def __init__(
        self,
        *,
        sandbox_app: Starlette,
        admin_app: Starlette,
        sandbox_bind: tuple[str, int] = ("0.0.0.0", 8000),
        admin_bind: tuple[str, int] = ("0.0.0.0", 8080),
    ) -> None:
        self.sandbox_app = sandbox_app
        self.admin_app = admin_app
        s_host = _resolve_bind_host(sandbox_bind[0])
        a_host = _resolve_bind_host(admin_bind[0])
        self._sandbox_server = uvicorn.Server(
            uvicorn.Config(sandbox_app, host=s_host, port=sandbox_bind[1], log_level="warning")
        )
        self._admin_server = uvicorn.Server(
            uvicorn.Config(admin_app, host=a_host, port=admin_bind[1], log_level="warning")
        )

    async def serve(self) -> None:
        await asyncio.gather(self._sandbox_server.serve(), self._admin_server.serve())

    def shutdown(self) -> None:
        self._sandbox_server.should_exit = True
        self._admin_server.should_exit = True


__all__ = [
    "AdminIngressDeps",
    "AdminSecurityConfig",
    "DualListenerServer",
    "SandboxProxyDeps",
    "create_admin_ingress_app",
    "create_sandbox_proxy_app",
]
