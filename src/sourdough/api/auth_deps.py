"""L5 Ed25519 auth verification, step-up guards, Idempotency-Key, and error envelopes."""

from __future__ import annotations

import ipaddress
import json
from dataclasses import dataclass
from typing import TYPE_CHECKING

from fastapi import Request
from fastapi.responses import JSONResponse

from sourdough.foundation.errors import (
    AuthenticationError,
    AuthorizationError,
    ConflictError,
    NotFoundError,
    SourdoughError,
    ValidationError,
)
from sourdough.foundation.ids import new_trace_id
from sourdough.foundation.types import MemberRole, sha256_hex
from sourdough.security.auth import (
    AuthenticatedCaller,
    SignedRequestHeaders,
    build_resolution_signing_envelope,
    verify_and_consume_step_up,
    verify_company_request,
    verify_host_request,
)
from sourdough.security.idempotency import (
    get_active_idempotency_key,
    insert_idempotency_key_once,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from sourdough.api.context import MountedCompany, NodeRuntime
    from sourdough.foundation.config import RuntimeConfig
    from sourdough.platform.db.runtime import SqlWriteHandle


def get_node(request: Request) -> NodeRuntime:
    """Resolve the active `NodeRuntime` mounted on `request.app.state.node`."""
    if not isinstance(request, Request):
        raise ValidationError("invalid_request", "Expected FastAPI Request instance.")
    node: NodeRuntime = request.app.state.node
    return node


_LOOPBACK_CLIENT_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "::1", "localhost", "testclient"})
_LOOPBACK_HOST_HEADERS: frozenset[str] = frozenset(
    {"127.0.0.1", "localhost", "[::1]", "testserver"}
)
_API_IDEMPOTENCY_TTL_SECONDS = 86_400


@dataclass(frozen=True, slots=True)
class VerifiedRequestContext:
    """Verified incoming HTTP request state + raw body bytes."""

    trace_id: str
    method: str
    path_and_query: str
    body: bytes
    headers: SignedRequestHeaders
    is_loopback: bool
    expected_rp_id: str | None = None
    expected_origin: str | None = None


def extract_raw_path_and_query(request: Request) -> str:
    """Return canonical `<raw_path>` or `<raw_path>?<raw_query>` matching `sourdough-http-v1`."""
    raw_path_bytes = request.scope.get("raw_path")
    if isinstance(raw_path_bytes, (bytes, bytearray)) and raw_path_bytes:
        path = bytes(raw_path_bytes).split(b"?", 1)[0].decode("latin-1")
    else:
        path = request.url.path
    raw_query_bytes = request.scope.get("query_string")
    if isinstance(raw_query_bytes, (bytes, bytearray)):
        query = bytes(raw_query_bytes).decode("latin-1")
    else:
        query = request.url.query
    return f"{path}?{query}" if query else path


def is_loopback_request(request: Request) -> bool:
    """Determine whether the transport peer address is strictly loopback."""
    client = request.client
    if client is None:
        return False
    return client.host in _LOOPBACK_CLIENT_HOSTS


def _peer_matches_trusted_proxy(peer_host: str, trusted_entries: tuple[str, ...]) -> bool:
    if not trusted_entries:
        return False
    try:
        peer_ip = ipaddress.ip_address(peer_host)
    except ValueError:
        return peer_host in trusted_entries
    for raw in trusted_entries:
        entry = raw.strip()
        if not entry:
            continue
        try:
            if "/" in entry:
                if peer_ip in ipaddress.ip_network(entry, strict=False):
                    return True
            elif peer_ip == ipaddress.ip_address(entry):
                return True
        except ValueError:
            continue
    return False


def is_confidential_transport(request: Request, config: RuntimeConfig) -> bool:
    """Return True strictly for HTTPS, E2EE Noise tunnels, loopback, or verified TLS proxies."""
    if request.url.scheme.lower() == "https":
        return True
    if is_loopback_request(request):
        return True
    client = request.client
    if client is None:
        return False
    if _peer_matches_trusted_proxy(client.host, config.trusted_tls_proxy_ips):
        fwd = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
        return fwd == "https"
    return False


