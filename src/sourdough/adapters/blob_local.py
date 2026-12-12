"""Local content-addressed BlobStore adapter under `<company_dir>/blobs/`."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import threading
from dataclasses import dataclass
from typing import TYPE_CHECKING

from sourdough.foundation.errors import (
    InvariantViolationError,
    NotFoundError,
    PayloadTooLargeError,
    ValidationError,
)
from sourdough.foundation.ids import generate_uuidv7_str
from sourdough.foundation.ports import BlobMetadata
from sourdough.foundation.types import BlobTier, CursorPage, Provenance, sha256_hex

if TYPE_CHECKING:
    import pathlib
    from collections.abc import Iterator

_VALID_TIERS: tuple[BlobTier, ...] = ("artifacts", "ephemeral")


@dataclass(frozen=True, slots=True)
class _IndexEntry:
    created_at: str
    blob_id: str
    tier: BlobTier
    size_bytes: int


def _safe_segment(value: str, label: str) -> str:
    """Reject empty or traversal-bearing path segments."""
    if not value or "/" in value or "\\" in value or ".." in value or "\x00" in value:
        raise ValidationError(
            "invalid_identifier", f"Invalid {label}: {value!r}", details={label: value}
        )
    return value


def _meta_to_dict(
    meta: BlobMetadata,
    *,
    bin_name: str,
    generation: str,
) -> dict[str, str | int]:
    return {
        "blob_id": meta.blob_id,
        "tier": meta.tier,
        "size_bytes": meta.size_bytes,
        "sha256": meta.sha256,
        "content_type": meta.content_type,
        "provenance": meta.provenance,
        "created_at": meta.created_at,
        "bin_name": bin_name,
        "generation": generation,
    }


def _parse_tier(raw: object) -> BlobTier:
    if raw == "artifacts":
        return "artifacts"
    if raw == "ephemeral":
        return "ephemeral"
    raise InvariantViolationError("corrupt_blob_metadata", f"Invalid blob tier: {raw!r}")


def _parse_provenance(raw: object) -> Provenance:
    if raw == "trusted_charter":
        return "trusted_charter"
    if raw == "human_judgment":
        return "human_judgment"
    if raw == "internal_workspace":
        return "internal_workspace"
    if raw == "untrusted_external":
        return "untrusted_external"
    raise InvariantViolationError("corrupt_blob_metadata", f"Invalid blob provenance: {raw!r}")


def _meta_from_json(raw: bytes) -> tuple[BlobMetadata, str, str]:
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise InvariantViolationError(
            "corrupt_blob_metadata", "Blob metadata JSON is corrupt."
        ) from exc
    if not isinstance(parsed, dict):
        raise InvariantViolationError("corrupt_blob_metadata", "Blob metadata is not a JSON object")
    blob_id = parsed.get("blob_id")
    size_bytes = parsed.get("size_bytes")
    digest = parsed.get("sha256")
    content_type = parsed.get("content_type")
    created_at = parsed.get("created_at")
    if (
        not isinstance(blob_id, str)
        or not isinstance(size_bytes, int)
        or not isinstance(digest, str)
        or not isinstance(content_type, str)
        or not isinstance(created_at, str)
    ):
        raise InvariantViolationError("corrupt_blob_metadata", "Blob metadata fields are invalid")
    bin_raw = parsed.get("bin_name")
    bin_name = _safe_segment(bin_raw, "bin_name") if isinstance(bin_raw, str) else f"{blob_id}.bin"
    gen_raw = parsed.get("generation")
    generation = gen_raw if isinstance(gen_raw, str) else ""
    meta = BlobMetadata(
        blob_id=blob_id,
        tier=_parse_tier(parsed.get("tier")),
        size_bytes=size_bytes,
        sha256=digest,
        content_type=content_type,
        provenance=_parse_provenance(parsed.get("provenance")),
        created_at=created_at,
    )
    return meta, bin_name, generation


class LocalBlobStore:
    """Crash-atomic, per-company locked filesystem implementation of `BlobStore`."""

    def __init__(self, data_dir: pathlib.Path) -> None:
        """Initialize local blob store anchored at `data_dir`."""
        self._data_dir = data_dir
        self._locks_guard = threading.Lock()
        self._company_locks: dict[str, threading.RLock] = {}

    def _lock_for(self, company_id: str) -> threading.RLock:
        safe_cid = _safe_segment(company_id, "company_id")
        with self._locks_guard:
            lock = self._company_locks.get(safe_cid)
            if lock is None:
                lock = threading.RLock()
                self._company_locks[safe_cid] = lock
            return lock

    def _company_blobs_dir(self, company_id: str) -> pathlib.Path:
        safe_cid = _safe_segment(company_id, "company_id")
        return self._data_dir / "companies" / safe_cid / "blobs"

    def _index_path(self, company_id: str) -> pathlib.Path:
        return self._company_blobs_dir(company_id) / "index.json"

    def _load_or_rebuild_index(self, company_id: str) -> list[_IndexEntry]:
        idx_path = self._index_path(company_id)
        if idx_path.is_file():
            try:
                loaded = json.loads(idx_path.read_text(encoding="utf-8"))
            except OSError, UnicodeDecodeError, json.JSONDecodeError:
                loaded = None
            if isinstance(loaded, list):
                parsed = _parse_index_entries(loaded)
                if parsed is not None:
                    return parsed
        entries = self._rebuild_index_from_disk(company_id)
        if entries or idx_path.parent.exists():
            self._save_index(company_id, entries)
        return entries

    def _rebuild_index_from_disk(self, company_id: str) -> list[_IndexEntry]:
        root = self._company_blobs_dir(company_id)
        by_id: dict[str, tuple[str, _IndexEntry]] = {}
        for tier_name in _VALID_TIERS:
            tier_dir = root / tier_name
            if not tier_dir.exists():
                continue
            for meta_path in sorted(tier_dir.glob("*.meta.json")):
                meta, bin_name, generation = _meta_from_json(meta_path.read_bytes())
                if not (tier_dir / bin_name).is_file():
                    continue
                entry = _IndexEntry(
                    created_at=meta.created_at,
                    blob_id=meta.blob_id,
                    tier=tier_name,
                    size_bytes=meta.size_bytes,
                )
                prev = by_id.get(meta.blob_id)
                if prev is None or generation > prev[0]:
                    by_id[meta.blob_id] = (generation, entry)
        entries = [item[1] for item in by_id.values()]
        entries.sort(key=lambda e: (e.created_at, e.blob_id), reverse=True)
        return entries

    def _save_index(self, company_id: str, entries: list[_IndexEntry]) -> None:
        idx_path = self._index_path(company_id)
        idx_path.parent.mkdir(parents=True, exist_ok=True)
        raw = json.dumps(
            [[e.created_at, e.blob_id, e.tier, e.size_bytes] for e in entries],
            separators=(",", ":"),
        ).encode("utf-8")
        _atomic_write_bytes(idx_path, raw)

    def _locate(
        self,
        company_id: str,
        blob_id: str,
    ) -> tuple[pathlib.Path, pathlib.Path, BlobMetadata, str] | None:
        safe_bid = _safe_segment(blob_id, "blob_id")
        root = self._company_blobs_dir(company_id)
        best: tuple[str, pathlib.Path, pathlib.Path, BlobMetadata] | None = None
        for tier_name in _VALID_TIERS:
            tier_dir = root / tier_name
            meta_path = tier_dir / f"{safe_bid}.meta.json"
            if not meta_path.is_file():
                continue
            meta, bin_name, generation = _meta_from_json(meta_path.read_bytes())
            bin_path = tier_dir / bin_name
            if not bin_path.is_file():
                continue
            if best is None or generation > best[0]:
                best = (generation, bin_path, meta_path, meta)
        if best is None:
            return None
        return best[1], best[2], best[3], best[0]

    def put(
        self,
        company_id: str,
        data: bytes,
        *,
        tier: BlobTier,
        content_type: str,
        provenance: Provenance,
        blob_id: str | None = None,
        created_at: str,
        max_blob_bytes: int,
        max_company_blob_bytes: int,
    ) -> BlobMetadata:
        """Store a bounded company-scoped blob via staged generation + atomic metadata commit."""
        if len(data) > max_blob_bytes:
            raise PayloadTooLargeError(
                "blob_too_large",
                f"Blob size {len(data)} exceeds limit {max_blob_bytes}",
                details={"size_bytes": len(data)},
            )

        chosen_id = (
            _safe_segment(blob_id, "blob_id")
            if blob_id is not None
            else f"blb_{generate_uuidv7_str()}"
        )
        generation = generate_uuidv7_str()
        bin_name = f"{chosen_id}.{generation}.bin"
        meta = BlobMetadata(
            blob_id=chosen_id,
            tier=tier,
            size_bytes=len(data),
            sha256=sha256_hex(data),
            content_type=content_type,
            provenance=provenance,
            created_at=created_at,
        )

        with self._lock_for(company_id):
            index = self._load_or_rebuild_index(company_id)
            existing = self._locate(company_id, chosen_id)
            existing_bytes = existing[2].size_bytes if existing is not None else 0
            total_bytes = sum(e.size_bytes for e in index)
            projected = total_bytes - existing_bytes + len(data)
            if projected > max_company_blob_bytes:
                raise PayloadTooLargeError(
                    "blob_quota_exceeded",
                    f"Company blob quota exceeded: {projected} > {max_company_blob_bytes}",
                    details={"projected_bytes": projected},
                )

            tier_dir = self._company_blobs_dir(company_id) / tier
            tier_dir.mkdir(parents=True, exist_ok=True)
            staged_bin = tier_dir / bin_name
            meta_path = tier_dir / f"{chosen_id}.meta.json"

            # Invalidate index BEFORE publishing metadata so any crash before the new index
            # is written triggers automatic rebuild from committed metadata on next access.
            self._index_path(company_id).unlink(missing_ok=True)

            # Stage new generation bytes first without disturbing any prior committed pair.
            _atomic_write_bytes(staged_bin, data)
            try:
                _atomic_write_bytes(
                    meta_path,
                    json.dumps(
                        _meta_to_dict(meta, bin_name=bin_name, generation=generation),
                        sort_keys=True,
                    ).encode("utf-8"),
                )
            except BaseException:
                staged_bin.unlink(missing_ok=True)
                raise

            # Clean up superseded files across both tiers only after new metadata is committed.
            self._purge_blob_files(
                company_id,
                chosen_id,
                keep_bin=staged_bin,
                keep_meta=meta_path,
            )

            updated_index = [e for e in index if e.blob_id != chosen_id]
            updated_index.append(
                _IndexEntry(
                    created_at=meta.created_at,
                    blob_id=meta.blob_id,
                    tier=tier,
                    size_bytes=meta.size_bytes,
                )
            )
            updated_index.sort(key=lambda e: (e.created_at, e.blob_id), reverse=True)
            self._save_index(company_id, updated_index)
            return meta

    def get(self, company_id: str, blob_id: str) -> tuple[bytes, BlobMetadata]:
        """Retrieve exact bytes and verified metadata for a company-scoped blob."""
        with self._lock_for(company_id):
            located = self._locate(company_id, blob_id)
            if located is None:
                raise NotFoundError(
                    "blob_not_found",
                    f"Blob not found: {blob_id}",
                    details={"blob_id": blob_id},
                )
            bin_path, _meta_path, meta, _gen = located
            data = bin_path.read_bytes()
            if sha256_hex(data) != meta.sha256 or len(data) != meta.size_bytes:
                raise InvariantViolationError(
                    "blob_integrity_mismatch",
                    f"Blob checksum mismatch for {blob_id}",
                    details={"blob_id": blob_id},
                )
            return data, meta

    def open_verified_stream(
        self,
        company_id: str,
        blob_id: str,
        *,
        chunk_size: int = 65_536,
    ) -> tuple[Iterator[bytes], BlobMetadata]:
        """Verify blob SHA-256 in bounded chunks and stream from the same open file descriptor."""
        step = max(4096, chunk_size)
        with self._lock_for(company_id):
            located = self._locate(company_id, blob_id)
            if located is None:
                raise NotFoundError(
                    "blob_not_found",
                    f"Blob not found: {blob_id}",
                    details={"blob_id": blob_id},
                )
            bin_path, _meta_path, meta, _gen = located
            fh = bin_path.open("rb")
        try:
            _verify_stream_checksum(fh, meta=meta, blob_id=blob_id, step=step)
            fh.seek(0)
        except BaseException:
            fh.close()
            raise

        def _iter_chunks() -> Iterator[bytes]:
            try:
                while chunk := fh.read(step):
                    yield chunk
            finally:
                fh.close()

        return _iter_chunks(), meta

    def _purge_blob_files(
        self,
        company_id: str,
        blob_id: str,
        *,
        keep_bin: pathlib.Path | None = None,
        keep_meta: pathlib.Path | None = None,
        delete_last_meta: pathlib.Path | None = None,
    ) -> None:
        """Delete all metadata and payload generations for `blob_id` across both tiers.

        When `delete_last_meta` is set, older/superseded tier pairs are removed before the
        active winning pair so a mid-delete crash can never resurrect an older generation.
        """
        safe_bid = _safe_segment(blob_id, "blob_id")
        root = self._company_blobs_dir(company_id)
        deferred: tuple[pathlib.Path, pathlib.Path] | None = None

        for tier_name in _VALID_TIERS:
            tier_dir = root / tier_name
            if not tier_dir.exists():
                continue
            meta_path = tier_dir / f"{safe_bid}.meta.json"
            if meta_path == keep_meta or not meta_path.is_file():
                continue
            if delete_last_meta is not None and meta_path == delete_last_meta:
                deferred = (tier_dir, meta_path)
                continue
            _unlink_meta_and_referenced_bin(tier_dir, meta_path, keep_bin=keep_bin)

        if deferred is not None:
            _unlink_meta_and_referenced_bin(deferred[0], deferred[1], keep_bin=keep_bin)

        for tier_name in _VALID_TIERS:
            _unlink_orphan_bins(root / tier_name, safe_bid, keep_bin=keep_bin)

    def delete(self, company_id: str, blob_id: str) -> bool:
        """Delete a blob idempotently across both tiers without resurrecting older generations."""
        with self._lock_for(company_id):
            located = self._locate(company_id, blob_id)
            if located is None:
                return False
            _bin_path, meta_path, _, _ = located
            index = self._load_or_rebuild_index(company_id)
            self._index_path(company_id).unlink(missing_ok=True)
            self._purge_blob_files(company_id, blob_id, delete_last_meta=meta_path)
            updated = [e for e in index if e.blob_id != blob_id]
            self._save_index(company_id, updated)
            return True

    def list_blobs(
        self,
        company_id: str,
        *,
        tier: BlobTier | None = None,
        limit: int = 200,
        cursor: str | None = None,
    ) -> CursorPage[BlobMetadata]:
        """List stored blobs within `limit` by reading only the requested page's metadata files."""
        if limit < 1:
            raise ValidationError("invalid_limit", "Blob list limit must be >= 1.")
        cursor_key = _decode_blob_cursor(cursor) if cursor is not None else None
        with self._lock_for(company_id):
            index = self._load_or_rebuild_index(company_id)
            root = self._company_blobs_dir(company_id)
            selected: list[BlobMetadata] = []
            has_more = False
            for entry in index:
                if tier is not None and entry.tier != tier:
                    continue
                if cursor_key is not None and (entry.created_at, entry.blob_id) >= cursor_key:
                    continue
                meta_path = root / entry.tier / f"{entry.blob_id}.meta.json"
                if not meta_path.is_file():
                    continue
                if len(selected) == limit:
                    has_more = True
                    break
                meta, _, _ = _meta_from_json(meta_path.read_bytes())
                selected.append(meta)
            page_items = tuple(selected)
            next_cursor = _encode_blob_cursor(page_items[-1]) if has_more and page_items else None
            return CursorPage(items=page_items, next_cursor=next_cursor, has_more=has_more)

    def reap_ephemeral(self, company_id: str, *, cutoff_utc_iso: str) -> int:
        """Delete ephemeral blobs older than `cutoff_utc_iso` and return count deleted."""
        deleted = 0
        with self._lock_for(company_id):
            index = self._load_or_rebuild_index(company_id)
            root = self._company_blobs_dir(company_id)
            remaining: list[_IndexEntry] = []
            for entry in index:
                if entry.tier == "ephemeral" and entry.created_at < cutoff_utc_iso:
                    meta_path = root / "ephemeral" / f"{entry.blob_id}.meta.json"
                    if meta_path.is_file():
                        if deleted == 0:
                            self._index_path(company_id).unlink(missing_ok=True)
                        self._purge_blob_files(
                            company_id,
                            entry.blob_id,
                            delete_last_meta=meta_path,
                        )
                        deleted += 1
                else:
                    remaining.append(entry)
            if deleted > 0:
                self._save_index(company_id, remaining)
        return deleted

    def delete_company_blobs(self, company_id: str) -> None:
        """Irreversibly purge all blobs belonging to `company_id`."""
        with self._lock_for(company_id):
            root = self._company_blobs_dir(company_id)
            if root.exists():
                shutil.rmtree(root)


