"""Admin Ingress (:8080) core FastAPI router, SSE stream & RFC 9457 validation handler."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field
from typing import Annotated, Any

from fastapi import APIRouter, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response, StreamingResponse

from sourdough.foundation.contracts.proxy import (
    ActionCallRequest,
    ActionDispatcher,
    AdminAuditHandler,
    AdminHandler,
    AdminOpsHandler,
    AdminProductionHandler,
    AdminSseEvent,
    ConnectorAdminHandler,
    WebhookIngress,
)
from sourdough.foundation.contracts.types import Clock, SystemClock
from sourdough.foundation.errors import NotFoundError, SourdoughError, ValidationFailedError
from sourdough.foundation.scrubbing import scrub_text
from sourdough.foundation.telemetry import current_trace_id, get_logger
from sourdough.runtime.proxy.admin_schemas import (
    AdminActionCallRequest,
    AdminActionCallResponse,
    BoolFlagQuery,
    BootstrapRequestBody,
    BootstrapResponse,
    ConfigPatchRequest,
    ConfigPatchResponse,
    ConfigResponse,
    ExportBundleResponse,
    HealthStatusResponse,
    PauseEngageRequest,
    PauseEngageResponse,
    PauseResumeResponse,
    SystemStatusResponse,
    WebhookAcceptedResponse,
)
from sourdough.runtime.proxy.admin_schemas_connectors import ConnectorViewResponse
from sourdough.runtime.proxy.admin_security import AdminSecurityConfig, validate_admin_actor
from sourdough.runtime.proxy.body import (
    MAX_WEBHOOK_BODY_BYTES,
    build_problem_exception_handlers,
    problem_json,
    read_bounded_body,
    to_json_value,
)

_LOC_PREFIXES = frozenset({"body", "query", "path", "header", "cookie"})


@dataclass(frozen=True, slots=True)
class AdminIngressDeps:
    """Dependencies injected into the :8080 admin_ingress FastAPI application."""

    admin: AdminHandler
    dispatcher: ActionDispatcher
    admin_ops: AdminOpsHandler | None = None
    admin_audit: AdminAuditHandler | None = None
    admin_prod: AdminProductionHandler | None = None
    connector_admin: ConnectorAdminHandler | None = None
    webhook_ingress: WebhookIngress | None = None
    security: AdminSecurityConfig | None = None
    sse_heartbeat_seconds: float = 15.0
    clock: Clock = field(default_factory=SystemClock)


def problem_response(exc: SourdoughError, request: Request) -> JSONResponse:
    """Serialize any SourdoughError to RFC 9457 application/problem+json."""
    return problem_json(exc, request)


def extract_admin_actor(request: Request, deps: AdminIngressDeps) -> str:
    """Validate optional X-Sourdough-Actor header against syntax and live Board admin_ids."""
    return validate_admin_actor(request.headers.get("x-sourdough-actor"), deps.security)


def dto_to_dict(payload: object) -> dict[str, Any]:
    """Convert a frozen admin DTO or mapping into a JSON-native dict for FastAPI validation."""
    converted = to_json_value(payload)
    if not isinstance(converted, dict):
        raise TypeError("Admin response payload must serialize to a JSON object.")
    return converted


def _format_single_validation_error(err: dict[str, Any]) -> str:
    err_type = str(err.get("type") or "")
    if err_type == "json_invalid":
        return "Invalid JSON body."
    if err_type == "extra_forbidden":
        return "Unknown field in request body."
    raw_loc: Sequence[Any] = err.get("loc") or ()
    parts = [str(part) for part in raw_loc]
    if parts and parts[0] in _LOC_PREFIXES:
        parts = parts[1:]
    field_name = parts[0] if parts and not parts[0].isdigit() else "body"
    if err_type == "missing":
        return f"Missing required field '{field_name}'."
    msg = str(err.get("msg") or "Invalid value.").strip()
    if msg.startswith("Value error, "):
        msg = msg[len("Value error, ") :]
    return f"{field_name}: {msg.rstrip('.')}."


def format_request_validation_error(exc: RequestValidationError) -> str:
    """Format FastAPI/Pydantic errors cleanly without ever echoing caller input or secrets."""
    formatted: list[str] = []
    for raw_err in exc.errors():
        if not isinstance(raw_err, dict):
            continue
        item = _format_single_validation_error(raw_err)
        if item not in formatted:
            formatted.append(item)
        if len(formatted) >= 4:
            break
    summary = "; ".join(formatted) if formatted else "Request validation failed."
    return scrub_text(summary)


def build_admin_exception_handlers() -> dict[Any, Any]:
    """Return :8080 FastAPI exception handlers producing canonical RFC 9457 problem+json."""
    handlers = build_problem_exception_handlers()

    async def _handle_validation(request: Request, exc: RequestValidationError) -> JSONResponse:
        detail = format_request_validation_error(exc)
        return problem_json(ValidationFailedError(detail), request)

    handlers[RequestValidationError] = _handle_validation
    return handlers


_SSE_CLEANUP_ERRORS = (SourdoughError, OSError, TimeoutError, RuntimeError, ValueError)


async def _cleanup_sse_stream(
    pending: asyncio.Task[AdminSseEvent] | None, it: AsyncIterator[AdminSseEvent]
) -> None:
    if pending is not None:
        pending.cancel()
        try:
            await pending
        except asyncio.CancelledError, StopAsyncIteration:
            pass
        except _SSE_CLEANUP_ERRORS as exc:
            get_logger("sourdough.runtime.proxy.admin").warning(
                "sse_stream_pending_task_failed", error=str(exc)
            )
    aclose = getattr(it, "aclose", None)
    if callable(aclose):
        try:
            await aclose()
        except asyncio.CancelledError:
            pass
        except _SSE_CLEANUP_ERRORS as exc:
            get_logger("sourdough.runtime.proxy.admin").warning(
                "sse_stream_aclose_failed", error=str(exc)
            )


async def _stream_sse_events(
    request: Request, it: AsyncIterator[AdminSseEvent], heartbeat: float
) -> AsyncIterator[str]:
    yield ": heartbeat\n\n"

    async def _pull() -> AdminSseEvent:
        return await it.__anext__()

    pending: asyncio.Task[AdminSseEvent] | None = None
    try:
        while not await request.is_disconnected():
            if pending is None:
                pending = asyncio.create_task(_pull())
            done, _ = await asyncio.wait({pending}, timeout=heartbeat)
            if not done:
                yield ": heartbeat\n\n"
                continue
            task, pending = pending, None
            try:
                ev = task.result()
            except StopAsyncIteration:
                break
            payload = json.dumps(dict(ev.data), ensure_ascii=False)
            yield f"id: {ev.event_id}\nevent: {ev.event_type}\ndata: {payload}\n\n"
    finally:
        await _cleanup_sse_stream(pending, it)


async def handle_sse_stream(
    request: Request, deps: AdminIngressDeps
) -> StreamingResponse | JSONResponse:
    """Stream live Control Plane Server-Sent Events with periodic heartbeats."""
    last_id = request.headers.get("last-event-id")
    heartbeat = max(0.02, float(deps.sse_heartbeat_seconds))
    try:
        it = deps.admin.stream_events(last_event_id=last_id).__aiter__()
    except SourdoughError as exc:
        return problem_response(exc, request)
    return StreamingResponse(
        _stream_sse_events(request, it, heartbeat),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


def _require_ops(deps: AdminIngressDeps, label: str) -> AdminOpsHandler:
    if deps.admin_ops is None:
        raise NotFoundError(f"{label} endpoint not enabled.")
    return deps.admin_ops


def _register_company_routes(router: APIRouter, deps: AdminIngressDeps) -> None:
    @router.get(
        "/healthz",
        operation_id="get_healthz",
        tags=["health"],
        response_model=HealthStatusResponse,
    )
    async def get_healthz() -> dict[str, Any]:
        return dto_to_dict(await deps.admin.health())

    @router.get(
        "/v1/admin/status",
        operation_id="get_admin_status",
        tags=["company"],
        response_model=SystemStatusResponse,
    )
    async def get_admin_status() -> dict[str, Any]:
        return dto_to_dict(await deps.admin.status())

    @router.get(
        "/v1/admin/config",
        operation_id="get_admin_config",
        tags=["company"],
        response_model=ConfigResponse,
    )
    async def get_admin_config() -> dict[str, Any]:
        return dto_to_dict(await deps.admin.get_config())

    @router.patch(
        "/v1/admin/config",
        operation_id="patch_admin_config",
        tags=["company"],
        response_model=ConfigPatchResponse,
    )
    async def patch_admin_config(request: Request, body: ConfigPatchRequest) -> dict[str, Any]:
        actor = extract_admin_actor(request, deps)
        snap = await deps.admin.patch_config(
            body.patch,
            base_hash=body.base_hash,
            replace_paths=body.replace_paths or [],
            actor_id=actor,
            override_readiness_gate=body.override_readiness_gate,
            override_reason=body.override_reason,
        )
        return dto_to_dict(snap)

    @router.post(
        "/v1/admin/bootstrap",
        operation_id="bootstrap_company",
        tags=["company"],
        response_model=BootstrapResponse,
    )
    async def bootstrap_company(request: Request, body: BootstrapRequestBody) -> dict[str, Any]:
        ops = _require_ops(deps, "Bootstrap")
        actor = extract_admin_actor(request, deps)
        payload = body.model_dump(exclude_unset=True)
        if payload.get("kickoff_message") is None:
            payload.pop("kickoff_message", None)
        return dto_to_dict(await ops.bootstrap(payload, actor_id=actor))

    @router.post(
        "/v1/admin/export",
        operation_id="export_company_bundle",
        tags=["company"],
        response_model=ExportBundleResponse,
    )
    async def export_company_bundle() -> dict[str, Any]:
        ops = _require_ops(deps, "Export")
        return dto_to_dict(await ops.export_bundle())

    @router.post(
        "/v1/admin/actions/call",
        operation_id="call_admin_action",
        tags=["company"],
        response_model=AdminActionCallResponse,
    )
    async def call_admin_action(request: Request, body: AdminActionCallRequest) -> dict[str, Any]:
        actor = extract_admin_actor(request, deps)
        res = await deps.dispatcher.call_action(
            ActionCallRequest(
                actor_id=actor,
                action=body.action,
                args=body.args or {},
                idempotency_key=body.idempotency_key,
                dry_run=body.dry_run,
                trace_id=current_trace_id(),
            )
        )
        return {
            "ok": True,
            "action": res.action,
            "data": dict(res.data),
            "meta": {"trace_id": res.trace_id or current_trace_id()},
        }


def _register_runtime_routes(router: APIRouter, deps: AdminIngressDeps) -> None:
    @router.post(
        "/v1/admin/pause",
        operation_id="engage_pause",
        tags=["operations"],
        response_model=PauseEngageResponse,
    )
    async def engage_pause(request: Request, body: PauseEngageRequest) -> dict[str, Any]:
        ops = _require_ops(deps, "Pause")
        actor = extract_admin_actor(request, deps)
        return dto_to_dict(
            await ops.engage_pause(body.scope, reason=body.reason or "", actor_id=actor)
        )

    @router.delete(
        "/v1/admin/pause/{scope:path}",
        operation_id="resume_pause",
        tags=["operations"],
        response_model=PauseResumeResponse,
    )
    async def resume_pause(scope: str, request: Request) -> dict[str, Any]:
        ops = _require_ops(deps, "Pause")
        actor = extract_admin_actor(request, deps)
        return dto_to_dict(await ops.resume_pause(scope, actor_id=actor))

    @router.get(
        "/v1/admin/events/stream",
        operation_id="stream_admin_events",
        tags=["operations"],
        response_class=StreamingResponse,
        response_model=None,
        responses={
            200: {
                "description": "Server-Sent Events stream with 15s heartbeats.",
                "content": {"text/event-stream": {"schema": {"type": "string"}}},
            }
        },
    )
    async def stream_admin_events(request: Request) -> StreamingResponse | JSONResponse:
        return await handle_sse_stream(request, deps)

    @router.get(
        "/v1/connectors/{name}/views/{view_id}",
        operation_id="get_connector_view",
        tags=["views"],
        response_model=ConnectorViewResponse,
        response_model_exclude_unset=True,
    )
    async def get_connector_view(
        name: str,
        view_id: str,
        request: Request,
        *,
        refresh: Annotated[BoolFlagQuery, Query()] = False,
    ) -> dict[str, Any]:
        params = {k: v for k, v in request.query_params.items() if k != "refresh"}
        data = await deps.admin.fetch_connector_view(name, view_id, params=params, refresh=refresh)
        return dto_to_dict(data)

    @router.post(
        "/v1/webhooks/{name}",
        operation_id="receive_webhook",
        tags=["webhooks"],
        status_code=202,
        response_model=WebhookAcceptedResponse,
        responses={
            200: {
                "description": "Signed webhook URL verification challenge response.",
                "model": dict[str, Any],
            }
        },
    )
    async def receive_webhook(name: str, request: Request) -> Response:
        if deps.webhook_ingress is None:
            raise NotFoundError("Webhooks not enabled.")
        raw_body = await read_bounded_body(
            request, max_bytes=MAX_WEBHOOK_BODY_BYTES, label="Webhook payload"
        )
        res = await deps.webhook_ingress.handle_webhook(
            name,
            headers=dict(request.headers),
            raw_body=raw_body,
            received_at_ns=deps.clock.now_ns(),
        )
        if res.challenge_response is not None:
            return JSONResponse(dict(res.challenge_response), status_code=200)
        return JSONResponse(
            {"accepted": res.accepted_events, "deduplicated": res.deduplicated_events},
            status_code=202,
        )


def build_core_admin_router(deps: AdminIngressDeps) -> APIRouter:
    """Build FastAPI router for core :8080 health, company, pause, SSE, views & webhooks."""
    router = APIRouter()
    _register_company_routes(router, deps)
    _register_runtime_routes(router, deps)
    return router
