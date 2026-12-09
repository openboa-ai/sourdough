"""Admin Ingress (:8080) FastAPI router for Board oversight, recovery & Company App Views."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Query, Request

from sourdough.foundation.contracts.proxy import AdminProductionHandler
from sourdough.foundation.errors import NotFoundError
from sourdough.runtime.proxy.admin import AdminIngressDeps, dto_to_dict, extract_admin_actor
from sourdough.runtime.proxy.admin_schemas import (
    BoardAckRequest,
    BoardAckResponse,
    BoardDigestResponse,
    BoardOverviewResponse,
    BoolFlagQuery,
    Limit20Query,
    Limit100Query,
    OptionalIntQuery,
)
from sourdough.runtime.proxy.admin_schemas_connectors import (
    AppViewListResponse,
    AppViewRenderResponse,
)
from sourdough.runtime.proxy.admin_schemas_governance import (
    ApprovalDecideRequest,
    ApprovalDecideResponse,
    ApprovalListResponse,
    WorkValidateRequest,
    WorkValidationResponse,
)
from sourdough.runtime.proxy.admin_schemas_ops import (
    BriefingListResponse,
    InboxActionResponse,
    InboxListResponse,
    OutboxResolveRequest,
    OutboxResolveResponse,
    WorkApprovalResponse,
    WorkApproveRequest,
)


def _require_prod(deps: AdminIngressDeps, label: str) -> AdminProductionHandler:
    if deps.admin_prod is None:
        raise NotFoundError(f"{label} endpoint not enabled.")
    return deps.admin_prod


def _register_oversight_routes(router: APIRouter, deps: AdminIngressDeps) -> None:
    @router.get(
        "/v1/admin/overview",
        operation_id="get_admin_overview",
        tags=["company"],
        response_model=BoardOverviewResponse,
    )
    async def get_admin_overview() -> dict[str, Any]:
        prod = _require_prod(deps, "Overview")
        return dto_to_dict(await prod.get_overview())

    @router.get(
        "/v1/admin/digest",
        operation_id="get_admin_digest",
        tags=["company"],
        response_model=BoardDigestResponse,
    )
    async def get_admin_digest(
        since_ns: Annotated[OptionalIntQuery, Query()] = None,
    ) -> dict[str, Any]:
        prod = _require_prod(deps, "Digest")
        return dto_to_dict(await prod.get_digest(since_ns=since_ns))

    @router.post(
        "/v1/admin/board/ack",
        operation_id="ack_board_visit",
        tags=["company"],
        response_model=BoardAckResponse,
    )
    async def ack_board_visit(
        request: Request, body: BoardAckRequest | None = None
    ) -> dict[str, Any]:
        prod = _require_prod(deps, "Board ack")
        actor = extract_admin_actor(request, deps)
        ack_at_ns = body.ack_at_ns if body is not None else None
        return dto_to_dict(await prod.ack_board_visit(ack_at_ns=ack_at_ns, actor_id=actor))

    @router.get(
        "/v1/admin/briefings",
        operation_id="list_briefings",
        tags=["company"],
        response_model=BriefingListResponse,
    )
    async def list_briefings(
        cursor: str | None = Query(default=None),
        limit: Annotated[Limit20Query, Query()] = 20,
        since_ns: Annotated[OptionalIntQuery, Query()] = None,
    ) -> dict[str, Any]:
        prod = _require_prod(deps, "Briefings")
        return dto_to_dict(
            await prod.list_briefings(cursor=cursor or None, limit=limit, since_ns=since_ns)
        )


def _register_recovery_and_view_routes(router: APIRouter, deps: AdminIngressDeps) -> None:
    @router.post(
        "/v1/admin/work/{work_id}/approve",
        operation_id="approve_work",
        tags=["operations"],
        response_model=WorkApprovalResponse,
    )
    async def approve_work(
        work_id: str, request: Request, body: WorkApproveRequest
    ) -> dict[str, Any]:
        prod = _require_prod(deps, "Work approve")
        actor = extract_admin_actor(request, deps)
        return dto_to_dict(
            await prod.approve_work(
                work_id,
                expected_version=body.expected_version,
                title=body.title or "",
                actor_id=actor,
            )
        )

    @router.get(
        "/v1/admin/inbox",
        operation_id="list_inbox",
        tags=["operations"],
        response_model=InboxListResponse,
    )
    async def list_inbox(
        agent_id: str | None = Query(default=None),
        state: str | None = Query(default=None),
        limit: Annotated[Limit100Query, Query()] = 100,
    ) -> dict[str, Any]:
        prod = _require_prod(deps, "Inbox")
        return dto_to_dict(
            await prod.list_inbox(agent_id=agent_id or None, state=state or None, limit=limit)
        )

    @router.post(
        "/v1/admin/inbox/{item_id}/retry",
        operation_id="retry_inbox",
        tags=["operations"],
        response_model=InboxActionResponse,
    )
    async def retry_inbox(item_id: str, request: Request) -> dict[str, Any]:
        prod = _require_prod(deps, "Inbox retry")
        actor = extract_admin_actor(request, deps)
        return dto_to_dict(await prod.retry_inbox(item_id, actor_id=actor))

    @router.post(
        "/v1/admin/inbox/{item_id}/cancel",
        operation_id="cancel_inbox",
        tags=["operations"],
        response_model=InboxActionResponse,
    )
    async def cancel_inbox(item_id: str, request: Request) -> dict[str, Any]:
        prod = _require_prod(deps, "Inbox cancel")
        actor = extract_admin_actor(request, deps)
        return dto_to_dict(await prod.cancel_inbox(item_id, actor_id=actor))

    @router.post(
        "/v1/admin/outbox/{outbox_id}/resolve",
        operation_id="resolve_outbox",
        tags=["operations"],
        response_model=OutboxResolveResponse,
    )
    async def resolve_outbox(
        outbox_id: str, request: Request, body: OutboxResolveRequest
    ) -> dict[str, Any]:
        prod = _require_prod(deps, "Outbox resolve")
        actor = extract_admin_actor(request, deps)
        return dto_to_dict(
            await prod.resolve_outbox(
                outbox_id, outcome=body.outcome, reason=body.reason or "", actor_id=actor
            )
        )

    @router.get(
        "/v1/admin/views",
        operation_id="list_app_views",
        tags=["views"],
        response_model=AppViewListResponse,
    )
    async def list_app_views() -> dict[str, Any]:
        prod = _require_prod(deps, "App views")
        return dto_to_dict(await prod.list_app_views())

    @router.get(
        "/v1/admin/views/{view_id:path}/render",
        operation_id="render_app_view",
        tags=["views"],
        response_model=AppViewRenderResponse,
    )
    async def render_app_view(
        view_id: str,
        request: Request,
        refresh: Annotated[BoolFlagQuery, Query()] = False,
    ) -> dict[str, Any]:
        prod = _require_prod(deps, "App views render")
        actor = extract_admin_actor(request, deps)
        return dto_to_dict(await prod.render_app_view(view_id, actor_id=actor, refresh=refresh))


def _register_governance_routes(router: APIRouter, deps: AdminIngressDeps) -> None:
    @router.get(
        "/v1/admin/approvals",
        operation_id="list_approvals",
        tags=["operations"],
        response_model=ApprovalListResponse,
    )
    async def list_approvals(
        request: Request,
        status: str | None = Query(default=None),
        requester_id: str | None = Query(default=None),
        work_id: str | None = Query(default=None),
        limit: Annotated[Limit100Query, Query()] = 100,
    ) -> dict[str, Any]:
        prod = _require_prod(deps, "Approvals")
        actor = extract_admin_actor(request, deps)
        return dto_to_dict(
            await prod.list_approvals(
                status=status or None,
                requester_id=requester_id or None,
                work_id=work_id or None,
                limit=limit,
                actor_id=actor,
            )
        )

    @router.post(
        "/v1/admin/approvals/{approval_id}/decide",
        operation_id="decide_approval",
        tags=["operations"],
        response_model=ApprovalDecideResponse,
    )
    async def decide_approval(
        approval_id: str,
        request: Request,
        body: ApprovalDecideRequest,
    ) -> dict[str, Any]:
        prod = _require_prod(deps, "Approvals decide")
        actor = extract_admin_actor(request, deps)
        return dto_to_dict(
            await prod.decide_approval(
                approval_id,
                decision=body.decision,
                note=body.note,
                actor_id=actor,
            )
        )

    @router.post(
        "/v1/admin/work/{work_id}/validate",
        operation_id="validate_work",
        tags=["operations"],
        response_model=WorkValidationResponse,
    )
    async def validate_work(
        work_id: str,
        request: Request,
        body: WorkValidateRequest | None = None,
    ) -> dict[str, Any]:
        prod = _require_prod(deps, "Work validate")
        actor = extract_admin_actor(request, deps)
        dry_run = body.dry_run if body is not None else False
        return dto_to_dict(await prod.validate_work(work_id, dry_run=dry_run, actor_id=actor))


def build_production_admin_router(deps: AdminIngressDeps) -> APIRouter:
    """Build FastAPI router for :8080 oversight, work approval, inbox/outbox & App Views."""
    router = APIRouter()
    _register_oversight_routes(router, deps)
    _register_recovery_and_view_routes(router, deps)
    _register_governance_routes(router, deps)
    return router
