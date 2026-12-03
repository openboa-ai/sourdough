"""Admin Ingress (:8080) Connector lifecycle route handlers."""

from __future__ import annotations

import json
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse

from sourdough.foundation.errors import SourdoughError, ValidationFailedError
from sourdough.runtime.proxy.admin import AdminIngressDeps, problem_response


async def handle_list_connector_catalog(request: Request, deps: AdminIngressDeps) -> JSONResponse:
    if deps.connector_admin is None:
        return JSONResponse({"detail": "Connector admin not enabled."}, status_code=404)
    try:
        return JSONResponse(dict(await deps.connector_admin.list_connector_catalog()))
    except SourdoughError as exc:
        return problem_response(exc, request)


async def handle_list_connectors(request: Request, deps: AdminIngressDeps) -> JSONResponse:
    if deps.connector_admin is None:
        return JSONResponse({"detail": "Connector admin not enabled."}, status_code=404)
    try:
        return JSONResponse(dict(await deps.connector_admin.list_connectors()))
    except SourdoughError as exc:
        return problem_response(exc, request)


async def handle_register_connector(request: Request, deps: AdminIngressDeps) -> JSONResponse:
    if deps.connector_admin is None:
        return JSONResponse({"detail": "Connector admin not enabled."}, status_code=404)
    try:
        body: Any = json.loads((await request.body()).decode("utf-8"))
        if not isinstance(body, dict):
            raise ValidationFailedError("Connector registration requires a JSON object.")
        actor = request.headers.get("x-sourdough-actor", "board:owner")
        res = await deps.connector_admin.register_connector(body, actor_id=actor)
        return JSONResponse(dict(res), status_code=201)
    except UnicodeDecodeError, json.JSONDecodeError:
        return problem_response(ValidationFailedError("Invalid JSON body."), request)
    except SourdoughError as exc:
        return problem_response(exc, request)


async def handle_sync_connector(request: Request, deps: AdminIngressDeps) -> JSONResponse:
    if deps.connector_admin is None:
        return JSONResponse({"detail": "Connector admin not enabled."}, status_code=404)
    try:
        name = str(request.path_params["name"])
        actor = request.headers.get("x-sourdough-actor", "board:owner")
        return JSONResponse(dict(await deps.connector_admin.sync_connector(name, actor_id=actor)))
    except SourdoughError as exc:
        return problem_response(exc, request)


async def handle_test_connector(request: Request, deps: AdminIngressDeps) -> JSONResponse:
    if deps.connector_admin is None:
        return JSONResponse({"detail": "Connector admin not enabled."}, status_code=404)
    try:
        name = str(request.path_params["name"])
        return JSONResponse(dict(await deps.connector_admin.test_connector(name)))
    except SourdoughError as exc:
        return problem_response(exc, request)


async def handle_delete_connector(request: Request, deps: AdminIngressDeps) -> JSONResponse:
    if deps.connector_admin is None:
        return JSONResponse({"detail": "Connector admin not enabled."}, status_code=404)
    try:
        name = str(request.path_params["name"])
        return JSONResponse(dict(await deps.connector_admin.delete_connector(name)))
    except SourdoughError as exc:
        return problem_response(exc, request)


async def handle_reconcile_connector(request: Request, deps: AdminIngressDeps) -> JSONResponse:
    if deps.connector_admin is None:
        return JSONResponse({"detail": "Connector admin not enabled."}, status_code=404)
    try:
        body: Any = json.loads((await request.body()).decode("utf-8"))
        if not isinstance(body, dict) or not isinstance(body.get("idempotency_key"), str):
            raise ValidationFailedError(
                "Reconcile requires JSON object with string 'idempotency_key'."
            )
        name = str(request.path_params["name"])
        actor = request.headers.get("x-sourdough-actor", "board:owner")
        res = await deps.connector_admin.reconcile_connector(
            name, idempotency_key=body["idempotency_key"], actor_id=actor
        )
        return JSONResponse(dict(res))
    except UnicodeDecodeError, json.JSONDecodeError:
        return problem_response(ValidationFailedError("Invalid JSON body."), request)
    except SourdoughError as exc:
        return problem_response(exc, request)
