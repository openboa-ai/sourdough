"""Admin Ingress (:8080) HTTP route handlers with RFC 9457 Problem Details & SSE."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse, StreamingResponse

from sourdough.foundation.contracts.proxy import (
    ActionCallRequest,
    ActionDispatcher,
    AdminHandler,
    WebhookIngress,
)
from sourdough.foundation.contracts.types import Clock, SystemClock
from sourdough.foundation.errors import SourdoughError, ValidationFailedError
from sourdough.foundation.telemetry import current_trace_id


@dataclass(frozen=True, slots=True)
class AdminIngressDeps:
    """Dependencies injected into the :8080 admin_ingress Starlette application."""

    admin: AdminHandler
    dispatcher: ActionDispatcher
    webhook_ingress: WebhookIngress | None = None
    clock: Clock = field(default_factory=SystemClock)


def problem_response(exc: SourdoughError, request: Request) -> JSONResponse:
    """Serialize any SourdoughError to RFC 9457 application/problem+json."""
    return JSONResponse(
        exc.to_problem_details(instance=str(request.url.path), trace_id=current_trace_id()),
        status_code=exc.status_code,
        media_type="application/problem+json",
    )


async def handle_healthz(request: Request, deps: AdminIngressDeps) -> JSONResponse:
    del request
    return JSONResponse(dict(await deps.admin.health()))


async def handle_status(request: Request, deps: AdminIngressDeps) -> JSONResponse:
    try:
        return JSONResponse(dict(await deps.admin.status()))
    except SourdoughError as exc:
        return problem_response(exc, request)


async def handle_get_config(request: Request, deps: AdminIngressDeps) -> JSONResponse:
    try:
        return JSONResponse(dict(await deps.admin.get_config()))
    except SourdoughError as exc:
        return problem_response(exc, request)


async def handle_patch_config(request: Request, deps: AdminIngressDeps) -> JSONResponse:
    try:
        body: Any = json.loads((await request.body()).decode("utf-8"))
        if not isinstance(body, dict) or not isinstance(body.get("base_hash"), str):
            raise ValidationFailedError("PATCH /v1/admin/config requires patch and base_hash.")
        patch = body.get("patch")
        if not isinstance(patch, dict):
            raise ValidationFailedError("'patch' must be a JSON object.")
        replace_paths = body.get("replace_paths") or []
        actor = request.headers.get("x-sourdough-actor", "board:owner")
        snap = await deps.admin.patch_config(
            patch,
            base_hash=body["base_hash"],
            replace_paths=replace_paths,
            actor_id=actor,
        )
        return JSONResponse(dict(snap))
    except UnicodeDecodeError, json.JSONDecodeError:
        return problem_response(ValidationFailedError("Invalid JSON body."), request)
    except SourdoughError as exc:
        return problem_response(exc, request)


async def handle_admin_action_call(request: Request, deps: AdminIngressDeps) -> JSONResponse:
    try:
        body: Any = json.loads((await request.body()).decode("utf-8"))
        if not isinstance(body, dict) or not isinstance(body.get("action"), str):
            raise ValidationFailedError("Requires JSON object with 'action'.")
        actor = request.headers.get("x-sourdough-actor", "board:owner")
        res = await deps.dispatcher.call_action(
            ActionCallRequest(
                actor_id=actor,
                action=body["action"],
                args=body.get("args") or {},
                idempotency_key=body.get("idempotency_key"),
                dry_run=bool(body.get("dry_run", False)),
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
    except UnicodeDecodeError, json.JSONDecodeError:
        return problem_response(ValidationFailedError("Invalid JSON body."), request)
    except SourdoughError as exc:
        return problem_response(exc, request)


async def handle_sse_stream(request: Request, deps: AdminIngressDeps) -> StreamingResponse:
    last_id = request.headers.get("last-event-id")

    async def _gen() -> AsyncIterator[str]:
        yield ": heartbeat\n\n"
        async for ev in deps.admin.stream_events(last_event_id=last_id):
            payload = json.dumps(dict(ev.data), ensure_ascii=False)
            yield f"id: {ev.event_id}\nevent: {ev.event_type}\ndata: {payload}\n\n"

    return StreamingResponse(_gen(), media_type="text/event-stream")


async def handle_connector_view(request: Request, deps: AdminIngressDeps) -> JSONResponse:
    try:
        name = str(request.path_params["name"])
        view_id = str(request.path_params["view_id"])
        refresh = request.query_params.get("refresh", "").lower() in {"1", "true"}
        params = {k: v for k, v in request.query_params.items() if k != "refresh"}
        data = await deps.admin.fetch_connector_view(name, view_id, params=params, refresh=refresh)
        return JSONResponse(dict(data))
    except SourdoughError as exc:
        return problem_response(exc, request)


async def handle_webhook(request: Request, deps: AdminIngressDeps) -> JSONResponse:
    if deps.webhook_ingress is None:
        return JSONResponse({"detail": "Webhooks not enabled."}, status_code=404)
    try:
        name = str(request.path_params["name"])
        res = await deps.webhook_ingress.handle_webhook(
            name,
            headers=dict(request.headers),
            raw_body=await request.body(),
            received_at_ns=deps.clock.now_ns(),
        )
        return JSONResponse(
            {"accepted": res.accepted_events, "deduplicated": res.deduplicated_events},
            status_code=202,
        )
    except SourdoughError as exc:
        return problem_response(exc, request)