def _parse_index_entries(loaded: list[object]) -> list[_IndexEntry] | None:
    entries: list[_IndexEntry] = []
    for item in loaded:
        if not isinstance(item, list) or len(item) != 4:
            return None
        created_at, blob_id, tier_raw, size_bytes = item
        if (
            not isinstance(created_at, str)
            or not isinstance(blob_id, str)
            or tier_raw not in _VALID_TIERS
            or not isinstance(size_bytes, int)
        ):
            return None
        tier_val: BlobTier = "artifacts" if tier_raw == "artifacts" else "ephemeral"
        entries.append(
            _IndexEntry(
                created_at=created_at,
                blob_id=blob_id,
                tier=tier_val,
                size_bytes=size_bytes,
            )
        )
    return entries


def _verify_stream_checksum(
    fh: object,
    *,
    meta: BlobMetadata,
    blob_id: str,
    step: int,
) -> None:
    read_fn = getattr(fh, "read", None)
    if not callable(read_fn):
        raise InvariantViolationError("blob_stream_unreadable", f"Unreadable blob {blob_id}")
    hasher = hashlib.sha256()
    total = 0
    while True:
        chunk = read_fn(step)
        if not isinstance(chunk, bytes) or not chunk:
            break
        hasher.update(chunk)
        total += len(chunk)
    if hasher.hexdigest() != meta.sha256 or total != meta.size_bytes:
        raise InvariantViolationError(
            "blob_integrity_mismatch",
            f"Blob checksum mismatch for {blob_id}",
            details={"blob_id": blob_id},
        )


