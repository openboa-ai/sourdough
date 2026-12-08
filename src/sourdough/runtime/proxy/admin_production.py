"""Admin Ingress (:8080) production oversight & recovery routes."""

from __future__ import annotations

from starlette.requests import Request
from starlette.responses import JSONResponse

from sourdough.foundation.errors import NotFoundError, SourdoughError, ValidationFailedError
from sourdough.runtime.proxy.admin import (
    AdminIngressDeps,
    extract_admin_actor,
    problem_response,
)
from sourdough.runtime.proxy.admin_audit import _parse_int_query
from sourdough.runtime.proxy.body import dataclass_to_json_response, read_json_object


def _parse_optional_int_query(request: Request, name: str) -> int | None:
    raw = request.query_params.get(name)
    if raw is None or not raw.strip():
        return None
    try:
        return int(raw.strip())
    except ValueError as exc:
        raise ValidationFailedError(f"Query parameter '{name}' must be an integer.") from exc


async def handle_overview(request: Request, deps: AdminIngressDeps) -> JSONResponse:
    if deps.admin_prod is None:
        return problem_response(NotFoundError("Overview endpoint not enabled."), request)
    try:
        return dataclass_to_json_response(await deps.admin_prod.get_overview())
    except SourdoughError as exc:
        return problem_response(exc, request)


async def handle_digest(request: Request, deps: AdminIngressDeps) -> JSONResponse:
    if deps.admin_prod is None:
        return problem_response(NotFoundError("Digest endpoint not enabled."), request)
    try:
        since_ns = _parse_optional_int_query(request, "since_ns")
        return dataclass_to_json_response(await deps.admin_prod.get_digest(since_ns=since_ns))
    except SourdoughError as exc:
        return problem_response(exc, request)


async def handle_board_ack(request: Request, deps: AdminIngressDeps) -> JSONResponse:
    if deps.admin_prod is None:
        return problem_response(NotFoundError("Board ack endpoint not enabled."), request)
    try:
        body = await read_json_object(request, allow_empty=True, label="Board ack body")
        ack_at_ns = body.get("ack_at_ns")
        if ack_at_ns is not None and (
            isinstance(ack_at_ns, bool) or not isinstance(ack_at_ns, int)
        ):
            raise ValidationFailedError("'ack_at_ns' must be an integer.")
        actor = extract_admin_actor(request, deps)
        return dataclass_to_json_response(
            await deps.admin_prod.ack_board_visit(ack_at_ns=ack_at_ns, actor_id=actor)
        )
    except SourdoughError as exc:
        return problem_response(exc, request)


async def handle_approve_work(request: Request, deps: AdminIngressDeps) -> JSONResponse:
    if deps.admin_prod is None:
        return problem_response(NotFoundError("Work approve endpoint not enabled."), request)
    try:
        body = await read_json_object(request, label="Work approve body")
        exp_ver = body.get("expected_version")
        if isinstance(exp_ver, bool) or not isinstance(exp_ver, int):
            raise ValidationFailedError("Approve requires integer 'expected_version'.")
        work_id = str(request.path_params["work_id"])
        actor = extract_admin_actor(request, deps)
        res = await deps.admin_prod.approve_work(
            work_id,
            expected_version=exp_ver,
            title=str(body.get("title", "")),
            actor_id=actor,
        )
        return dataclass_to_json_response(res)
    except SourdoughError as exc:
        return problem_response(exc, request)


async def handle_repo_branches(request: Request, deps: AdminIngressDeps) -> JSONResponse:
    if deps.admin_prod is None:
        return problem_response(NotFoundError("Repo branches endpoint not enabled."), request)
    try:
        prefix = request.query_params.get("prefix", "")
        return dataclass_to_json_response(await deps.admin_prod.list_repo_branches(prefix=prefix))
    except SourdoughError as exc:
        return problem_response(exc, request)


async def handle_list_briefings(request: Request, deps: AdminIngressDeps) -> JSONResponse:
    if deps.admin_prod is None:
        return problem_response(NotFoundError("Briefings endpoint not enabled."), request)
    try:
        cursor = request.query_params.get("cursor") or None
        limit = _parse_int_query(request, "limit", 20)
        since_ns = _parse_optional_int_query(request, "since_ns")
        return dataclass_to_json_response(
            await deps.admin_prod.list_briefings(cursor=cursor, limit=limit, since_ns=since_ns)
        )
    except SourdoughError as exc:
        return problem_response(exc, request)


async def handle_list_inbox(request: Request, deps: AdminIngressDeps) -> JSONResponse:
    if deps.admin_prod is None:
        return problem_response(NotFoundError("Inbox endpoint not enabled."), request)
    try:
        agent_id = request.query_params.get("agent_id") or None
        state = request.query_params.get("state") or None
        limit = _parse_int_query(request, "limit", 100)
        return dataclass_to_json_response(
            await deps.admin_prod.list_inbox(agent_id=agent_id, state=state, limit=limit)
        )
    except SourdoughError as exc:
        return problem_response(exc, request)


