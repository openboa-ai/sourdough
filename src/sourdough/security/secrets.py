"""L2 server-only Secrets lifecycle: write-ahead creation, grace rotation, revocation, sweeper."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict, TypeAdapter
from pydantic import ValidationError as PydanticValidationError

from sourdough.foundation.clock import Clock, format_utc
from sourdough.foundation.errors import ConflictError, NotFoundError, ValidationError
from sourdough.foundation.ids import generate_uuidv7_str, new_id
from sourdough.foundation.types import CoverageResult, SecretStatus
from sourdough.security.audit import append_audit_event

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from sourdough.foundation.ids import EntityKind
    from sourdough.foundation.ports import SecretStore
    from sourdough.platform.db.runtime import CompanyDatabase, SqlReadHandle, SqlWriteHandle

_PENDING_HANDLE_TTL_SECONDS = 300
_ROTATION_GRACE_SECONDS = 60


@dataclass(frozen=True, slots=True)
class SupersededRefEntry:
    """Tracked pending or superseded ciphertext handle inside `superseded_refs_json`."""

    store_ref: str
    status: str  # pending | superseded
    delete_after_at: str


@dataclass(frozen=True, slots=True)
class SecretRecord:
    """Metadata-only view of one company secret (never carries plaintext)."""

    secret_id: str
    name: str
    connector_id: str | None
    status: SecretStatus
    store_ref: str | None
    superseded_refs: tuple[SupersededRefEntry, ...]
    version: int
    revoked_at: str | None
    created_at: str
    updated_at: str


class _SupersededRefCodec(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    store_ref: str
    status: str
    delete_after_at: str


def _parse_superseded(raw_json: str) -> tuple[SupersededRefEntry, ...]:
    adapter: TypeAdapter[list[_SupersededRefCodec]] = TypeAdapter(list[_SupersededRefCodec])
    try:
        items = adapter.validate_json(raw_json)
    except PydanticValidationError as exc:
        raise ValidationError(
            "invalid_superseded_refs", "Secret superseded_refs_json metadata is malformed."
        ) from exc
    return tuple(
        SupersededRefEntry(
            store_ref=item.store_ref,
            status=item.status,
            delete_after_at=item.delete_after_at,
        )
        for item in items
    )


def _dump_superseded(entries: tuple[SupersededRefEntry, ...]) -> str:
    adapter: TypeAdapter[list[_SupersededRefCodec]] = TypeAdapter(list[_SupersededRefCodec])
    models = [
        _SupersededRefCodec(
            store_ref=e.store_ref,
            status=e.status,
            delete_after_at=e.delete_after_at,
        )
        for e in entries
    ]
    return adapter.dump_json(models).decode("utf-8")


def _row_to_secret(row: Mapping[str, str | int | float | bytes | None]) -> SecretRecord:
    raw_status = str(row["status"])
    status: SecretStatus = "revoked"
    if raw_status == "pending":
        status = "pending"
    elif raw_status == "active":
        status = "active"
    elif raw_status == "awaiting_rebind":
        status = "awaiting_rebind"
    return SecretRecord(
        secret_id=str(row["secret_id"]),
        name=str(row["name"]),
        connector_id=str(row["connector_id"]) if row["connector_id"] is not None else None,
        status=status,
        store_ref=str(row["store_ref"]) if row["store_ref"] is not None else None,
        superseded_refs=_parse_superseded(str(row["superseded_refs_json"])),
        version=int(row["version"] or 1),
        revoked_at=str(row["revoked_at"]) if row["revoked_at"] is not None else None,
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


def list_secrets(
    handle: SqlReadHandle | SqlWriteHandle,
    *,
    include_revoked: bool = False,
    limit: int = 200,
) -> CoverageResult[SecretRecord]:
    """List metadata-only company secrets bounded by `limit` with honest coverage."""
    sql = (
        "SELECT * FROM secrets ORDER BY created_at DESC, secret_id DESC;"
        if include_revoked
        else (
            "SELECT * FROM secrets WHERE status <> 'revoked' "
            "ORDER BY created_at DESC, secret_id DESC;"
        )
    )
    page = handle.fetch_bounded(sql, max_rows=limit)
    return CoverageResult(
        items=tuple(_row_to_secret(r) for r in page.items),
        has_more=page.has_more,
        coverage_complete=page.coverage_complete,
    )


def get_secret(handle: SqlReadHandle | SqlWriteHandle, secret_id: str) -> SecretRecord:
    """Fetch a single secret metadata row by ID."""
    row = handle.fetchone("SELECT * FROM secrets WHERE secret_id = ?;", (secret_id,))
    if row is None:
        raise NotFoundError("secret_not_found", f"Secret '{secret_id}' not found.")
    return _row_to_secret(row)


def get_active_secret_by_name(
    handle: SqlReadHandle | SqlWriteHandle,
    name: str,
) -> SecretRecord | None:
    """Resolve an active, unrevoked secret metadata row by name."""
    row = handle.fetchone(
        "SELECT * FROM secrets WHERE name = ? AND status = 'active' "
        "AND revoked_at IS NULL AND store_ref IS NOT NULL;",
        (name,),
    )
    return _row_to_secret(row) if row is not None else None


def has_inactive_secret_by_name(
    handle: SqlReadHandle | SqlWriteHandle,
    name: str,
) -> bool:
    """Return True if the company has a revoked/awaiting_rebind/pending secret row for `name`."""
    row = handle.fetchone(
        "SELECT 1 FROM secrets "
        "WHERE name = ? AND status IN ('awaiting_rebind', 'revoked', 'pending') "
        "LIMIT 1;",
        (name,),
    )
    return row is not None


class SecretService:
    """Crash- and race-safe orchestration of SQLite metadata + `SecretStore` ciphertext."""

    def __init__(
        self,
        *,
        company_id: str,
        db: CompanyDatabase,
        secret_store: SecretStore,
        clock: Clock,
        on_revoked: Callable[[str], None] | None = None,
        id_generator: Callable[[EntityKind], str] = new_id,
    ) -> None:
        """Initialize secret lifecycle manager for one mounted company."""
        self._company_id = company_id
        self._db = db
        self._store = secret_store
        self._clock = clock
        self._on_revoked = on_revoked
        self._id_generator = id_generator

    def _new_secret_id(self) -> str:
        return self._id_generator("secret")

    def _new_handle_suffix(self) -> str:
        if self._id_generator is not new_id:
            return self._id_generator("secret").split("_", 1)[-1]
        return generate_uuidv7_str()

    def _prepare_pending_secret_tx(
        self,
        tx: SqlWriteHandle,
        *,
        name: str,
        connector_id: str | None,
        authorize_in_tx: Callable[[SqlWriteHandle], None] | None,
        resolve_resume_id_in_tx: Callable[[SqlWriteHandle], str | None] | None,
        on_pending_in_tx: Callable[[SqlWriteHandle, str], None] | None,
        on_committed_in_tx: Callable[[SqlWriteHandle, SecretRecord], None] | None,
    ) -> tuple[SecretRecord | None, str, str, int]:
        if authorize_in_tx is not None:
            authorize_in_tx(tx)
        resume_id = resolve_resume_id_in_tx(tx) if resolve_resume_id_in_tx is not None else None
        secret_id = resume_id or self._new_secret_id()
        handle = f"{secret_id}@v1_{self._new_handle_suffix()}"
        now = self._clock.now_utc()
        now_iso = format_utc(now)
        delete_after = format_utc(now + timedelta(seconds=_PENDING_HANDLE_TTL_SECONDS))
        pending_entry = SupersededRefEntry(handle, "pending", delete_after)
        existing_row = (
            tx.fetchone("SELECT * FROM secrets WHERE secret_id = ?;", (secret_id,))
            if resume_id is not None
            else None
        )
        if existing_row is not None:
            existing = _row_to_secret(existing_row)
            if existing.status == "active":
                if on_committed_in_tx is not None:
                    on_committed_in_tx(tx, existing)
                return existing, secret_id, handle, existing.version
            if existing.status == "pending":
                next_sup = (*existing.superseded_refs, pending_entry)
                tx.execute(
                    "UPDATE secrets SET superseded_refs_json = ?, updated_at = ? "
                    "WHERE secret_id = ?;",
                    (_dump_superseded(next_sup), now_iso, secret_id),
                )
                if on_pending_in_tx is not None:
                    on_pending_in_tx(tx, secret_id)
                return None, secret_id, handle, existing.version
            was_created = tx.fetchone(
                "SELECT 1 AS hit FROM audit_log "
                "WHERE event_name = 'secret.created' AND target_ref = ? LIMIT 1;",
                (secret_id,),
            )
            if existing.status != "revoked" or was_created is not None:
                raise ConflictError(
                    "secret_version_conflict",
                    f"In-flight secret '{secret_id}' transitioned to '{existing.status}'.",
                )
            # Abandoned pending row was swept before creation ever completed; start fresh attempt.
            secret_id = self._new_secret_id()
            handle = f"{secret_id}@v1_{self._new_handle_suffix()}"
            pending_entry = SupersededRefEntry(handle, "pending", delete_after)
        tx.execute(
            "INSERT INTO secrets ("
            "secret_id, name, connector_id, status, store_ref, superseded_refs_json, "
            "version, revoked_at, created_at, updated_at"
            ") VALUES (?, ?, ?, 'pending', NULL, ?, 1, NULL, ?, ?);",
            (
                secret_id,
                name.strip(),
                connector_id,
                _dump_superseded((pending_entry,)),
                now_iso,
                now_iso,
            ),
        )
        if on_pending_in_tx is not None:
            on_pending_in_tx(tx, secret_id)
        return None, secret_id, handle, 1

    def create_secret(
        self,
        *,
        name: str,
        plaintext: str,
        actor_id: str,
        device_id: str | None,
        trace_id: str,
        connector_id: str | None = None,
        authorize_in_tx: Callable[[SqlWriteHandle], None] | None = None,
        resolve_resume_id_in_tx: Callable[[SqlWriteHandle], str | None] | None = None,
        on_pending_in_tx: Callable[[SqlWriteHandle, str], None] | None = None,
        on_committed_in_tx: Callable[[SqlWriteHandle, SecretRecord], None] | None = None,
    ) -> SecretRecord:
        """Write-ahead create secret (`pending -> SecretStore.put -> active`) crash-safely."""
        if not name.strip() or not plaintext:
            raise ValidationError("invalid_secret", "Secret name and value must be non-empty.")

        # Tx 1: write-ahead pending metadata row (or resume an in-flight pending row) before put().
        with self._db.write_tx() as tx:
            already_active, secret_id, handle, expected_pending_version = (
                self._prepare_pending_secret_tx(
                    tx,
                    name=name,
                    connector_id=connector_id,
                    authorize_in_tx=authorize_in_tx,
                    resolve_resume_id_in_tx=resolve_resume_id_in_tx,
                    on_pending_in_tx=on_pending_in_tx,
                    on_committed_in_tx=on_committed_in_tx,
                )
            )
            if already_active is not None:
                return already_active

        # External vault write outside SQLite Tx.
        self._store.put(self._company_id, handle, plaintext)

        # Tx 2: promote pending -> active, preserving any earlier pending handles for sweep.
        raced = False
        created: SecretRecord | None = None
        with self._db.write_tx() as tx:
            if authorize_in_tx is not None:
                try:
                    authorize_in_tx(tx)
                except BaseException:
                    self._store.delete(self._company_id, handle)
                    raise
            live = get_secret(tx, secret_id)
            if live.status != "pending" or live.version != expected_pending_version:
                raced = True
            else:
                remaining = tuple(e for e in live.superseded_refs if e.store_ref != handle)
                now2 = format_utc(self._clock.now_utc())
                tx.execute(
                    "UPDATE secrets SET status = 'active', store_ref = ?, "
                    "superseded_refs_json = ?, version = version + 1, updated_at = ? "
                    "WHERE secret_id = ? AND status = 'pending' AND version = ?;",
                    (
                        handle,
                        _dump_superseded(remaining),
                        now2,
                        secret_id,
                        expected_pending_version,
                    ),
                )
                append_audit_event(
                    tx,
                    actor_type="member",
                    actor_id=actor_id,
                    device_id=device_id,
                    event_name="secret.created",
                    target_ref=secret_id,
                    outcome="succeeded",
                    trace_id=trace_id,
                    clock=self._clock,
                    id_generator=self._id_generator,
                    details={"name": name.strip(), "connector_id": connector_id},
                )
                created = get_secret(tx, secret_id)
                if on_committed_in_tx is not None:
                    on_committed_in_tx(tx, created)
        if raced or created is None:
            self._store.delete(self._company_id, handle)
            raise ConflictError("secret_version_conflict", "Secret creation raced concurrently.")
        return created

    def rotate_secret(
        self,
        *,
        secret_id: str,
        plaintext: str,
        expected_version: int,
        actor_id: str,
        device_id: str | None,
        trace_id: str,
        authorize_in_tx: Callable[[SqlWriteHandle], None] | None = None,
    ) -> SecretRecord:
        """Race-safe rotation supporting `active` & `awaiting_rebind` with 60s grace window."""
        if not plaintext:
            raise ValidationError("invalid_secret", "Rotated secret value must be non-empty.")

        # Tx 1: write-ahead register candidate handle inside superseded_refs_json.
        with self._db.write_tx() as tx:
            if authorize_in_tx is not None:
                authorize_in_tx(tx)
            current = get_secret(tx, secret_id)
            if current.status not in {"active", "awaiting_rebind"}:
                raise ConflictError(
                    "secret_not_rotatable", f"Secret status '{current.status}' cannot rotate."
                )
            if current.version != expected_version:
                raise ConflictError(
                    "version_conflict",
                    f"Expected secret version {expected_version}, found {current.version}.",
                )
            new_handle = f"{secret_id}@v{current.version + 1}_{self._new_handle_suffix()}"
            now = self._clock.now_utc()
            pending_expiry = format_utc(now + timedelta(seconds=_PENDING_HANDLE_TTL_SECONDS))
            next_sup = (
                *current.superseded_refs,
                SupersededRefEntry(new_handle, "pending", pending_expiry),
            )
            tx.execute(
                "UPDATE secrets SET superseded_refs_json = ?, updated_at = ? WHERE secret_id = ?;",
                (_dump_superseded(next_sup), format_utc(now), secret_id),
            )

        self._store.put(self._company_id, new_handle, plaintext)

        # Tx 2: CAS promote new_handle -> store_ref and schedule prior ref for 60s grace delete.
        raced = False
        rotated: SecretRecord | None = None
        with self._db.write_tx() as tx:
            if authorize_in_tx is not None:
                try:
                    authorize_in_tx(tx)
                except BaseException:
                    self._store.delete(self._company_id, new_handle)
                    raise
            live = get_secret(tx, secret_id)
            if live.version != expected_version or live.status not in {"active", "awaiting_rebind"}:
                # Keep new_handle tracked in superseded_refs_json until SecretStore.delete succeeds!
                raced = True
            else:
                now2 = self._clock.now_utc()
                now2_iso = format_utc(now2)
                remaining = [e for e in live.superseded_refs if e.store_ref != new_handle]
                if live.store_ref is not None:
                    grace_at = format_utc(now2 + timedelta(seconds=_ROTATION_GRACE_SECONDS))
                    remaining.append(SupersededRefEntry(live.store_ref, "superseded", grace_at))
                tx.execute(
                    "UPDATE secrets SET status = 'active', store_ref = ?, "
                    "superseded_refs_json = ?, version = version + 1, updated_at = ? "
                    "WHERE secret_id = ? AND version = ?;",
                    (
                        new_handle,
                        _dump_superseded(tuple(remaining)),
                        now2_iso,
                        secret_id,
                        expected_version,
                    ),
                )
                append_audit_event(
                    tx,
                    actor_type="member",
                    actor_id=actor_id,
                    device_id=device_id,
                    event_name="secret.rotated",
                    target_ref=secret_id,
                    outcome="succeeded",
                    trace_id=trace_id,
                    clock=self._clock,
                    id_generator=self._id_generator,
                    details={"previous_status": live.status},
                )
                rotated = get_secret(tx, secret_id)
        if raced or rotated is None:
            self._store.delete(self._company_id, new_handle)
            with self._db.write_tx() as tx:
                live_after = get_secret(tx, secret_id)
                cleaned = tuple(e for e in live_after.superseded_refs if e.store_ref != new_handle)
                tx.execute(
                    "UPDATE secrets SET superseded_refs_json = ?, updated_at = ? "
                    "WHERE secret_id = ?;",
                    (_dump_superseded(cleaned), format_utc(self._clock.now_utc()), secret_id),
                )
            raise ConflictError(
                "version_conflict", "Concurrent rotation detected; retry with latest version."
            )
        return rotated

    def revoke_secret(
        self,
        *,
        secret_id: str,
        actor_id: str,
        device_id: str | None,
        trace_id: str,
        authorize_in_tx: Callable[[SqlWriteHandle], None] | None = None,
    ) -> SecretRecord:
        """Immediately mark secret revoked and purge active + superseded ciphertext."""
        with self._db.write_tx() as tx:
            if authorize_in_tx is not None:
                authorize_in_tx(tx)
            current = get_secret(tx, secret_id)
            now_iso = format_utc(self._clock.now_utc())
            old_ref = current.store_ref
            prior_entries = current.superseded_refs
            tx.execute(
                "UPDATE secrets SET status = 'revoked', revoked_at = COALESCE(revoked_at, ?), "
                "version = version + 1, updated_at = ? WHERE secret_id = ?;",
                (now_iso, now_iso, secret_id),
            )
            append_audit_event(
                tx,
                actor_type="member",
                actor_id=actor_id,
                device_id=device_id,
                event_name="secret.revoked",
                target_ref=secret_id,
                outcome="succeeded",
                trace_id=trace_id,
                clock=self._clock,
                id_generator=self._id_generator,
                details={"name": current.name},
            )
        if self._on_revoked is not None:
            self._on_revoked(secret_id)
        deleted_refs: set[str] = set()
        prunable_superseded: set[str] = set()
        if old_ref is not None:
            self._store.delete(self._company_id, old_ref)
            deleted_refs.add(old_ref)
        for entry in prior_entries:
            if entry.store_ref not in deleted_refs:
                self._store.delete(self._company_id, entry.store_ref)
                deleted_refs.add(entry.store_ref)
            # Retain in-flight 'pending' handles until delete_after_at expires so a racing
            # SecretStore.put that lands after revocation remains discoverable by the sweeper.
            if entry.status != "pending":
                prunable_superseded.add(entry.store_ref)
        if old_ref is not None or prunable_superseded:
            with self._db.write_tx() as tx:
                live = get_secret(tx, secret_id)
                remaining = tuple(
                    e
                    for e in live.superseded_refs
                    if e.status == "pending" or e.store_ref not in prunable_superseded
                )
                tx.execute(
                    "UPDATE secrets SET store_ref = CASE WHEN store_ref = ? THEN NULL "
                    "ELSE store_ref END, superseded_refs_json = ? "
                    "WHERE secret_id = ? AND status = 'revoked';",
                    (old_ref, _dump_superseded(remaining), secret_id),
                )
        with self._db.read_conn() as ro:
            return get_secret(ro, secret_id)

    def resolve_active_plaintext(self, secret_id: str) -> str:
        """Verify live unrevoked active status and decrypt ciphertext strictly in memory."""
        with self._db.read_conn() as ro:
            rec = get_secret(ro, secret_id)
        if rec.status != "active" or rec.revoked_at is not None or rec.store_ref is None:
            raise ConflictError(
                "secret_unavailable",
                f"Secret '{secret_id}' is not active (status={rec.status}).",
            )
        return self._store.get(self._company_id, rec.store_ref)

    def sweep_orphaned_and_revoked(self, *, batch_size: int = 200) -> int:
        """Pause-exempt sweeper purging expired handles and abandoned `pending` creations."""
        now_iso = format_utc(self._clock.now_utc())
        cleaned_count = 0
        cursor_secret_id = ""
        while True:
            with self._db.read_conn() as ro:
                page = ro.fetch_bounded(
                    "SELECT * FROM secrets WHERE secret_id > ? ORDER BY secret_id ASC;",
                    (cursor_secret_id,),
                    max_rows=batch_size,
                )
            if not page.items:
                break
            records = [_row_to_secret(r) for r in page.items]
            for rec in records:
                cursor_secret_id = rec.secret_id
                cleaned_count += self._sweep_one_secret(rec, now_iso)
            if not page.has_more:
                break
        return cleaned_count

    def _fence_secret_for_sweep(self, secret_id: str, now_iso: str) -> tuple[str | None, list[str]]:
        with self._db.write_tx() as tx:
            live = get_secret(tx, secret_id)
            revoked_active_ref = (
                live.store_ref if live.status == "revoked" and live.store_ref is not None else None
            )
            expired_entries: list[SupersededRefEntry] = []
            unexpired_entries: list[SupersededRefEntry] = []
            for entry in live.superseded_refs:
                is_live_active = live.status == "active" and entry.store_ref == live.store_ref
                if entry.delete_after_at <= now_iso and not is_live_active:
                    expired_entries.append(entry)
                else:
                    unexpired_entries.append(entry)
            if live.status == "pending" and not unexpired_entries:
                tx.execute(
                    "UPDATE secrets SET status = 'revoked', revoked_at = ?, "
                    "version = version + 1, updated_at = ? "
                    "WHERE secret_id = ? AND status = 'pending';",
                    (now_iso, now_iso, live.secret_id),
                )
            elif any(e.status == "pending" for e in expired_entries):
                tx.execute(
                    "UPDATE secrets SET version = version + 1, updated_at = ? WHERE secret_id = ?;",
                    (now_iso, live.secret_id),
                )
            return revoked_active_ref, [e.store_ref for e in expired_entries]

    def _sweep_one_secret(self, rec: SecretRecord, now_iso: str) -> int:
        if (rec.status in {"active", "awaiting_rebind"} and not rec.superseded_refs) or (
            rec.status == "revoked" and rec.store_ref is None and not rec.superseded_refs
        ):
            return 0
        revoked_active_ref, fenced_handles = self._fence_secret_for_sweep(rec.secret_id, now_iso)
        deleted_refs = 0
        if revoked_active_ref is not None:
            self._store.delete(self._company_id, revoked_active_ref)
            deleted_refs += 1
        deleted_set: set[str] = set()
        for handle in fenced_handles:
            if handle != revoked_active_ref:
                self._store.delete(self._company_id, handle)
                deleted_refs += 1
            deleted_set.add(handle)
        if revoked_active_ref is not None or deleted_set:
            with self._db.write_tx() as tx:
                live2 = get_secret(tx, rec.secret_id)
                kept = tuple(e for e in live2.superseded_refs if e.store_ref not in deleted_set)
                next_store_ref = (
                    None
                    if live2.status == "revoked" and live2.store_ref == revoked_active_ref
                    else live2.store_ref
                )
                tx.execute(
                    "UPDATE secrets SET store_ref = ?, superseded_refs_json = ?, updated_at = ? "
                    "WHERE secret_id = ?;",
                    (next_store_ref, _dump_superseded(kept), now_iso, rec.secret_id),
                )
        return deleted_refs
