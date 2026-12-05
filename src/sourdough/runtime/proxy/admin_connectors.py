"""Admin Ingress (:8080) Connector lifecycle route handlers."""

from __future__ import annotations

from starlette.requests import Request
from starlette.responses import JSONResponse

from sourdough.foundation.errors import NotFoundError, SourdoughError, ValidationFailedError
from sourdough.runtime.proxy.admin import (
    AdminIngressDeps,
    extract_admin_actor,
    problem_response,
)
from sourdough.runtime.proxy.body import dataclass_to_json_response, read_json_object


async def handle_list_connector_catalog(request: Request, deps: AdminIngressDeps) -> JSONResponse:
    if deps.connector_admin is None:
        return problem_response(NotFoundError("Connector admin not enabled."), request)
    try:
        return dataclass_to_json_response(await deps.connector_admin.list_connector_catalog())
    except SourdoughError as exc:
        return problem_response(exc, request)


async def handle_list_connectors(request: Request, deps: AdminIngressDeps) -> JSONResponse:
    if deps.connector_admin is None:
        return problem_response(NotFoundError("Connector admin not enabled."), request)
    try:
        return dataclass_to_json_response(await deps.connector_admin.list_connectors())
    except SourdoughError as exc:
        return problem_response(exc, request)


async def handle_register_connector(request: Request, deps: AdminIngressDeps) -> JSONResponse:
    if deps.connector_admin is None:
        return problem_response(NotFoundError("Connector admin not enabled."), request)
    try:
        body = await read_json_object(request, label="Connector registration body")
        actor = extract_admin_actor(request, deps)
        res = await deps.connector_admin.register_connector(body, actor_id=actor)
        return dataclass_to_json_response(res, status_code=201)
    except SourdoughError as exc:
        return problem_response(exc, request)


async def handle_sync_connector(request: Request, deps: AdminIngressDeps) -> JSONResponse:
    if deps.connector_admin is None:
        return problem_response(NotFoundError("Connector admin not enabled."), request)
    try:
        name = str(request.path_params["name"])
        actor = extract_admin_actor(request, deps)
        return dataclass_to_json_response(
            await deps.connector_admin.sync_connector(name, actor_id=actor)
        )
    except SourdoughError as exc:
        return problem_response(exc, request)


async def handle_test_connector(request: Request, deps: AdminIngressDeps) -> JSONResponse:
    if deps.connector_admin is None:
        return problem_response(NotFoundError("Connector admin not enabled."), request)
    try:
        name = str(request.path_params["name"])
        return dataclass_to_json_response(await deps.connector_admin.test_connector(name))
    except SourdoughError as exc:
        return problem_response(exc, request)


async def handle_delete_connector(request: Request, deps: AdminIngressDeps) -> JSONResponse:
    if deps.connector_admin is None:
        return problem_response(NotFoundError("Connector admin not enabled."), request)
    try:
        name = str(request.path_params["name"])
        return dataclass_to_json_response(await deps.connector_admin.delete_connector(name))
    except SourdoughError as exc:
        return problem_response(exc, request)


async def handle_reconcile_connector(request: Request, deps: AdminIngressDeps) -> JSONResponse:
    if deps.connector_admin is None:
        return problem_response(NotFoundError("Connector admin not enabled."), request)
    try:
        body = await read_json_object(request, label="Connector reconcile body")
        if not isinstance(body.get("idempotency_key"), str):
            raise ValidationFailedError(
                "Reconcile requires JSON object with string 'idempotency_key'."
            )
        name = str(request.path_params["name"])
        actor = extract_admin_actor(request, deps)
        res = await deps.connector_admin.reconcile_connector(
            name, idempotency_key=body["idempotency_key"], actor_id=actor
        )
        return dataclass_to_json_response(res)
    except SourdoughError as exc:
        return problem_response(exc, request)
