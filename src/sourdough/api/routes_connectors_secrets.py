"""L5 Connectors, Inbound Webhooks, Secrets, and Metrics routes."""

from __future__ import annotations

import hashlib
import hmac
from datetime import datetime, timedelta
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
    run_idempotent_post,
)
from sourdough.api.schemas import (
    CreateConnectorRequest,
    CreateSecretRequest,
    PagedListResponse,
    RotateSecretRequest,
    UpdateConnectorRequest,
)
from sourdough.api.serializers import connector_to_dict, secret_to_dict
from sourdough.company.presence import compute_briefing
from sourdough.company.tasks import create_task, prepare_task_creation_git_context
from sourdough.company.triggers import (
    TriggerRecord,
    current_fires_today,
    list_triggers,
    resolve_max_fires_per_day,
    resolve_min_interval_seconds,
)
from sourdough.foundation.clock import format_utc, parse_utc, utc_date_str
from sourdough.foundation.errors import (
    AuthenticationError,
    AuthorizationError,
    ConflictError,
    NotFoundError,
    PayloadTooLargeError,
)
from sourdough.foundation.ids import new_trace_id
from sourdough.platform.sovereignty import get_company
from sourdough.security.gateway import (
    connector_destination_fingerprint,
    create_connector,
    get_connector,
    list_connectors,
    update_connector,
)
from sourdough.security.idempotency import insert_idempotency_key_once
from sourdough.security.secrets import list_secrets

if TYPE_CHECKING:
    from sourdough.api.context import MountedCompany
    from sourdough.foundation.types import ConnectorStatus, MemberRole
    from sourdough.platform.db.runtime import SqlWriteHandle

_OWNER_ONLY: frozenset[MemberRole] = frozenset({"owner"})
_WEBHOOK_MAX_SKEW_SECONDS = 300

connectors_secrets_router = APIRouter(
    prefix="/api/v1/companies/{company_id}", tags=["workspace-security"]
)


# ---------------------------------------------------------------------------
# Connectors & Inbound Channel Webhooks
# ---------------------------------------------------------------------------


@connectors_secrets_router.get("/connectors", response_model=PagedListResponse)
async def get_connectors_route(company_id: str, request: Request) -> PagedListResponse:
    """List registered external Connectors."""
    node = get_node(request)
    mounted = get_mounted_or_404(node, company_id)
    ctx = await read_verified_context(request)
    with mounted.db.write_tx() as tx:
        authenticate_company_in_tx(tx, mounted=mounted, node=node, ctx=ctx)
        page = list_connectors(tx)
        items = [connector_to_dict(c) for c in page.items]
    return PagedListResponse(items=items, has_more=page.has_more)


@connectors_secrets_router.post("/connectors", status_code=201)
async def post_connector_route(
    company_id: str,
    request: Request,
    body: CreateConnectorRequest,
) -> JSONResponse:
    """Register external Connector (owner step-up; channel defaults strictly to waiting_on_you)."""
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
        if get_company(tx).paused:
            raise ConflictError("company_paused", "Cannot add connectors while paused.")
        cfg = dict(body.config)
        if body.kind == "channel" and "outbound_events" not in cfg:
            cfg["outbound_events"] = ["waiting_on_you"]

        def _do() -> dict[str, object]:
            conn = create_connector(
                tx, slug=body.slug, kind=body.kind, config=cfg, clock=node.clock
            )
            return connector_to_dict(conn)

        result = run_idempotent_post(
            tx, request=request, caller=caller, ctx=ctx, node=node, execute=_do
        )
    return JSONResponse(status_code=201, content=result)


