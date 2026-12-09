"""Admin Ingress (:8080) FastAPI router for repo audit, rollback, shifts & operator steer."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Query, Request

from sourdough.foundation.contracts.proxy import AdminAuditHandler, AdminProductionHandler
from sourdough.foundation.errors import NotFoundError
from sourdough.runtime.proxy.admin import AdminIngressDeps, dto_to_dict, extract_admin_actor
from sourdough.runtime.proxy.admin_schemas import Limit20Query, Limit30Query
from sourdough.runtime.proxy.admin_schemas_operations import (
    AgentSteerRequest,
    AgentSteerResponse,
    RepoBranchesResponse,
    RepoDiffResponse,
    RepoFileContentResponse,
    RepoFilesResponse,
    RepoFileWriteRequest,
    RepoFileWriteResponse,
    RepoLogResponse,
    RepoRollbackRequest,
    RepoRollbackResponse,
    ShiftListResponse,
    ShiftTranscriptResponse,
)


def _require_audit(deps: AdminIngressDeps, label: str) -> AdminAuditHandler:
    if deps.admin_audit is None:
        raise NotFoundError(f"{label} endpoint not enabled.")
    return deps.admin_audit


def _require_prod(deps: AdminIngressDeps, label: str) -> AdminProductionHandler:
    if deps.admin_prod is None:
        raise NotFoundError(f"{label} endpoint not enabled.")
    return deps.admin_prod


def _register_repo_routes(router: APIRouter, deps: AdminIngressDeps) -> None:
    @router.get(
        "/v1/admin/repos/files",
        operation_id="list_repo_files",
        tags=["repo"],
        response_model=RepoFilesResponse,
    )
    async def list_repo_files(
        ref: str = Query(default="main"),
        prefix: str = Query(default=""),
    ) -> dict[str, Any]:
        audit = _require_audit(deps, "Repo audit")
        return dto_to_dict(await audit.list_repo_files(ref=ref, prefix=prefix))

    @router.get(
        "/v1/admin/repos/file",
        operation_id="read_repo_file",
        tags=["repo"],
        response_model=RepoFileContentResponse,
    )
    async def read_repo_file(
        path: str = Query(default=""),
        ref: str = Query(default="main"),
    ) -> dict[str, Any]:
        audit = _require_audit(deps, "Repo audit")
        return dto_to_dict(await audit.read_repo_file(path, ref=ref))

    @router.put(
        "/v1/admin/repos/file",
        operation_id="write_repo_file",
        tags=["repo"],
        response_model=RepoFileWriteResponse,
    )
    async def write_repo_file(request: Request, body: RepoFileWriteRequest) -> dict[str, Any]:
        audit = _require_audit(deps, "Repo write")
        actor = extract_admin_actor(request, deps)
        return dto_to_dict(
            await audit.write_repo_file(
                body.path,
                body.content,
                expected_blob_sha=body.expected_blob_sha,
                message=body.message,
                actor_id=actor,
            )
        )

    @router.get(
        "/v1/admin/repos/log",
        operation_id="list_repo_log",
        tags=["repo"],
        response_model=RepoLogResponse,
    )
    async def list_repo_log(
        ref: str = Query(default="main"),
        path: str = Query(default=""),
        limit: Annotated[Limit20Query, Query()] = 20,
    ) -> dict[str, Any]:
        audit = _require_audit(deps, "Repo audit")
        return dto_to_dict(await audit.list_repo_log(ref=ref, path=path, limit=limit))

    @router.get(
        "/v1/admin/repos/diff",
        operation_id="diff_repo",
        tags=["repo"],
        response_model=RepoDiffResponse,
    )
    async def diff_repo(
        base: str = Query(default=""),
        head: str = Query(default=""),
        path: str = Query(default=""),
    ) -> dict[str, Any]:
        audit = _require_audit(deps, "Repo audit")
        return dto_to_dict(await audit.diff_repo(base, head, path=path))

    @router.get(
        "/v1/admin/repos/branches",
        operation_id="list_repo_branches",
        tags=["repo"],
        response_model=RepoBranchesResponse,
    )
    async def list_repo_branches(prefix: str = Query(default="")) -> dict[str, Any]:
        prod = _require_prod(deps, "Repo branches")
        return dto_to_dict(await prod.list_repo_branches(prefix=prefix))

    @router.post(
        "/v1/admin/repos/agents/{agent_id}/rollback",
        operation_id="rollback_agent_repo",
        tags=["repo"],
        response_model=RepoRollbackResponse,
    )
    async def rollback_agent_repo(
        agent_id: str, request: Request, body: RepoRollbackRequest
    ) -> dict[str, Any]:
        audit = _require_audit(deps, "Repo rollback")
        actor = extract_admin_actor(request, deps)
        return dto_to_dict(
            await audit.rollback_agent_repo(
                agent_id, target_sha=body.target_sha, reason=body.reason or "", actor_id=actor
            )
        )


def _register_shift_and_steer_routes(router: APIRouter, deps: AdminIngressDeps) -> None:
    @router.get(
        "/v1/admin/shifts",
        operation_id="list_shifts",
        tags=["operations"],
        response_model=ShiftListResponse,
    )
    async def list_shifts(
        agent_id: str | None = Query(default=None),
        status: str | None = Query(default=None),
        cursor: str | None = Query(default=None),
        limit: Annotated[Limit30Query, Query()] = 30,
    ) -> dict[str, Any]:
        audit = _require_audit(deps, "Shifts")
        return dto_to_dict(
            await audit.list_shifts(
                agent_id=agent_id or None,
                status=status or None,
                cursor=cursor or None,
                limit=limit,
            )
        )

    @router.get(
        "/v1/admin/shifts/{shift_id}/transcript",
        operation_id="get_shift_transcript",
        tags=["operations"],
        response_model=ShiftTranscriptResponse,
    )
    async def get_shift_transcript(shift_id: str) -> dict[str, Any]:
        audit = _require_audit(deps, "Shift transcript")
        return dto_to_dict(await audit.get_shift_transcript(shift_id))

    @router.post(
        "/v1/admin/agents/{agent_id}/steer",
        operation_id="steer_agent",
        tags=["operations"],
        response_model=AgentSteerResponse,
    )
    async def steer_agent(
        agent_id: str, request: Request, body: AgentSteerRequest
    ) -> dict[str, Any]:
        audit = _require_audit(deps, "Agent steer")
        actor = extract_admin_actor(request, deps)
        return dto_to_dict(
            await audit.steer_agent(agent_id, mode=body.mode, message=body.message, actor_id=actor)
        )


def build_audit_admin_router(deps: AdminIngressDeps) -> APIRouter:
    """Build FastAPI router for :8080 repo audit, rollback, shift transcripts & steer."""
    router = APIRouter()
    _register_repo_routes(router, deps)
    _register_shift_and_steer_routes(router, deps)
    return router
