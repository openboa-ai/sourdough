"""Dual-Listener ASGI apps (:8000 sandbox_proxy vs :8080 admin_ingress) & DualListenerServer."""

from __future__ import annotations

import asyncio
import functools
import ipaddress
import pathlib
import socket
import threading
from dataclasses import dataclass

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from sourdough.foundation.contracts.proxy import ActionDispatcher, PauseGuard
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
from sourdough.runtime.proxy.admin_connectors import (
    handle_delete_connector,
    handle_list_connectors,
    handle_register_connector,
    handle_sync_connector,
    handle_test_connector,
)
from sourdough.runtime.proxy.git import handle_git_proxy
from sourdough.runtime.proxy.llm import LlmProxyService
from sourdough.runtime.proxy.tokens import ShiftTokenRegistry


@dataclass(frozen=True, slots=True)
class SandboxProxyDeps:
    """Dependencies injected into the :8000 sandbox_proxy Starlette application."""

    tokens: ShiftTokenRegistry
    dispatcher: ActionDispatcher
    bare_repo_path: pathlib.Path
    repo_write_lock: threading.Lock
    pause_guard: PauseGuard | None = None
    llm_proxy: LlmProxyService | None = None
    default_branch: str = "main"


def create_sandbox_proxy_app(deps: SandboxProxyDeps) -> Starlette:
    """Build :8000 sandbox_proxy ASGI app (Plane 2 ONLY; zero admin/webhook routes)."""

    async def _list(request: Request) -> JSONResponse:
        return await handle_list_actions(
            request, tokens=deps.tokens, pause_guard=deps.pause_guard, dispatcher=deps.dispatcher
        )

    async def _describe(request: Request) -> JSONResponse:
        return await handle_describe_action(
            request, tokens=deps.tokens, pause_guard=deps.pause_guard, dispatcher=deps.dispatcher
        )

    async def _call(request: Request) -> JSONResponse:
        return await handle_call_action(
            request, tokens=deps.tokens, pause_guard=deps.pause_guard, dispatcher=deps.dispatcher
        )

    async def _llm(request: Request) -> Response:
        if deps.llm_proxy is None:
            return JSONResponse({"ok": False, "error": {"code": "not_found"}}, status_code=404)
        return await deps.llm_proxy.handle_proxy_request(
            request, tokens=deps.tokens, pause_guard=deps.pause_guard
        )

    async def _git(request: Request) -> Response:
        return await handle_git_proxy(
            request,
            bare_repo_path=deps.bare_repo_path,
            repo_write_lock=deps.repo_write_lock,
            tokens=deps.tokens,
            pause_guard=deps.pause_guard,
            default_branch=deps.default_branch,
        )

    routes = [
        Route("/v1/actions", _list, methods=["GET"]),
        Route("/v1/actions/call", _call, methods=["POST"]),
        Route("/v1/actions/{action:str}", _describe, methods=["GET"]),
        Route("/v1/llm/{provider:str}/{path:path}", _llm, methods=["GET", "POST", "PUT", "DELETE"]),
        Route("/v1/git/repo.git/{path:path}", _git, methods=["GET", "POST"]),
    ]
    return Starlette(routes=routes)


def create_admin_ingress_app(deps: AdminIngressDeps) -> Starlette:
    """Build :8080 admin_ingress ASGI app (Board/CLI, SSE, Webhooks, Read-Through Views)."""
    routes = [
        Route("/healthz", functools.partial(handle_healthz, deps=deps), methods=["GET"]),
        Route("/v1/admin/status", functools.partial(handle_status, deps=deps), methods=["GET"]),
        Route("/v1/admin/config", functools.partial(handle_get_config, deps=deps), methods=["GET"]),
        Route(
            "/v1/admin/config",
            functools.partial(handle_patch_config, deps=deps),
            methods=["PATCH"],
        ),
        Route(
            "/v1/admin/bootstrap",
            functools.partial(handle_bootstrap, deps=deps),
            methods=["POST"],
        ),
        Route(
            "/v1/admin/export",
            functools.partial(handle_export, deps=deps),
            methods=["POST"],
        ),
        Route(
            "/v1/admin/pause",
            functools.partial(handle_pause_engage, deps=deps),
            methods=["POST"],
        ),
        Route(
            "/v1/admin/pause/{scope:path}",
            functools.partial(handle_pause_resume, deps=deps),
            methods=["DELETE"],
        ),
        Route(
            "/v1/admin/connectors",
            functools.partial(handle_list_connectors, deps=deps),
            methods=["GET"],
        ),
        Route(
            "/v1/admin/connectors",
            functools.partial(handle_register_connector, deps=deps),
            methods=["POST"],
        ),
        Route(
            "/v1/admin/connectors/{name:str}/sync",
            functools.partial(handle_sync_connector, deps=deps),
            methods=["POST"],
        ),
        Route(
            "/v1/admin/connectors/{name:str}/test",
            functools.partial(handle_test_connector, deps=deps),
            methods=["POST"],
        ),
        Route(
            "/v1/admin/connectors/{name:str}",
            functools.partial(handle_delete_connector, deps=deps),
            methods=["DELETE"],
        ),
        Route(
            "/v1/admin/actions/call",
            functools.partial(handle_admin_action_call, deps=deps),
            methods=["POST"],
        ),
        Route(
            "/v1/admin/events/stream",
            functools.partial(handle_sse_stream, deps=deps),
            methods=["GET"],
        ),
        Route(
            "/v1/connectors/{name:str}/views/{view_id:str}",
            functools.partial(handle_connector_view, deps=deps),
            methods=["GET"],
        ),
        Route(
            "/v1/webhooks/{name:str}",
            functools.partial(handle_webhook, deps=deps),
            methods=["POST"],
        ),
    ]
    return Starlette(routes=routes)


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
    "DualListenerServer",
    "SandboxProxyDeps",
    "create_admin_ingress_app",
    "create_sandbox_proxy_app",
]
