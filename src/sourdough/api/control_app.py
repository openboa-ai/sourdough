"""Loopback-only Control Plane FastAPI app (`/healthz`, `/api/v1/*`, `sse-starlette` events)."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sse_starlette import EventSourceResponse, ServerSentEvent

from sourdough.api.auth import validate_loopback_host_and_origin, verify_host_bearer
from sourdough.api.routes_ops import build_ops_router, to_json_dict
from sourdough.api.schemas import (
    AttachWorkspaceRequest,
    CreateAgentRequest,
    CreateTriggerRequest,
    InitCompanyRequest,
    PauseCompanyRequest,
    UpdateAgentRequest,
    UpdatePolicyRequest,
    UpdateTriggerRequest,
    UpdateWorkspaceRequest,
    WriteProtectedFileRequest,
)
from sourdough.company.briefing import get_briefing
from sourdough.company.company import (
    create_agent,
    get_company,
    init_company,
    list_agents,
    pause_company,
    resume_company,
    update_agent,
    update_company_policy,
)
from sourdough.company.triggers import create_trigger, list_triggers, update_trigger
from sourdough.company.workspaces import (
    attach_git_workspace,
    list_workspaces,
    read_workspace_file,
    update_workspace,
    write_protected_file,
)
from sourdough.domain.errors import SourdoughError

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

    from starlette.responses import Response

    from sourdough.company.runtime import CompanyRuntime


def _parse_last_event_id(request: Request) -> int | None:
    raw = request.headers.get("last-event-id") or request.query_params.get("last_event_id")
    if raw is None or not raw.strip():
        return None
    try:
        return int(raw.strip())
    except ValueError:
        return None


def _register_stream_routes(router: APIRouter, rt: CompanyRuntime) -> None:
    @router.get("/briefing")
    def _briefing() -> dict[str, object]:
        return get_briefing(rt)

    @router.get("/events")
    async def _events(request: Request, max_events: int | None = None) -> EventSourceResponse:
        last_id = _parse_last_event_id(request)

        async def _stream() -> AsyncIterator[ServerSentEvent]:
            emitted = 0
            async for ev in rt.events.subscribe(last_event_id=last_id):
                if await request.is_disconnected():
                    break
                data = json.dumps(
                    {
                        "event_type": ev.event_type,
                        "occurred_at": ev.occurred_at,
                        "payload": ev.payload,
                    },
                    sort_keys=True,
                )
                yield ServerSentEvent(id=str(ev.event_id), event=ev.event_type, data=data)
                emitted += 1
                if max_events is not None and emitted >= max_events:
                    break

        return EventSourceResponse(_stream())


def _register_company_routes(router: APIRouter, rt: CompanyRuntime) -> None:
    @router.post("/company/init", status_code=201)
    async def _init_company(body: InitCompanyRequest) -> object:
        rec = await init_company(
            rt, name=body.name, charter_md=body.charter_md, checks_json=body.checks_json
        )
        return to_json_dict(rec)

    @router.get("/company")
    def _get_company() -> object:
        return to_json_dict(get_company(rt))

    @router.put("/company/policy")
    def _update_policy(body: UpdatePolicyRequest) -> object:
        return to_json_dict(update_company_policy(rt, body.policy))

    @router.post("/company/pause")
    async def _pause(body: PauseCompanyRequest) -> object:
        return to_json_dict(await pause_company(rt, reason=body.reason))

    @router.post("/company/resume")
    async def _resume() -> object:
        return to_json_dict(await resume_company(rt))


def _register_workspace_routes(router: APIRouter, rt: CompanyRuntime) -> None:
    @router.get("/workspaces")
    def _list_workspaces() -> dict[str, object]:
        return {"items": to_json_dict(list_workspaces(rt))}

    @router.post("/workspaces", status_code=201)
    async def _attach_workspace(body: AttachWorkspaceRequest) -> object:
        rec = await attach_git_workspace(
            rt,
            slug=body.slug,
            root_path=body.root_path,
            default_branch=body.default_branch,
            check_policy_json=body.check_policy_json,
        )
        return to_json_dict(rec)

    @router.patch("/workspaces/{workspace_id}")
    def _update_workspace(workspace_id: str, body: UpdateWorkspaceRequest) -> object:
        rec = update_workspace(
            rt,
            workspace_id,
            enabled=body.enabled,
            default_branch=body.default_branch,
            check_policy_json=body.check_policy_json,
        )
        return to_json_dict(rec)

    @router.get("/workspaces/{slug}/file")
    async def _read_file(slug: str, path: str) -> dict[str, object]:
        content = await read_workspace_file(rt, slug, path)
        return {"workspace": slug, "path": path, "content": content}

    @router.put("/workspaces/{slug}/protected-file")
    async def _write_protected(slug: str, body: WriteProtectedFileRequest) -> dict[str, object]:
        sha = await write_protected_file(
            rt, workspace_slug=slug, rel_path=body.path, content=body.content, reason=body.reason
        )
        return {"workspace": slug, "path": body.path, "commit_sha": sha}


def _register_agent_trigger_routes(router: APIRouter, rt: CompanyRuntime) -> None:
    @router.get("/agents")
    def _list_agents() -> dict[str, object]:
        return {"items": to_json_dict(list_agents(rt))}

    @router.post("/agents", status_code=201)
    def _create_agent(body: CreateAgentRequest) -> object:
        rec = create_agent(
            rt,
            slug=body.slug,
            name=body.name,
            mandate=body.mandate,
            harness=body.harness,
            model=body.model,
            harness_options=body.harness_options,
            writable_paths=body.writable_paths,
            allowed_connectors=body.allowed_connectors,
            daily_budget_micros=body.daily_budget_micros,
            max_concurrent_runs=body.max_concurrent_runs,
        )
        return to_json_dict(rec)

    @router.patch("/agents/{agent_id}")
    def _update_agent(agent_id: str, body: UpdateAgentRequest) -> object:
        rec = update_agent(
            rt,
            agent_id,
            status=body.status,
            mandate=body.mandate,
            daily_budget_micros=body.daily_budget_micros,
            max_concurrent_runs=body.max_concurrent_runs,
        )
        return to_json_dict(rec)

    @router.get("/triggers")
    def _list_triggers() -> dict[str, object]:
        return {"items": to_json_dict(list_triggers(rt))}

    @router.post("/triggers", status_code=201)
    def _create_trigger(body: CreateTriggerRequest) -> object:
        rec = create_trigger(
            rt,
            kind=body.kind,
            agent_id=body.agent_id,
            schedule_expr=body.schedule_expr,
            connector_slug=body.connector_slug,
            signal_filter=body.signal_filter,
            precheck_cmd=body.precheck_cmd,
            work_template=body.work_template,
        )
        return to_json_dict(rec)

    @router.patch("/triggers/{trigger_id}")
    def _update_trigger(trigger_id: str, body: UpdateTriggerRequest) -> object:
        return to_json_dict(update_trigger(rt, trigger_id, enabled=body.enabled))


def create_control_app(rt: CompanyRuntime, *, host_token: str) -> FastAPI:
    """Construct loopback-bound Control Plane FastAPI application."""
    app = FastAPI(title="Sourdough Control Plane", version="0.4.0")

    @app.middleware("http")
    async def _loopback_boundary_middleware(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        try:
            validate_loopback_host_and_origin(request)
        except SourdoughError as exc:
            return JSONResponse(status_code=exc.status_code, content=exc.to_envelope())
        return await call_next(request)

    @app.exception_handler(SourdoughError)
    async def _handle_sourdough_error(_request: Request, exc: SourdoughError) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content=exc.to_envelope())

    @app.exception_handler(RequestValidationError)
    async def _handle_validation_error(
        _request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        sanitized_errors = [
            {
                "loc": list(err.get("loc", ())),
                "msg": rt.scrubber.scrub_text(str(err.get("msg", ""))),
                "type": str(err.get("type", "value_error")),
            }
            for err in exc.errors()
        ]
        return JSONResponse(
            status_code=422,
            content={
                "error": {
                    "code": "validation_error",
                    "message": "Invalid request payload.",
                    "detail": {"errors": sanitized_errors},
                }
            },
        )

    @app.get("/healthz")
    def _healthz() -> dict[str, object]:
        return {"status": "ok", "version": "0.4.0"}

    def _require_auth(request: Request) -> None:
        verify_host_bearer(request, expected_token=host_token)

    api_router = APIRouter(prefix="/api/v1", dependencies=[Depends(_require_auth)])
    _register_stream_routes(api_router, rt)
    _register_company_routes(api_router, rt)
    _register_workspace_routes(api_router, rt)
    _register_agent_trigger_routes(api_router, rt)
    api_router.include_router(build_ops_router(rt))
    app.include_router(api_router)
    return app
