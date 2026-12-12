"""L1 Sovereign Node host registry (`host.json`), company records, and member/device store."""

from __future__ import annotations

import base64
import contextlib
import fcntl
import hmac
import json
import os
import threading
from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING

import cbor2

from sourdough.foundation.clock import Clock, format_utc
from sourdough.foundation.errors import (
    AuthenticationError,
    BadRequestError,
    ConflictError,
    NotFoundError,
    ServiceUnavailableError,
    ValidationError,
)
from sourdough.foundation.ids import is_valid_slug, new_id
from sourdough.foundation.types import (
    CompanyPolicy,
    CompanyStatus,
    CoverageResult,
    DeviceKind,
    MemberRole,
    MemberStatus,
    StepUpCredentialKind,
    sha256_hex,
)
from sourdough.platform.db.runtime import CompanyDatabase, SqlReadHandle, SqlWriteHandle

if TYPE_CHECKING:
    import pathlib
    from collections.abc import Iterator


@contextlib.contextmanager
def _file_lock(lock_path: pathlib.Path) -> Iterator[None]:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _atomic_write_text_0600(path: pathlib.Path, text: str) -> None:
    tmp = path.with_suffix(f"{path.suffix}.tmp.{os.getpid()}.{threading.get_ident()}")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(text.encode("utf-8"))
            fh.flush()
            os.fsync(fh.fileno())
        tmp.replace(path)
        path.chmod(0o600)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


@dataclass(frozen=True, slots=True)
class CompanyRecord:
    """Single-row sovereign company identity and policy record."""

    company_id: str
    slug: str
    name: str
    status: CompanyStatus
    paused: bool
    policy: CompanyPolicy
    node_public_key_ed25519: str
    owner_recovery_key_sha256: str
    relay_url: str | None
    version: int
    created_at: str
    updated_at: str

    @property
    def node_id(self) -> str:
        """Return canonical 64-char hex `sha256(node_public_key_ed25519)` routing handle."""
        return sha256_hex(self.node_public_key_ed25519)


@dataclass(frozen=True, slots=True)
class MemberRecord:
    """Sovereign human member enrolled inside a single Company."""

    member_id: str
    display_name: str
    role: MemberRole
    status: MemberStatus
    last_visited_at: str | None
    created_at: str
    updated_at: str


@dataclass(frozen=True, slots=True)
class DeviceRecord:
    """Paired Ed25519 Device key belonging to a Member inside a Company."""

    device_id: str
    member_id: str
    name: str
    kind: DeviceKind
    public_key_ed25519: str
    key_fingerprint_sha256: str
    step_up_capable: bool
    step_up_credential_kind: StepUpCredentialKind
    step_up_credential_id: str | None
    step_up_public_key_cose: str | None
    step_up_sign_count: int
    last_used_at: str | None
    revoked_at: str | None
    created_at: str


@dataclass(frozen=True, slots=True)
class PairingInviteRecord:
    """Single-use short-TTL pairing or team onboarding invite."""

    invite_id: str
    target_member_id: str | None
    invited_role: MemberRole | None
    invited_display_name: str | None
    token_sha256: str
    created_by_member_id: str
    expires_at: str
    consumed_at: str | None
    revoked_at: str | None
    created_at: str


