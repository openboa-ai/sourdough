"""Admin Ingress (:8080) FastAPI router for connectors, OAuth 2.1 & write-only secrets."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request

from sourdough.foundation.contracts.proxy import AdminProductionHandler, ConnectorAdminHandler
from sourdough.foundation.errors import NotFoundError
from sourdough.runtime.proxy.admin import AdminIngressDeps, dto_to_dict, extract_admin_actor
from sourdough.runtime.proxy.admin_schemas import BoolFlagQuery
from sourdough.runtime.proxy.admin_schemas_connectors import (
    ConnectorCatalogResponse,
    ConnectorDeleteResponse,
    ConnectorListResponse,
    ConnectorPatchRequest,
    ConnectorPatchResponse,
    ConnectorReconcileRequest,
    ConnectorReconcileResponse,
    ConnectorRegistrationResponse,
    ConnectorSyncRequest,
    ConnectorSyncResponse,
    ConnectorTestResponse,
    OAuthCallbackRequest,
    OAuthCallbackResponse,
    OAuthStartRequest,
    OAuthStartResponse,
    RegisterConnectorRequest,
    SecretDeleteResponse,
    SecretPutRequest,
    SecretPutResponse,
)


@dataclass(frozen=True, slots=True)
class _OAuthCallbackQuery:
    code: str
    state: str
    redirect_uri: str | None


def _oauth_callback_query(
    code: str = Query(default=""),
    state: str = Query(default=""),
    redirect_uri: str | None = Query(default=None),
) -> _OAuthCallbackQuery:
    return _OAuthCallbackQuery(code=code, state=state, redirect_uri=redirect_uri)


def _require_connector_admin(
    deps: AdminIngressDeps, label: str = "Connector admin"
) -> ConnectorAdminHandler:
    if deps.connector_admin is None:
        raise NotFoundError(f"{label} not enabled.")
    return deps.connector_admin


def _require_admin_prod(deps: AdminIngressDeps, label: str) -> AdminProductionHandler:
    if deps.admin_prod is None:
        raise NotFoundError(f"{label} not enabled.")
    return deps.admin_prod


def _register_catalog_and_oauth_static_routes(router: APIRouter, deps: AdminIngressDeps) -> None:
    @router.get(
        "/v1/admin/connectors/catalog",
        operation_id="list_connector_catalog",
        tags=["connectors"],
        response_model=ConnectorCatalogResponse,
    )
    async def list_connector_catalog() -> dict[str, Any]:
        conn = _require_connector_admin(deps)
        return dto_to_dict(await conn.list_connector_catalog())

    @router.get(
        "/v1/admin/connectors/oauth/callback",
        operation_id="callback_connector_oauth_get",
        tags=["connectors"],
        response_model=OAuthCallbackResponse,
    )
    async def callback_connector_oauth_get(
        request: Request,
        code: str = Query(default=""),
        state: str = Query(default=""),
        redirect_uri: str | None = Query(default=None),
    ) -> dict[str, Any]:
        prod = _require_admin_prod(deps, "Connector OAuth callback")
        actor = extract_admin_actor(request, deps)
        return dto_to_dict(
            await prod.callback_connector_oauth(
                None, code=code, state=state, redirect_uri=redirect_uri or None, actor_id=actor
            )
        )

    @router.post(
        "/v1/admin/connectors/oauth/callback",
        operation_id="callback_connector_oauth_post",
        tags=["connectors"],
        response_model=OAuthCallbackResponse,
    )
    async def callback_connector_oauth_post(
        request: Request,
        code: str = Query(default=""),
        state: str = Query(default=""),
        redirect_uri: str | None = Query(default=None),
        body: OAuthCallbackRequest | None = None,
    ) -> dict[str, Any]:
        prod = _require_admin_prod(deps, "Connector OAuth callback")
        eff_code = code or (body.code if body is not None else "")
        eff_state = state or (body.state if body is not None else "")
        eff_redir = (redirect_uri or None) or (body.redirect_uri if body is not None else None)
        actor = extract_admin_actor(request, deps)
        return dto_to_dict(
            await prod.callback_connector_oauth(
                None, code=eff_code, state=eff_state, redirect_uri=eff_redir, actor_id=actor
            )
        )


def _register_connector_lifecycle_routes(router: APIRouter, deps: AdminIngressDeps) -> None:
    @router.get(
        "/v1/admin/connectors",
        operation_id="list_connectors",
        tags=["connectors"],
        response_model=ConnectorListResponse,
    )
    async def list_connectors() -> dict[str, Any]:
        conn = _require_connector_admin(deps)
        return dto_to_dict(await conn.list_connectors())

    @router.post(
        "/v1/admin/connectors",
        operation_id="register_connector",
        tags=["connectors"],
        status_code=201,
        response_model=ConnectorRegistrationResponse,
    )
    async def register_connector(
        request: Request, body: RegisterConnectorRequest
    ) -> dict[str, Any]:
        conn = _require_connector_admin(deps)
        actor = extract_admin_actor(request, deps)
        payload = body.model_dump(exclude_unset=True)
        if payload.get("auto_sync") is None:
            payload.pop("auto_sync", None)
        return dto_to_dict(await conn.register_connector(payload, actor_id=actor))

    @router.post(
        "/v1/admin/connectors/{name}/sync",
        operation_id="sync_connector",
        tags=["connectors"],
        response_model=ConnectorSyncResponse,
    )
    async def sync_connector(
        name: str,
        request: Request,
        *,
        preview: Annotated[BoolFlagQuery, Query()] = False,
        approve: Annotated[BoolFlagQuery, Query()] = False,
        body: ConnectorSyncRequest | None = None,
    ) -> dict[str, Any]:
        conn = _require_connector_admin(deps)
        actor = extract_admin_actor(request, deps)
        eff_preview = preview or bool(body.preview if body is not None else False)
        eff_approve = approve or bool(body.approve if body is not None else False)
        expected_pins = body.expected_pins if body is not None else None
        return dto_to_dict(
            await conn.sync_connector(
                name,
                actor_id=actor,
                preview=eff_preview,
                approve=eff_approve,
                expected_pins=expected_pins,
            )
        )

    @router.post(
        "/v1/admin/connectors/{name}/test",
        operation_id="test_connector",
        tags=["connectors"],
        response_model=ConnectorTestResponse,
    )
    async def test_connector(name: str) -> dict[str, Any]:
        conn = _require_connector_admin(deps)
        return dto_to_dict(await conn.test_connector(name))

    @router.post(
        "/v1/admin/connectors/{name}/reconcile",
        operation_id="reconcile_connector",
        tags=["connectors"],
        response_model=ConnectorReconcileResponse,
    )
    async def reconcile_connector(
        name: str, request: Request, body: ConnectorReconcileRequest
    ) -> dict[str, Any]:
        conn = _require_connector_admin(deps)
        actor = extract_admin_actor(request, deps)
        return dto_to_dict(
            await conn.reconcile_connector(
                name, idempotency_key=body.idempotency_key, actor_id=actor
            )
        )


def _register_connector_oauth_and_secret_routes(router: APIRouter, deps: AdminIngressDeps) -> None:
    @router.post(
        "/v1/admin/connectors/{name}/oauth/start",
        operation_id="start_connector_oauth",
        tags=["connectors"],
        response_model=OAuthStartResponse,
    )
    async def start_connector_oauth(
        name: str, body: OAuthStartRequest | None = None
    ) -> dict[str, Any]:
        prod = _require_admin_prod(deps, "Connector OAuth endpoint")
        redirect_uri = body.redirect_uri if body is not None else None
        return dto_to_dict(await prod.start_connector_oauth(name, redirect_uri=redirect_uri))

    @router.get(
        "/v1/admin/connectors/{name}/oauth/callback",
        operation_id="callback_named_connector_oauth_get",
        tags=["connectors"],
        response_model=OAuthCallbackResponse,
    )
    async def callback_named_connector_oauth_get(
        name: str,
        request: Request,
        code: str = Query(default=""),
        state: str = Query(default=""),
        redirect_uri: str | None = Query(default=None),
    ) -> dict[str, Any]:
        prod = _require_admin_prod(deps, "Connector OAuth callback")
        actor = extract_admin_actor(request, deps)
        return dto_to_dict(
            await prod.callback_connector_oauth(
                name, code=code, state=state, redirect_uri=redirect_uri or None, actor_id=actor
            )
        )

    @router.post(
        "/v1/admin/connectors/{name}/oauth/callback",
        operation_id="callback_named_connector_oauth_post",
        tags=["connectors"],
        response_model=OAuthCallbackResponse,
    )
    async def callback_named_connector_oauth_post(
        name: str,
        request: Request,
        query: Annotated[_OAuthCallbackQuery, Depends(_oauth_callback_query)],
        body: OAuthCallbackRequest | None = None,
    ) -> dict[str, Any]:
        prod = _require_admin_prod(deps, "Connector OAuth callback")
        eff_code = query.code or (body.code if body is not None else "")
        eff_state = query.state or (body.state if body is not None else "")
        eff_redir = (query.redirect_uri or None) or (
            body.redirect_uri if body is not None else None
        )
        actor = extract_admin_actor(request, deps)
        return dto_to_dict(
            await prod.callback_connector_oauth(
                name, code=eff_code, state=eff_state, redirect_uri=eff_redir, actor_id=actor
            )
        )

    @router.patch(
        "/v1/admin/connectors/{name}",
        operation_id="patch_connector",
        tags=["connectors"],
        response_model=ConnectorPatchResponse,
    )
    async def patch_connector(
        name: str, request: Request, body: ConnectorPatchRequest
    ) -> dict[str, Any]:
        prod = _require_admin_prod(deps, "Connector patch endpoint")
        actor = extract_admin_actor(request, deps)
        payload = body.model_dump(exclude_unset=True)
        return dto_to_dict(await prod.patch_connector(name, payload, actor_id=actor))

    @router.delete(
        "/v1/admin/connectors/{name}",
        operation_id="delete_connector",
        tags=["connectors"],
        response_model=ConnectorDeleteResponse,
    )
    async def delete_connector(name: str) -> dict[str, Any]:
        conn = _require_connector_admin(deps)
        return dto_to_dict(await conn.delete_connector(name))

    @router.put(
        "/v1/admin/secrets/{key}",
        operation_id="put_secret",
        tags=["secrets"],
        response_model=SecretPutResponse,
    )
    async def put_secret(key: str, request: Request, body: SecretPutRequest) -> dict[str, Any]:
        conn = _require_connector_admin(deps, "Secret admin")
        actor = extract_admin_actor(request, deps)
        return dto_to_dict(
            await conn.put_secret(
                key, body.value, allow_ephemeral=bool(body.allow_ephemeral), actor_id=actor
            )
        )

    @router.delete(
        "/v1/admin/secrets/{key}",
        operation_id="delete_secret",
        tags=["secrets"],
        response_model=SecretDeleteResponse,
    )
    async def delete_secret(key: str, request: Request) -> dict[str, Any]:
        conn = _require_connector_admin(deps, "Secret admin")
        actor = extract_admin_actor(request, deps)
        return dto_to_dict(await conn.delete_secret(key, actor_id=actor))


def build_connectors_admin_router(deps: AdminIngressDeps) -> APIRouter:
    """Build FastAPI router for :8080 connectors, OAuth 2.1 callbacks & write-only secrets."""
    router = APIRouter()
    _register_catalog_and_oauth_static_routes(router, deps)
    _register_connector_lifecycle_routes(router, deps)
    _register_connector_oauth_and_secret_routes(router, deps)
    return router
