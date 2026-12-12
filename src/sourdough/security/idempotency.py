"""L2 `idempotency_keys` TTL store for HTTP, nonces, step-up, webhooks, spend, and alerts."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING

from sourdough.foundation.clock import Clock, format_utc
from sourdough.foundation.errors import ConflictError, ValidationError

_MIN_TTL_BY_SCOPE: dict[str, int] = {
    "auth_nonce": 180,
    "api": 86_400,
    "webhook": 86_400,
    "spend": 86_400,
}

if TYPE_CHECKING:
    from collections.abc import Mapping

    from sourdough.platform.db.runtime import SqlReadHandle, SqlWriteHandle


@dataclass(frozen=True, slots=True)
class IdempotencyRecord:
    """Stored deduplication or short-TTL challenge row from `idempotency_keys`."""

    scope_kind: str
    dedupe_key: str
    request_sha256: str | None
    response_status: int | None
    response_json: str | None
    created_at: str
    expires_at: str


def insert_idempotency_key_once(
    tx: SqlWriteHandle,
    *,
    scope_kind: str,
    dedupe_key: str,
    ttl_seconds: int,
    clock: Clock,
    request_sha256: str | None = None,
    response_status: int | None = None,
    response_json: str | None = None,
) -> bool:
    """Atomically insert `(scope_kind, dedupe_key)` returning True strictly if freshly inserted."""
    min_ttl = _MIN_TTL_BY_SCOPE.get(scope_kind, 1)
    if ttl_seconds < min_ttl:
        raise ValidationError(
            "invalid_idempotency_ttl",
            f"Idempotency TTL for scope '{scope_kind}' must be >= {min_ttl}s.",
        )
    now = clock.now_utc()
    now_iso = format_utc(now)
    expires_iso = format_utc(now + timedelta(seconds=ttl_seconds))
    # Clear any expired row for the exact key first so expired keys do not block re-use.
    tx.execute(
        "DELETE FROM idempotency_keys WHERE scope_kind = ? AND dedupe_key = ? AND expires_at <= ?;",
        (scope_kind, dedupe_key, now_iso),
    )
    inserted = tx.execute(
        "INSERT INTO idempotency_keys ("
        "scope_kind, dedupe_key, request_sha256, response_status, response_json, "
        "created_at, expires_at"
        ") VALUES (?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(scope_kind, dedupe_key) DO NOTHING;",
        (
            scope_kind,
            dedupe_key,
            request_sha256,
            response_status,
            response_json,
            now_iso,
            expires_iso,
        ),
    )
    return inserted == 1


def get_active_idempotency_key(
    handle: SqlReadHandle | SqlWriteHandle,
    *,
    scope_kind: str,
    dedupe_key: str,
    clock: Clock,
) -> IdempotencyRecord | None:
    """Fetch an un-expired idempotency record if present."""
    now_iso = format_utc(clock.now_utc())
    row = handle.fetchone(
        "SELECT * FROM idempotency_keys "
        "WHERE scope_kind = ? AND dedupe_key = ? AND expires_at > ?;",
        (scope_kind, dedupe_key, now_iso),
    )
    return _row_to_record(row) if row is not None else None


def check_or_record_http_idempotency(
    tx: SqlWriteHandle,
    *,
    dedupe_key: str,
    request_sha256: str,
    response_status: int,
    response_json: str,
    clock: Clock,
    ttl_seconds: int = 86_400,
) -> IdempotencyRecord | None:
    """Return prior replay record (409 on payload mismatch), or insert and return None."""
    existing = get_active_idempotency_key(
        tx,
        scope_kind="api",
        dedupe_key=dedupe_key,
        clock=clock,
    )
    if existing is not None:
        if existing.request_sha256 != request_sha256:
            raise ConflictError(
                "idempotency_payload_mismatch",
                "Idempotency-Key was previously used with a different request payload.",
            )
        return existing
    insert_idempotency_key_once(
        tx,
        scope_kind="api",
        dedupe_key=dedupe_key,
        ttl_seconds=ttl_seconds,
        clock=clock,
        request_sha256=request_sha256,
        response_status=response_status,
        response_json=response_json,
    )
    return None


def consume_idempotency_key(
    tx: SqlWriteHandle,
    *,
    scope_kind: str,
    dedupe_key: str,
    clock: Clock,
) -> IdempotencyRecord | None:
    """Atomically read and delete one un-expired key (used for single-use step-up challenges)."""
    existing = get_active_idempotency_key(
        tx,
        scope_kind=scope_kind,
        dedupe_key=dedupe_key,
        clock=clock,
    )
    if existing is None:
        return None
    deleted = tx.execute(
        "DELETE FROM idempotency_keys WHERE scope_kind = ? AND dedupe_key = ?;",
        (scope_kind, dedupe_key),
    )
    return existing if deleted == 1 else None


def gc_expired_idempotency_keys(tx: SqlWriteHandle, *, clock: Clock) -> int:
    """Delete expired rows from `idempotency_keys` and return count removed."""
    now_iso = format_utc(clock.now_utc())
    return tx.execute(
        "DELETE FROM idempotency_keys WHERE expires_at <= ?;",
        (now_iso,),
    )


def _row_to_record(row: Mapping[str, str | int | float | bytes | None]) -> IdempotencyRecord:
    return IdempotencyRecord(
        scope_kind=str(row["scope_kind"]),
        dedupe_key=str(row["dedupe_key"]),
        request_sha256=str(row["request_sha256"]) if row["request_sha256"] is not None else None,
        response_status=int(row["response_status"]) if row["response_status"] is not None else None,
        response_json=str(row["response_json"]) if row["response_json"] is not None else None,
        created_at=str(row["created_at"]),
        expires_at=str(row["expires_at"]),
    )
