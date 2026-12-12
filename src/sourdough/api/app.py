"""L5 FastAPI application factory assembling all `/api/v1` routes, security headers, and SPA."""

from __future__ import annotations

import re
import threading
from typing import TYPE_CHECKING

from fastapi import FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import MutableHeaders

from sourdough.api.auth_deps import (
    assert_loopback_host_header,
    sourdough_error_response,
)
from sourdough.api.routes_agents_tasks import agents_tasks_router
from sourdough.api.routes_connectors_secrets import connectors_secrets_router
from sourdough.api.routes_host import host_router
from sourdough.api.routes_proposals_triggers import proposals_triggers_router
from sourdough.api.routes_secrets_metrics import secrets_metrics_router
from sourdough.api.routes_sovereignty import sovereignty_router
from sourdough.api.routes_workspace_policy import workspace_policy_router
from sourdough.foundation.errors import (
    BadRequestError,
    NotFoundError,
    PayloadTooLargeError,
    ServiceUnavailableError,
    SourdoughError,
)
from sourdough.foundation.ids import new_trace_id

if TYPE_CHECKING:
    import pathlib

    from starlette.types import ASGIApp, Message, Receive, Scope, Send

    from sourdough.api.context import NodeRuntime

_DEFAULT_API_BODY_BYTES = 2 * 1024 * 1024
_WORKSPACE_PUT_BODY_BYTES = 4 * 1024 * 1024
_TRACE_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")


class _BodyTooLargeError(Exception):
    def __init__(self, limit_bytes: int) -> None:
        super().__init__(f"Request body exceeds {limit_bytes} bytes.")
        self.limit_bytes = limit_bytes


def _safe_trace_id(raw: str | None) -> str:
    candidate = (raw or "").strip()
    if candidate and _TRACE_ID_RE.fullmatch(candidate):
        return candidate
    return new_trace_id()


def _ensure_scope_trace_id(scope: Scope) -> str:
    state = scope.get("state")
    if isinstance(state, dict):
        existing = state.get("trace_id")
        if isinstance(existing, str) and existing:
            return existing
    trace_id = _safe_trace_id(_extract_header_value(scope, b"x-trace-id"))
    if isinstance(state, dict):
        state["trace_id"] = trace_id
    else:
        scope["state"] = {"trace_id": trace_id}
    raw_headers = scope.get("headers")
    filtered = [
        (k, v)
        for k, v in (raw_headers if isinstance(raw_headers, (list, tuple)) else ())
        if not (isinstance(k, bytes) and k.lower() == b"x-trace-id")
    ]
    filtered.append((b"x-trace-id", trace_id.encode("ascii")))
    scope["headers"] = filtered
    return trace_id


def _apply_security_headers(response: Response, trace_id: str) -> Response:
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault("X-Trace-Id", trace_id)
    return response


def _body_limit_for_scope(scope: Scope, *, node: NodeRuntime) -> int:
    path = str(scope.get("path", ""))
    parts = [seg for seg in path.split("/") if seg]
    if parts == ["api", "v1", "companies", "import"]:
        return node.config.max_import_bundle_bytes
    if (
        len(parts) == 7
        and parts[:3] == ["api", "v1", "companies"]
        and parts[4] == "connectors"
        and parts[6] == "webhook"
    ):
        return node.config.max_webhook_body_bytes
    if (
        len(parts) == 6
        and parts[:3] == ["api", "v1", "companies"]
        and parts[4:] == ["workspace", "file"]
    ):
        return _WORKSPACE_PUT_BODY_BYTES
    return _DEFAULT_API_BODY_BYTES


def _extract_header_values(scope: Scope, name: bytes) -> list[str]:
    raw_headers = scope.get("headers")
    if not isinstance(raw_headers, (list, tuple)):
        return []
    return [
        v.decode("latin-1").strip()
        for k, v in raw_headers
        if isinstance(k, bytes) and k.lower() == name and isinstance(v, bytes)
    ]


def _extract_header_value(scope: Scope, name: bytes) -> str | None:
    vals = _extract_header_values(scope, name)
    return vals[0] if vals else None


