"""Dual-Listener ASGI apps (:8000 sandbox_proxy vs :8080 admin_ingress) & DualListenerServer."""

from __future__ import annotations

import asyncio
import ipaddress
import pathlib
import socket
import threading
from dataclasses import dataclass
from typing import Any

import uvicorn
from fastapi import FastAPI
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
    build_admin_exception_handlers,
    build_core_admin_router,
)
from sourdough.runtime.proxy.admin_audit import build_audit_admin_router
from sourdough.runtime.proxy.admin_connectors import build_connectors_admin_router
from sourdough.runtime.proxy.admin_production import build_production_admin_router
from sourdough.runtime.proxy.admin_schemas import ProblemDetailsResponse
from sourdough.runtime.proxy.admin_security import (
    AdminSecurityConfig,
    build_admin_middleware,
    build_spa_route,
)
from sourdough.runtime.proxy.body import build_problem_exception_handlers, problem_json
from sourdough.runtime.proxy.git import GitProxyDeps, GitPushTracker, handle_git_proxy
from sourdough.runtime.proxy.llm import LlmProxyService
from sourdough.runtime.proxy.tokens import ShiftTokenRegistry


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
    """Build :8000 sandbox_proxy ASGI app (Plane 2 ONLY; thin Starlette, zero admin routes)."""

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


def _rewrite_problem_json_422(schema: dict[str, Any]) -> dict[str, Any]:
    """Declare RFC 9457 application/problem+json on every 422 OpenAPI response entry."""
    for methods in schema.get("paths", {}).values():
        if not isinstance(methods, dict):
            continue
        for operation in methods.values():
            if not isinstance(operation, dict):
                continue
            resp_422 = operation.get("responses", {}).get("422")
            content = resp_422.get("content") if isinstance(resp_422, dict) else None
            if isinstance(content, dict) and "application/json" in content:
                content["application/problem+json"] = content.pop("application/json")
    return schema


class _AdminFastAPI(FastAPI):
    """FastAPI app whose OpenAPI 422 responses truthfully declare application/problem+json."""

    def openapi(self) -> dict[str, Any]:
        if self.openapi_schema is not None:
            return self.openapi_schema
        self.openapi_schema = _rewrite_problem_json_422(super().openapi())
        return self.openapi_schema


def create_admin_ingress_app(deps: AdminIngressDeps) -> FastAPI:
    """Build :8080 admin_ingress FastAPI app (Board/CLI, SSE, Audit, Webhooks, Views & SPA)."""
    sec = deps.security or AdminSecurityConfig()
    app = _AdminFastAPI(
        title="Sourdough Control Plane Admin API",
        version="0.1.0",
        openapi_url="/v1/admin/openapi.json",
        docs_url=None,
        redoc_url=None,
        middleware=build_admin_middleware(sec),
        exception_handlers=build_admin_exception_handlers(),
        responses={
            422: {
                "model": ProblemDetailsResponse,
                "description": "RFC 9457 Validation Error",
            }
        },
    )
    app.include_router(build_core_admin_router(deps))
    app.include_router(build_connectors_admin_router(deps))
    app.include_router(build_audit_admin_router(deps))
    app.include_router(build_production_admin_router(deps))
    if sec.client_dist_dir is not None:
        app.router.routes.append(build_spa_route(sec.client_dist_dir))
    return app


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
