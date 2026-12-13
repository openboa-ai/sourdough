"""L5 Company Sovereignty routes: detail, briefing, pause/resume, export, SSE, auth, relay."""

from __future__ import annotations

import asyncio
import contextlib
import json
import pathlib
from typing import TYPE_CHECKING

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from sourdough.api.auth_deps import (
    authenticate_company_in_tx,
    get_mounted_or_404,
    get_node,
    read_verified_context,
    upgrade_caller_step_up,
)
from sourdough.api.schemas import (
    BriefingAckRequest,
    BriefingAckResponse,
    CompanySummaryDto,
    CreatePairingInviteRequest,
    PagedListResponse,
    PairRedeemRequest,
    PauseCompanyRequest,
    RecoverOwnerRequest,
    RelayClaimProofRequest,
    RelayClaimProofResponse,
    RelayConfigRequest,
    ResumeCompanyRequest,
    RotateRecoveryKeyRequest,
    StepUpChallengeRequest,
    StepUpChallengeResponse,
    UpdateMemberRequest,
)
from sourdough.api.serializers import (
    company_to_summary_dto,
    device_to_dict,
    invite_to_dict,
    member_to_dict,
)
from sourdough.company.presence import ack_briefing, compute_briefing, compute_presence
from sourdough.company.use_cases import (
    delete_company_use_case,
    export_company_bundle_to_file,
    pause_company_use_case,
    resume_company_use_case,
)
from sourdough.foundation.clock import format_utc
from sourdough.foundation.errors import (
    AuthenticationError,
    AuthorizationError,
    ConflictError,
    NotFoundError,
    RateLimitError,
    ServiceUnavailableError,
    ValidationError,
)
from sourdough.foundation.ids import new_trace_id
from sourdough.foundation.types import MemberRole, sha256_hex
from sourdough.platform.sovereignty import (
    create_pairing_invite,
    get_company,
    get_member,
    redeem_pairing_invite,
    revoke_device,
    revoke_member,
    update_member_role,
)
from sourdough.security.audit import append_audit_event
from sourdough.security.auth import (
    OwnerRecoveryRequest,
    apply_owner_recovery,
    mint_step_up_challenge,
    rotate_owner_recovery,
)
from sourdough.security.crypto import (
    canonical_pair_signing_payload,
    canonical_relay_claim_payload,
    random_token_b64u,
    sign_ed25519,
    verify_ed25519,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Mapping

    from starlette.types import Receive, Scope, Send

    from sourdough.api.auth_deps import VerifiedRequestContext
    from sourdough.api.context import MountedCompany, NodeRuntime
    from sourdough.company.monitor import BusEvent
    from sourdough.foundation.clock import Clock
    from sourdough.platform.db.runtime import SqlWriteHandle
    from sourdough.security.auth import AuthenticatedCaller

_OWNER_ONLY: frozenset[MemberRole] = frozenset({"owner"})
_OPERATOR_OR_OWNER: frozenset[MemberRole] = frozenset({"owner", "operator"})

sovereignty_router = APIRouter(prefix="/api/v1/companies/{company_id}", tags=["sovereignty"])


def _auth_owner_step_up(
    tx: SqlWriteHandle,
    mounted: MountedCompany,
    node: NodeRuntime,
    ctx: VerifiedRequestContext,
) -> AuthenticatedCaller:
    return authenticate_company_in_tx(
        tx, mounted=mounted, node=node, ctx=ctx, required_roles=_OWNER_ONLY, require_step_up=True
    )


def _parse_keyset_cursor(cursor: str | None) -> tuple[str, str] | None:
    if cursor is None:
        return None
    ts, sep, eid = cursor.partition("|")
    if not sep or not ts or not eid:
        raise ValidationError("invalid_cursor", f"Malformed pagination cursor: {cursor!r}")
    return ts, eid


def _audit_member(
    tx: SqlWriteHandle,
    caller: AuthenticatedCaller,
    event: str,
    target: str,
    trace_id: str,
    clock: Clock,
    details: dict[str, object] | None = None,
) -> None:
    append_audit_event(
        tx,
        actor_type="member",
        actor_id=caller.member.member_id,
        device_id=caller.device.device_id,
        event_name=event,
        target_ref=target,
        outcome="succeeded",
        trace_id=trace_id,
        clock=clock,
        details=details,
    )


def _load_ctx(request: Request, company_id: str) -> tuple[NodeRuntime, MountedCompany]:
    node = get_node(request)
    return node, get_mounted_or_404(node, company_id)


@sovereignty_router.get("", response_model=CompanySummaryDto)
async def get_company_detail(company_id: str, request: Request) -> CompanySummaryDto:
    """Return company summary, `node_public_key_ed25519`, and authoritative 3-state Presence."""
    node, mounted = _load_ctx(request, company_id)
    ctx = await read_verified_context(request)
    with mounted.db.write_tx() as tx:
        authenticate_company_in_tx(tx, mounted=mounted, node=node, ctx=ctx)
        comp = get_company(tx)
        pres = compute_presence(tx, clock=node.clock)
    return company_to_summary_dto(comp, pres)


@sovereignty_router.get("/briefing")
async def get_briefing(
    company_id: str,
    request: Request,
    since: str | None = Query(default=None),
) -> JSONResponse:
    """Compute `$0`-LLM time-compressed `Since Last Visit` briefing and 4 honest vital signs."""
    node, mounted = _load_ctx(request, company_id)
    ctx = await read_verified_context(request)
    with mounted.db.write_tx() as tx:
        caller = authenticate_company_in_tx(tx, mounted=mounted, node=node, ctx=ctx)
        briefing = compute_briefing(
            tx, member_id=caller.member.member_id, clock=node.clock, since_override=since
        )
    return JSONResponse(content=briefing)


@sovereignty_router.post("/briefing/ack", response_model=BriefingAckResponse)
async def post_briefing_ack(
    company_id: str,
    request: Request,
    body: BriefingAckRequest,
) -> BriefingAckResponse:
    """Advance caller's `members.last_visited_at` clamped <= now() (permitted while paused)."""
    node, mounted = _load_ctx(request, company_id)
    ctx = await read_verified_context(request)
    with mounted.db.write_tx() as tx:
        caller = authenticate_company_in_tx(tx, mounted=mounted, node=node, ctx=ctx)
        visited = ack_briefing(
            tx, member_id=caller.member.member_id, ack_at=body.ack_at, clock=node.clock
        )
    return BriefingAckResponse(last_visited_at=visited)


@sovereignty_router.post("/pause", response_model=CompanySummaryDto)
async def post_pause_company(
    company_id: str,
    request: Request,
    body: PauseCompanyRequest,
) -> CompanySummaryDto:
    """Activate instant 0ms Company Pause kill switch."""
    node, mounted = _load_ctx(request, company_id)
    ctx = await read_verified_context(request)
    with mounted.db.write_tx() as tx:
        caller = authenticate_company_in_tx(
            tx, mounted=mounted, node=node, ctx=ctx, required_roles=_OPERATOR_OR_OWNER
        )
        check_sandboxes = mounted.merge_gate.cancel_active_checks("company_paused")
        mounted.supervisor.cancel_active_sessions("company_paused")
        comp, sandboxes = pause_company_use_case(
            tx,
            caller=caller,
            reason=body.reason,
            trace_id=ctx.trace_id,
            clock=node.clock,
            extra_sandbox_ids=check_sandboxes,
        )
        pres = compute_presence(tx, clock=node.clock)
    if sandboxes:
        await node.destroy_sandboxes(company_id, sandboxes)
    mounted.event_bus.publish("company.paused", {"company_id": company_id})
    return company_to_summary_dto(comp, pres)


@sovereignty_router.post("/resume", response_model=CompanySummaryDto)
async def post_resume_company(
    company_id: str,
    request: Request,
    body: ResumeCompanyRequest,
) -> CompanySummaryDto:
    """Resume paused company (owner signed step-up; blocked 503 if `--execution-suspended`)."""
    node, mounted = _load_ctx(request, company_id)
    if node.config.execution_suspended:
        raise ServiceUnavailableError(
            "execution_suspended",
            "Node is running in --execution-suspended maintenance/export-only mode.",
        )
    ctx = await read_verified_context(request)
    with mounted.db.write_tx() as tx:
        caller = _auth_owner_step_up(tx, mounted, node, ctx)
        comp = resume_company_use_case(
            tx, caller=caller, reason=body.reason, trace_id=ctx.trace_id, clock=node.clock
        )
        pres = compute_presence(tx, clock=node.clock)
    mounted.event_bus.publish("company.resumed", {"company_id": company_id})
    return company_to_summary_dto(comp, pres)


def _assert_export_mode_ready(mounted: MountedCompany, *, mode: str) -> None:
    if mode not in {"declarative", "snapshot"}:
        raise ValidationError("invalid_export_mode", f"Unsupported export mode: {mode!r}")
    if mode != "snapshot":
        return
    with mounted.db.read_conn() as ro:
        if not get_company(ro).paused:
            raise ConflictError(
                "snapshot_requires_pause",
                "Pause the company before exporting a lossless SQLite snapshot.",
            )
        inflight = ro.fetchone(
            "SELECT 1 AS hit FROM external_actions "
            "WHERE status IN ('executing', 'unknown') LIMIT 1;",
        )
        if inflight is not None:
            raise ConflictError(
                "active_external_actions_unresolved",
                "Reconcile executing or unknown actions before exporting a snapshot.",
            )


async def _run_export_with_slot(
    *,
    node: NodeRuntime,
    mounted: MountedCompany,
    company_id: str,
    mode: str,
    tmp_dir: pathlib.Path,
) -> pathlib.Path:
    try:
        export_task = asyncio.create_task(
            asyncio.to_thread(
                export_company_bundle_to_file,
                company_id=company_id,
                db=mounted.db,
                git=mounted.git,
                mode=mode,
                tmp_dir=tmp_dir,
                clock=node.clock,
                blob_store=mounted.blob_store,
                max_bundle_bytes=node.config.max_import_bundle_bytes,
            )
        )
    except BaseException:
        node.release_export_slot()
        raise

    def _cleanup_orphan(done_task: asyncio.Task[pathlib.Path]) -> None:
        if not done_task.cancelled() and done_task.exception() is None:
            done_task.result().unlink(missing_ok=True)
        node.release_export_slot()

    try:
        return await asyncio.shield(export_task)
    except asyncio.CancelledError:
        export_task.add_done_callback(_cleanup_orphan)
        raise
    except BaseException:
        node.release_export_slot()
        raise


@sovereignty_router.get("/export")
async def get_company_export(
    company_id: str,
    request: Request,
    mode: str = Query(default="declarative"),
) -> Response:
    """Export portable `.tar.gz` bundle (`declarative` or paused-only `snapshot`)."""
    node, mounted = _load_ctx(request, company_id)
    ctx = await read_verified_context(request)
    with mounted.db.write_tx() as tx:
        authenticate_company_in_tx(
            tx, mounted=mounted, node=node, ctx=ctx, required_roles=_OWNER_ONLY
        )
    _assert_export_mode_ready(mounted, mode=mode)
    tmp_dir = pathlib.Path(node.config.data_dir) / "tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    if not node.try_acquire_export_slot():
        raise RateLimitError(
            "export_concurrency_limit_exceeded",
            "Too many concurrent company exports in progress on this node; retry shortly.",
        )
    bundle_path = await _run_export_with_slot(
        node=node, mounted=mounted, company_id=company_id, mode=mode, tmp_dir=tmp_dir
    )

    cleaned = False

    def _cleanup_export_once() -> None:
        nonlocal cleaned
        if not cleaned:
            cleaned = True
            bundle_path.unlink(missing_ok=True)
            node.release_export_slot()

    async def _stream_export_file() -> AsyncIterator[bytes]:
        try:
            with bundle_path.open("rb") as fh:
                while chunk := await asyncio.to_thread(fh.read, 65_536):
                    yield chunk
        finally:
            _cleanup_export_once()

    disp = f'attachment; filename="sourdough-{company_id}-{mode}.tar.gz"'
    return _ManagedStreamResponse(
        _stream_export_file(),
        on_finish=_cleanup_export_once,
        media_type="application/gzip",
        headers={"Content-Disposition": disp, "X-Content-Type-Options": "nosniff"},
    )


@sovereignty_router.delete("", status_code=202)
async def delete_company_route(company_id: str, request: Request) -> JSONResponse:
    """Irreversibly delete company (`owner` step-up + `X-Confirm-Company-Slug`)."""
    node, mounted = _load_ctx(request, company_id)
    ctx = await read_verified_context(request)
    sandboxes: list[str] = []
    with mounted.db.write_tx() as tx:
        caller = _auth_owner_step_up(tx, mounted, node, ctx)
        deleted = delete_company_use_case(
            tx,
            caller=caller,
            confirm_slug=ctx.headers.confirm_slug,
            trace_id=ctx.trace_id,
            clock=node.clock,
            sandboxes_to_destroy=sandboxes,
        )
    mounted.supervisor.cancel_active_sessions("company_deleted")
    if sandboxes:
        await node.destroy_sandboxes(company_id, tuple(dict.fromkeys(sandboxes)))
    node.schedule_company_purge(company_id)
    return JSONResponse(
        status_code=202,
        content={"company_id": deleted.company_id, "status": deleted.status},
    )


def _is_sse_caller_still_active(mounted: MountedCompany, *, device_id: str, member_id: str) -> bool:
    with mounted.db.read_conn() as ro:
        dev = ro.fetchone(
            "SELECT revoked_at FROM member_devices WHERE device_id = ?;",
            (device_id,),
        )
        mem = ro.fetchone("SELECT status FROM members WHERE member_id = ?;", (member_id,))
        comp = get_company(ro)
    return (
        comp.status == "active"
        and dev is not None
        and dev["revoked_at"] is None
        and mem is not None
        and str(mem["status"]) == "active"
    )


_SSE_KEEPALIVE_SECONDS = 15.0


class _ManagedStreamResponse(StreamingResponse):
    """StreamingResponse guaranteeing slot/temp cleanup even on pre-iteration client abort."""

    def __init__(
        self,
        content: AsyncIterator[str] | AsyncIterator[bytes],
        *,
        on_finish: Callable[[], None],
        media_type: str,
        headers: Mapping[str, str],
    ) -> None:
        super().__init__(content, media_type=media_type, headers=dict(headers))
        self._on_finish = on_finish

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            self._on_finish()


async def _iter_sse_frames(
    *,
    mounted: MountedCompany,
    request: Request,
    device_id: str,
    member_id: str,
    on_finish: Callable[[], None],
) -> AsyncIterator[str]:
    sub = mounted.event_bus.subscribe()

    async def _read_next() -> BusEvent:
        return await anext(sub)

    next_ev_task: asyncio.Task[BusEvent] | None = None
    try:
        yield "event: connected\ndata: {}\n\n"
        while not await request.is_disconnected():
            if next_ev_task is None:
                next_ev_task = asyncio.create_task(_read_next())
            done, _ = await asyncio.wait({next_ev_task}, timeout=_SSE_KEEPALIVE_SECONDS)
            if not done:
                if not _is_sse_caller_still_active(
                    mounted, device_id=device_id, member_id=member_id
                ):
                    break
                yield ": keepalive\n\n"
                continue
            finished = next_ev_task
            next_ev_task = None
            try:
                ev = finished.result()
            except StopAsyncIteration:
                break
            if not _is_sse_caller_still_active(mounted, device_id=device_id, member_id=member_id):
                break
            yield f"event: {ev.event}\ndata: {json.dumps(ev.data, sort_keys=True)}\n\n"
    finally:
        if next_ev_task is not None and not next_ev_task.done():
            next_ev_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, StopAsyncIteration):
                await next_ev_task
        await sub.aclose()
        on_finish()


