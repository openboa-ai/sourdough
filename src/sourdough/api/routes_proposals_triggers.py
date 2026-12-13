"""L5 Company OS routes: Triggers, Proposals, External Actions, and Findings."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse

from sourdough.api.auth_deps import (
    authenticate_company_in_tx,
    build_verified_resolution_envelope,
    get_mounted_or_404,
    get_node,
    parse_if_match_version,
    read_verified_context,
    run_idempotent_post,
    upgrade_caller_step_up,
)
from sourdough.api.schemas import (
    CreateTriggerRequest,
    PagedListResponse,
    PromoteFindingRequest,
    ReconcileExternalActionRequest,
    ResolveProposalRequest,
    UpdateFindingRequest,
    UpdateTriggerRequest,
)
from sourdough.api.serializers import (
    external_action_to_dict,
    finding_to_dict,
    proposal_to_dict,
    task_to_dict,
    trigger_to_dict,
)
from sourdough.company.agents import get_agent
from sourdough.company.findings import (
    get_finding,
    list_findings,
    promote_finding_to_task,
    resolve_finding,
)
from sourdough.company.tasks import WaitOutput, create_task, prepare_task_creation_git_context
from sourdough.company.triggers import (
    compute_next_cron_fire_for_trigger,
    compute_next_cron_fire_on_or_after_utc_day,
    create_trigger,
    current_fires_today,
    delete_trigger,
    get_trigger,
    list_triggers,
    pause_trigger,
    resolve_max_fires_per_day,
    resume_trigger,
    update_trigger,
)
from sourdough.company.use_cases import (
    reconcile_external_action_use_case,
    resolve_proposal_coordinated,
)
from sourdough.foundation.clock import format_utc, utc_date_str
from sourdough.foundation.errors import (
    AuthenticationError,
    AuthorizationError,
    ConflictError,
    RateLimitError,
    ValidationError,
)
from sourdough.foundation.types import sha256_hex
from sourdough.platform.sovereignty import get_company
from sourdough.security.gateway import get_external_action, list_external_actions
from sourdough.security.idempotency import get_active_idempotency_key
from sourdough.security.proposals import get_proposal, list_proposals

if TYPE_CHECKING:
    from sourdough.company.triggers import TriggerRecord
    from sourdough.foundation.types import (
        FindingStatus,
        JsonValue,
        MemberRole,
        ProposalStatus,
        Provenance,
    )
    from sourdough.platform.db.runtime import SqlWriteHandle
    from sourdough.security.auth import AuthenticatedCaller

proposals_triggers_router = APIRouter(prefix="/api/v1/companies/{company_id}", tags=["company-os"])

_OPERATOR_OR_OWNER: frozenset[MemberRole] = frozenset({"owner", "operator"})


def _revalidate_caller_in_tx(
    tx: SqlWriteHandle,
    *,
    caller: AuthenticatedCaller,
    required_roles: frozenset[MemberRole],
) -> None:
    """Re-verify member status, device revocation, and role inside the mutation transaction."""
    mem = tx.fetchone(
        "SELECT role, status FROM members WHERE member_id = ?;",
        (caller.member.member_id,),
    )
    dev = tx.fetchone(
        "SELECT revoked_at FROM member_devices WHERE device_id = ?;",
        (caller.device.device_id,),
    )
    if (
        mem is None
        or str(mem["status"]) != "active"
        or dev is None
        or dev["revoked_at"] is not None
    ):
        raise AuthenticationError(
            "device_revoked",
            "Authenticated member or device is no longer active.",
        )
    if str(mem["role"]) not in required_roles:
        raise AuthorizationError(
            "insufficient_role",
            f"Role '{mem['role']!s}' is not permitted for this operation.",
        )


def _opt_proposal_status(raw: str | None) -> ProposalStatus | None:
    if raw is None:
        return None
    mapping: dict[str, ProposalStatus] = {
        "pending": "pending",
        "approved": "approved",
        "steered": "steered",
        "rejected": "rejected",
        "reconciled": "reconciled",
        "expired": "expired",
    }
    if raw not in mapping:
        raise ValidationError("invalid_proposal_status", f"Unknown proposal status '{raw}'.")
    return mapping[raw]


def _opt_finding_status(raw: str | None) -> FindingStatus | None:
    if raw is None:
        return None
    mapping: dict[str, FindingStatus] = {
        "open": "open",
        "acknowledged": "acknowledged",
        "promoted": "promoted",
        "dismissed": "dismissed",
    }
    if raw not in mapping:
        raise ValidationError("invalid_finding_status", f"Unknown finding status '{raw}'.")
    return mapping[raw]


# ---------------------------------------------------------------------------
# Triggers
# ---------------------------------------------------------------------------


@proposals_triggers_router.get("/triggers", response_model=PagedListResponse)
async def get_triggers_route(
    company_id: str,
    request: Request,
    owner_agent_id: str | None = Query(default=None),
    cursor: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
) -> PagedListResponse:
    """List cursor-paginated company Triggers newest-first."""
    node = get_node(request)
    mounted = get_mounted_or_404(node, company_id)
    ctx = await read_verified_context(request)
    cur = _parse_keyset_cursor(cursor)
    with mounted.db.write_tx() as tx:
        authenticate_company_in_tx(tx, mounted=mounted, node=node, ctx=ctx)
        page = list_triggers(tx, owner_agent_id=owner_agent_id, after_cursor=cur, limit=limit)
    next_cursor = (
        f"{page.items[-1].created_at}|{page.items[-1].trigger_id}"
        if (page.has_more and page.items)
        else None
    )
    return PagedListResponse(
        items=[trigger_to_dict(t) for t in page.items],
        next_cursor=next_cursor,
        has_more=page.has_more,
    )


@proposals_triggers_router.post("/triggers", status_code=201)
async def post_trigger_route(
    company_id: str,
    request: Request,
    body: CreateTriggerRequest,
) -> JSONResponse:
    """Create cron, timer, or connector event Trigger."""
    node = get_node(request)
    mounted = get_mounted_or_404(node, company_id)
    ctx = await read_verified_context(request)
    with mounted.db.write_tx() as tx:
        caller = authenticate_company_in_tx(
            tx, mounted=mounted, node=node, ctx=ctx, required_roles=_OPERATOR_OR_OWNER
        )

        def _do() -> dict[str, object]:
            tr = create_trigger(
                tx,
                owner_agent_id=body.owner_agent_id,
                kind=body.kind,
                priority_lane=body.priority_lane,
                connector_id=body.connector_id,
                spec=body.spec,
                pace_limits=body.pace_limits,
                next_fire_at=body.next_fire_at,
                clock=node.clock,
            )
            return trigger_to_dict(tr)

        result = run_idempotent_post(
            tx, request=request, caller=caller, ctx=ctx, node=node, execute=_do
        )
    return JSONResponse(status_code=201, content=result)


@proposals_triggers_router.get("/triggers/{trigger_id}")
async def get_trigger_route(company_id: str, trigger_id: str, request: Request) -> JSONResponse:
    """Fetch single Trigger."""
    node = get_node(request)
    mounted = get_mounted_or_404(node, company_id)
    ctx = await read_verified_context(request)
    with mounted.db.write_tx() as tx:
        authenticate_company_in_tx(tx, mounted=mounted, node=node, ctx=ctx)
        tr = get_trigger(tx, trigger_id)
    return JSONResponse(content=trigger_to_dict(tr))


@proposals_triggers_router.patch("/triggers/{trigger_id}")
async def patch_trigger_route(
    company_id: str,
    trigger_id: str,
    request: Request,
    body: UpdateTriggerRequest,
) -> JSONResponse:
    """Update Trigger spec/pace limits with optimistic version CAS."""
    node = get_node(request)
    mounted = get_mounted_or_404(node, company_id)
    ctx = await read_verified_context(request)
    expected_ver = parse_if_match_version(request, body.version)
    with mounted.db.write_tx() as tx:
        caller = authenticate_company_in_tx(
            tx, mounted=mounted, node=node, ctx=ctx, required_roles=_OPERATOR_OR_OWNER
        )
        tr = update_trigger(
            tx,
            trigger_id=trigger_id,
            expected_version=expected_ver,
            spec=body.spec,
            pace_limits=body.pace_limits,
            next_fire_at=body.next_fire_at,
            clock=node.clock,
            caller_role=caller.member.role,
        )
    return JSONResponse(content=trigger_to_dict(tr))


def _parse_keyset_cursor(cursor: str | None) -> tuple[str, str] | None:
    if cursor is None:
        return None
    ts, sep, eid = cursor.partition("|")
    if not sep or not ts or not eid:
        raise ValidationError("invalid_cursor", f"Malformed pagination cursor: {cursor!r}")
    return ts, eid


def _advance_trigger_after_manual_fire(
    tx: SqlWriteHandle, *, tr: TriggerRecord, now: datetime
) -> None:
    now_iso = format_utc(now)
    day_str = utc_date_str(now)
    fires_today = current_fires_today(tr, day_str) + 1
    if tr.kind == "timer":
        tx.execute(
            "UPDATE triggers SET status = 'fired', fires_today = ?, "
            "fires_window_date = ?, last_fired_at = ?, next_fire_at = NULL, "
            "coalesced_since = NULL, updated_at = ? WHERE trigger_id = ?;",
            (fires_today, day_str, now_iso, now_iso, tr.trigger_id),
        )
        return
    if tr.kind == "cron":
        comp = get_company(tx)
        max_day = resolve_max_fires_per_day(
            tr,
            default_learning_max=comp.policy.learning_bounds.max_learning_fires_per_day,
        )
        next_fire = (
            compute_next_cron_fire_on_or_after_utc_day(tr, now)
            if (max_day is not None and fires_today >= max_day)
            else compute_next_cron_fire_for_trigger(tr, now)
        )
        tx.execute(
            "UPDATE triggers SET fires_today = ?, fires_window_date = ?, "
            "last_fired_at = ?, next_fire_at = ?, coalesced_since = NULL, "
            "updated_at = ? WHERE trigger_id = ?;",
            (fires_today, day_str, now_iso, next_fire, now_iso, tr.trigger_id),
        )
        return
    tx.execute(
        "UPDATE triggers SET fires_today = ?, fires_window_date = ?, "
        "last_fired_at = ?, coalesced_since = NULL, updated_at = ? "
        "WHERE trigger_id = ?;",
        (fires_today, day_str, now_iso, now_iso, tr.trigger_id),
    )


def _assert_manual_fire_eligible(
    tx: SqlWriteHandle, *, trigger_id: str, now: datetime
) -> TriggerRecord:
    tr = get_trigger(tx, trigger_id)
    if tr.status != "active":
        raise ConflictError(
            "trigger_not_active",
            f"Trigger '{trigger_id}' has status '{tr.status}' and cannot be fired.",
        )
    active_row = tx.fetchone(
        "SELECT task_id FROM tasks WHERE trigger_id = ? "
        "AND status NOT IN ('done', 'cancelled') LIMIT 1;",
        (tr.trigger_id,),
    )
    if active_row is not None:
        raise ConflictError(
            "trigger_task_already_active",
            f"Trigger '{trigger_id}' already has an active task '{active_row['task_id']!s}'.",
        )
    comp = get_company(tx)
    fires_today = current_fires_today(tr, utc_date_str(now))
    max_per_day = resolve_max_fires_per_day(
        tr,
        default_learning_max=comp.policy.learning_bounds.max_learning_fires_per_day,
    )
    if max_per_day is not None and fires_today >= max_per_day:
        raise RateLimitError(
            "trigger_daily_cap_exceeded",
            f"Trigger '{trigger_id}' reached its daily limit of {max_per_day} fire(s).",
        )
    return tr


@proposals_triggers_router.post("/triggers/{trigger_id}/fire", status_code=201)
async def post_fire_trigger(company_id: str, trigger_id: str, request: Request) -> JSONResponse:
    """Manually fire an active Trigger atomically with firing bookkeeping and idempotency."""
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
    git_ctx = prepare_task_creation_git_context(mounted.git, company_id=company_id)
    with mounted.db.write_tx() as tx:
        _revalidate_caller_in_tx(tx, caller=caller, required_roles=_OPERATOR_OR_OWNER)

        def _do() -> dict[str, object]:
            now = node.clock.now_utc()
            tr = _assert_manual_fire_eligible(tx, trigger_id=trigger_id, now=now)
            learning_ctx: dict[str, JsonValue] | None = None
            if tr.is_learning_trigger:
                agent = get_agent(tx, tr.owner_agent_id)
                learning_ctx = {
                    "window_end_at": format_utc(now - timedelta(seconds=60)),
                    "launch_model_preference": agent.model_preference,
                }
            title = str(tr.spec.get("title") or f"Trigger run ({tr.trigger_id})")
            desc = str(tr.spec.get("description") or "Manual trigger fire.")
            raw_prov = tr.spec.get("initial_prompt_provenance")
            initial_prov: Provenance | None = (
                "untrusted_external" if raw_prov == "untrusted_external" else None
            )
            task, ses = create_task(
                tx,
                git_context=git_ctx,
                title=title,
                description=desc,
                owner_agent_id=tr.owner_agent_id,
                priority_lane=tr.priority_lane,
                trigger_id=tr.trigger_id,
                learning_context=learning_ctx,
                clock=node.clock,
                config=node.config,
                actor_type="member",
                actor_id=caller.member.member_id,
                device_id=caller.device.device_id,
                trace_id=ctx.trace_id,
                initial_prompt_provenance=initial_prov,
                scrubber=mounted.scrubber,
            )
            _advance_trigger_after_manual_fire(tx, tr=tr, now=now)
            out = task_to_dict(task)
            out["session_id"] = ses.session_id
            return out

        result = run_idempotent_post(
            tx, request=request, caller=caller, ctx=ctx, node=node, execute=_do
        )
    return JSONResponse(status_code=201, content=result)


@proposals_triggers_router.post("/triggers/{trigger_id}/pause")
async def post_pause_trigger(company_id: str, trigger_id: str, request: Request) -> JSONResponse:
    """Pause Trigger cleanly (`paused_reason = NULL`)."""
    node = get_node(request)
    mounted = get_mounted_or_404(node, company_id)
    ctx = await read_verified_context(request)
    with mounted.db.write_tx() as tx:
        authenticate_company_in_tx(
            tx, mounted=mounted, node=node, ctx=ctx, required_roles=_OPERATOR_OR_OWNER
        )
        tr = pause_trigger(tx, trigger_id=trigger_id, clock=node.clock)
    return JSONResponse(content=trigger_to_dict(tr))


@proposals_triggers_router.post("/triggers/{trigger_id}/resume")
async def post_resume_trigger(company_id: str, trigger_id: str, request: Request) -> JSONResponse:
    """Resume Trigger clearing circuit breaker state and advancing past-due cron."""
    node = get_node(request)
    mounted = get_mounted_or_404(node, company_id)
    ctx = await read_verified_context(request)
    with mounted.db.write_tx() as tx:
        authenticate_company_in_tx(
            tx, mounted=mounted, node=node, ctx=ctx, required_roles=_OPERATOR_OR_OWNER
        )
        tr = resume_trigger(tx, trigger_id=trigger_id, clock=node.clock)
    return JSONResponse(content=trigger_to_dict(tr))


@proposals_triggers_router.delete("/triggers/{trigger_id}")
async def delete_trigger_route(company_id: str, trigger_id: str, request: Request) -> JSONResponse:
    """Delete Trigger (owner required for built-in P3 learning triggers)."""
    node = get_node(request)
    mounted = get_mounted_or_404(node, company_id)
    ctx = await read_verified_context(request)
    with mounted.db.write_tx() as tx:
        caller = authenticate_company_in_tx(
            tx, mounted=mounted, node=node, ctx=ctx, required_roles=_OPERATOR_OR_OWNER
        )
        tr = get_trigger(tx, trigger_id)
        if tr.is_learning_trigger and caller.member.role != "owner":
            raise AuthorizationError(
                "owner_required", "Deleting built-in learning triggers requires owner role."
            )
        delete_trigger(tx, trigger_id=trigger_id)
    return JSONResponse(content={"trigger_id": trigger_id, "deleted": True})


# ---------------------------------------------------------------------------
# Proposals, External Actions, and Findings
# ---------------------------------------------------------------------------


@proposals_triggers_router.get("/proposals", response_model=PagedListResponse)
async def get_proposals_route(
    company_id: str,
    request: Request,
    status: str | None = Query(default=None),
    cursor: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
) -> PagedListResponse:
    """List cursor-paginated Proposals."""
    node = get_node(request)
    mounted = get_mounted_or_404(node, company_id)
    ctx = await read_verified_context(request)
    with mounted.db.write_tx() as tx:
        authenticate_company_in_tx(tx, mounted=mounted, node=node, ctx=ctx)
        page = list_proposals(tx, status=_opt_proposal_status(status), cursor=cursor, limit=limit)
    return PagedListResponse(
        items=[proposal_to_dict(p) for p in page.items],
        next_cursor=page.next_cursor,
        has_more=page.has_more,
    )


@proposals_triggers_router.get("/proposals/{proposal_id}")
async def get_proposal_route(company_id: str, proposal_id: str, request: Request) -> JSONResponse:
    """Fetch single Proposal detail."""
    node = get_node(request)
    mounted = get_mounted_or_404(node, company_id)
    ctx = await read_verified_context(request)
    with mounted.db.write_tx() as tx:
        authenticate_company_in_tx(tx, mounted=mounted, node=node, ctx=ctx)
        prop = get_proposal(tx, proposal_id)
    return JSONResponse(content=proposal_to_dict(prop))


@proposals_triggers_router.post("/proposals/{proposal_id}/resolve")
async def post_resolve_proposal(
    company_id: str,
    proposal_id: str,
    request: Request,
    body: ResolveProposalRequest,
) -> JSONResponse:
    """Resolve Proposal (`approve | steer | reject`) with non-repudiation signature storage."""
    node = get_node(request)
    mounted = get_mounted_or_404(node, company_id)
    ctx = await read_verified_context(request)
    dec_map = {
        "approve": "approved",
        "approved": "approved",
        "steer": "steered",
        "steered": "steered",
        "reject": "rejected",
        "rejected": "rejected",
    }
    decision = dec_map.get(body.decision.strip().lower(), body.decision)
    with mounted.db.write_tx() as tx:
        caller = authenticate_company_in_tx(
            tx, mounted=mounted, node=node, ctx=ctx, required_roles=_OPERATOR_OR_OWNER
        )
        if caller.member.role == "owner" and ctx.headers.step_up_challenge_id is not None:
            caller = upgrade_caller_step_up(tx, caller=caller, node=node, ctx=ctx)
    envelope = build_verified_resolution_envelope(
        company_id=company_id,
        ctx=ctx,
        caller=caller,
    )
    resolved = await resolve_proposal_coordinated(
        mounted.db,
        company_id=company_id,
        git=mounted.git,
        proposal_id=proposal_id,
        decision=decision,
        expected_payload_sha256=body.payload_sha256,
        caller=caller,
        signature_ed25519=ctx.headers.signature_b64u,
        signed_envelope_json=envelope,
        resolution_note=body.resolution_note,
        cancel_task=body.cancel_task,
        trace_id=ctx.trace_id,
        clock=node.clock,
        wait_output=WaitOutput(node.config, mounted.blob_store, company_id),
        scrubber=mounted.scrubber,
        sandbox=mounted.sandbox,
    )
    mounted.event_bus.publish(
        "proposal.resolved", {"proposal_id": proposal_id, "status": resolved.status}
    )
    return JSONResponse(content=proposal_to_dict(resolved))


@proposals_triggers_router.get("/external-actions", response_model=PagedListResponse)
async def get_external_actions_route(
    company_id: str,
    request: Request,
    status: str | None = Query(default=None),
    cursor: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
) -> PagedListResponse:
    """List cursor-paginated External Actions newest-first."""
    node = get_node(request)
    mounted = get_mounted_or_404(node, company_id)
    ctx = await read_verified_context(request)
    cur = _parse_keyset_cursor(cursor)
    with mounted.db.write_tx() as tx:
        authenticate_company_in_tx(tx, mounted=mounted, node=node, ctx=ctx)
        page = list_external_actions(tx, status=status, after_cursor=cur, limit=limit)
    next_cursor = (
        f"{page.items[-1].created_at}|{page.items[-1].external_action_id}"
        if (page.has_more and page.items)
        else None
    )
    return PagedListResponse(
        items=[external_action_to_dict(ea) for ea in page.items],
        next_cursor=next_cursor,
        has_more=page.has_more,
    )


@proposals_triggers_router.get("/external-actions/{external_action_id}")
async def get_external_action_route(
    company_id: str, external_action_id: str, request: Request
) -> JSONResponse:
    """Fetch single External Action."""
    node = get_node(request)
    mounted = get_mounted_or_404(node, company_id)
    ctx = await read_verified_context(request)
    with mounted.db.write_tx() as tx:
        authenticate_company_in_tx(tx, mounted=mounted, node=node, ctx=ctx)
        ea = get_external_action(tx, external_action_id)
    return JSONResponse(content=external_action_to_dict(ea))


@proposals_triggers_router.post("/external-actions/{external_action_id}/reconcile")
async def post_reconcile_external_action(
    company_id: str,
    external_action_id: str,
    request: Request,
    body: ReconcileExternalActionRequest,
) -> JSONResponse:
    """Reconcile an `unknown` External Action (permitted while paused; step-up if financial)."""
    node = get_node(request)
    mounted = get_mounted_or_404(node, company_id)
    ctx = await read_verified_context(request)
    with mounted.db.write_tx() as tx:
        caller = authenticate_company_in_tx(
            tx, mounted=mounted, node=node, ctx=ctx, required_roles=_OPERATOR_OR_OWNER
        )
        if caller.member.role == "owner" and ctx.headers.step_up_challenge_id is not None:
            caller = upgrade_caller_step_up(tx, caller=caller, node=node, ctx=ctx)
        envelope = build_verified_resolution_envelope(
            company_id=company_id,
            ctx=ctx,
            caller=caller,
        )
        if body.manual_outcome is None:
            raise ValidationError(
                "manual_outcome_required",
                "manual_outcome must be 'confirmed' or 'failed'.",
            )
        rec = reconcile_external_action_use_case(
            tx,
            external_action_id=external_action_id,
            manual_outcome=body.manual_outcome,
            upstream_ref=body.upstream_ref,
            evidence_note=body.evidence_note,
            caller=caller,
            signature_ed25519=ctx.headers.signature_b64u,
            signed_envelope_json=envelope,
            trace_id=ctx.trace_id,
            clock=node.clock,
            scrubber=mounted.scrubber,
        )
    mounted.event_bus.publish(
        "external_action.reconciled",
        {"external_action_id": external_action_id, "status": rec.status},
    )
    return JSONResponse(content=external_action_to_dict(rec))


@proposals_triggers_router.get("/findings", response_model=PagedListResponse)
async def get_findings_route(
    company_id: str,
    request: Request,
    status: str | None = Query(default=None),
    cursor: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
) -> PagedListResponse:
    """List cursor-paginated company Findings newest-first."""
    node = get_node(request)
    mounted = get_mounted_or_404(node, company_id)
    ctx = await read_verified_context(request)
    cur = _parse_keyset_cursor(cursor)
    with mounted.db.write_tx() as tx:
        authenticate_company_in_tx(tx, mounted=mounted, node=node, ctx=ctx)
        page = list_findings(tx, status=_opt_finding_status(status), after_cursor=cur, limit=limit)
    next_cursor = (
        f"{page.items[-1].created_at}|{page.items[-1].finding_id}"
        if (page.has_more and page.items)
        else None
    )
    return PagedListResponse(
        items=[finding_to_dict(f) for f in page.items],
        next_cursor=next_cursor,
        has_more=page.has_more,
    )


@proposals_triggers_router.get("/findings/{finding_id}")
async def get_finding_route(company_id: str, finding_id: str, request: Request) -> JSONResponse:
    """Fetch single Finding."""
    node = get_node(request)
    mounted = get_mounted_or_404(node, company_id)
    ctx = await read_verified_context(request)
    with mounted.db.write_tx() as tx:
        authenticate_company_in_tx(tx, mounted=mounted, node=node, ctx=ctx)
        fnd = get_finding(tx, finding_id)
    return JSONResponse(content=finding_to_dict(fnd))


@proposals_triggers_router.patch("/findings/{finding_id}")
async def patch_finding_route(
    company_id: str,
    finding_id: str,
    request: Request,
    body: UpdateFindingRequest,
) -> JSONResponse:
    """Acknowledge or dismiss a Finding (permitted while paused)."""
    node = get_node(request)
    mounted = get_mounted_or_404(node, company_id)
    ctx = await read_verified_context(request)
    with mounted.db.write_tx() as tx:
        caller = authenticate_company_in_tx(
            tx, mounted=mounted, node=node, ctx=ctx, required_roles=_OPERATOR_OR_OWNER
        )
        if body.status not in {"acknowledged", "dismissed"}:
            raise ConflictError(
                "invalid_finding_status", "PATCH /findings accepts 'acknowledged' or 'dismissed'."
            )
        fnd = resolve_finding(
            tx,
            finding_id=finding_id,
            status=body.status,
            member_id=caller.member.member_id,
            device_id=caller.device.device_id,
            trace_id=ctx.trace_id,
            clock=node.clock,
            resolution_note=body.resolution_note,
            scrubber=mounted.scrubber,
        )
    return JSONResponse(content=finding_to_dict(fnd))


@proposals_triggers_router.post("/findings/{finding_id}/promote", status_code=201)
async def post_promote_finding(
    company_id: str,
    finding_id: str,
    request: Request,
    body: PromoteFindingRequest | None = None,
) -> JSONResponse:
    """Promote an open/acknowledged Finding atomically into a P1 Task."""
    node = get_node(request)
    mounted = get_mounted_or_404(node, company_id)
    ctx = await read_verified_context(request)
    with mounted.db.write_tx() as tx:
        caller = authenticate_company_in_tx(
            tx, mounted=mounted, node=node, ctx=ctx, required_roles=_OPERATOR_OR_OWNER
        )
    git_ctx = prepare_task_creation_git_context(mounted.git, company_id=company_id)
    with mounted.db.write_tx() as tx:
        _revalidate_caller_in_tx(tx, caller=caller, required_roles=_OPERATOR_OR_OWNER)

        def _do() -> dict[str, object]:
            fnd, task = promote_finding_to_task(
                tx,
                git_context=git_ctx,
                finding_id=finding_id,
                owner_agent_id=body.owner_agent_id if body is not None else None,
                member_id=caller.member.member_id,
                device_id=caller.device.device_id,
                trace_id=ctx.trace_id,
                config=node.config,
                clock=node.clock,
                scrubber=mounted.scrubber,
            )
            return {"finding": finding_to_dict(fnd), "task": task_to_dict(task)}

        result = run_idempotent_post(
            tx, request=request, caller=caller, ctx=ctx, node=node, execute=_do
        )
    return JSONResponse(status_code=201, content=result)