async def handle_retry_inbox(request: Request, deps: AdminIngressDeps) -> JSONResponse:
    if deps.admin_prod is None:
        return problem_response(NotFoundError("Inbox retry endpoint not enabled."), request)
    try:
        item_id = str(request.path_params["item_id"])
        actor = extract_admin_actor(request, deps)
        return dataclass_to_json_response(
            await deps.admin_prod.retry_inbox(item_id, actor_id=actor)
        )
    except SourdoughError as exc:
        return problem_response(exc, request)


async def handle_cancel_inbox(request: Request, deps: AdminIngressDeps) -> JSONResponse:
    if deps.admin_prod is None:
        return problem_response(NotFoundError("Inbox cancel endpoint not enabled."), request)
    try:
        item_id = str(request.path_params["item_id"])
        actor = extract_admin_actor(request, deps)
        return dataclass_to_json_response(
            await deps.admin_prod.cancel_inbox(item_id, actor_id=actor)
        )
    except SourdoughError as exc:
        return problem_response(exc, request)


async def handle_resolve_outbox(request: Request, deps: AdminIngressDeps) -> JSONResponse:
    if deps.admin_prod is None:
        return problem_response(NotFoundError("Outbox resolve endpoint not enabled."), request)
    try:
        body = await read_json_object(request, label="Outbox resolve body")
        if not isinstance(body.get("outcome"), str):
            raise ValidationFailedError("Outbox resolve requires JSON object with 'outcome'.")
        outbox_id = str(request.path_params["outbox_id"])
        actor = extract_admin_actor(request, deps)
        res = await deps.admin_prod.resolve_outbox(
            outbox_id,
            outcome=body["outcome"],
            reason=str(body.get("reason", "")),
            actor_id=actor,
        )
        return dataclass_to_json_response(res)
    except SourdoughError as exc:
        return problem_response(exc, request)


async def handle_patch_connector(request: Request, deps: AdminIngressDeps) -> JSONResponse:
    if deps.admin_prod is None:
        return problem_response(NotFoundError("Connector patch endpoint not enabled."), request)
    try:
        body = await read_json_object(request, label="Connector patch body")
        name = str(request.path_params["name"])
        actor = extract_admin_actor(request, deps)
        return dataclass_to_json_response(
            await deps.admin_prod.patch_connector(name, body, actor_id=actor)
        )
    except SourdoughError as exc:
        return problem_response(exc, request)


async def handle_start_connector_oauth(request: Request, deps: AdminIngressDeps) -> JSONResponse:
    if deps.admin_prod is None:
        return problem_response(NotFoundError("Connector OAuth endpoint not enabled."), request)
    try:
        name = str(request.path_params["name"])
        body = await read_json_object(request, allow_empty=True, label="OAuth start body")
        redirect_uri = body.get("redirect_uri")
        if redirect_uri is not None and not isinstance(redirect_uri, str):
            raise ValidationFailedError("OAuth 'redirect_uri' must be a string.")
        return dataclass_to_json_response(
            await deps.admin_prod.start_connector_oauth(name, redirect_uri=redirect_uri)
        )
    except SourdoughError as exc:
        return problem_response(exc, request)


async def handle_callback_connector_oauth(request: Request, deps: AdminIngressDeps) -> JSONResponse:
    if deps.admin_prod is None:
        return problem_response(NotFoundError("Connector OAuth callback not enabled."), request)
    try:
        raw_name = request.path_params.get("name")
        name: str | None = str(raw_name) if raw_name else None
        code = request.query_params.get("code", "")
        state = request.query_params.get("state", "")
        redirect_uri: str | None = request.query_params.get("redirect_uri") or None
        if request.method == "POST":
            body = await read_json_object(request, allow_empty=True, label="OAuth callback body")
            if not code:
                code = str(body.get("code", ""))
            if not state:
                state = str(body.get("state", ""))
            if redirect_uri is None and isinstance(body.get("redirect_uri"), str):
                redirect_uri = body["redirect_uri"]
        actor = extract_admin_actor(request, deps)
        return dataclass_to_json_response(
            await deps.admin_prod.callback_connector_oauth(
                name, code=code, state=state, redirect_uri=redirect_uri, actor_id=actor
            )
        )
    except SourdoughError as exc:
        return problem_response(exc, request)


async def handle_list_app_views(request: Request, deps: AdminIngressDeps) -> JSONResponse:
    if deps.admin_prod is None:
        return problem_response(NotFoundError("App views endpoint not enabled."), request)
    try:
        return dataclass_to_json_response(await deps.admin_prod.list_app_views())
    except SourdoughError as exc:
        return problem_response(exc, request)


async def handle_render_app_view(request: Request, deps: AdminIngressDeps) -> JSONResponse:
    if deps.admin_prod is None:
        return problem_response(NotFoundError("App views render endpoint not enabled."), request)
    try:
        view_id = str(request.path_params["view_id"])
        raw_refresh = request.query_params.get("refresh", "false").strip().lower()
        refresh = raw_refresh in {"1", "true", "yes"}
        actor = extract_admin_actor(request, deps)
        return dataclass_to_json_response(
            await deps.admin_prod.render_app_view(view_id, actor_id=actor, refresh=refresh)
        )
    except SourdoughError as exc:
        return problem_response(exc, request)