@sovereignty_router.get("/events")
async def stream_company_events(company_id: str, request: Request) -> StreamingResponse:
    """Signed `fetch()` ephemeral SSE stream tearing down immediately on revocation."""
    node, mounted = _load_ctx(request, company_id)
    ctx = await read_verified_context(request)
    with mounted.db.write_tx() as tx:
        caller = authenticate_company_in_tx(tx, mounted=mounted, node=node, ctx=ctx)
        device_id = caller.device.device_id
        member_id = caller.member.member_id
        device_key = caller.device.public_key_ed25519

    node.acquire_sse_slot(company_id=company_id, device_key=device_key)
    released = False

    def _release_once() -> None:
        nonlocal released
        if not released:
            released = True
            node.release_sse_slot(company_id=company_id, device_key=device_key)

    return _ManagedStreamResponse(
        _iter_sse_frames(
            mounted=mounted,
            request=request,
            device_id=device_id,
            member_id=member_id,
            on_finish=_release_once,
        ),
        on_finish=_release_once,
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@sovereignty_router.post("/auth/challenge", response_model=StepUpChallengeResponse)
async def post_auth_challenge(
    company_id: str,
    request: Request,
    body: StepUpChallengeRequest,
) -> StepUpChallengeResponse:
    """Mint a 60s single-use owner step-up challenge bound to an exact mutation."""
    node, mounted = _load_ctx(request, company_id)
    ctx = await read_verified_context(request)
    with mounted.db.write_tx() as tx:
        caller = authenticate_company_in_tx(
            tx, mounted=mounted, node=node, ctx=ctx, required_roles=_OWNER_ONLY
        )
        chg = mint_step_up_challenge(
            tx,
            caller=caller,
            method=body.method,
            path_and_query=body.path_and_query,
            body_sha256=body.body_sha256,
            confirm_slug_header=body.confirm_slug_header,
            clock=node.clock,
        )
    return StepUpChallengeResponse(
        challenge_id=chg.challenge_id,
        nonce=chg.nonce,
        canonical_digest_sha256=chg.canonical_digest_sha256,
        expires_at=chg.expires_at,
    )


@sovereignty_router.post("/pair", status_code=201)
async def post_pair_redeem(
    company_id: str,
    request: Request,
    body: PairRedeemRequest,
) -> JSONResponse:
    """Redeem single-use pairing invite token with `sourdough-pair-v1` Ed25519 PoP."""
    node, mounted = _load_ctx(request, company_id)
    token_sha = sha256_hex(body.token.strip())
    pop_payload = canonical_pair_signing_payload(
        company_id=company_id,
        invite_token_sha256=token_sha,
        new_device_public_key_ed25519=body.new_device_public_key_ed25519,
        noise_handshake_hash=body.noise_handshake_hash,
    )
    if not verify_ed25519(
        body.new_device_public_key_ed25519,
        pop_payload,
        body.proof_of_possession_ed25519,
    ):
        raise AuthenticationError("invite_invalid", "Pairing proof-of-possession failed.")
    with mounted.db.write_tx() as tx:
        member, device = redeem_pairing_invite(
            tx,
            token_sha256=token_sha,
            new_device_public_key_ed25519=body.new_device_public_key_ed25519,
            device_name=body.device_name,
            device_kind=body.device_kind,
            clock=node.clock,
            step_up_credential_kind=body.step_up_credential_kind,
            step_up_credential_id=body.step_up_credential_id,
            step_up_public_key_cose=body.step_up_public_key_cose,
        )
        append_audit_event(
            tx,
            actor_type="member",
            actor_id=member.member_id,
            device_id=device.device_id,
            event_name="device.paired",
            target_ref=device.device_id,
            outcome="succeeded",
            trace_id=new_trace_id(),
            clock=node.clock,
        )
    return JSONResponse(
        status_code=201,
        content={"member": member_to_dict(member), "device": device_to_dict(device)},
    )


@sovereignty_router.post("/recover", status_code=201)
async def post_owner_recover(
    company_id: str,
    request: Request,
    body: RecoverOwnerRequest,
) -> JSONResponse:
    """Redeem offline Owner Recovery Key (`sourdough-recover-v1`)."""
    node, mounted = _load_ctx(request, company_id)
    raw_body = await request.body()
    ts = (request.headers.get("x-sourdough-timestamp") or "").strip()
    nonce = (request.headers.get("x-sourdough-nonce") or "").strip()
    sig = (request.headers.get("x-sourdough-signature") or "").strip()
    trace_id = (request.headers.get("x-trace-id") or "").strip() or new_trace_id()
    with mounted.db.write_tx() as tx:
        new_dev = apply_owner_recovery(
            tx,
            company_id=company_id,
            request=OwnerRecoveryRequest(
                recovery_public_key_ed25519=body.recovery_public_key_ed25519,
                target_owner_member_id=body.target_owner_member_id,
                new_device_public_key_ed25519=body.new_device_public_key_ed25519,
                device_name=body.device_name,
                device_kind=body.device_kind,
                revoke_device_ids=tuple(body.revoke_device_ids),
                revoke_all_other_devices=body.revoke_all_other_devices,
                new_owner_recovery_key_sha256=body.new_owner_recovery_key_sha256,
                step_up_credential_kind=body.step_up_credential_kind,
                step_up_credential_id=body.step_up_credential_id,
                step_up_public_key_cose=body.step_up_public_key_cose,
            ),
            raw_body=raw_body,
            timestamp_s=ts,
            nonce=nonce,
            signature_b64u=sig,
            trace_id=trace_id,
            clock=node.clock,
        )
    return JSONResponse(status_code=201, content={"device": device_to_dict(new_dev)})


@sovereignty_router.post("/recovery-key/rotate")
async def post_rotate_recovery_key(
    company_id: str,
    request: Request,
    body: RotateRecoveryKeyRequest,
) -> JSONResponse:
    """Atomically rotate `company.owner_recovery_key_sha256` (owner step-up)."""
    node, mounted = _load_ctx(request, company_id)
    ctx = await read_verified_context(request)
    with mounted.db.write_tx() as tx:
        caller = _auth_owner_step_up(tx, mounted, node, ctx)
        ver = rotate_owner_recovery(
            tx,
            caller=caller,
            new_owner_recovery_key_sha256=body.new_owner_recovery_key_sha256,
            trace_id=ctx.trace_id,
            clock=node.clock,
        )
    return JSONResponse(content={"company_id": company_id, "version": ver})


@sovereignty_router.get("/relay")
async def get_relay_config(company_id: str, request: Request) -> JSONResponse:
    """Inspect company E2EE Relay attachment and node public identity."""
    node, mounted = _load_ctx(request, company_id)
    ctx = await read_verified_context(request)
    with mounted.db.write_tx() as tx:
        authenticate_company_in_tx(tx, mounted=mounted, node=node, ctx=ctx)
        comp = get_company(tx)
    return JSONResponse(
        content={
            "company_id": comp.company_id,
            "relay_url": comp.relay_url,
            "node_id": comp.node_id,
            "node_public_key_ed25519": comp.node_public_key_ed25519,
        },
    )


@sovereignty_router.put("/relay")
async def put_relay_config(
    company_id: str,
    request: Request,
    body: RelayConfigRequest,
) -> JSONResponse:
    """Configure outbound E2EE Relay URL (owner step-up)."""
    node, mounted = _load_ctx(request, company_id)
    ctx = await read_verified_context(request)
    relay_url = body.relay_url.strip()
    with mounted.db.write_tx() as tx:
        caller = _auth_owner_step_up(tx, mounted, node, ctx)
        if not relay_url.startswith(("wss://", "https://")):
            raise ValidationError("invalid_relay_url", "relay_url must use wss:// or https://.")
        tx.execute(
            "UPDATE company SET relay_url = ?, version = version + 1 WHERE singleton = 1;",
            (relay_url,),
        )
        _audit_member(
            tx,
            caller,
            "relay.configured",
            company_id,
            ctx.trace_id,
            node.clock,
            {"relay_url": relay_url},
        )
        comp = get_company(tx)
    await node.configure_company_relay(company_id, comp.relay_url)
    return JSONResponse(
        content={
            "company_id": comp.company_id,
            "relay_url": comp.relay_url,
            "node_id": comp.node_id,
        },
    )


@sovereignty_router.delete("/relay")
async def delete_relay_config(company_id: str, request: Request) -> JSONResponse:
    """Detach outbound E2EE Relay transport."""
    node, mounted = _load_ctx(request, company_id)
    ctx = await read_verified_context(request)
    with mounted.db.write_tx() as tx:
        caller = authenticate_company_in_tx(
            tx, mounted=mounted, node=node, ctx=ctx, required_roles=_OWNER_ONLY
        )
        tx.execute(
            "UPDATE company SET relay_url = NULL, version = version + 1 WHERE singleton = 1;"
        )
        _audit_member(tx, caller, "relay.disconnected", company_id, ctx.trace_id, node.clock)
    await node.configure_company_relay(company_id, None)
    return JSONResponse(content={"company_id": company_id, "relay_url": None})


@sovereignty_router.post("/relay/claim-proof", response_model=RelayClaimProofResponse)
async def post_relay_claim_proof(
    company_id: str,
    request: Request,
    body: RelayClaimProofRequest,
) -> RelayClaimProofResponse:
    """Sign `"sourdough-relay-claim-v1"` PoP with server-only `node.key` (owner step-up)."""
    node, mounted = _load_ctx(request, company_id)
    ctx = await read_verified_context(request)
    with mounted.db.write_tx() as tx:
        _auth_owner_step_up(tx, mounted, node, ctx)
        comp = get_company(tx)
    payload = canonical_relay_claim_payload(
        relay_host=body.relay_host,
        node_id=comp.node_id,
        challenge_nonce=body.nonce,
        expires_at=body.expires_at,
    )
    sig = sign_ed25519(mounted.node_private_key_ed25519, payload)
    return RelayClaimProofResponse(
        company_id=comp.company_id,
        node_id=comp.node_id,
        node_public_key_ed25519=comp.node_public_key_ed25519,
        relay_host=body.relay_host,
        nonce=body.nonce,
        expires_at=body.expires_at,
        signature_ed25519=sig,
    )


@sovereignty_router.get("/members", response_model=PagedListResponse)
async def get_members_route(
    company_id: str,
    request: Request,
    cursor: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
) -> PagedListResponse:
    """List cursor-paginated company members."""
    node, mounted = _load_ctx(request, company_id)
    ctx = await read_verified_context(request)
    cur = _parse_keyset_cursor(cursor)
    where = "WHERE (created_at > ? OR (created_at = ? AND member_id > ?)) " if cur else ""
    params: tuple[str | int, ...] = (cur[0], cur[0], cur[1], limit + 1) if cur else (limit + 1,)
    sql = (
        f"SELECT member_id, created_at FROM members {where}"
        "ORDER BY created_at ASC, member_id ASC LIMIT ?;"
    )
    with mounted.db.write_tx() as tx:
        authenticate_company_in_tx(tx, mounted=mounted, node=node, ctx=ctx)
        page = tx.fetch_bounded(sql, params, max_rows=limit)
        items = [member_to_dict(get_member(tx, str(r["member_id"]))) for r in page.items]
    next_cursor = (
        f"{page.items[-1]['created_at']!s}|{page.items[-1]['member_id']!s}"
        if (page.has_more and page.items)
        else None
    )
    return PagedListResponse(items=items, next_cursor=next_cursor, has_more=page.has_more)


@sovereignty_router.patch("/members/{member_id}")
async def patch_member_route(
    company_id: str,
    member_id: str,
    request: Request,
    body: UpdateMemberRequest,
) -> JSONResponse:
    """Update member display name or role (owner step-up; enforces last-owner invariant)."""
    node, mounted = _load_ctx(request, company_id)
    ctx = await read_verified_context(request)
    with mounted.db.write_tx() as tx:
        caller = _auth_owner_step_up(tx, mounted, node, ctx)
        if body.display_name is not None:
            clean_name = body.display_name.strip()
            if not clean_name:
                raise ValidationError("invalid_display_name", "display_name must be non-empty.")
            tx.execute(
                "UPDATE members SET display_name = ? WHERE member_id = ?;",
                (clean_name, member_id),
            )
        updated = (
            update_member_role(tx, member_id=member_id, new_role=body.role, clock=node.clock)
            if body.role is not None
            else get_member(tx, member_id)
        )
        _audit_member(tx, caller, "member.updated", member_id, ctx.trace_id, node.clock)
    return JSONResponse(content=member_to_dict(updated))


@sovereignty_router.delete("/members/{member_id}")
async def delete_member_route(
    company_id: str,
    member_id: str,
    request: Request,
) -> JSONResponse:
    """Soft-revoke member and cascade revocation to devices and open invites (owner step-up)."""
    node, mounted = _load_ctx(request, company_id)
    ctx = await read_verified_context(request)
    with mounted.db.write_tx() as tx:
        caller = _auth_owner_step_up(tx, mounted, node, ctx)
        revoked = revoke_member(tx, member_id=member_id, clock=node.clock)
        _audit_member(tx, caller, "member.revoked", member_id, ctx.trace_id, node.clock)
    return JSONResponse(content=member_to_dict(revoked))


@sovereignty_router.get("/devices", response_model=PagedListResponse)
async def get_devices_route(
    company_id: str,
    request: Request,
    cursor: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
) -> PagedListResponse:
    """List cursor-paginated paired Ed25519 devices inside the company."""
    node, mounted = _load_ctx(request, company_id)
    ctx = await read_verified_context(request)
    cur = _parse_keyset_cursor(cursor)
    where = "WHERE (created_at > ? OR (created_at = ? AND device_id > ?)) " if cur else ""
    params: tuple[str | int, ...] = (cur[0], cur[0], cur[1], limit + 1) if cur else (limit + 1,)
    sql = f"SELECT * FROM member_devices {where}ORDER BY created_at ASC, device_id ASC LIMIT ?;"
    with mounted.db.write_tx() as tx:
        authenticate_company_in_tx(tx, mounted=mounted, node=node, ctx=ctx)
        page = tx.fetch_bounded(sql, params, max_rows=limit)
    items: list[dict[str, object]] = [
        {
            "device_id": str(r["device_id"]),
            "member_id": str(r["member_id"]),
            "name": str(r["name"]),
            "kind": str(r["kind"]),
            "public_key_ed25519": str(r["public_key_ed25519"]),
            "key_fingerprint_sha256": str(r["key_fingerprint_sha256"]),
            "step_up_capable": bool(r["step_up_capable"]),
            "step_up_credential_kind": str(r["step_up_credential_kind"]),
            "last_used_at": r["last_used_at"],
            "revoked_at": r["revoked_at"],
            "created_at": str(r["created_at"]),
        }
        for r in page.items
    ]
    next_cursor = (
        f"{page.items[-1]['created_at']!s}|{page.items[-1]['device_id']!s}"
        if (page.has_more and page.items)
        else None
    )
    return PagedListResponse(items=items, next_cursor=next_cursor, has_more=page.has_more)


@sovereignty_router.delete("/devices/{device_id}")
async def delete_device_route(
    company_id: str,
    device_id: str,
    request: Request,
) -> JSONResponse:
    """Soft-revoke a paired device (owner step-up required for another member's device)."""
    node, mounted = _load_ctx(request, company_id)
    ctx = await read_verified_context(request)
    with mounted.db.write_tx() as tx:
        caller = authenticate_company_in_tx(tx, mounted=mounted, node=node, ctx=ctx)
        target_row = tx.fetchone(
            "SELECT member_id FROM member_devices WHERE device_id = ?;",
            (device_id,),
        )
        is_other = (
            target_row is not None and str(target_row["member_id"]) != caller.member.member_id
        )
        if is_other:
            if caller.member.role != "owner":
                raise AuthorizationError(
                    "owner_required", "Only owners may revoke another member's device."
                )
            caller = upgrade_caller_step_up(tx, caller=caller, node=node, ctx=ctx)
        revoked = revoke_device(tx, device_id=device_id, clock=node.clock)
        _audit_member(tx, caller, "device.revoked", device_id, ctx.trace_id, node.clock)
    return JSONResponse(content=device_to_dict(revoked))


_INVITE_FIELDS: tuple[str, ...] = (
    "invite_id",
    "target_member_id",
    "invited_role",
    "invited_display_name",
    "created_by_member_id",
    "expires_at",
    "consumed_at",
    "revoked_at",
    "created_at",
)


@sovereignty_router.get("/pairing-invites", response_model=PagedListResponse)
async def get_invites_route(
    company_id: str,
    request: Request,
    cursor: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
) -> PagedListResponse:
    """List cursor-paginated pairing invites (metadata only; never exposing raw tokens)."""
    node, mounted = _load_ctx(request, company_id)
    ctx = await read_verified_context(request)
    cur = _parse_keyset_cursor(cursor)
    where = "WHERE (created_at < ? OR (created_at = ? AND invite_id < ?)) " if cur else ""
    params: tuple[str | int, ...] = (cur[0], cur[0], cur[1], limit + 1) if cur else (limit + 1,)
    sql = f"SELECT * FROM pairing_invites {where}ORDER BY created_at DESC, invite_id DESC LIMIT ?;"
    with mounted.db.write_tx() as tx:
        authenticate_company_in_tx(tx, mounted=mounted, node=node, ctx=ctx)
        page = tx.fetch_bounded(sql, params, max_rows=limit)
    items: list[dict[str, object]] = [{k: r[k] for k in _INVITE_FIELDS} for r in page.items]
    next_cursor = (
        f"{page.items[-1]['created_at']!s}|{page.items[-1]['invite_id']!s}"
        if (page.has_more and page.items)
        else None
    )
    return PagedListResponse(items=items, next_cursor=next_cursor, has_more=page.has_more)


@sovereignty_router.post("/pairing-invites", status_code=201)
async def post_invite_route(
    company_id: str,
    request: Request,
    body: CreatePairingInviteRequest,
) -> JSONResponse:
    """Create a short-TTL single-use pairing invite (owner step-up for owners & team invites)."""
    node, mounted = _load_ctx(request, company_id)
    ctx = await read_verified_context(request)
    with mounted.db.write_tx() as tx:
        caller = authenticate_company_in_tx(tx, mounted=mounted, node=node, ctx=ctx)
        needs_owner_stepup = (
            caller.member.role == "owner"
            or body.target_member_id is None
            or body.target_member_id != caller.member.member_id
        )
        if needs_owner_stepup:
            if caller.member.role != "owner":
                raise AuthorizationError(
                    "owner_required",
                    "Non-owners may only create personal pairing invites for themselves.",
                )
            caller = upgrade_caller_step_up(tx, caller=caller, node=node, ctx=ctx)
        raw_token = random_token_b64u(32)
        inv = create_pairing_invite(
            tx,
            created_by_member_id=caller.member.member_id,
            token_sha256=sha256_hex(raw_token),
            clock=node.clock,
            ttl_seconds=body.ttl_seconds,
            target_member_id=body.target_member_id,
            invited_role=body.invited_role,
            invited_display_name=body.invited_display_name,
        )
        _audit_member(tx, caller, "pairing_invite.created", inv.invite_id, ctx.trace_id, node.clock)
    out = invite_to_dict(inv)
    out["token"] = raw_token
    return JSONResponse(status_code=201, content=out)


@sovereignty_router.delete("/pairing-invites/{invite_id}")
async def delete_invite_route(company_id: str, invite_id: str, request: Request) -> JSONResponse:
    """Revoke an unconsumed pairing invite immediately (permitted while paused)."""
    node, mounted = _load_ctx(request, company_id)
    ctx = await read_verified_context(request)
    with mounted.db.write_tx() as tx:
        caller = authenticate_company_in_tx(tx, mounted=mounted, node=node, ctx=ctx)
        row = tx.fetchone("SELECT * FROM pairing_invites WHERE invite_id = ?;", (invite_id,))
        if row is None:
            raise NotFoundError("invite_not_found", f"Invite '{invite_id}' not found.")
        if (
            caller.member.role != "owner"
            and str(row["created_by_member_id"]) != caller.member.member_id
        ):
            raise AuthorizationError("owner_required", "Cannot revoke another member's invite.")
        now_iso = format_utc(node.clock.now_utc())
        tx.execute(
            "UPDATE pairing_invites SET revoked_at = COALESCE(revoked_at, ?) WHERE invite_id = ?;",
            (now_iso, invite_id),
        )
    return JSONResponse(content={"invite_id": invite_id, "revoked": True})
