"""L5 Company OS routes: persistent Agents, Tasks (handoff/steer/cancel/undo), and Sessions."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse

from sourdough.api.auth_deps import (
    authenticate_company_in_tx,
    get_mounted_or_404,
    get_node,
    parse_if_match_version,
    read_verified_context,
    run_idempotent_post,
    upgrade_caller_step_up,
)
from sourdough.api.schemas import (
    CreateAgentRequest,
    CreateTaskRequest,
    PagedListResponse,
    SteerTaskRequest,
    UndoTaskRequest,
    UpdateAgentRequest,
    UpdateTaskRequest,
)
from sourdough.api.serializers import (
    agent_to_dict,
    session_event_to_dict,
    session_to_dict,
    task_to_dict,
)
from sourdough.company.agents import (
    UNSET_SANDBOX_IMAGE,
    _is_agent_policy_non_widening,
    create_agent,
    get_agent,
    pause_agent,
    resume_agent,
    retire_agent,
    update_agent,
)
from sourdough.company.task_control import cancel_task_coordinated
from sourdough.company.task_handoff import handoff_task_coordinated, update_or_handoff_task
from sourdough.company.task_steer import steer_task
from sourdough.company.tasks import (
    create_task,
    get_task,
    list_tasks,
    prepare_task_creation_git_context,
    wake_parent_sessions_waiting_on_task,
)
from sourdough.foundation.clock import format_utc
from sourdough.foundation.errors import ConflictError, ValidationError
from sourdough.foundation.types import sha256_hex
from sourdough.platform.sovereignty import get_company
from sourdough.runtime.sessions import (
    get_session,
    list_session_events,
    transition_session_terminal,
)
from sourdough.security.idempotency import get_active_idempotency_key

if TYPE_CHECKING:
    from sourdough.foundation.types import MemberRole, TaskStatus

agents_tasks_router = APIRouter(prefix="/api/v1/companies/{company_id}", tags=["company-os"])

_OWNER_ONLY: frozenset[MemberRole] = frozenset({"owner"})
_OPERATOR_OR_OWNER: frozenset[MemberRole] = frozenset({"owner", "operator"})


def _opt_task_status(raw: str | None) -> TaskStatus | None:
    if raw is None:
        return None
    mapping: dict[str, TaskStatus] = {
        "open": "open",
        "running": "running",
        "waiting_human": "waiting_human",
        "blocked": "blocked",
        "done": "done",
        "cancelled": "cancelled",
    }
    if raw not in mapping:
        raise ValidationError("invalid_task_status", f"Unknown task status '{raw}'.")
    return mapping[raw]


# ---------------------------------------------------------------------------
# Agents
# ---------------------------------------------------------------------------


def _parse_keyset_cursor(cursor: str | None) -> tuple[str, str] | None:
    if cursor is None:
        return None
    ts, sep, eid = cursor.partition("|")
    if not sep or not ts or not eid:
        raise ValidationError("invalid_cursor", f"Malformed pagination cursor: {cursor!r}")
    return ts, eid


@agents_tasks_router.get("/agents", response_model=PagedListResponse)
async def get_agents_route(
    company_id: str,
    request: Request,
    *,
    include_retired: bool = Query(default=False),
    cursor: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
) -> PagedListResponse:
    """List cursor-paginated persistent company agents."""
    node = get_node(request)
    mounted = get_mounted_or_404(node, company_id)
    ctx = await read_verified_context(request)
    cur = _parse_keyset_cursor(cursor)
    with mounted.db.write_tx() as tx:
        authenticate_company_in_tx(tx, mounted=mounted, node=node, ctx=ctx)
        clauses: list[str] = []
        params: list[str] = []
        if not include_retired:
            clauses.append("status <> 'retired'")
        if cur is not None:
            clauses.append("(created_at > ? OR (created_at = ? AND agent_id > ?))")
            params.extend([cur[0], cur[0], cur[1]])
        where = f"WHERE {' AND '.join(clauses)} " if clauses else ""
        page = tx.fetch_bounded(
            f"SELECT agent_id, created_at FROM agents {where}"
            "ORDER BY created_at ASC, agent_id ASC;",
            tuple(params),
            max_rows=limit,
        )
        items = [agent_to_dict(get_agent(tx, str(r["agent_id"]))) for r in page.items]
    next_cursor = (
        f"{page.items[-1]['created_at']!s}|{page.items[-1]['agent_id']!s}"
        if (page.has_more and page.items)
        else None
    )
    return PagedListResponse(items=items, next_cursor=next_cursor, has_more=page.has_more)


@agents_tasks_router.post("/agents", status_code=201)
async def post_agent_route(
    company_id: str,
    request: Request,
    body: CreateAgentRequest,
) -> JSONResponse:
    """Create persistent Agent and default P3 learning trigger (owner step-up)."""
    node = get_node(request)
    mounted = get_mounted_or_404(node, company_id)
    ctx = await read_verified_context(request)
    with mounted.db.write_tx() as tx:
        caller = authenticate_company_in_tx(
            tx,
            mounted=mounted,
            node=node,
            ctx=ctx,
            required_roles=_OWNER_ONLY,
            require_step_up=True,
        )

        def _do() -> dict[str, object]:
            agent, trig_id = create_agent(
                tx,
                slug=body.slug,
                name=body.name,
                role_summary=body.role_summary,
                model_preference=body.model_preference,
                sandbox_image=body.sandbox_image,
                policy=body.policy,
                clock=node.clock,
                actor_id=caller.member.member_id,
                device_id=caller.device.device_id,
                trace_id=ctx.trace_id,
            )
            out = agent_to_dict(agent)
            out["learning_trigger_id"] = trig_id
            return out

        result = run_idempotent_post(
            tx, request=request, caller=caller, ctx=ctx, node=node, execute=_do
        )
    mounted.event_bus.publish("agent.created", {"agent_id": result["agent_id"]})
    return JSONResponse(status_code=201, content=result)


@agents_tasks_router.get("/agents/{agent_id}")
async def get_agent_route(company_id: str, agent_id: str, request: Request) -> JSONResponse:
    """Fetch one persistent Agent."""
    node = get_node(request)
    mounted = get_mounted_or_404(node, company_id)
    ctx = await read_verified_context(request)
    with mounted.db.write_tx() as tx:
        authenticate_company_in_tx(tx, mounted=mounted, node=node, ctx=ctx)
        agent = get_agent(tx, agent_id)
    return JSONResponse(content=agent_to_dict(agent))


@agents_tasks_router.patch("/agents/{agent_id}")
async def patch_agent_route(
    company_id: str,
    agent_id: str,
    request: Request,
    body: UpdateAgentRequest,
) -> JSONResponse:
    """Update Agent metadata or policy with optimistic version CAS."""
    node = get_node(request)
    mounted = get_mounted_or_404(node, company_id)
    ctx = await read_verified_context(request)
    expected_ver = parse_if_match_version(request, body.version)
    sandbox_supplied = "sandbox_image" in body.model_fields_set
    with mounted.db.write_tx() as tx:
        caller = authenticate_company_in_tx(
            tx, mounted=mounted, node=node, ctx=ctx, required_roles=_OWNER_ONLY
        )
        widens_policy = False
        if body.policy is not None:
            current_agent = get_agent(tx, agent_id)
            widens_policy = not _is_agent_policy_non_widening(
                get_company(tx).policy, current_agent.policy, body.policy
            )
        if sandbox_supplied or widens_policy:
            caller = upgrade_caller_step_up(tx, caller=caller, node=node, ctx=ctx)
        updated = update_agent(
            tx,
            agent_id=agent_id,
            expected_version=expected_ver,
            name=body.name,
            role_summary=body.role_summary,
            model_preference=body.model_preference,
            sandbox_image=body.sandbox_image if sandbox_supplied else UNSET_SANDBOX_IMAGE,
            policy=body.policy,
            actor_id=caller.member.member_id,
            device_id=caller.device.device_id,
            trace_id=ctx.trace_id,
            clock=node.clock,
        )
    return JSONResponse(content=agent_to_dict(updated))


@agents_tasks_router.post("/agents/{agent_id}/pause")
async def post_pause_agent(company_id: str, agent_id: str, request: Request) -> JSONResponse:
    """Pause Agent, park active sessions, and destroy active sandboxes."""
    node = get_node(request)
    mounted = get_mounted_or_404(node, company_id)
    ctx = await read_verified_context(request)
    with mounted.db.write_tx() as tx:
        caller = authenticate_company_in_tx(
            tx, mounted=mounted, node=node, ctx=ctx, required_roles=_OWNER_ONLY
        )
        paused, sandboxes = pause_agent(
            tx,
            agent_id=agent_id,
            actor_id=caller.member.member_id,
            device_id=caller.device.device_id,
            trace_id=ctx.trace_id,
            clock=node.clock,
        )
    if sandboxes:
        await node.destroy_sandboxes(company_id, sandboxes)
    return JSONResponse(content=agent_to_dict(paused))


@agents_tasks_router.post("/agents/{agent_id}/resume")
async def post_resume_agent(company_id: str, agent_id: str, request: Request) -> JSONResponse:
    """Resume paused Agent (advancing past-due cron triggers)."""
    node = get_node(request)
    mounted = get_mounted_or_404(node, company_id)
    ctx = await read_verified_context(request)
    with mounted.db.write_tx() as tx:
        caller = authenticate_company_in_tx(
            tx, mounted=mounted, node=node, ctx=ctx, required_roles=_OWNER_ONLY
        )
        resumed = resume_agent(
            tx,
            agent_id=agent_id,
            actor_id=caller.member.member_id,
            device_id=caller.device.device_id,
            trace_id=ctx.trace_id,
            clock=node.clock,
        )
    return JSONResponse(content=agent_to_dict(resumed))


@agents_tasks_router.post("/agents/{agent_id}/retire")
async def post_retire_agent(company_id: str, agent_id: str, request: Request) -> JSONResponse:
    """Retire Agent cleanly once 0 non-terminal tasks and 0 operational triggers remain."""
    node = get_node(request)
    mounted = get_mounted_or_404(node, company_id)
    ctx = await read_verified_context(request)
    with mounted.db.write_tx() as tx:
        caller = authenticate_company_in_tx(
            tx, mounted=mounted, node=node, ctx=ctx, required_roles=_OWNER_ONLY
        )
        retired = retire_agent(
            tx,
            agent_id=agent_id,
            actor_id=caller.member.member_id,
            device_id=caller.device.device_id,
            trace_id=ctx.trace_id,
            clock=node.clock,
        )
    return JSONResponse(content=agent_to_dict(retired))


# ---------------------------------------------------------------------------
# Tasks
# ---------------------------------------------------------------------------


@agents_tasks_router.get("/tasks", response_model=PagedListResponse)
async def get_tasks_route(
    company_id: str,
    request: Request,
    status: str | None = Query(default=None),
    owner_agent_id: str | None = Query(default=None),
    cursor: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
) -> PagedListResponse:
    """List cursor-paginated company tasks newest-first."""
    node = get_node(request)
    mounted = get_mounted_or_404(node, company_id)
    ctx = await read_verified_context(request)
    cur = _parse_keyset_cursor(cursor)
    with mounted.db.write_tx() as tx:
        authenticate_company_in_tx(tx, mounted=mounted, node=node, ctx=ctx)
        page = list_tasks(
            tx,
            status=_opt_task_status(status),
            owner_agent_id=owner_agent_id,
            after_cursor=cur,
            limit=limit,
        )
    next_cursor = (
        f"{page.items[-1].created_at}|{page.items[-1].task_id}"
        if (page.has_more and page.items)
        else None
    )
    return PagedListResponse(
        items=[task_to_dict(t) for t in page.items],
        next_cursor=next_cursor,
        has_more=page.has_more,
    )


@agents_tasks_router.post("/tasks", status_code=201)
async def post_task_route(
    company_id: str,
    request: Request,
    body: CreateTaskRequest,
) -> JSONResponse:
    """Create Task and atomically enqueue its initial Session."""
    node = get_node(request)
    mounted = get_mounted_or_404(node, company_id)
    ctx = await read_verified_context(request)
    header_key = (request.headers.get("idempotency-key") or "").strip()
    with mounted.db.write_tx() as tx:
        caller = authenticate_company_in_tx(
            tx, mounted=mounted, node=node, ctx=ctx, required_roles=_OPERATOR_OR_OWNER
        )
        if header_key:
            dedupe_key = f"{caller.member.member_id}:{ctx.method}:{request.url.path}:{header_key}"
            existing = get_active_idempotency_key(
                tx, scope_kind="api", dedupe_key=dedupe_key, clock=node.clock
            )
            if existing is not None:
                if existing.request_sha256 != sha256_hex(ctx.body):
                    raise ConflictError(
                        "idempotency_key_conflict",
                        "Idempotency-Key reused with a different request payload.",
                    )
                if existing.response_json is not None:
                    cached = json.loads(existing.response_json)
                    if isinstance(cached, dict):
                        return JSONResponse(status_code=201, content=cached)
    git_ctx = prepare_task_creation_git_context(
        mounted.git, company_id=company_id, review_branch=body.review_branch
    )
    with mounted.db.write_tx() as tx:

        def _do() -> dict[str, object]:
            task, ses = create_task(
                tx,
                git_context=git_ctx,
                title=body.title,
                description=body.description,
                owner_agent_id=body.owner_agent_id,
                priority_lane=body.priority_lane,
                parent_task_id=body.parent_task_id,
                acceptance_criteria=body.acceptance_criteria,
                review_branch=body.review_branch,
                clock=node.clock,
                config=node.config,
                actor_type="member",
                actor_id=caller.member.member_id,
                device_id=caller.device.device_id,
                trace_id=ctx.trace_id,
                scrubber=mounted.scrubber,
            )
            out = task_to_dict(task)
            out["initial_session_id"] = ses.session_id
            return out

        result = run_idempotent_post(
            tx, request=request, caller=caller, ctx=ctx, node=node, execute=_do
        )
    mounted.event_bus.publish("task.created", {"task_id": result["task_id"]})
    return JSONResponse(status_code=201, content=result)


@agents_tasks_router.get("/tasks/{task_id}")
async def get_task_route(company_id: str, task_id: str, request: Request) -> JSONResponse:
    """Fetch single Task detail."""
    node = get_node(request)
    mounted = get_mounted_or_404(node, company_id)
    ctx = await read_verified_context(request)
    with mounted.db.write_tx() as tx:
        authenticate_company_in_tx(tx, mounted=mounted, node=node, ctx=ctx)
        task = get_task(tx, task_id)
    return JSONResponse(content=task_to_dict(task))


@agents_tasks_router.patch("/tasks/{task_id}")
async def patch_task_route(
    company_id: str,
    task_id: str,
    request: Request,
    body: UpdateTaskRequest,
) -> JSONResponse:
    """Update Task metadata or execute single-step fenced atomic owner handoff."""
    node = get_node(request)
    mounted = get_mounted_or_404(node, company_id)
    ctx = await read_verified_context(request)
    expected_ver = parse_if_match_version(request, body.version)
    needs_handoff = False
    sandboxes: list[str] = []
    try:
        with mounted.db.write_tx() as tx:
            caller = authenticate_company_in_tx(
                tx, mounted=mounted, node=node, ctx=ctx, required_roles=_OPERATOR_OR_OWNER
            )
            if body.owner_agent_id is not None:
                snap_task = get_task(tx, task_id)
                needs_handoff = body.owner_agent_id != snap_task.owner_agent_id
            if not needs_handoff:
                updated, direct_sandboxes = update_or_handoff_task(
                    tx,
                    task_id=task_id,
                    expected_version=expected_ver,
                    title=body.title,
                    description=body.description,
                    priority_lane=body.priority_lane,
                    new_owner_agent_id=body.owner_agent_id,
                    actor_id=caller.member.member_id,
                    device_id=caller.device.device_id,
                    trace_id=ctx.trace_id,
                    clock=node.clock,
                    scrubber=mounted.scrubber,
                )
                sandboxes.extend(direct_sandboxes)
        if needs_handoff and body.owner_agent_id is not None:
            updated, _ = handoff_task_coordinated(
                mounted.db,
                company_id=company_id,
                git=mounted.git,
                task_id=task_id,
                expected_version=expected_ver,
                new_owner_agent_id=body.owner_agent_id,
                title=body.title,
                description=body.description,
                priority_lane=body.priority_lane,
                actor_id=caller.member.member_id,
                device_id=caller.device.device_id,
                trace_id=ctx.trace_id,
                clock=node.clock,
                scrubber=mounted.scrubber,
                sandboxes_to_destroy=sandboxes,
            )
    finally:
        if sandboxes:
            await node.destroy_sandboxes(company_id, tuple(dict.fromkeys(sandboxes)))
    return JSONResponse(content=task_to_dict(updated))


@agents_tasks_router.post("/tasks/{task_id}/steer")
async def post_steer_task(
    company_id: str,
    task_id: str,
    request: Request,
    body: SteerTaskRequest,
) -> JSONResponse:
    """Human steer waking `waiting_async` / `blocked` tasks cleanly."""
    node = get_node(request)
    mounted = get_mounted_or_404(node, company_id)
    ctx = await read_verified_context(request)
    sandboxes: list[str] = []
    try:
        with mounted.db.write_tx() as tx:
            caller = authenticate_company_in_tx(
                tx, mounted=mounted, node=node, ctx=ctx, required_roles=_OPERATOR_OR_OWNER
            )
            task, sid = steer_task(
                tx,
                task_id=task_id,
                message=body.message,
                member_id=caller.member.member_id,
                device_id=caller.device.device_id,
                trace_id=ctx.trace_id,
                clock=node.clock,
                scrubber=mounted.scrubber,
                blob_store=mounted.blob_store,
                company_id=company_id,
                sandboxes_to_destroy=sandboxes,
            )
    finally:
        if sandboxes:
            await node.destroy_sandboxes(company_id, tuple(dict.fromkeys(sandboxes)))
    out = task_to_dict(task)
    out["session_id"] = sid
    mounted.event_bus.publish("task.steered", {"task_id": task_id, "session_id": sid})
    return JSONResponse(content=out)


@agents_tasks_router.post("/tasks/{task_id}/cancel")
async def post_cancel_task(company_id: str, task_id: str, request: Request) -> JSONResponse:
    """Cascade-cancel Task, pending proposals, sessions, and held actions."""
    node = get_node(request)
    mounted = get_mounted_or_404(node, company_id)
    ctx = await read_verified_context(request)
    with mounted.db.write_tx() as tx:
        caller = authenticate_company_in_tx(
            tx, mounted=mounted, node=node, ctx=ctx, required_roles=_OPERATOR_OR_OWNER
        )
    sandboxes: list[str] = []
    try:
        task, _ = cancel_task_coordinated(
            mounted.db,
            company_id=company_id,
            git=mounted.git,
            task_id=task_id,
            actor_type="member",
            actor_id=caller.member.member_id,
            device_id=caller.device.device_id,
            trace_id=ctx.trace_id,
            clock=node.clock,
            sandboxes_to_destroy=sandboxes,
            scrubber=mounted.scrubber,
        )
    finally:
        if sandboxes:
            await node.destroy_sandboxes(company_id, tuple(dict.fromkeys(sandboxes)))
    mounted.event_bus.publish("task.cancelled", {"task_id": task_id})
    return JSONResponse(content=task_to_dict(task))


@agents_tasks_router.post("/tasks/{task_id}/undo")
async def post_undo_task(
    company_id: str,
    task_id: str,
    request: Request,
    body: UndoTaskRequest | None = None,
) -> JSONResponse:
    """Authorization-checked non-destructive `[Undo]` revert of a merged Task."""
    node = get_node(request)
    mounted = get_mounted_or_404(node, company_id)
    ctx = await read_verified_context(request)
    with mounted.db.write_tx() as tx:
        caller = authenticate_company_in_tx(
            tx, mounted=mounted, node=node, ctx=ctx, required_roles=_OPERATOR_OR_OWNER
        )
        if caller.member.role == "owner" and ctx.headers.step_up_challenge_id is not None:
            caller = upgrade_caller_step_up(tx, caller=caller, node=node, ctx=ctx)
    undone = mounted.merge_gate.undo_task_merge(
        task_id=task_id,
        caller_role=caller.member.role,
        caller_step_up_verified=caller.step_up_verified,
        member_id=caller.member.member_id,
        device_id=caller.device.device_id,
        reason=body.reason if body is not None else None,
        trace_id=ctx.trace_id,
    )
    mounted.event_bus.publish("task.undone", {"task_id": task_id})
    return JSONResponse(content=task_to_dict(undone))


# ---------------------------------------------------------------------------
# Sessions
# ---------------------------------------------------------------------------


@agents_tasks_router.get("/sessions", response_model=PagedListResponse)
async def get_sessions_route(
    company_id: str,
    request: Request,
    task_id: str | None = Query(default=None),
    cursor: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
) -> PagedListResponse:
    """List cursor-paginated durable Sessions newest-first."""
    node = get_node(request)
    mounted = get_mounted_or_404(node, company_id)
    ctx = await read_verified_context(request)
    cur = _parse_keyset_cursor(cursor)
    with mounted.db.write_tx() as tx:
        authenticate_company_in_tx(tx, mounted=mounted, node=node, ctx=ctx)
        clauses: list[str] = []
        params: list[str] = []
        if task_id is not None:
            clauses.append("task_id = ?")
            params.append(task_id)
        if cur is not None:
            clauses.append("(created_at < ? OR (created_at = ? AND session_id < ?))")
            params.extend([cur[0], cur[0], cur[1]])
        where = f"WHERE {' AND '.join(clauses)} " if clauses else ""
        page = tx.fetch_bounded(
            f"SELECT session_id, created_at FROM sessions {where}"
            "ORDER BY created_at DESC, session_id DESC;",
            tuple(params),
            max_rows=limit,
        )
        items = [session_to_dict(get_session(tx, str(r["session_id"]))) for r in page.items]
    next_cursor = (
        f"{page.items[-1]['created_at']!s}|{page.items[-1]['session_id']!s}"
        if (page.has_more and page.items)
        else None
    )
    return PagedListResponse(items=items, next_cursor=next_cursor, has_more=page.has_more)


@agents_tasks_router.get("/sessions/{session_id}")
async def get_session_route(company_id: str, session_id: str, request: Request) -> JSONResponse:
    """Fetch single Session detail."""
    node = get_node(request)
    mounted = get_mounted_or_404(node, company_id)
    ctx = await read_verified_context(request)
    with mounted.db.write_tx() as tx:
        authenticate_company_in_tx(tx, mounted=mounted, node=node, ctx=ctx)
        ses = get_session(tx, session_id)
    return JSONResponse(content=session_to_dict(ses))


@agents_tasks_router.get("/sessions/{session_id}/events", response_model=PagedListResponse)
async def get_session_events_route(
    company_id: str,
    session_id: str,
    request: Request,
    after_seq: int = Query(default=0, ge=0),
    cursor: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=200),
) -> PagedListResponse:
    """Read bounded cursor-paginated append-only `session_events` journal."""
    node = get_node(request)
    mounted = get_mounted_or_404(node, company_id)
    ctx = await read_verified_context(request)
    effective_after = after_seq
    if cursor is not None:
        raw_cur = cursor.strip()
        if not raw_cur.isdigit():
            raise ValidationError(
                "invalid_cursor", f"Session event cursor must be a non-negative int: {cursor!r}"
            )
        effective_after = int(raw_cur)
    with mounted.db.write_tx() as tx:
        authenticate_company_in_tx(tx, mounted=mounted, node=node, ctx=ctx)
        page = list_session_events(
            tx, session_id=session_id, after_seq=effective_after, limit=limit
        )
    next_cursor = str(page.items[-1].event_seq) if (page.has_more and page.items) else None
    return PagedListResponse(
        items=[session_event_to_dict(e) for e in page.items],
        next_cursor=next_cursor,
        has_more=page.has_more,
    )


@agents_tasks_router.post("/sessions/{session_id}/cancel")
async def post_cancel_session(company_id: str, session_id: str, request: Request) -> JSONResponse:
    """Cancel Session and move owning top-level Task to `blocked`."""
    node = get_node(request)
    mounted = get_mounted_or_404(node, company_id)
    ctx = await read_verified_context(request)
    with mounted.db.write_tx() as tx:
        authenticate_company_in_tx(
            tx, mounted=mounted, node=node, ctx=ctx, required_roles=_OPERATOR_OR_OWNER
        )
        before = get_session(tx, session_id)
        was_terminal = before.status in {"completed", "failed", "cancelled"}
        ses, sandboxes = transition_session_terminal(
            tx,
            session_id=session_id,
            target_status="cancelled",
            trace_id=ctx.trace_id,
            clock=node.clock,
            max_child_result_bytes=node.config.max_child_result_bytes,
            max_blob_bytes=node.config.max_blob_bytes,
            max_company_blob_bytes=node.config.max_company_blob_bytes,
            scrubber=mounted.scrubber,
            blob_store=mounted.blob_store,
            company_id=company_id,
        )
        if not was_terminal and ses.parent_session_id is None:
            now_iso = format_utc(node.clock.now_utc())
            blocked = tx.execute(
                "UPDATE tasks SET status = 'blocked', version = version + 1, updated_at = ? "
                "WHERE task_id = ? AND status IN ('open', 'running', 'waiting_human');",
                (now_iso, ses.task_id),
            )
            if blocked == 1:
                parent_row = tx.fetchone(
                    "SELECT parent_task_id FROM tasks WHERE task_id = ?;", (ses.task_id,)
                )
                if parent_row is not None and parent_row["parent_task_id"]:
                    wake_parent_sessions_waiting_on_task(
                        tx,
                        parent_task_id=str(parent_row["parent_task_id"]),
                        clock=node.clock,
                        max_child_result_bytes=node.config.max_child_result_bytes,
                        scrubber=mounted.scrubber,
                        blob_store=mounted.blob_store,
                        company_id=company_id,
                    )
    if sandboxes:
        await node.destroy_sandboxes(company_id, sandboxes)
    return JSONResponse(content=session_to_dict(ses))
