"""L5 Write-Only Secrets CRUD and Honest Metrics routes."""

from __future__ import annotations

import json
from datetime import timedelta
from typing import TYPE_CHECKING

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse

from sourdough.api.auth_deps import (
    authenticate_company_in_tx,
    get_mounted_or_404,
    get_node,
    is_confidential_transport,
    parse_if_match_version,
    read_verified_context,
)
from sourdough.api.schemas import (
    CreateSecretRequest,
    PagedListResponse,
    RotateSecretRequest,
)
from sourdough.api.serializers import secret_to_dict
from sourdough.company.presence import compute_briefing
from sourdough.foundation.clock import FixedClock, format_utc, parse_utc
from sourdough.foundation.errors import (
    AuthenticationError,
    AuthorizationError,
    ConflictError,
    ValidationError,
)
from sourdough.foundation.types import sha256_hex
from sourdough.security.idempotency import (
    get_active_idempotency_key,
    insert_idempotency_key_once,
)
from sourdough.security.secrets import SecretRecord, get_secret

if TYPE_CHECKING:
    from collections.abc import Callable

    from sourdough.api.auth_deps import VerifiedRequestContext
    from sourdough.api.context import MountedCompany, NodeRuntime
    from sourdough.foundation.types import MemberRole
    from sourdough.platform.db.runtime import SqlWriteHandle
    from sourdough.security.auth import AuthenticatedCaller

_OWNER_ONLY: frozenset[MemberRole] = frozenset({"owner"})

secrets_metrics_router = APIRouter(
    prefix="/api/v1/companies/{company_id}", tags=["workspace-security"]
)


def _auth_owner_step_up(
    tx: SqlWriteHandle, mounted: MountedCompany, node: NodeRuntime, ctx: VerifiedRequestContext
) -> AuthenticatedCaller:
    return authenticate_company_in_tx(
        tx, mounted=mounted, node=node, ctx=ctx, required_roles=_OWNER_ONLY, require_step_up=True
    )


def _make_owner_tx_guard(caller: AuthenticatedCaller) -> Callable[[SqlWriteHandle], None]:
    def _guard(tx: SqlWriteHandle) -> None:
        mem = tx.fetchone(
            "SELECT role, status FROM members WHERE member_id = ?;", (caller.member.member_id,)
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
                "device_revoked", "Authenticated member or device is inactive."
            )
        if str(mem["role"]) != "owner":
            raise AuthorizationError("owner_required", "Owner role required for secret mutation.")

    return _guard


def _parse_keyset_cursor(cursor: str | None) -> tuple[str, str] | None:
    if cursor is None:
        return None
    left, sep, right = cursor.partition("|")
    if not sep or not left or not right:
        raise ValidationError("invalid_cursor", f"Malformed pagination cursor: {cursor!r}")
    return left, right


class _IdempotentReplayError(Exception):
    def __init__(self, payload: dict[str, object]) -> None:
        super().__init__("idempotent_replay")
        self.payload = payload


def _lookup_secret_idempotency(
    tx: SqlWriteHandle, *, dedupe_key: str, req_sha: str, node: NodeRuntime
) -> dict[str, object] | None:
    existing = get_active_idempotency_key(
        tx, scope_kind="api", dedupe_key=dedupe_key, clock=node.clock
    )
    if existing is None:
        return None
    if existing.request_sha256 != req_sha:
        raise ConflictError(
            "idempotency_key_conflict", "Idempotency-Key reused with a different request payload."
        )
    if existing.response_json is not None:
        parsed = json.loads(existing.response_json)
        if isinstance(parsed, dict):
            return parsed
    return None


