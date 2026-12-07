"""Admin Ingress (:8080) HTTP route handlers with RFC 9457 Problem Details & SSE."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse, StreamingResponse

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
from sourdough.foundation.telemetry import current_trace_id, get_logger
from sourdough.runtime.proxy.admin_security import AdminSecurityConfig, validate_admin_actor
from sourdough.runtime.proxy.body import (
    MAX_BOOTSTRAP_BODY_BYTES,
    MAX_WEBHOOK_BODY_BYTES,
    dataclass_to_json_response,
    read_bounded_body,
    read_json_object,
)


@dataclass(frozen=True, slots=True)
class AdminIngressDeps:
    """Dependencies injected into the :8080 admin_ingress Starlette application."""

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
    return JSONResponse(
        exc.to_problem_details(instance=str(request.url.path), trace_id=current_trace_id()),
        status_code=exc.status_code,
        media_type="application/problem+json",
    )


def extract_admin_actor(request: Request, deps: AdminIngressDeps) -> str:
    """Validate optional X-Sourdough-Actor header against syntax and live Board admin_ids."""
    return validate_admin_actor(request.headers.get("x-sourdough-actor"), deps.security)


async def handle_healthz(request: Request, deps: AdminIngressDeps) -> JSONResponse:
    del request
    return dataclass_to_json_response(await deps.admin.health())


async def handle_status(request: Request, deps: AdminIngressDeps) -> JSONResponse:
    try:
        return dataclass_to_json_response(await deps.admin.status())
    except SourdoughError as exc:
        return problem_response(exc, request)


async def handle_get_config(request: Request, deps: AdminIngressDeps) -> JSONResponse:
    try:
        return dataclass_to_json_response(await deps.admin.get_config())
    except SourdoughError as exc:
        return problem_response(exc, request)


async def handle_patch_config(request: Request, deps: AdminIngressDeps) -> JSONResponse:
    try:
        body = await read_json_object(request, label="Config patch body")
        if not isinstance(body.get("base_hash"), str):
            raise ValidationFailedError("PATCH /v1/admin/config requires patch and base_hash.")
        patch = body.get("patch")
        if not isinstance(patch, dict):
            raise ValidationFailedError("'patch' must be a JSON object.")
        raw_replace = body.get("replace_paths")
        if raw_replace is None:
            replace_paths: list[str] = []
        elif isinstance(raw_replace, list) and all(isinstance(p, str) for p in raw_replace):
            replace_paths = raw_replace
        else:
            raise ValidationFailedError("'replace_paths' must be a list of strings.")
        actor = extract_admin_actor(request, deps)
        snap = await deps.admin.patch_config(
            patch,
            base_hash=body["base_hash"],
            replace_paths=replace_paths,
            actor_id=actor,
        )
        return dataclass_to_json_response(snap)
    except SourdoughError as exc:
        return problem_response(exc, request)


async def handle_admin_action_call(request: Request, deps: AdminIngressDeps) -> JSONResponse:
    try:
        body = await read_json_object(request, label="Admin action body")
        if not isinstance(body.get("action"), str):
            raise ValidationFailedError("Requires JSON object with 'action'.")
        actor = extract_admin_actor(request, deps)
        raw_args = body.get("args")
        args: Any = {} if raw_args is None else raw_args
        if not isinstance(args, dict):
            raise ValidationFailedError("Field 'args' must be a JSON object.")
        dry_run = body.get("dry_run", False)
        if not isinstance(dry_run, bool):
            raise ValidationFailedError("Field 'dry_run' must be a boolean.")
        res = await deps.dispatcher.call_action(
            ActionCallRequest(
                actor_id=actor,
                action=body["action"],
                args=args,
                idempotency_key=body.get("idempotency_key"),
                dry_run=dry_run,
                trace_id=current_trace_id(),
            )
        )
        return JSONResponse(
            {
                "ok": True,
                "action": res.action,
                "data": dict(res.data),
                "meta": {"trace_id": res.trace_id or current_trace_id()},
            }
        )
    except SourdoughError as exc:
        return problem_response(exc, request)


async def _cleanup_sse_stream(
    pending: asyncio.Task[AdminSseEvent] | None, it: AsyncIterator[AdminSseEvent]
) -> None:
    if pending is not None:
        pending.cancel()
        try:
            await pending
        except asyncio.CancelledError, StopAsyncIteration:
            pass
        except Exception as exc:
            get_logger("sourdough.runtime.proxy.admin").warning(
                "sse_stream_pending_task_failed", error=str(exc)
            )
    aclose = getattr(it, "aclose", None)
    if callable(aclose):
        try:
            await aclose()
        except asyncio.CancelledError:
            pass
        except Exception as exc:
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


async def handle_connector_view(request: Request, deps: AdminIngressDeps) -> JSONResponse:
    try:
        name = str(request.path_params["name"])
        view_id = str(request.path_params["view_id"])
        refresh = request.query_params.get("refresh", "").lower() in {"1", "true"}
        params = {k: v for k, v in request.query_params.items() if k != "refresh"}
        data = await deps.admin.fetch_connector_view(name, view_id, params=params, refresh=refresh)
        return dataclass_to_json_response(data)
    except SourdoughError as exc:
        return problem_response(exc, request)


async def handle_webhook(request: Request, deps: AdminIngressDeps) -> JSONResponse:
    if deps.webhook_ingress is None:
        return problem_response(NotFoundError("Webhooks not enabled."), request)
    try:
        name = str(request.path_params["name"])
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
    except SourdoughError as exc:
        return problem_response(exc, request)


async def handle_bootstrap(request: Request, deps: AdminIngressDeps) -> JSONResponse:
    if deps.admin_ops is None:
        return problem_response(NotFoundError("Bootstrap endpoint not enabled."), request)
    try:
        body = await read_json_object(
            request, max_bytes=MAX_BOOTSTRAP_BODY_BYTES, label="Bootstrap body"
        )
        actor = extract_admin_actor(request, deps)
        return dataclass_to_json_response(await deps.admin_ops.bootstrap(body, actor_id=actor))
    except SourdoughError as exc:
        return problem_response(exc, request)


async def handle_export(request: Request, deps: AdminIngressDeps) -> JSONResponse:
    if deps.admin_ops is None:
        return problem_response(NotFoundError("Export endpoint not enabled."), request)
    try:
        return dataclass_to_json_response(await deps.admin_ops.export_bundle())
    except SourdoughError as exc:
        return problem_response(exc, request)


async def handle_pause_engage(request: Request, deps: AdminIngressDeps) -> JSONResponse:
    if deps.admin_ops is None:
        return problem_response(NotFoundError("Pause endpoint not enabled."), request)
    try:
        body = await read_json_object(request, label="Pause request body")
        if not isinstance(body.get("scope"), str):
            raise ValidationFailedError("POST /v1/admin/pause requires string 'scope'.")
        actor = extract_admin_actor(request, deps)
        res = await deps.admin_ops.engage_pause(
            body["scope"], reason=str(body.get("reason", "")), actor_id=actor
        )
        return dataclass_to_json_response(res)
    except SourdoughError as exc:
        return problem_response(exc, request)


async def handle_pause_resume(request: Request, deps: AdminIngressDeps) -> JSONResponse:
    if deps.admin_ops is None:
        return problem_response(NotFoundError("Pause endpoint not enabled."), request)
    try:
        scope = str(request.path_params["scope"])
        actor = extract_admin_actor(request, deps)
        res = await deps.admin_ops.resume_pause(scope, actor_id=actor)
        return dataclass_to_json_response(res)
    except SourdoughError as exc:
        return problem_response(exc, request)
