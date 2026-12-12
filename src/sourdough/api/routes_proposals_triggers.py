"""L5 Company OS routes: Triggers, Proposals, External Actions, and Findings."""

from __future__ import annotations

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
from sourdough.company.findings import (
    get_finding,
    list_findings,
    promote_finding_to_task,
    resolve_finding,
)
from sourdough.company.tasks import create_task, prepare_task_creation_git_context
from sourdough.company.triggers import (
    create_trigger,
    delete_trigger,
    get_trigger,
    list_triggers,
    pause_trigger,
    resume_trigger,
    update_trigger,
)
from sourdough.company.use_cases import (
    reconcile_external_action_use_case,
    resolve_proposal_coordinated,
)
from sourdough.foundation.errors import (
    AuthorizationError,
    ConflictError,
    ValidationError,
)
from sourdough.security.gateway import get_external_action, list_external_actions
from sourdough.security.proposals import get_proposal, list_proposals

if TYPE_CHECKING:
    from sourdough.foundation.types import FindingStatus, MemberRole, ProposalStatus, Provenance

proposals_triggers_router = APIRouter(prefix="/api/v1/companies/{company_id}", tags=["company-os"])

_OPERATOR_OR_OWNER: frozenset[MemberRole] = frozenset({"owner", "operator"})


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
) -> PagedListResponse:
    """List company Triggers."""
    node = get_node(request)
    mounted = get_mounted_or_404(node, company_id)
    ctx = await read_verified_context(request)
    with mounted.db.write_tx() as tx:
        authenticate_company_in_tx(tx, mounted=mounted, node=node, ctx=ctx)
        page = list_triggers(tx, owner_agent_id=owner_agent_id)
    return PagedListResponse(
        items=[trigger_to_dict(t) for t in page.items],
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


@proposals_triggers_router.post("/triggers/{trigger_id}/fire", status_code=201)
async def post_fire_trigger(company_id: str, trigger_id: str, request: Request) -> JSONResponse:
    """Manually fire an active Trigger spawning its Task immediately."""
    node = get_node(request)
    mounted = get_mounted_or_404(node, company_id)
    ctx = await read_verified_context(request)
    with mounted.db.write_tx() as tx:
        caller = authenticate_company_in_tx(
            tx, mounted=mounted, node=node, ctx=ctx, required_roles=_OPERATOR_OR_OWNER
        )
    git_ctx = prepare_task_creation_git_context(mounted.git, company_id=company_id)
    with mounted.db.write_tx() as tx:
        tr = get_trigger(tx, trigger_id)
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
            clock=node.clock,
            config=node.config,
            actor_type="member",
            actor_id=caller.member.member_id,
            device_id=caller.device.device_id,
            trace_id=ctx.trace_id,
            initial_prompt_provenance=initial_prov,
            scrubber=mounted.scrubber,
        )
    out = task_to_dict(task)
    out["session_id"] = ses.session_id
    return JSONResponse(status_code=201, content=out)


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
    limit: int = Query(default=50, ge=1, le=200),
) -> PagedListResponse:
    """List External Actions newest-first."""
    node = get_node(request)
    mounted = get_mounted_or_404(node, company_id)
    ctx = await read_verified_context(request)
    with mounted.db.write_tx() as tx:
        authenticate_company_in_tx(tx, mounted=mounted, node=node, ctx=ctx)
        page = list_external_actions(tx, status=status, limit=limit)
    return PagedListResponse(
        items=[external_action_to_dict(ea) for ea in page.items],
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
    limit: int = Query(default=50, ge=1, le=200),
) -> PagedListResponse:
    """List company Findings."""
    node = get_node(request)
    mounted = get_mounted_or_404(node, company_id)
    ctx = await read_verified_context(request)
    with mounted.db.write_tx() as tx:
        authenticate_company_in_tx(tx, mounted=mounted, node=node, ctx=ctx)
        page = list_findings(tx, status=_opt_finding_status(status), limit=limit)
    return PagedListResponse(
        items=[finding_to_dict(f) for f in page.items],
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