def _check_content_length_error(scope: Scope, *, limit: int) -> SourdoughError | None:
    cl_vals = _extract_header_values(scope, b"content-length")
    if not cl_vals:
        return None
    if len(cl_vals) > 1:
        return BadRequestError("invalid_content_length", "Multiple Content-Length headers.")
    raw = cl_vals[0]
    if not raw or not (raw.isascii() and raw.isdigit()):
        return BadRequestError("invalid_content_length", "Invalid Content-Length header.")
    content_length = int(raw)
    if content_length > limit:
        return PayloadTooLargeError(
            "request_body_too_large",
            f"Request body exceeds maximum allowed {limit} bytes.",
        )
    return None


def _make_bounded_receive(receive: Receive, *, limit: int) -> Receive:
    received = 0

    async def _bounded_receive() -> Message:
        nonlocal received
        msg = await receive()
        if msg["type"] == "http.request":
            chunk = msg.get("body", b"")
            if isinstance(chunk, (bytes, bytearray)):
                received += len(chunk)
                if received > limit:
                    raise _BodyTooLargeError(limit)
        return msg

    return _bounded_receive


class _SecurityHeadersAndHostMiddleware:
    """Pure ASGI middleware enforcing loopback Host guard and standard response headers."""

    def __init__(self, app: ASGIApp, *, node: NodeRuntime) -> None:
        self._app = app
        self._node = node

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        trace_id = _ensure_scope_trace_id(scope)
        try:
            assert_loopback_host_header(Request(scope), bind_host=self._node.config.host)
        except SourdoughError as exc:
            resp = _apply_security_headers(
                sourdough_error_response(exc, trace_id=trace_id), trace_id
            )
            await resp(scope, receive, send)
            return

        response_started = False

        async def _send_with_headers(message: Message) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
                headers = MutableHeaders(scope=message)
                headers.setdefault("X-Content-Type-Options", "nosniff")
                headers.setdefault("X-Frame-Options", "DENY")
                headers.setdefault("Referrer-Policy", "no-referrer")
                headers.setdefault("X-Trace-Id", trace_id)
            await send(message)

        try:
            await self._app(scope, receive, _send_with_headers)
        except SourdoughError as exc:
            if response_started:
                raise
            resp = _apply_security_headers(
                sourdough_error_response(exc, trace_id=trace_id), trace_id
            )
            await resp(scope, receive, send)


class _MaxBodySizeMiddleware:
    """Pure ASGI streaming body cap enforced BEFORE buffering or authentication."""

    def __init__(self, app: ASGIApp, *, node: NodeRuntime) -> None:
        self._app = app
        self._node = node

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return

        limit = _body_limit_for_scope(scope, node=self._node)
        trace_id = _ensure_scope_trace_id(scope)
        cl_err = _check_content_length_error(scope, limit=limit)
        if cl_err is not None:
            resp = _apply_security_headers(
                sourdough_error_response(cl_err, trace_id=trace_id), trace_id
            )
            await resp(scope, receive, send)
            return

        response_started = False
        body_exceeded = False

        async def _bounded_receive() -> Message:
            nonlocal body_exceeded
            try:
                return await inner_receive()
            except _BodyTooLargeError:
                body_exceeded = True
                raise

        async def _tracked_send(msg: Message) -> None:
            nonlocal response_started
            if body_exceeded and not response_started:
                return
            if msg["type"] == "http.response.start":
                response_started = True
            await send(msg)

        inner_receive = _make_bounded_receive(receive, limit=limit)
        try:
            await self._app(scope, _bounded_receive, _tracked_send)
        except _BodyTooLargeError:
            body_exceeded = True
        if body_exceeded and not response_started:
            err = PayloadTooLargeError(
                "request_body_too_large",
                f"Request body exceeds maximum allowed {limit} bytes.",
            )
            resp = _apply_security_headers(
                sourdough_error_response(err, trace_id=trace_id), trace_id
            )
            await resp(scope, receive, send)


