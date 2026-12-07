"""Admin Ingress (:8080) Connector lifecycle & write-only SecretStore route handlers."""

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


def _truthy_flag(val: str | None) -> bool:
    return (val or "").strip().lower() in {"1", "true", "yes"}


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
        body = await read_json_object(request, allow_empty=True, label="Connector sync body")
        preview = _truthy_flag(request.query_params.get("preview")) or bool(
            body.get("preview", False)
        )
        approve = _truthy_flag(request.query_params.get("approve")) or bool(
            body.get("approve", False)
        )
        return dataclass_to_json_response(
            await deps.connector_admin.sync_connector(
                name, actor_id=actor, preview=preview, approve=approve
            )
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


async def handle_put_secret(request: Request, deps: AdminIngressDeps) -> JSONResponse:
    if deps.connector_admin is None:
        return problem_response(NotFoundError("Secret admin not enabled."), request)
    try:
        key = str(request.path_params["key"])
        body = await read_json_object(request, label="Secret put body")
        val = body.get("value")
        if not isinstance(val, str) or not val:
            raise ValidationFailedError("PUT /v1/admin/secrets/{key} requires non-empty 'value'.")
        allow_ephemeral = bool(body.get("allow_ephemeral", False))
        actor = extract_admin_actor(request, deps)
        return dataclass_to_json_response(
            await deps.connector_admin.put_secret(
                key, val, allow_ephemeral=allow_ephemeral, actor_id=actor
            )
        )
    except SourdoughError as exc:
        return problem_response(exc, request)


async def handle_delete_secret(request: Request, deps: AdminIngressDeps) -> JSONResponse:
    if deps.connector_admin is None:
        return problem_response(NotFoundError("Secret admin not enabled."), request)
    try:
        key = str(request.path_params["key"])
        actor = extract_admin_actor(request, deps)
        return dataclass_to_json_response(
            await deps.connector_admin.delete_secret(key, actor_id=actor)
        )
    except SourdoughError as exc:
        return problem_response(exc, request)
