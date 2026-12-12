"""L2 Ed25519 request authentication, WebAuthn UV step-up verification, and Owner Recovery."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING

from sourdough.foundation.clock import Clock, format_utc
from sourdough.foundation.errors import (
    AuthenticationError,
    AuthorizationError,
    ConflictError,
    StepUpRequiredError,
    ValidationError,
)
from sourdough.foundation.ids import new_id
from sourdough.foundation.types import DeviceKind, MemberRole, StepUpCredentialKind, sha256_hex
from sourdough.platform.sovereignty import (
    DeviceRecord,
    HostOperatorStore,
    MemberRecord,
    enroll_device,
    find_active_device_by_fingerprint,
    get_company,
    get_member,
    mark_device_used,
    revoke_device,
    rotate_owner_recovery_key,
    update_device_step_up_sign_count,
)
from sourdough.security.audit import append_audit_event
from sourdough.security.crypto import (
    canonical_http_signing_payload,
    canonical_recover_signing_payload,
    canonical_stepup_digest,
    constant_time_hex_eq,
    extract_cose_ed25519_public_key_b64u,
    random_token_b64u,
    verify_ed25519,
    verify_webauthn_uv_assertion,
)
from sourdough.security.idempotency import (
    consume_idempotency_key,
    insert_idempotency_key_once,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from sourdough.foundation.config import RuntimeConfig
    from sourdough.foundation.ids import EntityKind
    from sourdough.platform.db.runtime import SqlWriteHandle

_MAX_CLOCK_SKEW_SECONDS = 60
_AUTH_NONCE_TTL_SECONDS = 180
_STEP_UP_CHALLENGE_TTL_SECONDS = 60
_HEX_CHARS = frozenset("0123456789abcdefABCDEF")


def _is_sha256_hex(value: str) -> bool:
    return len(value) == 64 and all(ch in _HEX_CHARS for ch in value)


@dataclass(frozen=True, slots=True)
class SignedRequestHeaders:
    """Extracted Sourdough cryptographic signing headers."""

    key_fingerprint: str
    timestamp_s: str
    nonce: str
    signature_b64u: str
    device_id: str | None = None
    step_up_challenge_id: str | None = None
    step_up_assertion: str | None = None
    confirm_slug: str = ""


@dataclass(frozen=True, slots=True)
class AuthenticatedCaller:
    """Verified human Member + Device identity for a company-scoped request."""

    company_id: str
    member: MemberRecord
    device: DeviceRecord
    step_up_verified: bool = False
    step_up_envelope_json: str | None = None


@dataclass(frozen=True, slots=True)
class StepUpChallenge:
    """Issued short-TTL single-use step-up challenge bound to an exact mutation."""

    challenge_id: str
    nonce: str
    canonical_digest_sha256: str
    expires_at: str


def _validate_timestamp_window(timestamp_s: str, clock: Clock) -> int:
    try:
        ts_int = int(timestamp_s)
    except ValueError as exc:
        raise AuthenticationError(
            "invalid_timestamp",
            "X-Sourdough-Timestamp must be integer UTC epoch seconds.",
        ) from exc
    now_s = int(clock.now_utc().timestamp())
    if abs(now_s - ts_int) > _MAX_CLOCK_SKEW_SECONDS:
        raise AuthenticationError(
            "timestamp_out_of_range",
            "Request timestamp exceeds allowed +-60s clock skew window.",
        )
    return ts_int


def verify_host_request(
    *,
    host_store: HostOperatorStore,
    headers: SignedRequestHeaders,
    method: str,
    path_and_query: str,
    body: bytes,
    clock: Clock,
    fallback_company_pubkeys: tuple[str, ...] = (),
    require_operator: bool = True,
) -> tuple[str, bool]:
    """Verify host-scoped Ed25519 request; return `(matched_pubkey, is_host_operator)`."""
    _validate_timestamp_window(headers.timestamp_s, clock)
    if not headers.nonce.strip():
        raise AuthenticationError("missing_nonce", "X-Sourdough-Nonce header is required.")
    fp = headers.key_fingerprint.lower()
    operator_pubkey = host_store.lookup_by_fingerprint(fp)
    matched_pubkey = operator_pubkey
    is_operator = operator_pubkey is not None

    if matched_pubkey is None and not require_operator:
        for candidate in fallback_company_pubkeys:
            if constant_time_hex_eq(sha256_hex(candidate), fp):
                matched_pubkey = candidate
                break

    if matched_pubkey is None:
        if require_operator:
            raise AuthorizationError(
                "host_operator_required",
                "Host mutation requires an authorized operator key in host.json.",
            )
        raise AuthenticationError("unknown_key", "Signing key fingerprint is not recognized.")

    payload = canonical_http_signing_payload(
        scope="host",
        method=method,
        path_and_query=path_and_query,
        timestamp_s=headers.timestamp_s,
        nonce=headers.nonce,
        body_sha256=sha256_hex(body),
    )
    if not verify_ed25519(matched_pubkey, payload, headers.signature_b64u):
        raise AuthenticationError("invalid_signature", "Ed25519 request signature invalid.")

    # Record host nonce STRICTLY AFTER signature verification to prevent unauthenticated DoS.
    now = clock.now_utc()
    host_store.record_host_nonce(
        f"{fp}:{headers.nonce}",
        now_iso=format_utc(now),
        expires_iso=format_utc(now + timedelta(seconds=_AUTH_NONCE_TTL_SECONDS)),
    )
    return matched_pubkey, is_operator


def verify_company_request(
    tx: SqlWriteHandle,
    *,
    company_id: str,
    headers: SignedRequestHeaders,
    method: str,
    path_and_query: str,
    body: bytes,
    clock: Clock,
    required_roles: frozenset[MemberRole] | None = None,
) -> AuthenticatedCaller:
    """Verify Ed25519 signature against active `member_devices`, then record replay-proof nonce."""
    _validate_timestamp_window(headers.timestamp_s, clock)
    if not headers.nonce.strip():
        raise AuthenticationError("missing_nonce", "X-Sourdough-Nonce header is required.")
    company = get_company(tx)
    if company.company_id != company_id or company.status != "active":
        raise AuthenticationError("company_unavailable", "Target company is not active.")

    fp = headers.key_fingerprint.lower()
    resolved = find_active_device_by_fingerprint(tx, fp)
    if resolved is None:
        raise AuthenticationError("device_unauthorized", "Device key is unknown or revoked.")
    member, device = resolved
    if headers.device_id is not None and headers.device_id != device.device_id:
        raise AuthenticationError("device_id_mismatch", "Device ID header does not match key.")

    payload = canonical_http_signing_payload(
        scope=company_id,
        method=method,
        path_and_query=path_and_query,
        timestamp_s=headers.timestamp_s,
        nonce=headers.nonce,
        body_sha256=sha256_hex(body),
    )
    if not verify_ed25519(device.public_key_ed25519, payload, headers.signature_b64u):
        raise AuthenticationError("invalid_signature", "Ed25519 request signature invalid.")

    # Insert auth_nonce strictly AFTER signature verification!
    nonce_key = f"{device.device_id}:{headers.nonce}"
    fresh = insert_idempotency_key_once(
        tx,
        scope_kind="auth_nonce",
        dedupe_key=nonce_key,
        ttl_seconds=_AUTH_NONCE_TTL_SECONDS,
        clock=clock,
    )
    if not fresh:
        raise AuthenticationError(
            "auth_nonce_replayed",
            "Request nonce has already been used.",
            remediation="Generate a fresh unique X-Sourdough-Nonce per request.",
        )

    mark_device_used(tx, device_id=device.device_id, clock=clock)
    if required_roles is not None and member.role not in required_roles:
        raise AuthorizationError(
            "insufficient_role",
            f"Role '{member.role}' is not permitted for this operation.",
        )
    return AuthenticatedCaller(company_id=company_id, member=member, device=device)


def mint_step_up_challenge(
    tx: SqlWriteHandle,
    *,
    caller: AuthenticatedCaller,
    method: str,
    path_and_query: str,
    body_sha256: str,
    confirm_slug_header: str,
    clock: Clock,
) -> StepUpChallenge:
    """Mint a short-TTL (`60s`) single-use step-up challenge bound to exact target mutation."""
    if caller.member.role != "owner":
        raise AuthorizationError(
            "owner_required",
            "Step-up challenges may only be requested by an active owner.",
        )
    challenge_id = f"chg_{random_token_b64u(16)}"
    nonce = random_token_b64u(24)
    digest = canonical_stepup_digest(
        company_id=caller.company_id,
        member_id=caller.member.member_id,
        device_id=caller.device.device_id,
        challenge_id=challenge_id,
        nonce=nonce,
        method=method,
        path_and_query=path_and_query,
        body_sha256=body_sha256,
        confirm_slug_header=confirm_slug_header,
    )
    now = clock.now_utc()
    expires_iso = format_utc(now + timedelta(seconds=_STEP_UP_CHALLENGE_TTL_SECONDS))
    meta = {
        "company_id": caller.company_id,
        "member_id": caller.member.member_id,
        "device_id": caller.device.device_id,
        "challenge_id": challenge_id,
        "nonce": nonce,
        "method": method.upper(),
        "path_and_query": path_and_query,
        "body_sha256": body_sha256.lower(),
        "confirm_slug_header": confirm_slug_header,
        "canonical_digest_sha256": digest,
    }
    insert_idempotency_key_once(
        tx,
        scope_kind="step_up_challenge",
        dedupe_key=challenge_id,
        ttl_seconds=_STEP_UP_CHALLENGE_TTL_SECONDS,
        clock=clock,
        request_sha256=digest,
        response_json=json.dumps(meta, sort_keys=True),
    )
    return StepUpChallenge(
        challenge_id=challenge_id,
        nonce=nonce,
        canonical_digest_sha256=digest,
        expires_at=expires_iso,
    )


def verify_and_consume_step_up(
    tx: SqlWriteHandle,
    *,
    caller: AuthenticatedCaller,
    headers: SignedRequestHeaders,
    method: str,
    path_and_query: str,
    body: bytes,
    config: RuntimeConfig,
    is_loopback_client: bool,
    clock: Clock,
    expected_rp_id: str | None = None,
    expected_rp_ids: frozenset[str] | None = None,
    expected_origin: str | None = None,
    expected_origins: frozenset[str] | None = None,
) -> AuthenticatedCaller:
    """Enforce verifiable WebAuthn UV (or loopback-dev) step-up and consume challenge atomically."""
    if caller.member.role != "owner" or caller.member.status != "active":
        raise StepUpRequiredError("Active owner role is required for verifiable step-up.")
    dev = caller.device
    if not dev.step_up_capable or dev.step_up_credential_kind == "none":
        raise StepUpRequiredError(
            "Device lacks a distinct verifiable step-up credential (`step_up_capable = 0`).",
        )
    if not headers.step_up_challenge_id or not headers.step_up_assertion:
        raise StepUpRequiredError

    record = consume_idempotency_key(
        tx,
        scope_kind="step_up_challenge",
        dedupe_key=headers.step_up_challenge_id,
        clock=clock,
    )
    if record is None or record.response_json is None:
        raise StepUpRequiredError("Step-up challenge is missing, expired, or already consumed.")

    challenge_meta = json.loads(record.response_json)
    if not isinstance(challenge_meta, dict):
        raise StepUpRequiredError("Step-up challenge metadata is malformed.")
    step_up_nonce = str(challenge_meta.get("nonce", ""))
    body_sha = sha256_hex(body)
    expected_digest = canonical_stepup_digest(
        company_id=caller.company_id,
        member_id=caller.member.member_id,
        device_id=dev.device_id,
        challenge_id=headers.step_up_challenge_id,
        nonce=step_up_nonce,
        method=method,
        path_and_query=path_and_query,
        body_sha256=body_sha,
        confirm_slug_header=headers.confirm_slug,
    )
    if (
        challenge_meta.get("company_id") != caller.company_id
        or challenge_meta.get("device_id") != dev.device_id
        or challenge_meta.get("member_id") != caller.member.member_id
        or not constant_time_hex_eq(
            str(challenge_meta.get("canonical_digest_sha256", "")), expected_digest
        )
    ):
        raise StepUpRequiredError(
            "Step-up challenge does not match request target or signer device."
        )

    envelope = _verify_step_up_credential(
        tx,
        device=dev,
        assertion=headers.step_up_assertion,
        expected_digest=expected_digest,
        config=config,
        is_loopback_client=is_loopback_client,
        clock=clock,
        expected_rp_id=expected_rp_id,
        expected_rp_ids=expected_rp_ids,
        expected_origin=expected_origin,
        expected_origins=expected_origins,
    )
    envelope_payload = {
        "domain": "sourdough-stepup-v1",
        "company_id": caller.company_id,
        "member_id": caller.member.member_id,
        "device_id": dev.device_id,
        "credential_kind": dev.step_up_credential_kind,
        "challenge_id": headers.step_up_challenge_id,
        "nonce": step_up_nonce,
        "method": method.upper(),
        "path_and_query": path_and_query,
        "body_sha256": body_sha,
        "confirm_slug_header": headers.confirm_slug,
        "canonical_digest_sha256": expected_digest,
        "verified": envelope,
    }
    return AuthenticatedCaller(
        company_id=caller.company_id,
        member=caller.member,
        device=caller.device,
        step_up_verified=True,
        step_up_envelope_json=json.dumps(envelope_payload, sort_keys=True),
    )


def build_resolution_signing_envelope(
    *,
    company_id: str,
    method: str,
    path_and_query: str,
    timestamp_s: str,
    nonce: str,
    raw_body: bytes,
    http_signature_ed25519: str,
    step_up_envelope_json: str | None = None,
) -> str:
    """Build self-contained verifiable non-repudiation envelope for proposal/reconcile decisions."""
    body_sha256 = sha256_hex(raw_body)
    canonical_frame = canonical_http_signing_payload(
        scope=company_id,
        method=method,
        path_and_query=path_and_query,
        timestamp_s=timestamp_s,
        nonce=nonce,
        body_sha256=body_sha256,
    ).decode("utf-8")
    payload: dict[str, object] = {
        "domain": "sourdough-http-v1",
        "scope": company_id,
        "method": method.upper(),
        "path_and_query": path_and_query,
        "timestamp": timestamp_s,
        "nonce": nonce,
        "body_sha256": body_sha256,
        "raw_body": raw_body.decode("utf-8"),
        "canonical_signing_frame": canonical_frame,
        "http_signature_ed25519": http_signature_ed25519,
    }
    if step_up_envelope_json is not None:
        payload["step_up"] = json.loads(step_up_envelope_json)
    return json.dumps(payload, sort_keys=True)


def _verify_step_up_credential(
    tx: SqlWriteHandle,
    *,
    device: DeviceRecord,
    assertion: str,
    expected_digest: str,
    config: RuntimeConfig,
    is_loopback_client: bool,
    clock: Clock,
    expected_rp_id: str | None,
    expected_rp_ids: frozenset[str] | None,
    expected_origin: str | None,
    expected_origins: frozenset[str] | None,
) -> dict[str, object]:
    if device.step_up_public_key_cose is None:
        raise StepUpRequiredError("Device missing step-up public key material.")
    if device.step_up_credential_kind == "webauthn_uv":
        norm_transport = device.public_key_ed25519.strip().rstrip("=")
        cose_ed25519 = extract_cose_ed25519_public_key_b64u(device.step_up_public_key_cose)
        if device.step_up_public_key_cose.strip().rstrip("=") == norm_transport or (
            cose_ed25519 is not None and cose_ed25519.strip().rstrip("=") == norm_transport
        ):
            raise StepUpRequiredError(
                "WebAuthn step-up credential must use distinct key material from the transport key."
            )
        try:
            res = verify_webauthn_uv_assertion(
                cose_public_key_b64u=device.step_up_public_key_cose,
                assertion_json=assertion,
                expected_canonical_digest_sha256=expected_digest,
                prev_sign_count=device.step_up_sign_count,
                expected_rp_id=expected_rp_id,
                expected_rp_ids=expected_rp_ids,
                expected_origin=expected_origin,
                expected_origins=expected_origins,
            )
        except AuthenticationError as exc:
            raise StepUpRequiredError(exc.message) from exc
        update_device_step_up_sign_count(
            tx,
            device_id=device.device_id,
            new_sign_count=res.new_sign_count,
            clock=clock,
        )
        return {
            "sign_count": res.new_sign_count,
            "rp_id_hash_hex": res.rp_id_hash_hex,
            "origin": res.origin,
            "assertion": assertion,
        }

    if device.step_up_credential_kind == "local_dev_key":
        if (
            config.env == "production"
            or not config.allow_local_dev_stepup
            or not is_loopback_client
        ):
            raise StepUpRequiredError(
                "local_dev_key step-up is unconditionally forbidden in production or non-loopback.",
            )
        if device.step_up_public_key_cose.strip().rstrip(
            "="
        ) == device.public_key_ed25519.strip().rstrip("="):
            raise StepUpRequiredError(
                "local_dev_key must be cryptographically distinct from the transport device key.",
            )
        if not verify_ed25519(
            device.step_up_public_key_cose,
            expected_digest.encode("ascii"),
            assertion,
        ):
            raise StepUpRequiredError("Local dev step-up signature verification failed.")
        return {"local_dev_signature": assertion}

    raise StepUpRequiredError("Unsupported step-up credential kind.")


@dataclass(frozen=True, slots=True)
class OwnerRecoveryRequest:
    """Offline Owner Recovery payload verified under `sourdough-recover-v1`."""

    recovery_public_key_ed25519: str
    target_owner_member_id: str
    new_device_public_key_ed25519: str
    device_name: str
    device_kind: DeviceKind
    revoke_device_ids: tuple[str, ...] = ()
    revoke_all_other_devices: bool = False
    new_owner_recovery_key_sha256: str | None = None
    step_up_credential_kind: StepUpCredentialKind = "none"
    step_up_credential_id: str | None = None
    step_up_public_key_cose: str | None = None


def _validate_recovery_step_up_distinct(request: OwnerRecoveryRequest) -> None:
    if request.step_up_credential_kind == "none" or request.step_up_public_key_cose is None:
        return
    norm_rec = request.recovery_public_key_ed25519.strip().rstrip("=")
    norm_stepup = request.step_up_public_key_cose.strip().rstrip("=")
    cose_ed = extract_cose_ed25519_public_key_b64u(request.step_up_public_key_cose)
    if norm_stepup == norm_rec or (
        cose_ed is not None and cose_ed.strip().rstrip("=") == norm_rec
    ):
        raise ValidationError(
            "distinct_step_up_key_required",
            "Step-up credential key must be distinct from the offline owner recovery key.",
        )


def _apply_recovery_revocations(
    tx: SqlWriteHandle,
    *,
    new_device_id: str,
    request: OwnerRecoveryRequest,
    clock: Clock,
) -> None:
    if request.revoke_all_other_devices:
        cursor_id = ""
        while True:
            page = tx.fetch_bounded(
                "SELECT device_id FROM member_devices "
                "WHERE revoked_at IS NULL AND device_id <> ? AND device_id > ? "
                "ORDER BY device_id ASC;",
                (new_device_id, cursor_id),
                max_rows=200,
            )
            if not page.items:
                break
            for row in page.items:
                dev_id = str(row["device_id"])
                cursor_id = dev_id
                revoke_device(tx, device_id=dev_id, clock=clock)
            if not page.has_more:
                break
        return
    for dev_id in request.revoke_device_ids:
        if dev_id != new_device_id:
            revoke_device(tx, device_id=dev_id, clock=clock)


def apply_owner_recovery(
    tx: SqlWriteHandle,
    *,
    company_id: str,
    request: OwnerRecoveryRequest,
    raw_body: bytes,
    timestamp_s: str,
    nonce: str,
    signature_b64u: str,
    trace_id: str,
    clock: Clock,
    id_generator: Callable[[EntityKind], str] = new_id,
) -> DeviceRecord:
    """Verify offline Owner Recovery signature, enroll replacement owner device, and rotate."""
    _validate_timestamp_window(timestamp_s, clock)
    if not nonce.strip():
        raise AuthenticationError("missing_nonce", "Recovery nonce is required.")
    company = get_company(tx)
    if company.company_id != company_id or company.status != "active":
        raise AuthenticationError("company_unavailable", "Target company is not active.")
    if not constant_time_hex_eq(
        sha256_hex(request.recovery_public_key_ed25519),
        company.owner_recovery_key_sha256,
    ):
        raise AuthenticationError("invalid_recovery_key", "Recovery key hash mismatch.")

    target_owner = get_member(tx, request.target_owner_member_id)
    if target_owner.status != "active" or target_owner.role != "owner":
        raise ValidationError("invalid_recovery_target", "Recovery target must be an active owner.")

    payload = canonical_recover_signing_payload(
        company_id=company_id,
        target_owner_member_id=request.target_owner_member_id,
        timestamp_s=timestamp_s,
        nonce=nonce,
        body_sha256=sha256_hex(raw_body),
    )
    if not verify_ed25519(request.recovery_public_key_ed25519, payload, signature_b64u):
        raise AuthenticationError("invalid_recovery_signature", "Recovery signature invalid.")

    fresh = insert_idempotency_key_once(
        tx,
        scope_kind="auth_nonce",
        dedupe_key=f"recover:{nonce}",
        ttl_seconds=_AUTH_NONCE_TTL_SECONDS,
        clock=clock,
    )
    if not fresh:
        raise AuthenticationError("auth_nonce_replayed", "Recovery nonce has already been used.")

    _validate_recovery_step_up_distinct(request)

    new_dev = enroll_device(
        tx,
        member_id=target_owner.member_id,
        name=request.device_name,
        kind=request.device_kind,
        public_key_ed25519=request.new_device_public_key_ed25519,
        clock=clock,
        step_up_credential_kind=request.step_up_credential_kind,
        step_up_credential_id=request.step_up_credential_id,
        step_up_public_key_cose=request.step_up_public_key_cose,
    )
    _apply_recovery_revocations(
        tx,
        new_device_id=new_dev.device_id,
        request=request,
        clock=clock,
    )
    if request.new_owner_recovery_key_sha256 is not None:
        if not _is_sha256_hex(request.new_owner_recovery_key_sha256):
            raise ValidationError(
                "invalid_recovery_hash",
                "new_owner_recovery_key_sha256 must be a 64-char hex SHA-256 digest.",
            )
        rotate_owner_recovery_key(
            tx,
            new_recovery_key_sha256=request.new_owner_recovery_key_sha256.lower(),
            clock=clock,
        )

    append_audit_event(
        tx,
        actor_type="member",
        actor_id=target_owner.member_id,
        device_id=new_dev.device_id,
        event_name="owner.recovery.completed",
        target_ref=new_dev.device_id,
        outcome="succeeded",
        trace_id=trace_id,
        clock=clock,
        id_generator=id_generator,
        details={
            "revoked_all_others": request.revoke_all_other_devices,
            "rotated_recovery_key": request.new_owner_recovery_key_sha256 is not None,
        },
    )
    return new_dev


def rotate_owner_recovery(
    tx: SqlWriteHandle,
    *,
    caller: AuthenticatedCaller,
    new_owner_recovery_key_sha256: str,
    trace_id: str,
    clock: Clock,
    id_generator: Callable[[EntityKind], str] = new_id,
) -> int:
    """Rotate `company.owner_recovery_key_sha256` (requires verified owner step-up)."""
    if caller.member.role != "owner" or not caller.step_up_verified:
        raise StepUpRequiredError("Owner recovery key rotation requires verifiable step-up.")
    if not _is_sha256_hex(new_owner_recovery_key_sha256):
        raise ConflictError(
            "invalid_recovery_hash",
            "new_owner_recovery_key_sha256 must be a 64-char hex SHA-256 digest.",
        )
    updated = rotate_owner_recovery_key(
        tx,
        new_recovery_key_sha256=new_owner_recovery_key_sha256.lower(),
        clock=clock,
    )
    append_audit_event(
        tx,
        actor_type="member",
        actor_id=caller.member.member_id,
        device_id=caller.device.device_id,
        event_name="owner.recovery_key.rotated",
        target_ref=caller.company_id,
        outcome="succeeded",
        trace_id=trace_id,
        clock=clock,
        id_generator=id_generator,
    )
    return int(updated.version)
