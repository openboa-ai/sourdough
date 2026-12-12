"""L5 Connectors, Inbound Webhooks, Secrets, and Metrics routes."""

from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import Mapping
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
from sourdough.company.agents import get_agent
from sourdough.company.presence import compute_briefing
from sourdough.company.tasks import create_task, prepare_task_creation_git_context
from sourdough.company.triggers import (
    TriggerRecord,
    current_fires_today,
    get_trigger,
    resolve_max_fires_per_day,
    resolve_min_interval_seconds,
)
from sourdough.foundation.clock import (
    FixedClock,
    format_utc,
    parse_utc,
    utc_date_str,
    utc_month_start_str,
)
from sourdough.foundation.errors import (
    AuthenticationError,
    AuthorizationError,
    ConflictError,
    NotFoundError,
    PayloadTooLargeError,
    ValidationError,
)
from sourdough.foundation.ids import new_trace_id
from sourdough.platform.sovereignty import get_company
from sourdough.security.audit import append_audit_event
from sourdough.security.budget import get_budget_window
from sourdough.security.gateway import (
    connector_destination_fingerprint,
    create_connector,
    get_connector,
    update_connector,
)
from sourdough.security.idempotency import insert_idempotency_key_once
from sourdough.security.secrets import get_secret

if TYPE_CHECKING:
    from collections.abc import Callable

    from sourdough.api.auth_deps import VerifiedRequestContext
    from sourdough.api.context import MountedCompany, NodeRuntime
    from sourdough.foundation.types import CompanyPolicy, ConnectorKind, ConnectorStatus, MemberRole
    from sourdough.platform.db.runtime import SqlWriteHandle
    from sourdough.security.auth import AuthenticatedCaller

_OWNER_ONLY: frozenset[MemberRole] = frozenset({"owner"})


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


def _audit_connector(
    tx: SqlWriteHandle,
    caller: AuthenticatedCaller,
    event_name: str,
    target_ref: str,
    ctx: VerifiedRequestContext,
    node: NodeRuntime,
    details: dict[str, object] | None = None,
) -> None:
    append_audit_event(
        tx,
        actor_type="member",
        actor_id=caller.member.member_id,
        device_id=caller.device.device_id,
        event_name=event_name,
        target_ref=target_ref,
        outcome="succeeded",
        trace_id=ctx.trace_id,
        clock=node.clock,
        details=details,
    )


_WEBHOOK_MAX_SKEW_SECONDS = 300
_SAFE_HTTP_READ_METHODS: frozenset[str] = frozenset({"GET", "HEAD", "OPTIONS"})
_RISK_RANK: dict[str, int] = {
    "read": 0,
    "internal_write": 1,
    "external_write": 2,
    "irreversible": 3,
    "financial": 4,
}


def _parse_keyset_cursor(cursor: str | None) -> tuple[str, str] | None:
    if cursor is None:
        return None
    left, sep, right = cursor.partition("|")
    if not sep or not left or not right:
        raise ValidationError("invalid_cursor", f"Malformed pagination cursor: {cursor!r}")
    return left, right


def _risk_map_non_widening(old_raw: object, new_raw: object) -> bool:
    old_map = {str(k): str(v) for k, v in old_raw.items()} if isinstance(old_raw, dict) else {}
    new_map = {str(k): str(v) for k, v in new_raw.items()} if isinstance(new_raw, dict) else {}
    for action in set(old_map) | set(new_map):
        old_rank = _RISK_RANK.get(old_map.get(action, "external_write"), 2)
        new_rank = _RISK_RANK.get(new_map.get(action, "external_write"), 2)
        if new_rank < old_rank:
            return False
    return True


def _path_prefix_narrower(old_pref: str, new_pref: str) -> bool:
    o_root = ("/" + old_pref.lstrip("/")).rstrip("/")
    n_root = ("/" + new_pref.lstrip("/")).rstrip("/")
    return not o_root or n_root == o_root or n_root.startswith(f"{o_root}/")