@connectors_secrets_router.patch("/connectors/{connector_id}")
async def patch_connector_route(
    company_id: str,
    connector_id: str,
    request: Request,
    body: UpdateConnectorRequest,
) -> JSONResponse:
    """Update Connector config/status with version CAS and secret-rebind safety check."""
    node = get_node(request)
    mounted = get_mounted_or_404(node, company_id)
    ctx = await read_verified_context(request)
    expected_ver = parse_if_match_version(request, body.version)
    with mounted.db.write_tx() as tx:
        authenticate_company_in_tx(
            tx,
            mounted=mounted,
            node=node,
            ctx=ctx,
            required_roles=_OWNER_ONLY,
            require_step_up=True,
        )
        comp = get_company(tx)
        if comp.paused and (body.config is not None or body.status != "disabled"):
            raise ConflictError(
                "company_paused",
                "Only disabling a connector is permitted while company is paused.",
            )
        current = get_connector(tx, connector_id)
        if body.config is not None and (
            connector_destination_fingerprint(current.kind, body.config)
            != connector_destination_fingerprint(current.kind, current.config)
            or body.config.get("allowed_hosts") != current.config.get("allowed_hosts")
        ):
            sec_hit = tx.fetchone(
                "SELECT 1 AS h FROM secrets "
                "WHERE connector_id = ? AND status <> 'revoked' LIMIT 1;",
                (connector_id,),
            )
            if sec_hit is not None:
                raise ConflictError(
                    "connector_has_active_secrets",
                    "Revoke attached secrets before changing connector destination or "
                    "allowed_hosts.",
                )
        st: ConnectorStatus | None = None
        if body.status == "active":
            st = "active"
        elif body.status == "disabled":
            st = "disabled"
        updated = update_connector(
            tx,
            connector_id=connector_id,
            expected_version=expected_ver,
            config=body.config,
            status=st,
            clock=node.clock,
        )
    return JSONResponse(content=connector_to_dict(updated))


@connectors_secrets_router.post("/connectors/{connector_id}/disable")
async def post_disable_connector(
    company_id: str, connector_id: str, request: Request
) -> JSONResponse:
    """Immediately disable a Connector during incidents (permitted while paused)."""
    node = get_node(request)
    mounted = get_mounted_or_404(node, company_id)
    ctx = await read_verified_context(request)
    with mounted.db.write_tx() as tx:
        authenticate_company_in_tx(
            tx, mounted=mounted, node=node, ctx=ctx, required_roles=_OWNER_ONLY
        )
        cur = get_connector(tx, connector_id)
        updated = update_connector(
            tx,
            connector_id=connector_id,
            expected_version=cur.version,
            status="disabled",
            clock=node.clock,
        )
    return JSONResponse(content=connector_to_dict(updated))


@connectors_secrets_router.delete("/connectors/{connector_id}")
async def delete_connector_route(
    company_id: str, connector_id: str, request: Request
) -> JSONResponse:
    """Delete Connector once zero unrevoked secrets and zero active actions remain."""
    node = get_node(request)
    mounted = get_mounted_or_404(node, company_id)
    ctx = await read_verified_context(request)
    with mounted.db.write_tx() as tx:
        authenticate_company_in_tx(
            tx, mounted=mounted, node=node, ctx=ctx, required_roles=_OWNER_ONLY
        )
        sec_hit = tx.fetchone(
            "SELECT 1 AS h FROM secrets WHERE connector_id = ? AND status <> 'revoked' LIMIT 1;",
            (connector_id,),
        )
        if sec_hit is not None:
            raise ConflictError(
                "connector_has_active_secrets",
                "Revoke all attached secrets before deleting connector.",
            )
        ea_hit = tx.fetchone(
            "SELECT 1 AS h FROM external_actions WHERE connector_id = ? "
            "AND status IN ('held', 'executing', 'unknown') LIMIT 1;",
            (connector_id,),
        )
        if ea_hit is not None:
            raise ConflictError(
                "active_external_actions_unresolved",
                "Resolve active external actions before deleting connector.",
            )
        now_iso = format_utc(node.clock.now_utc())
        tx.execute(
            "UPDATE triggers SET status = 'cancelled', updated_at = ? "
            "WHERE connector_id = ? AND status <> 'cancelled';",
            (now_iso, connector_id),
        )
        tx.execute("DELETE FROM connectors WHERE connector_id = ?;", (connector_id,))
    return JSONResponse(content={"connector_id": connector_id, "deleted": True})


