"""L5 Host-scoped routes: health, readiness, OpenAPI, loopback bootstrap, company discovery."""

from __future__ import annotations

import base64

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse

from sourdough.api.auth_deps import (
    authenticate_host,
    extract_raw_path_and_query,
    get_node,
    is_confidential_transport,
    is_loopback_request,
    parse_signed_headers,
)
from sourdough.api.schemas import (
    BootstrapPairRequest,
    BootstrapPairResponse,
    CompanyListResponse,
    CompanySummaryDto,
    CreateCompanyRequest,
    CreateCompanyResponse,
    HealthResponse,
    ReadinessResponse,
)
from sourdough.api.serializers import company_to_summary_dto
from sourdough.company.presence import compute_presence
from sourdough.foundation.clock import format_utc
from sourdough.foundation.errors import (
    AuthenticationError,
    AuthorizationError,
    PayloadTooLargeError,
    ValidationError,
)
from sourdough.foundation.ids import new_trace_id
from sourdough.foundation.types import sha256_hex
from sourdough.platform.sovereignty import (
    enroll_device,
    find_active_device_by_fingerprint,
    get_company,
)
from sourdough.security.auth import verify_host_request

host_router = APIRouter()


@host_router.get("/healthz", response_model=HealthResponse, tags=["host"])
async def healthz() -> HealthResponse:
    """Return process liveness."""
    return HealthResponse(status="ok", version="0.2.0")


@host_router.get("/readyz", response_model=ReadinessResponse, tags=["host"])
async def readyz(request: Request) -> JSONResponse:
    """Return fail-closed dependency and schema-version readiness."""
    node = get_node(request)
    ready, checks = node.readiness_checks()
    payload = ReadinessResponse(ready=ready, checks=checks).model_dump()
    return JSONResponse(status_code=200 if ready else 503, content=payload)


@host_router.get("/api/v1/openapi.json", tags=["host"])
async def get_openapi_schema(request: Request) -> JSONResponse:
    """Serve authenticated OpenAPI 3.1 contract."""
    node = get_node(request)
    await authenticate_host(request, node, require_operator=False)
    return JSONResponse(content=request.app.openapi())


def _validate_bootstrap_enrollment(body: BootstrapPairRequest) -> None:
    """Validate device key and step-up credential invariants BEFORE consuming bootstrap token."""
    pub = body.device_public_key_ed25519.strip()
    try:
        padded = pub + "=" * (-len(pub) % 4)
        raw_pub = base64.urlsafe_b64decode(padded.encode("ascii"))
    except (ValueError, UnicodeEncodeError) as exc:
        raise ValidationError(
            "invalid_device_public_key", "device_public_key_ed25519 must be valid base64url."
        ) from exc
    if len(raw_pub) != 32:
        raise ValidationError(
            "invalid_device_public_key",
            "device_public_key_ed25519 must decode to a 32-byte Ed25519 public key.",
        )
    if not body.device_name.strip():
        raise ValidationError("invalid_device_name", "device_name must be non-empty.")
    kind = body.step_up_credential_kind
    if kind == "none":
        return
    cose = (body.step_up_public_key_cose or "").strip()
    if not cose:
        raise ValidationError(
            "missing_step_up_credential",
            f"step_up_credential_kind='{kind}' requires a step-up key.",
        )
    if kind == "webauthn_uv" and not (body.step_up_credential_id or "").strip():
        raise ValidationError(
            "missing_step_up_credential",
            "webauthn_uv enrollment requires a non-empty step_up_credential_id.",
        )
    if cose.rstrip("=") == pub.rstrip("="):
        raise ValidationError(
            "step_up_key_must_be_distinct",
            "Step-up credential key must be distinct from the transport Ed25519 key.",
        )


async def _read_bounded_body(request: Request, *, max_bytes: int, err_code: str) -> bytes:
    """Read request stream incrementally, raising 413 immediately once `max_bytes` is exceeded."""
    buf = bytearray()
    async for chunk in request.stream():
        if not chunk:
            continue
        if len(buf) + len(chunk) > max_bytes:
            raise PayloadTooLargeError(err_code, f"Request body exceeds {max_bytes} bytes.")
        buf.extend(chunk)
    return bytes(buf)


@host_router.post(
    "/api/v1/host/bootstrap-pair",
    response_model=BootstrapPairResponse,
    tags=["host"],
)
async def host_bootstrap_pair(
    request: Request,
    body: BootstrapPairRequest,
) -> BootstrapPairResponse:
    """Redeem loopback-only single-use 60s token enrolling browser WebCrypto Ed25519 key."""
    if not is_loopback_request(request):
        raise AuthorizationError(
            "loopback_only",
            "Host bootstrap pairing is strictly restricted to loopback clients.",
        )
    _validate_bootstrap_enrollment(body)
    node = get_node(request)
    token_sha = sha256_hex(body.token.strip())
    now_iso = format_utc(node.clock.now_utc())
    if not node.host_store.consume_bootstrap_token(token_sha, now_iso=now_iso):
        raise AuthenticationError(
            "invalid_bootstrap_token",
            "Bootstrap pairing token is invalid, expired, or already consumed.",
        )
    node.host_store.add_operator_key(body.device_public_key_ed25519)
    fp = sha256_hex(body.device_public_key_ed25519)
    enrolled_ids: list[str] = []
    for mounted in node.list_mounted_companies():
        with mounted.db.write_tx() as tx:
            if get_company(tx).status != "active":
                continue
            if find_active_device_by_fingerprint(tx, fp) is not None:
                enrolled_ids.append(mounted.company_id)
                continue
            owner_row = tx.fetchone(
                "SELECT member_id FROM members WHERE role = 'owner' AND status = 'active' "
                "ORDER BY created_at ASC LIMIT 1;"
            )
            if owner_row is None:
                continue
            enroll_device(
                tx,
                member_id=str(owner_row["member_id"]),
                name=body.device_name,
                kind="browser",
                public_key_ed25519=body.device_public_key_ed25519,
                clock=node.clock,
                step_up_credential_kind=body.step_up_credential_kind,
                step_up_credential_id=body.step_up_credential_id,
                step_up_public_key_cose=body.step_up_public_key_cose,
            )
            enrolled_ids.append(mounted.company_id)
    return BootstrapPairResponse(
        enrolled_company_ids=enrolled_ids,
        device_public_key_ed25519=body.device_public_key_ed25519,
        key_fingerprint_sha256=fp,
    )