def _effective_http_op(cfg: Mapping[str, object], op_name: str) -> tuple[int, str, str, bool]:
    """Resolve effective `(risk_rank, method, path_prefix, allow_body)` matching gateway egress."""
    raw_ops = cfg.get("operations")
    op_spec = raw_ops.get(op_name) if isinstance(raw_ops, Mapping) else None
    cfg_method = str(cfg.get("method") or "").strip().upper()
    if isinstance(op_spec, Mapping):
        method = str(op_spec.get("method") or cfg_method).strip().upper()
        risk_rank = _RISK_RANK.get(str(op_spec.get("risk") or "external_write"), 2)
        path_prefix = str(op_spec.get("path_prefix") or "").strip()
        raw_allow = op_spec.get("allow_body")
        allow_body = (
            False
            if risk_rank == 0
            else (
                raw_allow
                if isinstance(raw_allow, bool)
                else (method not in _SAFE_HTTP_READ_METHODS)
            )
        )
        return risk_rank, method, path_prefix, allow_body
    raw_risks = cfg.get("action_risks")
    risk_raw = raw_risks.get(op_name) if isinstance(raw_risks, Mapping) else None
    risk_rank = _RISK_RANK.get(str(risk_raw or "external_write"), 2)
    allow_body = False if risk_rank == 0 else (cfg_method not in _SAFE_HTTP_READ_METHODS)
    return risk_rank, cfg_method, "", allow_body


def _http_ops_non_widening(
    current_cfg: Mapping[str, object], new_cfg: Mapping[str, object]
) -> bool:
    old_m = str(current_cfg.get("method") or "").strip().upper()
    new_m = str(new_cfg.get("method") or "").strip().upper()
    if old_m and new_m != old_m:
        return False
    old_ops = current_cfg.get("operations")
    new_ops = new_cfg.get("operations")
    old_map = {str(k): v for k, v in old_ops.items()} if isinstance(old_ops, dict) else {}
    new_map = {str(k): v for k, v in new_ops.items()} if isinstance(new_ops, dict) else {}
    if not set(new_map).issubset(set(old_map)):
        return False
    for op_name, old_spec in old_map.items():
        if not isinstance(old_spec, Mapping):
            return False
        if op_name in new_map and not isinstance(new_map[op_name], Mapping):
            return False
        o_rank, o_method, o_pref, o_body = _effective_http_op(current_cfg, op_name)
        n_rank, n_method, n_pref, n_body = _effective_http_op(new_cfg, op_name)
        if n_rank < o_rank or (o_method and n_method != o_method):
            return False
        if o_pref and (not n_pref or not _path_prefix_narrower(o_pref, n_pref)):
            return False
        if (not o_body) and n_body:
            return False
    return True


def _is_non_widening_connector_patch(
    kind: ConnectorKind,
    current_cfg: Mapping[str, object],
    new_cfg: Mapping[str, object],
) -> bool:
    """Return True iff `new_cfg` preserves destination and never widens hosts, ops, or risk."""
    if connector_destination_fingerprint(kind, new_cfg) != connector_destination_fingerprint(
        kind, current_cfg
    ):
        return False
    cur_hosts = current_cfg.get("allowed_hosts")
    new_hosts = new_cfg.get("allowed_hosts")
    if isinstance(cur_hosts, list):
        if not isinstance(new_hosts, list):
            return False
        cur_set = {str(h).strip().lower() for h in cur_hosts}
        if not {str(h).strip().lower() for h in new_hosts}.issubset(cur_set):
            return False
    elif new_hosts is not None and not isinstance(new_hosts, list):
        return False
    if not _risk_map_non_widening(
        current_cfg.get("action_risks"), new_cfg.get("action_risks")
    ) or not _risk_map_non_widening(
        current_cfg.get("action_risk_overrides"), new_cfg.get("action_risk_overrides")
    ):
        return False
    return kind != "http" or _http_ops_non_widening(current_cfg, new_cfg)


connectors_secrets_router = APIRouter(
    prefix="/api/v1/companies/{company_id}", tags=["workspace-security"]
)


# ---------------------------------------------------------------------------
# Connectors & Inbound Channel Webhooks
# ---------------------------------------------------------------------------