def assert_loopback_host_header(request: Request, *, bind_host: str) -> None:
    """Enforce loopback `Host` header allowlisting when server binds loopback (DNS-rebinding)."""
    if bind_host not in {"127.0.0.1", "::1", "localhost"}:
        return
    host_hdr = (request.headers.get("host") or "").strip().lower()
    if not host_hdr:
        raise AuthenticationError("missing_host_header", "Host header is required.")
    hostname = host_hdr
    if hostname.startswith("["):
        end = hostname.find("]")
        hostname = hostname[: end + 1] if end != -1 else hostname
    elif ":" in hostname:
        hostname = hostname.split(":", 1)[0]
    if hostname not in _LOOPBACK_HOST_HEADERS:
        raise AuthorizationError(
            "invalid_loopback_host",
            f"Host '{host_hdr}' is rejected on a loopback-bound Sourdough node.",
        )


def parse_signed_headers(request: Request) -> SignedRequestHeaders:
    """Extract canonical `X-Sourdough-*` cryptographic signing headers."""
    fp = (request.headers.get("x-sourdough-key-fingerprint") or "").strip()
    ts = (request.headers.get("x-sourdough-timestamp") or "").strip()
    nonce = (request.headers.get("x-sourdough-nonce") or "").strip()
    sig = (request.headers.get("x-sourdough-signature") or "").strip()
    if not (fp and ts and nonce and sig):
        raise AuthenticationError(
            "missing_auth_headers",
            "Missing required X-Sourdough-Key-Fingerprint/Timestamp/Nonce/Signature headers.",
        )
    return SignedRequestHeaders(
        key_fingerprint=fp,
        timestamp_s=ts,
        nonce=nonce,
        signature_b64u=sig,
        device_id=(request.headers.get("x-sourdough-device-id") or "").strip() or None,
        step_up_challenge_id=(
            (request.headers.get("x-sourdough-step-up-challenge") or "").strip() or None
        ),
        step_up_assertion=(
            (request.headers.get("x-sourdough-step-up-assertion") or "").strip() or None
        ),
        confirm_slug=(request.headers.get("x-confirm-company-slug") or "").strip(),
    )


async def read_verified_context(request: Request) -> VerifiedRequestContext:
    """Validate required signing headers BEFORE reading request body to prevent unauth buffering."""
    trace_id = (request.headers.get("x-trace-id") or "").strip() or new_trace_id()
    headers = parse_signed_headers(request)
    body = await request.body()
    return VerifiedRequestContext(
        trace_id=trace_id,
        method=request.method.upper(),
        path_and_query=extract_raw_path_and_query(request),
        body=body,
        headers=headers,
        is_loopback=is_loopback_request(request),
    )


async def authenticate_host(
    request: Request,
    node: NodeRuntime,
    *,
    require_operator: bool,
) -> tuple[VerifiedRequestContext, str, bool]:
    """Authenticate a host-scoped Ed25519 request (`host.json` or fallback mounted device)."""
    ctx = await read_verified_context(request)
    fallback = () if require_operator else node.all_active_device_pubkeys()
    pubkey, is_op = verify_host_request(
        host_store=node.host_store,
        headers=ctx.headers,
        method=ctx.method,
        path_and_query=ctx.path_and_query,
        body=ctx.body,
        clock=node.clock,
        fallback_company_pubkeys=fallback,
        require_operator=require_operator,
    )
    return ctx, pubkey, is_op


def get_mounted_or_404(node: NodeRuntime, company_id: str) -> MountedCompany:
    """Resolve mounted company runtime or raise structured 404."""
    mounted = node.get_mounted_company(company_id)
    if mounted is None:
        raise NotFoundError("company_not_found", f"Company '{company_id}' is not mounted.")
    return mounted


def authenticate_company_in_tx(
    tx: SqlWriteHandle,
    *,
    mounted: MountedCompany,
    node: NodeRuntime,
    ctx: VerifiedRequestContext,
    required_roles: frozenset[MemberRole] | None = None,
    require_step_up: bool = False,
) -> AuthenticatedCaller:
    """Verify company-scoped Ed25519 signature (and optional WebAuthn UV step-up) inside `tx`."""
    caller = verify_company_request(
        tx,
        company_id=mounted.company_id,
        headers=ctx.headers,
        method=ctx.method,
        path_and_query=ctx.path_and_query,
        body=ctx.body,
        clock=node.clock,
        required_roles=required_roles,
    )
    if require_step_up:
        caller = upgrade_caller_step_up(tx, caller=caller, node=node, ctx=ctx)
    return caller