@secrets_metrics_router.get("/secrets", response_model=PagedListResponse)
async def get_secrets_route(
    company_id: str,
    request: Request,
    cursor: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
) -> PagedListResponse:
    """List cursor-paginated metadata-only company Secrets (owner only; zero plaintext)."""
    node = get_node(request)
    mounted = get_mounted_or_404(node, company_id)
    ctx = await read_verified_context(request)
    cur_pair = _parse_keyset_cursor(cursor)
    with mounted.db.write_tx() as tx:
        authenticate_company_in_tx(
            tx, mounted=mounted, node=node, ctx=ctx, required_roles=_OWNER_ONLY
        )
        if cur_pair is not None:
            page = tx.fetch_bounded(
                "SELECT secret_id, created_at FROM secrets "
                "WHERE created_at < ? OR (created_at = ? AND secret_id < ?) "
                "ORDER BY created_at DESC, secret_id DESC;",
                (cur_pair[0], cur_pair[0], cur_pair[1]),
                max_rows=limit,
            )
        else:
            page = tx.fetch_bounded(
                "SELECT secret_id, created_at FROM secrets "
                "ORDER BY created_at DESC, secret_id DESC;",
                max_rows=limit,
            )
        items = [secret_to_dict(get_secret(tx, str(r["secret_id"]))) for r in page.items]
    next_cursor = (
        f"{page.items[-1]['created_at']!s}|{page.items[-1]['secret_id']!s}"
        if (page.has_more and page.items)
        else None
    )
    return PagedListResponse(items=items, next_cursor=next_cursor, has_more=page.has_more)


@secrets_metrics_router.post("/secrets", status_code=201)
async def post_secret_route(
    company_id: str,
    request: Request,
    body: CreateSecretRequest,
) -> JSONResponse:
    """Create write-only Secret in encrypted vault (owner step-up, Idempotency-Key safe)."""
    node = get_node(request)
    if not is_confidential_transport(request, node.config):
        raise AuthorizationError(
            "tls_required_for_secrets",
            "Secret creation transmits plaintext credentials and requires confidential transport.",
        )
    mounted = get_mounted_or_404(node, company_id)
    ctx = await read_verified_context(request)
    header_key = (request.headers.get("idempotency-key") or "").strip()
    req_sha = sha256_hex(ctx.body)
    with mounted.db.write_tx() as tx:
        caller = _auth_owner_step_up(tx, mounted, node, ctx)
        dedupe_key = (
            f"{caller.member.member_id}:{ctx.method}:{request.url.path}:{header_key}"
            if header_key
            else ""
        )
        if dedupe_key:
            cached = _lookup_secret_idempotency(
                tx, dedupe_key=dedupe_key, req_sha=req_sha, node=node
            )
            if cached is not None:
                return JSONResponse(status_code=201, content=cached)
    owner_guard = _make_owner_tx_guard(caller)

    def _auth_and_idem(tx: SqlWriteHandle) -> None:
        owner_guard(tx)
        if dedupe_key:
            replay = _lookup_secret_idempotency(
                tx, dedupe_key=dedupe_key, req_sha=req_sha, node=node
            )
            if replay is not None:
                raise _IdempotentReplayError(replay)

    def _record_idem(tx: SqlWriteHandle, created: SecretRecord) -> None:
        if dedupe_key:
            insert_idempotency_key_once(
                tx,
                scope_kind="api",
                dedupe_key=dedupe_key,
                ttl_seconds=86_400,
                clock=node.clock,
                request_sha256=req_sha,
                response_status=201,
                response_json=json.dumps(secret_to_dict(created), sort_keys=True),
            )

    try:
        rec = mounted.secret_service.create_secret(
            name=body.name,
            plaintext=body.value,
            connector_id=body.connector_id,
            actor_id=caller.member.member_id,
            device_id=caller.device.device_id,
            trace_id=ctx.trace_id,
            authorize_in_tx=_auth_and_idem,
            on_committed_in_tx=_record_idem,
        )
    except _IdempotentReplayError as replay:
        return JSONResponse(status_code=201, content=replay.payload)
    mounted.scrubber.register(body.value)
    return JSONResponse(status_code=201, content=secret_to_dict(rec))


@secrets_metrics_router.post("/secrets/{secret_id}/rotate")
async def post_rotate_secret(
    company_id: str,
    secret_id: str,
    request: Request,
    body: RotateSecretRequest,
) -> JSONResponse:
    """Rotate Secret or rebind `awaiting_rebind -> active` with version CAS (owner step-up)."""
    node = get_node(request)
    if not is_confidential_transport(request, node.config):
        raise AuthorizationError(
            "tls_required_for_secrets",
            "Secret rotation transmits plaintext credentials and requires confidential transport.",
        )
    mounted = get_mounted_or_404(node, company_id)
    ctx = await read_verified_context(request)
    expected_ver = parse_if_match_version(request, body.version)
    with mounted.db.write_tx() as tx:
        caller = _auth_owner_step_up(tx, mounted, node, ctx)
    rec = mounted.secret_service.rotate_secret(
        secret_id=secret_id,
        expected_version=expected_ver,
        plaintext=body.value,
        actor_id=caller.member.member_id,
        device_id=caller.device.device_id,
        trace_id=ctx.trace_id,
        authorize_in_tx=_make_owner_tx_guard(caller),
    )
    mounted.scrubber.register(body.value)
    return JSONResponse(content=secret_to_dict(rec))