class HostOperatorStore:
    """Manages `<data_dir>/host.json` (mode `0600`) and bounded host `auth_nonce` store."""

    def __init__(
        self,
        data_dir: pathlib.Path,
        *,
        initial_public_keys: tuple[str, ...] = (),
        max_nonces: int = 10_000,
    ) -> None:
        """Initialize host operator key store and bounded in-memory nonce replay cache."""
        self.data_dir = data_dir
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.host_json_path = self.data_dir / "host.json"
        self.bootstrap_tokens_path = self.data_dir / "bootstrap_tokens.json"
        self._lock = threading.RLock()
        self._max_nonces = max_nonces
        self._nonces: dict[str, str] = {}
        if initial_public_keys:
            for key in initial_public_keys:
                self.add_operator_key(key)

    def list_operator_keys(self) -> tuple[str, ...]:
        """Load all authorized Ed25519 public keys from `<data_dir>/host.json`."""
        with self._lock:
            if not self.host_json_path.is_file():
                return ()
            raw = json.loads(self.host_json_path.read_text(encoding="utf-8"))
            keys = raw.get("operator_public_keys", [])
            return tuple(str(k) for k in keys if isinstance(k, str) and k)

    def add_operator_key(self, public_key_ed25519: str) -> None:
        """Atomically persist an authorized host operator public key (mode `0600`)."""
        with self._lock, _file_lock(self.data_dir / ".host.lock"):
            existing = list(self.list_operator_keys())
            if public_key_ed25519 in existing:
                return
            existing.append(public_key_ed25519)
            payload = json.dumps({"operator_public_keys": existing}, indent=2) + "\n"
            _atomic_write_text_0600(self.host_json_path, payload)

    def lookup_by_fingerprint(self, fingerprint_sha256: str) -> str | None:
        """Resolve an authorized host operator public key by its SHA-256 hex fingerprint."""
        for pubkey in self.list_operator_keys():
            if hmac.compare_digest(sha256_hex(pubkey), fingerprint_sha256):
                return pubkey
        return None

    def record_host_nonce(self, nonce: str, *, now_iso: str, expires_iso: str) -> None:
        """Insert a verified host-scoped `auth_nonce` (rejecting replay or live-cache overflow)."""
        with self._lock:
            for k in [key for key, exp in self._nonces.items() if exp <= now_iso]:
                del self._nonces[k]
            if nonce in self._nonces:
                raise AuthenticationError(
                    "auth_nonce_replayed",
                    "Request nonce has already been used.",
                    remediation="Generate a fresh unique X-Sourdough-Nonce per request.",
                )
            if len(self._nonces) >= self._max_nonces:
                raise ServiceUnavailableError(
                    "auth_nonce_cache_full",
                    "Host nonce replay cache is full with unexpired entries.",
                    remediation="Retry shortly once older authentication windows expire.",
                )
            self._nonces[nonce] = expires_iso

    def _load_bootstrap_tokens(self) -> dict[str, str]:
        if not self.bootstrap_tokens_path.is_file():
            return {}
        try:
            loaded = json.loads(self.bootstrap_tokens_path.read_text(encoding="utf-8"))
        except OSError, json.JSONDecodeError:
            return {}
        return (
            {k: v for k, v in loaded.items() if isinstance(k, str) and isinstance(v, str)}
            if isinstance(loaded, dict)
            else {}
        )

    def mint_bootstrap_token(self, token_sha256: str, *, expires_iso: str) -> None:
        """Atomically persist a single-use `60s` loopback bootstrap token across processes."""
        with self._lock, _file_lock(self.data_dir / ".bootstrap_tokens.lock"):
            tokens = self._load_bootstrap_tokens()
            tokens[token_sha256] = expires_iso
            _atomic_write_text_0600(
                self.bootstrap_tokens_path, json.dumps(tokens, indent=2, sort_keys=True) + "\n"
            )

    def consume_bootstrap_token(self, token_sha256: str, *, now_iso: str) -> bool:
        """Atomically consume a valid un-expired loopback bootstrap token across processes."""
        with self._lock, _file_lock(self.data_dir / ".bootstrap_tokens.lock"):
            tokens = self._load_bootstrap_tokens()
            exp = tokens.pop(token_sha256, None)
            pruned = {k: v for k, v in tokens.items() if v > now_iso}
            _atomic_write_text_0600(
                self.bootstrap_tokens_path, json.dumps(pruned, indent=2, sort_keys=True) + "\n"
            )
            return exp is not None and exp > now_iso


def _opt_str(val: object) -> str | None:
    return str(val) if val is not None else None


def _parse_role(val: object) -> MemberRole:
    s = str(val)
    return "owner" if s == "owner" else ("operator" if s == "operator" else "viewer")


def _parse_device_kind(val: object) -> DeviceKind:
    match str(val):
        case "browser":
            return "browser"
        case "mobile":
            return "mobile"
        case "desktop":
            return "desktop"
        case "cli":
            return "cli"
        case _:
            return "loopback"