def upgrade_caller_step_up(
    tx: SqlWriteHandle,
    *,
    caller: AuthenticatedCaller,
    node: NodeRuntime,
    ctx: VerifiedRequestContext,
) -> AuthenticatedCaller:
    """Verify and consume single-use step-up challenge bound to server-owned RP ID & origins."""
    return verify_and_consume_step_up(
        tx,
        caller=caller,
        headers=ctx.headers,
        method=ctx.method,
        path_and_query=ctx.path_and_query,
        body=ctx.body,
        config=node.config,
        is_loopback_client=ctx.is_loopback,
        clock=node.clock,
        expected_rp_ids=node.config.resolved_webauthn_rp_ids,
        expected_origins=node.config.resolved_webauthn_allowed_origins,
    )


def build_verified_resolution_envelope(
    *,
    company_id: str,
    ctx: VerifiedRequestContext,
    caller: AuthenticatedCaller,
) -> str:
    """Build self-contained signed request + verified step-up evidence for durable storage."""
    return build_resolution_signing_envelope(
        company_id=company_id,
        method=ctx.method,
        path_and_query=ctx.path_and_query,
        timestamp_s=ctx.headers.timestamp_s,
        nonce=ctx.headers.nonce,
        raw_body=ctx.body,
        http_signature_ed25519=ctx.headers.signature_b64u,
        step_up_envelope_json=caller.step_up_envelope_json,
    )


def parse_if_match_version(request: Request, body_version: int | None) -> int:
    """Resolve optimistic CAS `version` from `If-Match` header or JSON body."""
    raw = (request.headers.get("if-match") or "").strip().strip('"').removeprefix("W/").strip('"')
    if raw:
        try:
            return int(raw)
        except ValueError as exc:
            raise ValidationError(
                "invalid_if_match", "If-Match header must be an integer."
            ) from exc
    if body_version is not None:
        return body_version
    raise ValidationError(
        "version_required",
        "Provide integer version via If-Match header or request body 'version'.",
    )


def run_idempotent_post(
    tx: SqlWriteHandle,
    *,
    request: Request,
    caller: AuthenticatedCaller,
    ctx: VerifiedRequestContext,
    node: NodeRuntime,
    execute: Callable[[], dict[str, object]],
) -> dict[str, object]:
    """Execute a non-idempotent POST creation with optional `Idempotency-Key` replay safety."""
    header_key = (request.headers.get("idempotency-key") or "").strip()
    if not header_key:
        return execute()
    dedupe_key = f"{caller.member.member_id}:{ctx.method}:{request.url.path}:{header_key}"
    req_sha = sha256_hex(ctx.body)
    existing = get_active_idempotency_key(
        tx,
        scope_kind="api",
        dedupe_key=dedupe_key,
        clock=node.clock,
    )
    if existing is not None:
        if existing.request_sha256 != req_sha:
            raise ConflictError(
                "idempotency_key_conflict",
                "Idempotency-Key reused with a different request payload.",
            )
        if existing.response_json is not None:
            parsed = json.loads(existing.response_json)
            if isinstance(parsed, dict):
                return parsed
    result = execute()
    insert_idempotency_key_once(
        tx,
        scope_kind="api",
        dedupe_key=dedupe_key,
        ttl_seconds=_API_IDEMPOTENCY_TTL_SECONDS,
        clock=node.clock,
        request_sha256=req_sha,
        response_json=json.dumps(result, sort_keys=True),
    )
    return result


def sourdough_error_response(exc: SourdoughError, *, trace_id: str) -> JSONResponse:
    """Render structured `ErrorEnvelope` JSON response (`PRINCIPLES.md` #6)."""
    return JSONResponse(
        status_code=exc.http_status,
        content={
            "error": {
                "code": exc.code,
                "message": exc.message,
                "retryable": exc.retryable,
                "remediation": exc.remediation,
                "trace_id": trace_id,
                "details": dict(exc.details),
            },
        },
    )