@secrets_metrics_router.delete("/secrets/{secret_id}")
async def delete_secret_route(company_id: str, secret_id: str, request: Request) -> JSONResponse:
    """Revoke Secret immediately (owner step-up; permitted while paused)."""
    node = get_node(request)
    mounted = get_mounted_or_404(node, company_id)
    ctx = await read_verified_context(request)
    with mounted.db.write_tx() as tx:
        caller = _auth_owner_step_up(tx, mounted, node, ctx)
    rec = mounted.secret_service.revoke_secret(
        secret_id=secret_id,
        actor_id=caller.member.member_id,
        device_id=caller.device.device_id,
        trace_id=ctx.trace_id,
        authorize_in_tx=_make_owner_tx_guard(caller),
    )
    return JSONResponse(content=secret_to_dict(rec))


@secrets_metrics_router.get("/metrics")
async def get_metrics_route(
    company_id: str,
    request: Request,
    window_start_at: str | None = Query(default=None),
    window_end_at: str | None = Query(default=None),
) -> JSONResponse:
    """Return honest time-windowed autonomy, outcome breakout, and spend metrics."""
    node = get_node(request)
    mounted = get_mounted_or_404(node, company_id)
    ctx = await read_verified_context(request)
    eff_clock = node.clock
    eff_since = window_start_at
    if window_end_at is not None:
        try:
            end_dt = parse_utc(window_end_at)
        except ValueError as exc:
            raise ValidationError(
                "invalid_metrics_window", f"Invalid window_end_at timestamp: {window_end_at!r}"
            ) from exc
        if window_start_at is not None:
            try:
                start_dt = parse_utc(window_start_at)
            except ValueError as exc:
                raise ValidationError(
                    "invalid_metrics_window",
                    f"Invalid window_start_at timestamp: {window_start_at!r}",
                ) from exc
            if end_dt < start_dt:
                raise ValidationError(
                    "invalid_metrics_window", "window_end_at must be >= window_start_at."
                )
        else:
            eff_since = format_utc(end_dt - timedelta(days=7))
        eff_clock = FixedClock(end_dt)
    with mounted.db.write_tx() as tx:
        caller = authenticate_company_in_tx(tx, mounted=mounted, node=node, ctx=ctx)
        briefing = compute_briefing(
            tx,
            member_id=caller.member.member_id,
            clock=eff_clock,
            since_override=eff_since,
        )
        since_iso = str(briefing["since"])
        end_iso = str(briefing["as_of"])
        counts_row = tx.fetchone(
            "SELECT "
            "  COALESCE(SUM(CASE WHEN rollback_ref IS NOT NULL THEN 1 ELSE 0 END), 0) AS m_cnt, "
            "  COALESCE(SUM(CASE "
            "    WHEN rollback_ref IS NOT NULL "
            "     AND json_valid(merge_receipt_json) = 1 "
            "     AND json_type(merge_receipt_json, '$.checks_executed') = 'integer' "
            "     AND CAST(json_extract(merge_receipt_json, '$.checks_executed') AS INTEGER) > 0 "
            "    THEN 1 ELSE 0 END), 0) AS verified_cnt, "
            "  COALESCE(SUM(CASE WHEN rollback_ref IS NULL THEN 1 ELSE 0 END), 0) AS zero_diff_cnt "
            "FROM tasks WHERE status = 'done' AND completed_at > ? AND completed_at <= ?;",
            (since_iso, end_iso),
        )
    merged_cnt = int(counts_row["m_cnt"] or 0) if counts_row is not None else 0
    verified_cnt = int(counts_row["verified_cnt"] or 0) if counts_row is not None else 0
    zero_diff_cnt = int(counts_row["zero_diff_cnt"] or 0) if counts_row is not None else 0
    return JSONResponse(
        content={
            "vital_signs": briefing["vital_signs"],
            "budget": briefing["budget"],
            "check_verified_merges_count": verified_cnt,
            "unchecked_merges_count": max(0, merged_cnt - verified_cnt),
            "zero_diff_completions_count": zero_diff_cnt,
        },
    )