def _load_webhook_channel_secret(
    mounted: MountedCompany, *, company_id: str, connector_id: str
) -> tuple[str, str]:
    with mounted.db.read_conn() as ro:
        try:
            conn = get_connector(ro, connector_id)
        except NotFoundError as exc:
            raise AuthenticationError(
                "invalid_webhook_auth", "Webhook authentication failed."
            ) from exc
        if conn.kind != "channel" or conn.status != "active":
            raise AuthenticationError("invalid_webhook_auth", "Webhook authentication failed.")
        sec_row = ro.fetchone(
            "SELECT store_ref FROM secrets WHERE connector_id = ? AND status = 'active' "
            "ORDER BY created_at DESC LIMIT 1;",
            (connector_id,),
        )
    if sec_row is None or sec_row["store_ref"] is None:
        raise AuthenticationError("invalid_webhook_auth", "Webhook authentication failed.")
    try:
        secret_val = mounted.secret_store.get(company_id, str(sec_row["store_ref"]))
    except NotFoundError as exc:
        raise AuthenticationError("invalid_webhook_auth", "Webhook authentication failed.") from exc
    return conn.slug, secret_val


@connectors_secrets_router.post("/connectors/{connector_id}/webhook", status_code=202)
async def post_connector_webhook(
    company_id: str, connector_id: str, request: Request
) -> JSONResponse:
    """Inbound channel webhook authenticated strictly via constant-time HMAC + timestamp."""
    node = get_node(request)
    mounted = get_mounted_or_404(node, company_id)
    raw_body = await request.body()
    if len(raw_body) > node.config.max_webhook_body_bytes:
        raise PayloadTooLargeError(
            "webhook_payload_too_large", "Inbound webhook body exceeds max_webhook_body_bytes."
        )
    ts_hdr = (request.headers.get("x-sourdough-webhook-timestamp") or "").strip()
    sig_hdr = (request.headers.get("x-sourdough-webhook-signature") or "").strip()
    conn_slug, secret_val = _load_webhook_channel_secret(
        mounted, company_id=company_id, connector_id=connector_id
    )
    verified_ts = _verify_hmac_timestamp(
        raw_body=raw_body,
        timestamp_header=ts_hdr,
        signature_header=sig_hdr,
        shared_secret=secret_val,
        now_epoch=int(node.clock.now_utc().timestamp()),
    )
    dedupe = hashlib.sha256(f"{connector_id}:{verified_ts}:".encode("ascii") + raw_body).hexdigest()
    git_ctx = prepare_task_creation_git_context(mounted.git, company_id=company_id)
    with mounted.db.write_tx() as tx:
        comp = get_company(tx)
        if comp.paused:
            return JSONResponse(status_code=202, content={"accepted": True, "paused": True})
        fresh = insert_idempotency_key_once(
            tx,
            scope_kind="webhook",
            dedupe_key=dedupe,
            ttl_seconds=86_400,
            clock=node.clock,
        )
        if not fresh:
            return JSONResponse(status_code=202, content={"accepted": True, "duplicate": True})
        trigs = [
            t
            for t in list_triggers(tx, kind="event", limit=500).items
            if t.connector_id == connector_id and t.status == "active"
        ]
        now_dt = node.clock.now_utc()
        now_iso = format_utc(now_dt)
        day_str = utc_date_str(now_dt)
        spawned: list[str] = []
        coalesced: list[str] = []
        for tr in trigs:
            fires_so_far = current_fires_today(tr, day_str)
            max_per_day = resolve_max_fires_per_day(
                tr,
                default_learning_max=comp.policy.learning_bounds.max_learning_fires_per_day,
            )
            if _should_coalesce_event_trigger(
                tx,
                tr=tr,
                now_dt=now_dt,
                max_active_tasks=node.config.max_active_tasks_per_company,
            ):
                tx.execute(
                    "UPDATE triggers SET coalesced_since = COALESCE(coalesced_since, ?), "
                    "updated_at = ? WHERE trigger_id = ?;",
                    (now_iso, now_iso, tr.trigger_id),
                )
                coalesced.append(tr.trigger_id)
                continue
            if max_per_day is not None and fires_so_far >= max_per_day:
                continue
            ag_row = tx.fetchone(
                "SELECT status FROM agents WHERE agent_id = ?;", (tr.owner_agent_id,)
            )
            if ag_row is None or str(ag_row["status"]) != "active":
                continue
            task, _ = create_task(
                tx,
                git_context=git_ctx,
                title=f"Inbound event from {conn_slug}",
                description=mounted.scrubber.scrub_text(
                    raw_body.decode("utf-8", errors="replace")[:4000]
                ),
                owner_agent_id=tr.owner_agent_id,
                priority_lane=tr.priority_lane,
                trigger_id=tr.trigger_id,
                clock=node.clock,
                config=node.config,
                actor_type="system",
                actor_id=connector_id,
                trace_id=new_trace_id(),
                initial_prompt_provenance="untrusted_external",
                scrubber=mounted.scrubber,
            )
            tx.execute(
                "UPDATE triggers SET fires_today = ?, fires_window_date = ?, last_fired_at = ?, "
                "coalesced_since = NULL, updated_at = ? WHERE trigger_id = ?;",
                (fires_so_far + 1, day_str, now_iso, now_iso, tr.trigger_id),
            )
            spawned.append(task.task_id)
    return JSONResponse(
        status_code=202,
        content={"accepted": True, "task_ids": spawned, "coalesced_trigger_ids": coalesced},
    )