def _row_to_company(row: dict[str, str | int | float | bytes | None]) -> CompanyRecord:
    return CompanyRecord(
        company_id=str(row["company_id"]),
        slug=str(row["slug"]),
        name=str(row["name"]),
        status="deleted" if str(row["status"]) == "deleted" else "active",
        paused=bool(row["paused"]),
        policy=CompanyPolicy.model_validate_json(str(row["policy_json"])),
        node_public_key_ed25519=str(row["node_public_key_ed25519"]),
        owner_recovery_key_sha256=str(row["owner_recovery_key_sha256"]),
        relay_url=_opt_str(row["relay_url"]),
        version=int(row["version"] or 1),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


def _row_to_member(row: dict[str, str | int | float | bytes | None]) -> MemberRecord:
    return MemberRecord(
        member_id=str(row["member_id"]),
        display_name=str(row["display_name"]),
        role=_parse_role(row["role"]),
        status="revoked" if str(row["status"]) == "revoked" else "active",
        last_visited_at=_opt_str(row["last_visited_at"]),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


def _row_to_device(row: dict[str, str | int | float | bytes | None]) -> DeviceRecord:
    cred_raw = str(row["step_up_credential_kind"])
    cred_kind: StepUpCredentialKind = (
        "webauthn_uv"
        if cred_raw == "webauthn_uv"
        else ("local_dev_key" if cred_raw == "local_dev_key" else "none")
    )
    return DeviceRecord(
        device_id=str(row["device_id"]),
        member_id=str(row["member_id"]),
        name=str(row["name"]),
        kind=_parse_device_kind(row["kind"]),
        public_key_ed25519=str(row["public_key_ed25519"]),
        key_fingerprint_sha256=str(row["key_fingerprint_sha256"]),
        step_up_capable=bool(row["step_up_capable"]),
        step_up_credential_kind=cred_kind,
        step_up_credential_id=_opt_str(row["step_up_credential_id"]),
        step_up_public_key_cose=_opt_str(row["step_up_public_key_cose"]),
        step_up_sign_count=int(row["step_up_sign_count"] or 0),
        last_used_at=_opt_str(row["last_used_at"]),
        revoked_at=_opt_str(row["revoked_at"]),
        created_at=str(row["created_at"]),
    )


def _row_to_invite(row: dict[str, str | int | float | bytes | None]) -> PairingInviteRecord:
    return PairingInviteRecord(
        invite_id=str(row["invite_id"]),
        target_member_id=_opt_str(row["target_member_id"]),
        invited_role=_parse_role(row["invited_role"]) if row["invited_role"] is not None else None,
        invited_display_name=_opt_str(row["invited_display_name"]),
        token_sha256=str(row["token_sha256"]),
        created_by_member_id=str(row["created_by_member_id"]),
        expires_at=str(row["expires_at"]),
        consumed_at=_opt_str(row["consumed_at"]),
        revoked_at=_opt_str(row["revoked_at"]),
        created_at=str(row["created_at"]),
    )


def get_company(handle: SqlReadHandle | SqlWriteHandle) -> CompanyRecord:
    """Load the singleton company record."""
    row = handle.fetchone("SELECT * FROM company WHERE singleton = 1;")
    if row is None:
        raise NotFoundError("company_not_initialized", "Company singleton row does not exist.")
    return _row_to_company(row)


def insert_company_bootstrap(
    tx: SqlWriteHandle,
    *,
    company_id: str,
    slug: str,
    name: str,
    policy: CompanyPolicy,
    node_public_key_ed25519: str,
    owner_recovery_key_sha256: str,
    owner_display_name: str,
    owner_device_name: str,
    owner_device_kind: DeviceKind,
    owner_public_key_ed25519: str,
    relay_url: str | None,
    clock: Clock,
    step_up_credential_kind: StepUpCredentialKind = "none",
    step_up_credential_id: str | None = None,
    step_up_public_key_cose: str | None = None,
) -> tuple[CompanyRecord, MemberRecord, DeviceRecord]:
    """Initialize singleton company row alongside initial active `owner` and `Device`."""
    if not is_valid_slug(slug):
        raise BadRequestError(
            "invalid_slug",
            f"Company slug '{slug}' must match lowercase [a-z0-9-].",
        )
    now_iso = format_utc(clock.now_utc())
    tx.execute(
        "INSERT INTO company ("
        "singleton, company_id, slug, name, status, paused, policy_json, "
        "node_public_key_ed25519, owner_recovery_key_sha256, relay_url, "
        "version, created_at, updated_at"
        ") VALUES (1, ?, ?, ?, 'active', 0, ?, ?, ?, ?, 1, ?, ?);",
        (
            company_id,
            slug,
            name,
            policy.model_dump_json(),
            node_public_key_ed25519,
            owner_recovery_key_sha256,
            relay_url,
            now_iso,
            now_iso,
        ),
    )
    member_id = new_id("member")
    tx.execute(
        "INSERT INTO members ("
        "member_id, display_name, role, status, last_visited_at, created_at, updated_at"
        ") VALUES (?, ?, 'owner', 'active', NULL, ?, ?);",
        (member_id, owner_display_name, now_iso, now_iso),
    )
    device = enroll_device(
        tx,
        member_id=member_id,
        name=owner_device_name,
        kind=owner_device_kind,
        public_key_ed25519=owner_public_key_ed25519,
        clock=clock,
        step_up_credential_kind=step_up_credential_kind,
        step_up_credential_id=step_up_credential_id,
        step_up_public_key_cose=step_up_public_key_cose,
    )
    return get_company(tx), get_member(tx, member_id), device


def _norm_b64u(val: str) -> str:
    return val.strip().rstrip("=")


def _extract_cose_ed25519_b64u(cose_b64u: str) -> str | None:
    """Extract raw Ed25519 public key (Base64URL) from a CBOR COSE_Key if applicable."""
    try:
        clean = cose_b64u.strip()
        padded = clean + "=" * (-len(clean) % 4)
        decoded = cbor2.loads(base64.urlsafe_b64decode(padded.encode("ascii")))
    except ValueError, cbor2.CBORDecodeError:
        return None
    if not isinstance(decoded, dict):
        return None
    if decoded.get(1) == 1 and decoded.get(-1) == 6:
        raw_x = decoded.get(-2)
        if isinstance(raw_x, bytes) and len(raw_x) == 32:
            return base64.urlsafe_b64encode(raw_x).rstrip(b"=").decode("ascii")
    return None


def enroll_device(
    tx: SqlWriteHandle,
    *,
    member_id: str,
    name: str,
    kind: DeviceKind,
    public_key_ed25519: str,
    clock: Clock,
    step_up_credential_kind: StepUpCredentialKind = "none",
    step_up_credential_id: str | None = None,
    step_up_public_key_cose: str | None = None,
) -> DeviceRecord:
    """Insert a new active `member_devices` row (`step_up_capable = 0` unless distinct cred)."""
    now_iso = format_utc(clock.now_utc())
    device_id = new_id("device")
    fp = sha256_hex(public_key_ed25519)
    if step_up_credential_kind != "none":
        if not step_up_public_key_cose or not step_up_public_key_cose.strip():
            raise ValidationError(
                "missing_step_up_credential",
                f"step_up_credential_kind='{step_up_credential_kind}' requires a step-up key.",
            )
        if step_up_credential_kind == "webauthn_uv" and (
            not step_up_credential_id or not step_up_credential_id.strip()
        ):
            raise ValidationError(
                "missing_step_up_credential",
                "webauthn_uv enrollment requires a non-empty step_up_credential_id.",
            )
        norm_transport = _norm_b64u(public_key_ed25519)
        norm_stepup = _norm_b64u(step_up_public_key_cose)
        cose_ed25519 = _extract_cose_ed25519_b64u(step_up_public_key_cose)
        if norm_stepup == norm_transport or (
            cose_ed25519 is not None and _norm_b64u(cose_ed25519) == norm_transport
        ):
            raise ValidationError(
                "distinct_step_up_key_required",
                "Step-up credential must use key material distinct from the transport device key.",
            )
    step_up_capable = 1 if step_up_credential_kind != "none" else 0
    tx.execute(
        "INSERT INTO member_devices ("
        "device_id, member_id, name, kind, public_key_ed25519, key_fingerprint_sha256, "
        "step_up_capable, step_up_credential_kind, step_up_credential_id, "
        "step_up_public_key_cose, step_up_sign_count, last_used_at, revoked_at, created_at"
        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, NULL, NULL, ?);",
        (
            device_id,
            member_id,
            name,
            kind,
            public_key_ed25519,
            fp,
            step_up_capable,
            step_up_credential_kind,
            step_up_credential_id,
            step_up_public_key_cose,
            now_iso,
        ),
    )
    row = tx.fetchone("SELECT * FROM member_devices WHERE device_id = ?;", (device_id,))
    if row is None:
        raise NotFoundError("device_not_found", f"Device '{device_id}' missing after insert.")
    return _row_to_device(row)


def get_member(handle: SqlReadHandle | SqlWriteHandle, member_id: str) -> MemberRecord:
    """Fetch a member by `member_id`."""
    row = handle.fetchone("SELECT * FROM members WHERE member_id = ?;", (member_id,))
    if row is None:
        raise NotFoundError("member_not_found", f"Member '{member_id}' not found.")
    return _row_to_member(row)


def list_members(
    handle: SqlReadHandle | SqlWriteHandle,
    *,
    limit: int = 200,
) -> CoverageResult[MemberRecord]:
    """List company members bounded by `limit` with honest truncation coverage."""
    if limit < 1:
        raise ValidationError("invalid_limit", "Member list limit must be >= 1.")
    page = handle.fetch_bounded(
        "SELECT * FROM members ORDER BY created_at ASC LIMIT ?;",
        (limit + 1,),
        max_rows=limit,
    )
    return CoverageResult(
        items=tuple(_row_to_member(r) for r in page.items),
        has_more=page.has_more,
        coverage_complete=page.coverage_complete,
    )


def list_devices(
    handle: SqlReadHandle | SqlWriteHandle,
    *,
    member_id: str | None = None,
    limit: int = 200,
) -> CoverageResult[DeviceRecord]:
    """List paired devices bounded by `limit` with honest truncation coverage."""
    if limit < 1:
        raise ValidationError("invalid_limit", "Device list limit must be >= 1.")
    sql = (
        "SELECT * FROM member_devices WHERE member_id = ? ORDER BY created_at ASC LIMIT ?;"
        if member_id is not None
        else "SELECT * FROM member_devices ORDER BY created_at ASC LIMIT ?;"
    )
    params: tuple[str | int, ...] = (
        (member_id, limit + 1) if member_id is not None else (limit + 1,)
    )
    page = handle.fetch_bounded(sql, params, max_rows=limit)
    return CoverageResult(
        items=tuple(_row_to_device(r) for r in page.items),
        has_more=page.has_more,
        coverage_complete=page.coverage_complete,
    )


def find_active_device_by_fingerprint(
    handle: SqlReadHandle | SqlWriteHandle, fingerprint_sha256: str
) -> tuple[MemberRecord, DeviceRecord] | None:
    """Resolve an active unrevoked `(Member, Device)` pair by Ed25519 key fingerprint."""
    dev_row = handle.fetchone(
        "SELECT * FROM member_devices WHERE key_fingerprint_sha256 = ? AND revoked_at IS NULL;",
        (fingerprint_sha256,),
    )
    if dev_row is None:
        return None
    mem_row = handle.fetchone(
        "SELECT * FROM members WHERE member_id = ? AND status = 'active';",
        (str(dev_row["member_id"]),),
    )
    return (_row_to_member(mem_row), _row_to_device(dev_row)) if mem_row is not None else None


def count_active_owners_with_devices(
    tx: SqlWriteHandle,
    *,
    excluding_member_id: str | None = None,
    excluding_device_id: str | None = None,
) -> int:
    """Count active owners retaining >= 1 unrevoked device (mandatory last-owner invariant)."""
    row = tx.fetchone(
        "SELECT COUNT(DISTINCT m.member_id) AS cnt FROM members m "
        "JOIN member_devices d ON d.member_id = m.member_id "
        "WHERE m.status = 'active' AND m.role = 'owner' AND d.revoked_at IS NULL "
        "AND (? IS NULL OR m.member_id <> ?) AND (? IS NULL OR d.device_id <> ?);",
        (excluding_member_id, excluding_member_id, excluding_device_id, excluding_device_id),
    )
    return int(row["cnt"] or 0) if row is not None else 0


def update_member_role(
    tx: SqlWriteHandle,
    *,
    member_id: str,
    new_role: MemberRole,
    clock: Clock,
) -> MemberRecord:
    """Update a member's role while enforcing the race-free last-active-owner invariant."""
    member = get_member(tx, member_id)
    if member.status != "active":
        raise ConflictError("member_revoked", f"Member '{member_id}' is revoked.")
    if (
        member.role == "owner"
        and new_role != "owner"
        and count_active_owners_with_devices(tx, excluding_member_id=member_id) < 1
    ):
        raise ConflictError(
            "last_active_owner",
            "Cannot demote the last active owner holding an unrevoked Device.",
            remediation="Promote another active member with a paired device to owner first.",
        )
    now_iso = format_utc(clock.now_utc())
    tx.execute(
        "UPDATE members SET role = ?, updated_at = ? WHERE member_id = ?;",
        (new_role, now_iso, member_id),
    )
    return get_member(tx, member_id)


def revoke_member(
    tx: SqlWriteHandle,
    *,
    member_id: str,
    clock: Clock,
) -> MemberRecord:
    """Soft-revoke a member and cascade revocation to devices and open invites."""
    member = get_member(tx, member_id)
    if member.status == "revoked":
        return member
    if (
        member.role == "owner"
        and count_active_owners_with_devices(tx, excluding_member_id=member_id) < 1
    ):
        raise ConflictError(
            "last_active_owner",
            "Cannot revoke the last active owner holding an unrevoked Device.",
            remediation="Ensure another active owner with an unrevoked device exists first.",
        )
    now_iso = format_utc(clock.now_utc())
    tx.execute(
        "UPDATE members SET status = 'revoked', updated_at = ? WHERE member_id = ?;",
        (now_iso, member_id),
    )
    tx.execute(
        "UPDATE member_devices SET revoked_at = ? WHERE member_id = ? AND revoked_at IS NULL;",
        (now_iso, member_id),
    )
    tx.execute(
        "UPDATE pairing_invites SET revoked_at = ? "
        "WHERE (target_member_id = ? OR created_by_member_id = ?) "
        "  AND consumed_at IS NULL AND revoked_at IS NULL;",
        (now_iso, member_id, member_id),
    )
    return get_member(tx, member_id)


def revoke_device(
    tx: SqlWriteHandle,
    *,
    device_id: str,
    clock: Clock,
) -> DeviceRecord:
    """Soft-revoke a paired device while preserving >= 1 active owner with a device."""
    row = tx.fetchone("SELECT * FROM member_devices WHERE device_id = ?;", (device_id,))
    if row is None:
        raise NotFoundError("device_not_found", f"Device '{device_id}' not found.")
    device = _row_to_device(row)
    if device.revoked_at is not None:
        return device
    member = get_member(tx, device.member_id)
    if (
        member.role == "owner"
        and member.status == "active"
        and count_active_owners_with_devices(tx, excluding_device_id=device_id) < 1
    ):
        raise ConflictError(
            "last_active_owner_device",
            "Cannot revoke the last unrevoked Device of the last active owner.",
            remediation="Pair a replacement owner device before revoking this device.",
        )
    now_iso = format_utc(clock.now_utc())
    tx.execute(
        "UPDATE member_devices SET revoked_at = ? WHERE device_id = ?;",
        (now_iso, device_id),
    )
    updated = tx.fetchone("SELECT * FROM member_devices WHERE device_id = ?;", (device_id,))
    if updated is None:
        raise NotFoundError("device_not_found", f"Device '{device_id}' disappeared.")
    return _row_to_device(updated)


def create_pairing_invite(
    tx: SqlWriteHandle,
    *,
    created_by_member_id: str,
    token_sha256: str,
    clock: Clock,
    ttl_seconds: int = 600,
    target_member_id: str | None = None,
    invited_role: MemberRole | None = None,
    invited_display_name: str | None = None,
) -> PairingInviteRecord:
    """Create a single-use short-TTL device-pairing or team-onboarding invite."""
    now = clock.now_utc()
    now_iso = format_utc(now)
    expires_iso = format_utc(now + timedelta(seconds=ttl_seconds))
    invite_id = new_id("pairing_invite")
    tx.execute(
        "INSERT INTO pairing_invites ("
        "invite_id, target_member_id, invited_role, invited_display_name, "
        "token_sha256, created_by_member_id, expires_at, consumed_at, revoked_at, created_at"
        ") VALUES (?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?);",
        (
            invite_id,
            target_member_id,
            invited_role,
            invited_display_name,
            token_sha256,
            created_by_member_id,
            expires_iso,
            now_iso,
        ),
    )
    row = tx.fetchone("SELECT * FROM pairing_invites WHERE invite_id = ?;", (invite_id,))
    if row is None:
        raise NotFoundError("invite_not_found", f"Invite '{invite_id}' missing after insert.")
    return _row_to_invite(row)


def redeem_pairing_invite(
    tx: SqlWriteHandle,
    *,
    token_sha256: str,
    new_device_public_key_ed25519: str,
    device_name: str,
    device_kind: DeviceKind,
    clock: Clock,
    step_up_credential_kind: StepUpCredentialKind = "none",
    step_up_credential_id: str | None = None,
    step_up_public_key_cose: str | None = None,
) -> tuple[MemberRecord, DeviceRecord]:
    """Atomically redeem a valid single-use pairing invite (uniform 401 on failure)."""
    company = get_company(tx)
    if company.status != "active":
        raise AuthenticationError("invite_invalid", "Pairing invite is invalid or expired.")
    now_iso = format_utc(clock.now_utc())
    row = tx.fetchone(
        "SELECT * FROM pairing_invites "
        "WHERE token_sha256 = ? AND consumed_at IS NULL AND revoked_at IS NULL AND expires_at > ?;",
        (token_sha256, now_iso),
    )
    if row is None:
        raise AuthenticationError("invite_invalid", "Pairing invite is invalid or expired.")
    invite = _row_to_invite(row)

    creator = tx.fetchone(
        "SELECT * FROM members WHERE member_id = ? AND status = 'active';",
        (invite.created_by_member_id,),
    )
    if creator is None:
        raise AuthenticationError("invite_invalid", "Pairing invite is invalid or expired.")
    if invite.target_member_id is None and str(creator["role"]) != "owner":
        raise AuthenticationError("invite_invalid", "Pairing invite is invalid or expired.")

    changed = tx.execute(
        "UPDATE pairing_invites SET consumed_at = ? "
        "WHERE invite_id = ? AND consumed_at IS NULL AND revoked_at IS NULL AND expires_at > ?;",
        (now_iso, invite.invite_id, now_iso),
    )
    if changed != 1:
        raise AuthenticationError("invite_invalid", "Pairing invite is invalid or expired.")

    if invite.target_member_id is not None:
        target_row = tx.fetchone(
            "SELECT * FROM members WHERE member_id = ? AND status = 'active';",
            (invite.target_member_id,),
        )
        if target_row is None:
            raise AuthenticationError("invite_invalid", "Pairing invite is invalid or expired.")
        member = _row_to_member(target_row)
    else:
        member_id = new_id("member")
        tx.execute(
            "INSERT INTO members ("
            "member_id, display_name, role, status, last_visited_at, created_at, updated_at"
            ") VALUES (?, ?, ?, 'active', NULL, ?, ?);",
            (member_id, invite.invited_display_name, invite.invited_role, now_iso, now_iso),
        )
        member = get_member(tx, member_id)

    device = enroll_device(
        tx,
        member_id=member.member_id,
        name=device_name,
        kind=device_kind,
        public_key_ed25519=new_device_public_key_ed25519,
        clock=clock,
        step_up_credential_kind=step_up_credential_kind,
        step_up_credential_id=step_up_credential_id,
        step_up_public_key_cose=step_up_public_key_cose,
    )
    return member, device


def update_company_policy(
    tx: SqlWriteHandle,
    *,
    policy: CompanyPolicy,
    expected_version: int,
    clock: Clock,
) -> CompanyRecord:
    """Update `company.policy_json` with optimistic CAS on `version`."""
    now_iso = format_utc(clock.now_utc())
    changed = tx.execute(
        "UPDATE company SET policy_json = ?, version = version + 1, updated_at = ? "
        "WHERE singleton = 1 AND version = ?;",
        (policy.model_dump_json(), now_iso, expected_version),
    )
    if changed != 1:
        raise ConflictError(
            "version_conflict",
            "Company policy version mismatch; re-fetch GET /policy and retry.",
        )
    return get_company(tx)


def set_company_paused(tx: SqlWriteHandle, *, paused: bool, clock: Clock) -> CompanyRecord:
    """Flip `company.paused` flag atomically."""
    now_iso = format_utc(clock.now_utc())
    tx.execute(
        "UPDATE company SET paused = ?, version = version + 1, updated_at = ? WHERE singleton = 1;",
        (1 if paused else 0, now_iso),
    )
    return get_company(tx)


def set_company_relay_url(
    tx: SqlWriteHandle, *, relay_url: str | None, clock: Clock
) -> CompanyRecord:
    """Update or clear `company.relay_url`."""
    now_iso = format_utc(clock.now_utc())
    tx.execute(
        "UPDATE company SET relay_url = ?, version = version + 1, updated_at = ? "
        "WHERE singleton = 1;",
        (relay_url, now_iso),
    )
    return get_company(tx)


def rotate_owner_recovery_key(
    tx: SqlWriteHandle,
    *,
    new_recovery_key_sha256: str,
    clock: Clock,
) -> CompanyRecord:
    """Atomically rotate `company.owner_recovery_key_sha256`."""
    now_iso = format_utc(clock.now_utc())
    tx.execute(
        "UPDATE company SET owner_recovery_key_sha256 = ?, version = version + 1, updated_at = ? "
        "WHERE singleton = 1;",
        (new_recovery_key_sha256, now_iso),
    )
    return get_company(tx)


def update_member_last_visited(
    tx: SqlWriteHandle,
    *,
    member_id: str,
    ack_at_iso: str,
    clock: Clock,
) -> MemberRecord:
    """Monotonically advance `members.last_visited_at` clamped to `<= now()`."""
    now_iso = format_utc(clock.now_utc())
    clamped = ack_at_iso if ack_at_iso <= now_iso else now_iso
    tx.execute(
        "UPDATE members SET last_visited_at = "
        "CASE WHEN last_visited_at IS NULL OR last_visited_at < ? THEN ? ELSE last_visited_at END, "
        "updated_at = ? WHERE member_id = ?;",
        (clamped, clamped, now_iso, member_id),
    )
    return get_member(tx, member_id)


def update_device_step_up_sign_count(
    tx: SqlWriteHandle,
    *,
    device_id: str,
    new_sign_count: int,
    clock: Clock,
) -> None:
    """Monotonically advance WebAuthn `step_up_sign_count` and `last_used_at`."""
    now_iso = format_utc(clock.now_utc())
    tx.execute(
        "UPDATE member_devices SET step_up_sign_count = ?, last_used_at = ? WHERE device_id = ?;",
        (new_sign_count, now_iso, device_id),
    )


def mark_device_used(tx: SqlWriteHandle, *, device_id: str, clock: Clock) -> None:
    """Record `last_used_at` on a verified device."""
    now_iso = format_utc(clock.now_utc())
    tx.execute(
        "UPDATE member_devices SET last_used_at = ? WHERE device_id = ?;",
        (now_iso, device_id),
    )


def mark_company_deleted_and_revoke_all(tx: SqlWriteHandle, *, clock: Clock) -> CompanyRecord:
    """Mark company deleted, pause, and revoke all devices & pairing invites in one Tx."""
    now_iso = format_utc(clock.now_utc())
    tx.execute(
        "UPDATE company SET status = 'deleted', paused = 1, relay_url = NULL, "
        "version = version + 1, updated_at = ? WHERE singleton = 1;",
        (now_iso,),
    )
    tx.execute(
        "UPDATE member_devices SET revoked_at = ? WHERE revoked_at IS NULL;",
        (now_iso,),
    )
    tx.execute(
        "UPDATE pairing_invites SET revoked_at = ? "
        "WHERE consumed_at IS NULL AND revoked_at IS NULL;",
        (now_iso,),
    )
    return get_company(tx)


class NodeRegistry:
    """Mounts and manages physically isolated `<data_dir>/companies/<company_id>/` nodes."""

    def __init__(self, data_dir: pathlib.Path, *, single_company: bool = False) -> None:
        """Initialize company directory registry."""
        self.data_dir = data_dir
        self.companies_root = self.data_dir / "companies"
        self.companies_root.mkdir(parents=True, exist_ok=True)
        self.single_company = single_company
        self._lock = threading.RLock()
        self._mounted: dict[str, CompanyDatabase] = {}

    def mount_existing(self) -> tuple[str, ...]:
        """Discover and mount all existing `<data_dir>/companies/<company_id>/` directories."""
        mounted_ids: list[str] = []
        with self._lock:
            if self.single_company and self._mounted:
                return ()
            for candidate in sorted(self.companies_root.iterdir()):
                if self.single_company and self._mounted:
                    break
                if not candidate.is_dir() or not (candidate / "state.db").is_file():
                    continue
                company_id = candidate.name
                if company_id in self._mounted:
                    continue
                db = CompanyDatabase(candidate, auto_migrate=True)
                self._mounted[company_id] = db
                mounted_ids.append(company_id)
        return tuple(mounted_ids)

    def mount_company(self, company_id: str) -> CompanyDatabase:
        """Mount or return an already-mounted `CompanyDatabase`."""
        if (
            not company_id
            or company_id in {".", ".."}
            or any(t in company_id for t in ("/", "\\", "..", "\x00"))
        ):
            raise ValidationError("invalid_company_id", f"Invalid company_id: {company_id!r}")
        with self._lock:
            existing = self._mounted.get(company_id)
            if existing is not None:
                return existing
            if self.single_company and self._mounted:
                raise ConflictError(
                    "single_company_host",
                    "This host runs in --single-company mode and already mounts one company.",
                )
            db = CompanyDatabase(self.companies_root / company_id, auto_migrate=True)
            self._mounted[company_id] = db
            return db

    def get(self, company_id: str) -> CompanyDatabase:
        """Return mounted `CompanyDatabase` or raise 404."""
        with self._lock:
            db = self._mounted.get(company_id)
            if db is None:
                raise NotFoundError("company_not_found", f"Company '{company_id}' is not mounted.")
            return db

    def list_mounted_ids(self) -> tuple[str, ...]:
        """Return sorted IDs of all mounted companies."""
        with self._lock:
            return tuple(sorted(self._mounted))

    def unmount(self, company_id: str) -> None:
        """Close and unmount a company database cleanly."""
        with self._lock:
            db = self._mounted.pop(company_id, None)
            if db is not None:
                db.close()

    def close_all(self) -> None:
        """Close all mounted company databases and release all `node.lock` handles."""
        with self._lock:
            for db in self._mounted.values():
                db.close()
            self._mounted.clear()
