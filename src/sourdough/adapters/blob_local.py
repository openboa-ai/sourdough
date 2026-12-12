"""Local content-addressed BlobStore adapter under `<company_dir>/blobs/`."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import threading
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


def _safe_segment(value: str, label: str) -> str:
    """Reject empty or traversal-bearing path segments."""
    if not value or "/" in value or "\\" in value or ".." in value or "\x00" in value:
        raise ValidationError(
            "invalid_identifier", f"Invalid {label}: {value!r}", details={label: value}
        )
    return value


def _meta_to_dict(meta: BlobMetadata) -> dict[str, str | int]:
    return {
        "blob_id": meta.blob_id,
        "tier": meta.tier,
        "size_bytes": meta.size_bytes,
        "sha256": meta.sha256,
        "content_type": meta.content_type,
        "provenance": meta.provenance,
        "created_at": meta.created_at,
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


def _meta_from_json(raw: bytes) -> BlobMetadata:
    parsed = json.loads(raw.decode("utf-8"))
    if not isinstance(parsed, dict):
        raise InvariantViolationError("corrupt_blob_metadata", "Corrupt blob metadata JSON")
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
        raise InvariantViolationError("corrupt_blob_metadata", "Malformed blob metadata fields")
    return BlobMetadata(
        blob_id=blob_id,
        tier=_parse_tier(parsed.get("tier")),
        size_bytes=size_bytes,
        sha256=digest,
        content_type=content_type,
        provenance=_parse_provenance(parsed.get("provenance")),
        created_at=created_at,
    )


class LocalBlobStore:
    """Content-addressed local filesystem implementation of `BlobStore`."""

    def __init__(self, data_dir: pathlib.Path) -> None:
        """Initialize local blob store anchored at `data_dir`."""
        self._data_dir = data_dir
        self._lock = threading.RLock()

    def _company_blobs_dir(self, company_id: str) -> pathlib.Path:
        safe_cid = _safe_segment(company_id, "company_id")
        return self._data_dir / "companies" / safe_cid / "blobs"

    def _blob_paths(
        self,
        company_id: str,
        tier: BlobTier,
        blob_id: str,
    ) -> tuple[pathlib.Path, pathlib.Path]:
        safe_bid = _safe_segment(blob_id, "blob_id")
        tier_dir = self._company_blobs_dir(company_id) / tier
        return tier_dir / f"{safe_bid}.bin", tier_dir / f"{safe_bid}.meta.json"

    def _total_company_bytes(self, company_id: str) -> int:
        root = self._company_blobs_dir(company_id)
        if not root.exists():
            return 0
        total = 0
        for tier_name in _VALID_TIERS:
            tier_dir = root / tier_name
            if not tier_dir.exists():
                continue
            for entry in tier_dir.glob("*.bin"):
                total += entry.stat().st_size
        return total

    def _locate(self, company_id: str, blob_id: str) -> tuple[pathlib.Path, pathlib.Path] | None:
        safe_bid = _safe_segment(blob_id, "blob_id")
        root = self._company_blobs_dir(company_id)
        for tier_name in _VALID_TIERS:
            bin_path = root / tier_name / f"{safe_bid}.bin"
            meta_path = root / tier_name / f"{safe_bid}.meta.json"
            if bin_path.exists() and meta_path.exists():
                return bin_path, meta_path
        return None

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
        """Store a bounded company-scoped blob atomically and return metadata."""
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
        digest = sha256_hex(data)
        meta = BlobMetadata(
            blob_id=chosen_id,
            tier=tier,
            size_bytes=len(data),
            sha256=digest,
            content_type=content_type,
            provenance=provenance,
            created_at=created_at,
        )

        with self._lock:
            existing = self._locate(company_id, chosen_id)
            existing_bytes = existing[0].stat().st_size if existing is not None else 0
            projected = self._total_company_bytes(company_id) - existing_bytes + len(data)
            if projected > max_company_blob_bytes:
                raise PayloadTooLargeError(
                    "blob_quota_exceeded",
                    f"Company blob quota exceeded: {projected} > {max_company_blob_bytes}",
                    details={"projected_bytes": projected},
                )

            bin_path, meta_path = self._blob_paths(company_id, tier, chosen_id)
            bin_path.parent.mkdir(parents=True, exist_ok=True)
            if existing is not None and existing[0] != bin_path:
                existing[0].unlink(missing_ok=True)
                existing[1].unlink(missing_ok=True)

            _atomic_write_bytes(bin_path, data)
            _atomic_write_bytes(
                meta_path,
                json.dumps(_meta_to_dict(meta), sort_keys=True).encode("utf-8"),
            )
            return meta

    def get(self, company_id: str, blob_id: str) -> tuple[bytes, BlobMetadata]:
        """Retrieve exact bytes and verified metadata for a company-scoped blob."""
        with self._lock:
            located = self._locate(company_id, blob_id)
            if located is None:
                raise NotFoundError(
                    "blob_not_found",
                    f"Blob not found: {blob_id}",
                    details={"blob_id": blob_id},
                )
            bin_path, meta_path = located
            data = bin_path.read_bytes()
            meta = _meta_from_json(meta_path.read_bytes())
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
        with self._lock:
            located = self._locate(company_id, blob_id)
            if located is None:
                raise NotFoundError(
                    "blob_not_found",
                    f"Blob not found: {blob_id}",
                    details={"blob_id": blob_id},
                )
            bin_path, meta_path = located
            meta = _meta_from_json(meta_path.read_bytes())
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

    def delete(self, company_id: str, blob_id: str) -> bool:
        """Delete a blob idempotently."""
        with self._lock:
            located = self._locate(company_id, blob_id)
            if located is None:
                return False
            located[0].unlink(missing_ok=True)
            located[1].unlink(missing_ok=True)
            return True

    def list_blobs(
        self,
        company_id: str,
        *,
        tier: BlobTier | None = None,
        limit: int = 200,
        cursor: str | None = None,
    ) -> CursorPage[BlobMetadata]:
        """List stored blobs for a company within `limit` with honest cursor pagination."""
        if limit < 1:
            raise ValidationError("invalid_limit", "Blob list limit must be >= 1.")
        cursor_key = _decode_blob_cursor(cursor) if cursor is not None else None
        tiers: tuple[BlobTier, ...] = (tier,) if tier is not None else _VALID_TIERS
        with self._lock:
            root = self._company_blobs_dir(company_id)
            metas: list[BlobMetadata] = []
            for tier_name in tiers:
                tier_dir = root / tier_name
                if not tier_dir.exists():
                    continue
                metas.extend(
                    _meta_from_json(meta_path.read_bytes())
                    for meta_path in sorted(tier_dir.glob("*.meta.json"))
                )
            metas.sort(key=lambda m: (m.created_at, m.blob_id), reverse=True)
            if cursor_key is not None:
                metas = [m for m in metas if (m.created_at, m.blob_id) < cursor_key]
            page_items = tuple(metas[:limit])
            has_more = len(metas) > limit
            next_cursor = _encode_blob_cursor(page_items[-1]) if has_more and page_items else None
            return CursorPage(items=page_items, next_cursor=next_cursor, has_more=has_more)

    def reap_ephemeral(self, company_id: str, *, cutoff_utc_iso: str) -> int:
        """Delete ephemeral blobs older than `cutoff_utc_iso` and return count deleted."""
        deleted = 0
        with self._lock:
            eph_dir = self._company_blobs_dir(company_id) / "ephemeral"
            if not eph_dir.exists():
                return 0
            for meta_path in list(eph_dir.glob("*.meta.json")):
                meta = _meta_from_json(meta_path.read_bytes())
                if meta.created_at < cutoff_utc_iso:
                    bin_path = eph_dir / f"{meta.blob_id}.bin"
                    bin_path.unlink(missing_ok=True)
                    meta_path.unlink(missing_ok=True)
                    deleted += 1
        return deleted

    def delete_company_blobs(self, company_id: str) -> None:
        """Irreversibly purge all blobs belonging to `company_id`."""
        with self._lock:
            root = self._company_blobs_dir(company_id)
            if root.exists():
                shutil.rmtree(root)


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