def _encode_blob_cursor(meta: BlobMetadata) -> str:
    payload = json.dumps({"c": meta.created_at, "id": meta.blob_id}, separators=(",", ":")).encode(
        "utf-8"
    )
    return base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")


def _decode_blob_cursor(cursor: str) -> tuple[str, str]:
    try:
        padded = cursor + ("=" * (-len(cursor) % 4))
        raw = base64.urlsafe_b64decode(padded.encode("ascii"))
        parsed = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise ValidationError("invalid_cursor", "Malformed blob pagination cursor.") from exc
    if not isinstance(parsed, dict):
        raise ValidationError("invalid_cursor", "Malformed blob pagination cursor.")
    created_at = parsed.get("c")
    blob_id = parsed.get("id")
    if not isinstance(created_at, str) or not isinstance(blob_id, str) or not blob_id:
        raise ValidationError("invalid_cursor", "Malformed blob pagination cursor.")
    return created_at, blob_id


def _unlink_orphan_bins(
    tier_dir: pathlib.Path,
    safe_bid: str,
    *,
    keep_bin: pathlib.Path | None = None,
) -> None:
    if not tier_dir.exists():
        return
    legacy_name = f"{safe_bid}.bin"
    for candidate in tier_dir.iterdir():
        if candidate == keep_bin or not candidate.is_file():
            continue
        name = candidate.name
        if name == legacy_name:
            candidate.unlink(missing_ok=True)
            continue
        if name.endswith(".bin"):
            prefix, sep, gen = name[:-4].rpartition(".")
            if sep == "." and prefix == safe_bid and gen:
                candidate.unlink(missing_ok=True)


def _unlink_meta_and_referenced_bin(
    tier_dir: pathlib.Path,
    meta_path: pathlib.Path,
    *,
    keep_bin: pathlib.Path | None = None,
) -> None:
    ref_bin_name = ""
    try:
        _, ref_bin_name, _ = _meta_from_json(meta_path.read_bytes())
    except OSError, ValidationError, InvariantViolationError:
        ref_bin_name = ""
    meta_path.unlink(missing_ok=True)
    if ref_bin_name:
        ref_bin = tier_dir / ref_bin_name
        if ref_bin != keep_bin:
            ref_bin.unlink(missing_ok=True)


def _atomic_write_bytes(path: pathlib.Path, data: bytes) -> None:
    tmp_path = path.with_suffix(f"{path.suffix}.tmp.{os.getpid()}.{threading.get_ident()}")
    fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        tmp_path.replace(path)
        path.chmod(0o600)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
