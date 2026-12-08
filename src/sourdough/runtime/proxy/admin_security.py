"""Admin Ingress (:8080) security: streaming-safe Bearer auth, CORS & optional SPA hosting."""

from __future__ import annotations

import hmac
import pathlib
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from starlette.middleware import Middleware
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.routing import Route
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from sourdough.foundation.errors import (
    NotFoundError,
    PolicyDeniedError,
    SourdoughError,
    UnauthorizedError,
    ValidationFailedError,
)
from sourdough.foundation.telemetry import current_trace_id
from sourdough.runtime.proxy.body import (
    MAX_ADMIN_JSON_BYTES,
    MAX_BOOTSTRAP_BODY_BYTES,
    MAX_WEBHOOK_BODY_BYTES,
    problem_json,
    validate_content_length_headers,
)

_ACTOR_ID_RE = re.compile(r"^[a-z][a-z0-9_.-]{0,31}:[a-zA-Z0-9_.:@-]{1,96}$")

DEFAULT_CORS_ORIGIN_REGEX = r"^http://(127\.0\.0\.1|localhost)(:\d+)?$"
DEFAULT_CORS_ALLOW_METHODS = ("GET", "POST", "PATCH", "PUT", "DELETE", "OPTIONS")
DEFAULT_CORS_ALLOW_HEADERS = (
    "Authorization",
    "Content-Type",
    "Last-Event-ID",
    "Idempotency-Key",
    "X-Sourdough-Actor",
)


@dataclass(frozen=True, slots=True)
class AdminSecurityConfig:
    """Security & delivery policy for :8080 admin_ingress."""

    admin_token: str | None = None
    cors_origins: tuple[str, ...] = ()
    client_dist_dir: pathlib.Path | None = None
    allowed_admin_actors: tuple[str, ...] | None = None
    default_actor_id: str = "board:owner"
    admin_ids_provider: Callable[[], Sequence[str]] | None = None


def _resolve_allowed_actors(security: AdminSecurityConfig | None) -> tuple[str, ...] | None:
    if security is None:
        return None
    if security.admin_ids_provider is not None:
        return tuple(security.admin_ids_provider())
    return security.allowed_admin_actors


def validate_admin_actor(raw_header: str | None, security: AdminSecurityConfig | None) -> str:
    """Validate optional X-Sourdough-Actor header against syntax and live Board admin_ids."""
    allowed = _resolve_allowed_actors(security)
    if raw_header is None or not raw_header.strip():
        if allowed is not None:
            if not allowed:
                raise PolicyDeniedError(
                    "No Board administrators are configured in company.admin_ids.",
                    hint="Configure at least one principal in company.admin_ids.",
                )
            return allowed[0]
        return security.default_actor_id if security is not None else "board:owner"
    actor = raw_header.strip()
    if not _ACTOR_ID_RE.match(actor):
        raise ValidationFailedError(f"Malformed X-Sourdough-Actor header '{actor[:48]}'.")
    if allowed is not None and actor not in allowed:
        raise PolicyDeniedError(
            f"Actor '{actor}' is not an authorized Board administrator.",
            hint="Configure company.admin_ids or omit X-Sourdough-Actor to use default admin.",
        )
    return actor


def parse_cors_origins(raw: str | None) -> tuple[str, ...]:
    """Parse comma-separated SOURDOUGH_CORS_ORIGINS env value into clean origins."""
    if not raw:
        return ()
    return tuple(item.strip().rstrip("/") for item in raw.split(",") if item.strip())


def _is_auth_exempt(path: str) -> bool:
    if path == "/healthz" or path.startswith("/v1/webhooks/"):
        return True
    return not path.startswith("/v1/")


def _extract_bearer(headers: list[tuple[bytes, bytes]]) -> str | None:
    for raw_key, raw_val in headers:
        if raw_key.lower() == b"authorization":
            text = raw_val.decode("latin-1").strip()
            parts = text.split(" ", 1)
            if len(parts) == 2 and parts[0].lower() == "bearer":
                return parts[1].strip()
            return ""
    return None


class AdminBearerAuthMiddleware:
    """Pure ASGI constant-time Bearer guard (streaming-safe for SSE, zero URL query tokens)."""

    def __init__(self, app: ASGIApp, *, admin_token: str | None = None) -> None:
        self.app = app
        self._admin_token = admin_token or ""

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if not self._admin_token or scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        method = str(scope.get("method", "GET")).upper()
        path = str(scope.get("path", "/"))
        if method == "OPTIONS" or _is_auth_exempt(path):
            await self.app(scope, receive, send)
            return

        provided = _extract_bearer(list(scope.get("headers", ())))
        if not provided or not hmac.compare_digest(provided, self._admin_token):
            exc = UnauthorizedError(
                "Missing or invalid admin bearer token.",
                hint="Pass Authorization: Bearer <SOURDOUGH_ADMIN_TOKEN>.",
            )
            resp = JSONResponse(
                exc.to_problem_details(instance=path, trace_id=current_trace_id()),
                status_code=exc.status_code,
                media_type="application/problem+json",
                headers={"WWW-Authenticate": "Bearer"},
            )
            await resp(scope, receive, send)
            return

        await self.app(scope, receive, send)


def _extract_headers(headers: list[tuple[bytes, bytes]], name: bytes) -> list[str]:
    return [raw_val.decode("latin-1") for raw_key, raw_val in headers if raw_key.lower() == name]


