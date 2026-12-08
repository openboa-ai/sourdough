"""Admin Ingress (:8080) repo audit, rollback, shift transcript & operator steer routes."""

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


def _parse_int_query(request: Request, name: str, default: int) -> int:
    raw = request.query_params.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw.strip())
    except ValueError as exc:
        raise ValidationFailedError(f"Query parameter '{name}' must be an integer.") from exc


async def handle_repo_files(request: Request, deps: AdminIngressDeps) -> JSONResponse:
    if deps.admin_audit is None:
        return problem_response(NotFoundError("Repo audit endpoint not enabled."), request)
    try:
        ref = request.query_params.get("ref", "main")
        prefix = request.query_params.get("prefix", "")
        return dataclass_to_json_response(
            await deps.admin_audit.list_repo_files(ref=ref, prefix=prefix)
        )
    except SourdoughError as exc:
        return problem_response(exc, request)


async def handle_repo_file(request: Request, deps: AdminIngressDeps) -> JSONResponse:
    if deps.admin_audit is None:
        return problem_response(NotFoundError("Repo audit endpoint not enabled."), request)
    try:
        path = request.query_params.get("path", "")
        ref = request.query_params.get("ref", "main")
        return dataclass_to_json_response(await deps.admin_audit.read_repo_file(path, ref=ref))
    except SourdoughError as exc:
        return problem_response(exc, request)


async def handle_repo_file_write(request: Request, deps: AdminIngressDeps) -> JSONResponse:
    if deps.admin_audit is None:
        return problem_response(NotFoundError("Repo write endpoint not enabled."), request)
    try:
        body = await read_json_object(request, label="Repo file write body")
        path = body.get("path")
        content = body.get("content")
        if not isinstance(path, str) or not path.strip():
            raise ValidationFailedError("Repo write requires non-empty string 'path'.")
        if not isinstance(content, str):
            raise ValidationFailedError("Repo write requires string 'content'.")
        exp_sha = body.get("expected_blob_sha")
        if exp_sha is not None and not isinstance(exp_sha, str):
            raise ValidationFailedError("Field 'expected_blob_sha' must be a string or null.")
        msg = body.get("message", "")
        if not isinstance(msg, str):
            raise ValidationFailedError("Field 'message' must be a string.")
        actor = extract_admin_actor(request, deps)
        res = await deps.admin_audit.write_repo_file(
            path, content, expected_blob_sha=exp_sha, message=msg, actor_id=actor
        )
        return dataclass_to_json_response(res)
    except SourdoughError as exc:
        return problem_response(exc, request)


async def handle_repo_log(request: Request, deps: AdminIngressDeps) -> JSONResponse:
    if deps.admin_audit is None:
        return problem_response(NotFoundError("Repo audit endpoint not enabled."), request)
    try:
        ref = request.query_params.get("ref", "main")
        path = request.query_params.get("path", "")
        limit = _parse_int_query(request, "limit", 20)
        return dataclass_to_json_response(
            await deps.admin_audit.list_repo_log(ref=ref, path=path, limit=limit)
        )
    except SourdoughError as exc:
        return problem_response(exc, request)


async def handle_repo_diff(request: Request, deps: AdminIngressDeps) -> JSONResponse:
    if deps.admin_audit is None:
        return problem_response(NotFoundError("Repo audit endpoint not enabled."), request)
    try:
        base = request.query_params.get("base", "")
        head = request.query_params.get("head", "")
        path = request.query_params.get("path", "")
        return dataclass_to_json_response(await deps.admin_audit.diff_repo(base, head, path=path))
    except SourdoughError as exc:
        return problem_response(exc, request)


async def handle_repo_agent_rollback(request: Request, deps: AdminIngressDeps) -> JSONResponse:
    if deps.admin_audit is None:
        return problem_response(NotFoundError("Repo rollback endpoint not enabled."), request)
    try:
        body = await read_json_object(request, label="Rollback body")
        if not isinstance(body.get("target_sha"), str):
            raise ValidationFailedError("Rollback requires JSON object with string 'target_sha'.")
        agent_id = str(request.path_params["agent_id"])
        actor = extract_admin_actor(request, deps)
        res = await deps.admin_audit.rollback_agent_repo(
            agent_id,
            target_sha=body["target_sha"],
            reason=str(body.get("reason", "")),
            actor_id=actor,
        )
        return dataclass_to_json_response(res)
    except SourdoughError as exc:
        return problem_response(exc, request)


async def handle_list_shifts(request: Request, deps: AdminIngressDeps) -> JSONResponse:
    if deps.admin_audit is None:
        return problem_response(NotFoundError("Shifts endpoint not enabled."), request)
    try:
        agent_id = request.query_params.get("agent_id") or None
        status = request.query_params.get("status") or None
        cursor = request.query_params.get("cursor") or None
        limit = _parse_int_query(request, "limit", 30)
        return dataclass_to_json_response(
            await deps.admin_audit.list_shifts(
                agent_id=agent_id, status=status, cursor=cursor, limit=limit
            )
        )
    except SourdoughError as exc:
        return problem_response(exc, request)


async def handle_shift_transcript(request: Request, deps: AdminIngressDeps) -> JSONResponse:
    if deps.admin_audit is None:
        return problem_response(NotFoundError("Shift transcript endpoint not enabled."), request)
    try:
        shift_id = str(request.path_params["shift_id"])
        return dataclass_to_json_response(await deps.admin_audit.get_shift_transcript(shift_id))
    except SourdoughError as exc:
        return problem_response(exc, request)


async def handle_agent_steer(request: Request, deps: AdminIngressDeps) -> JSONResponse:
    if deps.admin_audit is None:
        return problem_response(NotFoundError("Agent steer endpoint not enabled."), request)
    try:
        body = await read_json_object(request, label="Steer body")
        if not isinstance(body.get("mode"), str) or not isinstance(body.get("message"), str):
            raise ValidationFailedError(
                "Steer requires JSON object with string 'mode' and 'message'."
            )
        agent_id = str(request.path_params["agent_id"])
        actor = extract_admin_actor(request, deps)
        res = await deps.admin_audit.steer_agent(
            agent_id,
            mode=body["mode"],
            message=body["message"],
            actor_id=actor,
        )
        return dataclass_to_json_response(res)
    except SourdoughError as exc:
        return problem_response(exc, request)