def _is_event_trigger_within_min_interval(tr: TriggerRecord, now_dt: datetime) -> bool:
    min_interval = resolve_min_interval_seconds(tr)
    if min_interval is None or tr.last_fired_at is None:
        return False
    return now_dt < parse_utc(tr.last_fired_at) + timedelta(seconds=min_interval)


def _should_coalesce_event_trigger(
    tx: SqlWriteHandle,
    *,
    tr: TriggerRecord,
    now_dt: datetime,
    max_active_tasks: int,
) -> bool:
    active_task = tx.fetchone(
        "SELECT task_id FROM tasks WHERE trigger_id = ? "
        "AND status NOT IN ('done', 'cancelled') LIMIT 1;",
        (tr.trigger_id,),
    )
    if active_task is not None or _is_event_trigger_within_min_interval(tr, now_dt):
        return True
    active_cnt_row = tx.fetchone(
        "SELECT COUNT(*) AS c FROM tasks WHERE status NOT IN ('done', 'cancelled');"
    )
    return active_cnt_row is not None and int(active_cnt_row["c"] or 0) >= max_active_tasks


def _verify_hmac_timestamp(
    *,
    raw_body: bytes,
    timestamp_header: str,
    signature_header: str,
    shared_secret: str,
    now_epoch: int,
) -> int:
    if not (timestamp_header and signature_header and shared_secret):
        raise AuthenticationError("invalid_webhook_auth", "Webhook authentication failed.")
    if (
        not timestamp_header.isascii()
        or not timestamp_header.isdigit()
        or (len(timestamp_header) > 1 and timestamp_header.startswith("0"))
    ):
        raise AuthenticationError("invalid_webhook_auth", "Webhook authentication failed.")
    ts_val = int(timestamp_header)
    if abs(now_epoch - ts_val) > _WEBHOOK_MAX_SKEW_SECONDS:
        raise AuthenticationError("invalid_webhook_auth", "Webhook authentication failed.")
    signed = f"{ts_val}.".encode("ascii") + raw_body
    expected = hmac.new(shared_secret.encode("utf-8"), signed, hashlib.sha256).hexdigest()
    provided = signature_header.removeprefix("sha256=").lower()
    if not hmac.compare_digest(expected, provided):
        raise AuthenticationError("invalid_webhook_auth", "Webhook authentication failed.")
    return ts_val


# ---------------------------------------------------------------------------
# Secrets, Audit & Metrics
# ---------------------------------------------------------------------------