@host_router.get("/api/v1/companies", response_model=CompanyListResponse, tags=["companies"])
async def list_companies_route(
    request: Request,
    cursor: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
) -> CompanyListResponse:
    """Return cursor-paginated mounted active companies where caller holds an active Device key."""
    node = get_node(request)
    _, caller_pubkey, _ = await authenticate_host(request, node, require_operator=False)
    fp = sha256_hex(caller_pubkey)
    ordered = sorted(node.list_mounted_companies(), key=lambda m: m.company_id)
    items: list[CompanySummaryDto] = []
    has_more = False
    for mounted in ordered:
        if cursor is not None and mounted.company_id <= cursor:
            continue
        with mounted.db.read_conn() as ro:
            if find_active_device_by_fingerprint(ro, fp) is None:
                continue
            comp = get_company(ro)
            if comp.status != "active":
                continue
            if len(items) >= limit:
                has_more = True
                break
            pres = compute_presence(ro, clock=node.clock)
        items.append(company_to_summary_dto(comp, pres))
    next_cursor = items[-1].company_id if (has_more and items) else None
    return CompanyListResponse(items=items, next_cursor=next_cursor, has_more=has_more)


@host_router.post(
    "/api/v1/companies",
    response_model=CreateCompanyResponse,
    status_code=201,
    tags=["companies"],
)
async def create_company_route(
    request: Request,
    body: CreateCompanyRequest,
) -> CreateCompanyResponse:
    """Create a physically isolated sovereign company (host-operator key in `host.json`)."""
    node = get_node(request)
    if not is_confidential_transport(request, node.config):
        raise AuthorizationError(
            "tls_required_for_recovery_credentials",
            "Company creation returns owner recovery private keys and requires HTTPS, "
            "an E2EE Noise tunnel, loopback, or a verified trusted TLS proxy.",
        )
    ctx, caller_pubkey, _ = await authenticate_host(request, node, require_operator=True)
    if node.config.single_company and len(node.list_mounted_companies()) >= 1:
        raise AuthorizationError(
            "single_company_host",
            "This Sovereign Node runs in --single-company mode and already mounts a company.",
        )
    mounted, comp, owner_member_id, dev, rec_priv, rec_pub = node.create_company(
        slug=body.slug,
        name=body.name,
        owner_display_name=body.owner_display_name,
        owner_device_name=body.owner_device_name,
        owner_device_kind=body.owner_device_kind,
        owner_public_key_ed25519=caller_pubkey,
        step_up_credential_kind=body.step_up_credential_kind,
        step_up_credential_id=body.step_up_credential_id,
        step_up_public_key_cose=body.step_up_public_key_cose,
        policy=body.policy,
        trace_id=ctx.trace_id,
    )
    with mounted.db.read_conn() as ro:
        pres = compute_presence(ro, clock=node.clock)
    return CreateCompanyResponse(
        company=company_to_summary_dto(comp, pres),
        owner_member_id=owner_member_id,
        owner_device_id=dev.device_id,
        owner_recovery_private_key_ed25519=rec_priv,
        owner_recovery_public_key_ed25519=rec_pub,
    )


@host_router.post("/api/v1/companies/import", status_code=201, tags=["companies"])
async def import_company_route(request: Request) -> JSONResponse:
    """Import a bounded declarative or snapshot bundle into a fresh isolated paused company."""
    node = get_node(request)
    if not is_confidential_transport(request, node.config):
        raise AuthorizationError(
            "tls_required_for_bundle_import",
            "Company bundle import transfers sensitive state and requires HTTPS, "
            "an E2EE Noise tunnel, loopback, or a verified trusted TLS proxy.",
        )
    trace_id = (request.headers.get("x-trace-id") or "").strip() or new_trace_id()
    headers = parse_signed_headers(request)
    raw_body = await _read_bounded_body(
        request,
        max_bytes=node.config.max_import_bundle_bytes,
        err_code="import_bundle_too_large",
    )
    caller_pubkey, _ = verify_host_request(
        host_store=node.host_store,
        headers=headers,
        method=request.method.upper(),
        path_and_query=extract_raw_path_and_query(request),
        body=raw_body,
        clock=node.clock,
        fallback_company_pubkeys=(),
        require_operator=True,
    )
    if node.config.single_company and len(node.list_mounted_companies()) >= 1:
        raise AuthorizationError(
            "single_company_host",
            "This Sovereign Node runs in --single-company mode and already mounts a company.",
        )
    receipt = node.import_company_bundle(
        bundle_bytes=raw_body,
        caller_public_key_ed25519=caller_pubkey,
        trace_id=trace_id,
    )
    return JSONResponse(status_code=201, content=receipt)