def _extract_header(headers: list[tuple[bytes, bytes]], name: bytes) -> str | None:
    for raw_key, raw_val in headers:
        if raw_key.lower() == name:
            return raw_val.decode("latin-1")
    return None


class AdminActorGuardMiddleware:
    """Pure ASGI guard validating X-Sourdough-Actor across all /v1/admin/* endpoints."""

    def __init__(self, app: ASGIApp, *, security: AdminSecurityConfig | None = None) -> None:
        self.app = app
        self._security = security

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        method = str(scope.get("method", "GET")).upper()
        path = str(scope.get("path", "/"))
        if method == "OPTIONS" or _is_auth_exempt(path):
            await self.app(scope, receive, send)
            return
        raw_actor = _extract_header(list(scope.get("headers", ())), b"x-sourdough-actor")
        try:
            validate_admin_actor(raw_actor, self._security)
        except SourdoughError as exc:
            resp = JSONResponse(
                exc.to_problem_details(instance=path, trace_id=current_trace_id()),
                status_code=exc.status_code,
                media_type="application/problem+json",
            )
            await resp(scope, receive, send)
            return
        await self.app(scope, receive, send)


def _body_limit_for_path(path: str) -> tuple[int, str]:
    if path == "/v1/admin/bootstrap":
        return MAX_BOOTSTRAP_BODY_BYTES, "Bootstrap body"
    if path.startswith("/v1/webhooks/"):
        return MAX_WEBHOOK_BODY_BYTES, "Webhook payload"
    return MAX_ADMIN_JSON_BYTES, "Request body"


def _problem_asgi_response(exc: SourdoughError, path: str) -> JSONResponse:
    return JSONResponse(
        exc.to_problem_details(instance=path, trace_id=current_trace_id()),
        status_code=exc.status_code,
        media_type="application/problem+json",
    )


def _wrap_bounded_receive(receive: Receive, *, max_bytes: int, label: str) -> Receive:
    seen = 0

    async def _bounded_receive() -> Message:
        nonlocal seen
        message = await receive()
        if message.get("type") == "http.request":
            chunk = message.get("body", b"")
            if isinstance(chunk, bytes | bytearray):
                seen += len(chunk)
            if seen > max_bytes:
                raise ValidationFailedError(f"{label} exceeds {max_bytes} byte limit.")
        return message

    return _bounded_receive


class AdminBodyLimitMiddleware:
    """Pure ASGI body byte-cap guard executed before FastAPI buffers or parses payloads."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or str(scope.get("method", "GET")).upper() == "OPTIONS":
            await self.app(scope, receive, send)
            return
        path = str(scope.get("path", "/"))
        max_bytes, label = _body_limit_for_path(path)
        raw_lengths = _extract_headers(list(scope.get("headers", ())), b"content-length")
        try:
            validate_content_length_headers(raw_lengths, max_bytes=max_bytes, label=label)
        except SourdoughError as exc:
            await _problem_asgi_response(exc, path)(scope, receive, send)
            return

        response_started = False

        async def _tracked_send(message: Message) -> None:
            nonlocal response_started
            if message.get("type") == "http.response.start":
                response_started = True
            await send(message)

        bounded_receive = _wrap_bounded_receive(receive, max_bytes=max_bytes, label=label)
        try:
            await self.app(scope, bounded_receive, _tracked_send)
        except ValidationFailedError as exc:
            if response_started:
                raise
            await _problem_asgi_response(exc, path)(scope, receive, send)


def build_admin_middleware(security: AdminSecurityConfig | None) -> list[Middleware]:
    """Compose outermost CORS middleware, optional Bearer auth, actor guard, and body cap."""
    cfg = security or AdminSecurityConfig()
    origins = ["zero://app", *cfg.cors_origins]
    middleware: list[Middleware] = [
        Middleware(
            CORSMiddleware,
            allow_origins=origins,
            allow_origin_regex=DEFAULT_CORS_ORIGIN_REGEX,
            allow_methods=list(DEFAULT_CORS_ALLOW_METHODS),
            allow_headers=list(DEFAULT_CORS_ALLOW_HEADERS),
            expose_headers=["Content-Type"],
        )
    ]
    if cfg.admin_token:
        middleware.append(Middleware(AdminBearerAuthMiddleware, admin_token=cfg.admin_token))
    middleware.append(Middleware(AdminActorGuardMiddleware, security=security))
    middleware.append(Middleware(AdminBodyLimitMiddleware))
    return middleware


def build_spa_route(dist_dir: pathlib.Path) -> Route:
    """Serve built apps/client/dist assets with HTML5 history fallback (excluding /v1/*)."""
    root = dist_dir.resolve()

    async def _serve_spa(request: Request) -> Response:
        rel = str(request.path_params.get("spa_path", "")).lstrip("/")
        if rel == "healthz" or rel == "v1" or rel.startswith("v1/"):
            return problem_json(NotFoundError("Not found."), request)
        candidate = (root / rel).resolve() if rel else (root / "index.html")
        if candidate.is_relative_to(root) and candidate.is_file():
            return FileResponse(candidate)
        index_file = root / "index.html"
        if index_file.is_file():
            return FileResponse(index_file)
        return problem_json(NotFoundError("Client bundle not found."), request)

    return Route("/{spa_path:path}", _serve_spa, methods=["GET"])


__all__ = [
    "AdminBearerAuthMiddleware",
    "AdminBodyLimitMiddleware",
    "AdminSecurityConfig",
    "build_admin_middleware",
    "build_spa_route",
    "parse_cors_origins",
]