@connectors_secrets_router.get("/secrets", response_model=PagedListResponse)
async def get_secrets_route(company_id: str, request: Request) -> PagedListResponse:
    """List metadata-only company Secrets (owner only; zero plaintext)."""
    node = get_node(request)
    mounted = get_mounted_or_404(node, company_id)
    ctx = await read_verified_context(request)
    with mounted.db.write_tx() as tx:
        authenticate_company_in_tx(
            tx, mounted=mounted, node=node, ctx=ctx, required_roles=_OWNER_ONLY
        )
        page = list_secrets(tx, include_revoked=True)
        items = [secret_to_dict(s) for s in page.items]
    return PagedListResponse(items=items, has_more=page.has_more)


@connectors_secrets_router.post("/secrets", status_code=201)
async def post_secret_route(
    company_id: str,
    request: Request,
    body: CreateSecretRequest,
) -> JSONResponse:
    """Create write-only Secret in encrypted vault (owner step-up)."""
    node = get_node(request)
    if not is_confidential_transport(request, node.config):
        raise AuthorizationError(
            "tls_required_for_secrets",
            "Secret creation transmits plaintext credentials and requires confidential transport.",
        )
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
    rec = mounted.secret_service.create_secret(
        name=body.name,
        plaintext=body.value,
        connector_id=body.connector_id,
        actor_id=caller.member.member_id,
        device_id=caller.device.device_id,
        trace_id=ctx.trace_id,
    )
    mounted.scrubber.register(body.value)
    return JSONResponse(status_code=201, content=secret_to_dict(rec))


@connectors_secrets_router.post("/secrets/{secret_id}/rotate")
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
        caller = authenticate_company_in_tx(
            tx,
            mounted=mounted,
            node=node,
            ctx=ctx,
            required_roles=_OWNER_ONLY,
            require_step_up=True,
        )
    rec = mounted.secret_service.rotate_secret(
        secret_id=secret_id,
        expected_version=expected_ver,
        plaintext=body.value,
        actor_id=caller.member.member_id,
        device_id=caller.device.device_id,
        trace_id=ctx.trace_id,
    )
    mounted.scrubber.register(body.value)
    return JSONResponse(content=secret_to_dict(rec))


@connectors_secrets_router.delete("/secrets/{secret_id}")
async def delete_secret_route(company_id: str, secret_id: str, request: Request) -> JSONResponse:
    """Revoke Secret immediately (owner step-up; permitted while paused)."""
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
    rec = mounted.secret_service.revoke_secret(
        secret_id=secret_id,
        actor_id=caller.member.member_id,
        device_id=caller.device.device_id,
        trace_id=ctx.trace_id,
    )
    return JSONResponse(content=secret_to_dict(rec))


@connectors_secrets_router.get("/metrics")
async def get_metrics_route(
    company_id: str,
    request: Request,
    window_start_at: str | None = Query(default=None),
) -> JSONResponse:
    """Return honest time-windowed autonomy, outcome breakout, and spend metrics."""
    node = get_node(request)
    mounted = get_mounted_or_404(node, company_id)
    ctx = await read_verified_context(request)
    with mounted.db.write_tx() as tx:
        caller = authenticate_company_in_tx(tx, mounted=mounted, node=node, ctx=ctx)
        briefing = compute_briefing(
            tx,
            member_id=caller.member.member_id,
            clock=node.clock,
            since_override=window_start_at,
        )
    return JSONResponse(
        content={
            "vital_signs": briefing["vital_signs"],
            "budget": briefing["budget"],
            "check_verified_merges_count": len(
                briefing["check_verified_merges"]
                if isinstance(briefing["check_verified_merges"], list)
                else []
            ),
            "unchecked_merges_count": len(
                briefing["unchecked_merges"]
                if isinstance(briefing["unchecked_merges"], list)
                else []
            ),
            "zero_diff_completions_count": len(
                briefing["zero_diff_completions"]
                if isinstance(briefing["zero_diff_completions"], list)
                else []
            ),
        },
    )