class _ConcurrencyLimitMiddleware:
    """Outermost ASGI middleware enforcing a node-wide concurrent HTTP/SSE connection ceiling."""

    def __init__(self, app: ASGIApp, *, max_concurrent: int) -> None:
        self._app = app
        self._semaphore = threading.BoundedSemaphore(max(1, max_concurrent))

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        trace_id = _ensure_scope_trace_id(scope)
        if not self._semaphore.acquire(blocking=False):
            err = ServiceUnavailableError(
                "server_concurrency_limit_exceeded",
                "Server concurrent connection ceiling reached.",
                remediation="Retry after closing idle streams or waiting briefly.",
            )
            resp = _apply_security_headers(
                sourdough_error_response(err, trace_id=trace_id), trace_id
            )
            await resp(scope, receive, send)
            return
        try:
            await self._app(scope, receive, send)
        finally:
            self._semaphore.release()


def _mount_static_spa(app: FastAPI, static_client_dir: pathlib.Path) -> None:
    assets_dir = static_client_dir / "assets"
    if assets_dir.is_dir():
        app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="client-assets")

    index_html = static_client_dir / "index.html"
    root_resolved = static_client_dir.resolve()

    @app.get("/{full_path:path}", include_in_schema=False)
    async def _serve_spa(full_path: str, request: Request) -> Response:
        trace_id = _ensure_scope_trace_id(request.scope)
        if full_path == "api" or full_path.startswith("api/"):
            return sourdough_error_response(
                NotFoundError("not_found", f"Unknown API endpoint '/{full_path}'."),
                trace_id=trace_id,
            )
        candidate = (static_client_dir / full_path).resolve()
        if full_path and candidate.is_file() and root_resolved in candidate.parents:
            return FileResponse(candidate)
        if index_html.is_file():
            return FileResponse(index_html)
        return sourdough_error_response(
            NotFoundError("client_not_built", "Web client bundle is not built."),
            trace_id=trace_id,
        )


def create_app(
    node: NodeRuntime,
    *,
    static_client_dir: pathlib.Path | None = None,
) -> FastAPI:
    """Create the canonical Sourdough v2 Headless HTTP/SSE FastAPI application."""
    app = FastAPI(
        title="Sourdough Sovereign Node API",
        version="0.2.0",
        openapi_url=None,
        docs_url=None,
        redoc_url=None,
    )
    app.state.node = node

    @app.exception_handler(SourdoughError)
    async def _handle_sourdough_error(request: Request, exc: SourdoughError) -> JSONResponse:
        trace_id = _ensure_scope_trace_id(request.scope)
        return sourdough_error_response(exc, trace_id=trace_id)

    @app.exception_handler(RequestValidationError)
    async def _handle_validation_error(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        trace_id = _ensure_scope_trace_id(request.scope)
        safe_errors = [
            {
                "loc": list(err.get("loc", ())),
                "msg": str(err.get("msg", "")),
                "type": str(err.get("type", "")),
            }
            for err in exc.errors()
        ]
        return JSONResponse(
            status_code=422,
            content={
                "error": {
                    "code": "request_validation_failed",
                    "message": "Request payload failed schema validation.",
                    "retryable": False,
                    "remediation": "Inspect error.details.errors and fix invalid fields.",
                    "trace_id": trace_id,
                    "details": {"errors": safe_errors},
                },
            },
        )

    app.include_router(host_router)
    app.include_router(sovereignty_router)
    app.include_router(agents_tasks_router)
    app.include_router(proposals_triggers_router)
    app.include_router(workspace_policy_router)
    app.include_router(connectors_secrets_router)
    app.include_router(secrets_metrics_router)

    if static_client_dir is not None and static_client_dir.is_dir():
        _mount_static_spa(app, static_client_dir)

    app.add_middleware(_SecurityHeadersAndHostMiddleware, node=node)
    app.add_middleware(_MaxBodySizeMiddleware, node=node)
    app.add_middleware(
        _ConcurrencyLimitMiddleware,
        max_concurrent=node.config.max_server_concurrent_connections,
    )
    return app