@connectors_secrets_router.get("/connectors", response_model=PagedListResponse)
async def get_connectors_route(
    company_id: str,
    request: Request,
    cursor: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
) -> PagedListResponse:
    """List cursor-paginated registered external Connectors ordered by slug."""
    node = get_node(request)
    mounted = get_mounted_or_404(node, company_id)
    ctx = await read_verified_context(request)
    cur = _parse_keyset_cursor(cursor)
    where = "WHERE (slug > ? OR (slug = ? AND connector_id > ?)) " if cur else ""
    params: tuple[str | int, ...] = (cur[0], cur[0], cur[1], limit + 1) if cur else (limit + 1,)
    sql = (
        f"SELECT connector_id, slug FROM connectors {where}"
        "ORDER BY slug ASC, connector_id ASC LIMIT ?;"
    )
    with mounted.db.write_tx() as tx:
        authenticate_company_in_tx(tx, mounted=mounted, node=node, ctx=ctx)
        page = tx.fetch_bounded(sql, params, max_rows=limit)
        items = [connector_to_dict(get_connector(tx, str(r["connector_id"]))) for r in page.items]
    next_cursor = (
        f"{page.items[-1]['slug']!s}|{page.items[-1]['connector_id']!s}"
        if (page.has_more and page.items)
        else None
    )
    return PagedListResponse(items=items, next_cursor=next_cursor, has_more=page.has_more)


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
        caller = _auth_owner_step_up(tx, mounted, node, ctx)
        if get_company(tx).paused:
            raise ConflictError("company_paused", "Cannot add connectors while paused.")
        cfg = dict(body.config)
        if body.kind == "channel" and "outbound_events" not in cfg:
            cfg["outbound_events"] = ["waiting_on_you"]

        def _do() -> dict[str, object]:
            conn = create_connector(
                tx, slug=body.slug, kind=body.kind, config=cfg, clock=node.clock
            )
            _audit_connector(
                tx,
                caller,
                "connector.created",
                conn.connector_id,
                ctx,
                node,
                {"slug": conn.slug, "kind": conn.kind},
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
        caller = _auth_owner_step_up(tx, mounted, node, ctx)
        comp = get_company(tx)
        current = get_connector(tx, connector_id)
        if comp.paused:
            if body.status == "active":
                raise ConflictError(
                    "company_paused",
                    "Cannot re-enable a connector while company is paused.",
                )
            if body.config is not None and not _is_non_widening_connector_patch(
                current.kind, current.config, body.config
            ):
                raise ConflictError(
                    "company_paused",
                    "Only disabling, narrowing, or manifest re-pinning is permitted while paused.",
                )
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
        _audit_connector(
            tx,
            caller,
            "connector.updated",
            connector_id,
            ctx,
            node,
            {"version": updated.version, "status": updated.status},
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
        caller = authenticate_company_in_tx(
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
        _audit_connector(tx, caller, "connector.disabled", connector_id, ctx, node)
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
        caller = authenticate_company_in_tx(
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
        _audit_connector(tx, caller, "connector.deleted", connector_id, ctx, node)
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


def _webhook_matches_trigger(
    spec: Mapping[str, object],
    payload: Mapping[str, object] | None,
    raw_text: str,
) -> bool:
    ev_types = spec.get("event_types")
    ev_single = spec.get("event_type") or spec.get("event")
    if isinstance(ev_types, list) or isinstance(ev_single, str):
        allowed = {str(x) for x in ev_types} if isinstance(ev_types, list) else {str(ev_single)}
        if payload is None:
            return False
        got = payload.get("event_type") or payload.get("event") or payload.get("type")
        if str(got) not in allowed:
            return False
    match_obj = spec.get("match") or spec.get("filter")
    if isinstance(match_obj, dict):
        if payload is None:
            return False
        for key, expected in match_obj.items():
            actual = payload.get(str(key))
            if isinstance(expected, list):
                if actual not in expected:
                    return False
            elif actual != expected:
                return False
    needle = spec.get("contains")
    return not (isinstance(needle, str) and needle and needle not in raw_text)


def _iter_active_connector_event_triggers(
    tx: SqlWriteHandle, *, connector_id: str
) -> list[TriggerRecord]:
    out: list[TriggerRecord] = []
    after_id = ""
    while True:
        page = tx.fetch_bounded(
            "SELECT trigger_id FROM triggers "
            "WHERE kind = 'event' AND connector_id = ? AND status = 'active' AND trigger_id > ? "
            "ORDER BY trigger_id ASC;",
            (connector_id, after_id),
            max_rows=200,
        )
        out.extend(get_trigger(tx, str(r["trigger_id"])) for r in page.items)
        if not page.has_more or not page.items:
            break
        after_id = str(page.items[-1]["trigger_id"])
    return out


def _is_webhook_budget_exhausted(
    tx: SqlWriteHandle,
    *,
    policy: CompanyPolicy,
    agent_id: str,
    agent_daily_cap: int | None,
    day_str: str,
    month_str: str,
) -> bool:
    d_win = get_budget_window(
        tx, period_kind="daily", window_date=day_str, scope_kind="operating", scope_ref=""
    )
    if (d_win.spent_micros + d_win.reserved_micros) >= policy.daily_budget_micros:
        return True
    if policy.monthly_budget_micros is not None:
        m_win = get_budget_window(
            tx, period_kind="monthly", window_date=month_str, scope_kind="operating", scope_ref=""
        )
        if (m_win.spent_micros + m_win.reserved_micros) >= policy.monthly_budget_micros:
            return True
    if agent_daily_cap is not None:
        a_win = get_budget_window(
            tx,
            period_kind="daily",
            window_date=day_str,
            scope_kind="operating",
            scope_ref=agent_id,
        )
        if (a_win.spent_micros + a_win.reserved_micros) >= agent_daily_cap:
            return True
    return False


def _parse_json_payload(raw_body: bytes) -> dict[str, object] | None:
    try:
        parsed = json.loads(raw_body.decode("utf-8"))
    except UnicodeDecodeError, json.JSONDecodeError:
        return None
    return dict(parsed) if isinstance(parsed, dict) else None


async def _read_bounded_webhook_body(request: Request, *, max_bytes: int) -> bytes:
    buf = bytearray()
    async for chunk in request.stream():
        if not chunk:
            continue
        if len(buf) + len(chunk) > max_bytes:
            raise PayloadTooLargeError(
                "webhook_payload_too_large", "Inbound webhook body exceeds max_webhook_body_bytes."
            )
        buf.extend(chunk)
    return bytes(buf)


@connectors_secrets_router.post("/connectors/{connector_id}/webhook", status_code=202)
async def post_connector_webhook(
    company_id: str, connector_id: str, request: Request
) -> JSONResponse:
    """Inbound channel webhook authenticated strictly via constant-time HMAC + timestamp."""
    node = get_node(request)
    mounted = get_mounted_or_404(node, company_id)
    raw_body = await _read_bounded_webhook_body(
        request, max_bytes=node.config.max_webhook_body_bytes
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
    raw_text = raw_body.decode("utf-8", errors="replace")
    parsed_payload = _parse_json_payload(raw_body)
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
        trigs = _iter_active_connector_event_triggers(tx, connector_id=connector_id)
        scrubbed_description = mounted.scrubber.scrub_text(raw_text)[:4000] if trigs else ""
        now_dt = node.clock.now_utc()
        now_iso = format_utc(now_dt)
        day_str = utc_date_str(now_dt)
        month_str = utc_month_start_str(now_dt)
        spawned: list[str] = []
        coalesced: list[str] = []
        for tr in trigs:
            if not _webhook_matches_trigger(tr.spec, parsed_payload, raw_text):
                continue
            agent = get_agent(tx, tr.owner_agent_id)
            if agent.status != "active":
                continue
            if _is_webhook_budget_exhausted(
                tx,
                policy=comp.policy,
                agent_id=agent.agent_id,
                agent_daily_cap=agent.policy.daily_operating_budget_micros,
                day_str=day_str,
                month_str=month_str,
            ):
                continue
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
            configured_title = str(tr.spec.get("title") or "").strip()
            configured_desc = str(tr.spec.get("description") or "").strip()
            task_title = mounted.scrubber.scrub_text(
                configured_title or f"Inbound event from {conn_slug}"
            )
            task_desc = (
                f"{mounted.scrubber.scrub_text(configured_desc)}\n\n"
                f"[Untrusted Webhook Payload from {conn_slug}]\n{scrubbed_description}"
                if configured_desc
                else scrubbed_description
            )
            task, _ = create_task(
                tx,
                git_context=git_ctx,
                title=task_title,
                description=task_desc,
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
    if not provided.isascii() or not hmac.compare_digest(
        expected.encode("ascii"), provided.encode("ascii")
    ):
        raise AuthenticationError("invalid_webhook_auth", "Webhook authentication failed.")
    return ts_val


# ---------------------------------------------------------------------------
# Secrets, Audit & Metrics
# ---------------------------------------------------------------------------


@connectors_secrets_router.get("/secrets", response_model=PagedListResponse)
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
        caller = _auth_owner_step_up(tx, mounted, node, ctx)
    rec = mounted.secret_service.create_secret(
        name=body.name,
        plaintext=body.value,
        connector_id=body.connector_id,
        actor_id=caller.member.member_id,
        device_id=caller.device.device_id,
        trace_id=ctx.trace_id,
        authorize_in_tx=_make_owner_tx_guard(caller),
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


@connectors_secrets_router.delete("/secrets/{secret_id}")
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


@connectors_secrets_router.get("/metrics")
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
