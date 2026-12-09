"""Content-addressed ArtifactService for durable blobs and :8000 delivery spills."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import os
import pathlib
import re
import stat
import tempfile
import threading
from collections.abc import Mapping, Sequence
from typing import Literal, NotRequired, TypedDict, Unpack

from sourdough.foundation.contracts.state import StateStore
from sourdough.foundation.contracts.state_models import ArtifactKind, ArtifactRecord
from sourdough.foundation.contracts.types import Clock, IdGenerator, SystemClock, UuidIdGenerator
from sourdough.foundation.errors import (
    NotFoundError,
    PolicyDeniedError,
    PreconditionFailedError,
    teaching_refusal,
)
from sourdough.foundation.json_codec import (
    JsonMapping,
    JsonObject,
    dump_json,
    parse_json_object,
)

MAX_ARTIFACT_BLOB_BYTES = 16 * 1024 * 1024
DEFAULT_COMPANY_ARTIFACT_QUOTA_BYTES = 256 * 1024 * 1024
DEFAULT_SPILL_TTL_SECONDS = 7 * 86400
MAX_ARTIFACT_READ_BYTES = 24576
_MAX_BINARY_CHUNK_BYTES = 18 * 1024
_MAX_JSON_CONTENT_BYTES = 26 * 1024
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")


class ArtifactServiceOptions(TypedDict, total=False):
    """Optional quota, blob limit, clock, and ID generator overrides for ArtifactService."""

    max_blob_bytes: int
    company_quota_bytes: int
    clock: Clock | None
    ids: IdGenerator | None


class StoreBlobOptions(TypedDict, total=False):
    """Optional association & identity fields when persisting an artifact blob."""

    work_id: str | None
    shift_id: str | None
    metadata: JsonMapping | None
    artifact_id: str | None


class _ArtifactChunkBase(TypedDict):
    artifact_id: str
    kind: ArtifactKind
    title: str
    sha256: str
    media_type: str
    offset_bytes: int
    returned_bytes: int
    total_bytes: int
    encoding: str
    content: str
    provenance: NotRequired[JsonObject]


class ArtifactChunkMore(_ArtifactChunkBase):
    """Paginated artifact chunk indicating additional unread bytes remain."""

    has_more: Literal[True]
    next_offset_bytes: int


class ArtifactChunkFinal(_ArtifactChunkBase):
    """Terminal artifact chunk indicating the end of the blob was reached."""

    has_more: Literal[False]
    next_offset_bytes: None


ArtifactChunkResult = ArtifactChunkMore | ArtifactChunkFinal


def validate_sha256_hex(digest: str) -> str:
    """Validate strict lowercase 64-character hexadecimal SHA-256 digest."""
    clean = digest.strip().lower()
    if not _HEX64_RE.match(clean):
        raise PreconditionFailedError("Artifact digest must be a valid 64-character hex SHA-256.")
    return clean


def _decode_chunk_safely(raw: bytes, *, has_trailing_bytes: bool) -> tuple[str, int, str]:
    """Decode raw slice as UTF-8 (backing off split multi-byte tails) or base64 for binary."""
    if not raw:
        return "", 0, "utf-8"
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        if has_trailing_bytes:
            for trim in (1, 2, 3):
                if len(raw) > trim:
                    try:
                        trimmed = raw[:-trim]
                        decoded = trimmed.decode("utf-8")
                    except UnicodeDecodeError:
                        continue
                    return _fit_utf8_json_budget(trimmed, decoded)
        limited = raw[:_MAX_BINARY_CHUNK_BYTES]
        return base64.b64encode(limited).decode("ascii"), len(limited), "base64"
    return _fit_utf8_json_budget(raw, text)


def _fit_utf8_json_budget(raw: bytes, text: str) -> tuple[str, int, str]:
    """Shrink heavily-escaped UTF-8 chunks so serialized artifact.read always stays < 32 KiB."""
    encoded_json = dump_json(text, sort_keys=False, ensure_ascii=False).encode("utf-8")
    if len(encoded_json) <= _MAX_JSON_CONTENT_BYTES:
        return text, len(raw), "utf-8"
    lo, hi = 1, len(text)
    best = text[:1]
    while lo <= hi:
        mid = (lo + hi) // 2
        candidate = text[:mid]
        if (
            len(dump_json(candidate, sort_keys=False, ensure_ascii=False).encode("utf-8"))
            <= _MAX_JSON_CONTENT_BYTES
        ):
            best = candidate
            lo = mid + 1
        else:
            hi = mid - 1
    return best, len(best.encode("utf-8")), "utf-8"


def _write_blob_atomic(blob_path: pathlib.Path, data: bytes) -> None:
    """Write content-addressed blob atomically via mkstemp + fchmod(0o600) + fsync + replace."""
    blob_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp_name = tempfile.mkstemp(dir=blob_path.parent, prefix=".art-", suffix=".tmp")
    tmp_path = pathlib.Path(tmp_name)
    fd_owned = True
    try:
        os.fchmod(fd, 0o600)
        fd_owned = False
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        tmp_path.replace(blob_path)
    except Exception:
        if fd_owned:
            os.close(fd)
        tmp_path.unlink(missing_ok=True)
        raise


def _read_blob_slice_nofollow(
    blob_path: pathlib.Path, *, offset_bytes: int, max_bytes: int
) -> tuple[bytes, int]:
    """Read a bounded byte slice via O_NOFOLLOW + regular-file verification."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(blob_path, flags)
    except FileNotFoundError as exc:
        raise NotFoundError("Artifact blob file is missing from storage.") from exc
    except OSError as exc:
        raise PreconditionFailedError(f"Refusing unsafe artifact blob read: {exc}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise PreconditionFailedError("Artifact blob path must be a regular file.")
        total_bytes = int(st.st_size)
        if offset_bytes >= total_bytes:
            return b"", total_bytes
        os.lseek(fd, offset_bytes, os.SEEK_SET)
        chunks: list[bytes] = []
        remaining = max_bytes
        while remaining > 0:
            part = os.read(fd, remaining)
            if not part:
                break
            chunks.append(part)
            remaining -= len(part)
        return b"".join(chunks), total_bytes
    finally:
        os.close(fd)


class ArtifactService:
    """Plane 1 content-addressed blob store & SQLite artifact registry with quota + TTL sweep."""

    def __init__(
        self,
        *,
        state: StateStore,
        data_dir: pathlib.Path,
        **opts: Unpack[ArtifactServiceOptions],
    ) -> None:
        max_blob_bytes = opts.get("max_blob_bytes", MAX_ARTIFACT_BLOB_BYTES)
        company_quota_bytes = opts.get("company_quota_bytes", DEFAULT_COMPANY_ARTIFACT_QUOTA_BYTES)
        clock = opts.get("clock")
        ids = opts.get("ids")
        self._state = state
        self._blobs_dir = data_dir / "artifacts"
        self._max_blob_bytes = max(1, int(max_blob_bytes))
        self._quota_bytes = max(1, int(company_quota_bytes))
        self._clock: Clock = clock or SystemClock()
        self._ids: IdGenerator = ids or UuidIdGenerator()
        self._io_lock = threading.Lock()

    @property
    def blobs_dir(self) -> pathlib.Path:
        return self._blobs_dir

    @property
    def max_blob_bytes(self) -> int:
        return self._max_blob_bytes

    def blob_path_for(self, sha256: str) -> pathlib.Path:
        clean = validate_sha256_hex(sha256)
        return self._blobs_dir / clean[:2] / clean

    def _current_disk_usage_bytes(self) -> int:
        if not self._blobs_dir.is_dir():
            return 0
        total = 0
        for shard in self._blobs_dir.iterdir():
            if not shard.is_dir() or shard.is_symlink():
                continue
            for entry in shard.iterdir():
                if entry.is_symlink() or not entry.is_file():
                    continue
                if _HEX64_RE.match(entry.name):
                    total += entry.stat().st_size
        return total

    def _unlink_if_unreferenced(self, sha256: str) -> None:
        path = self.blob_path_for(sha256)
        path.unlink(missing_ok=True)
        with contextlib.suppress(OSError):
            path.parent.rmdir()

    def _sweep_expired_locked(self, *, ttl_seconds: int) -> int:
        cutoff_ns = self._clock.now_ns() - int(max(0, ttl_seconds) * 1_000_000_000)
        deleted_total = 0
        for _ in range(100):
            with self._state.begin_write() as uow:
                removed = uow.artifacts.delete_expired_spills(older_than_ns=cutoff_ns, limit=500)
                if not removed:
                    break
                unreferenced = [
                    digest
                    for digest in {r.sha256 for r in removed}
                    if uow.artifacts.count_by_sha256(digest) == 0
                ]
                uow.commit()
            deleted_total += len(removed)
            for digest in unreferenced:
                self._unlink_if_unreferenced(digest)
            if len(removed) < 500:
                break
        return deleted_total

    def sweep_expired_spills(self, *, ttl_seconds: int = DEFAULT_SPILL_TTL_SECONDS) -> int:
        """Delete expired delivery_spill DB rows and unlink on-disk blobs with 0 DB references."""
        with self._io_lock:
            return self._sweep_expired_locked(ttl_seconds=ttl_seconds)

    def _ensure_blob_persisted_locked(self, blob_path: pathlib.Path, data: bytes) -> bool:
        """Ensure regular blob exists at blob_path under quota; return True if newly written."""
        if os.path.lexists(blob_path):
            st = blob_path.lstat()
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                raise PreconditionFailedError(
                    "Refusing unsafe non-regular file or symlink at artifact blob path."
                )
            return False
        used = self._current_disk_usage_bytes()
        if used + len(data) > self._quota_bytes:
            self._sweep_expired_locked(ttl_seconds=DEFAULT_SPILL_TTL_SECONDS)
            used = self._current_disk_usage_bytes()
            if used + len(data) > self._quota_bytes:
                raise PreconditionFailedError(
                    f"Company artifact blob quota exceeded ({used + len(data)} > "
                    f"{self._quota_bytes} bytes).",
                    hint="Sweep expired spills or reduce artifact blob size.",
                )
        _write_blob_atomic(blob_path, data)
        return True

    def store_blob(
        self,
        data: bytes,
        *,
        kind: ArtifactKind,
        title: str,
        created_by: str,
        media_type: str = "application/octet-stream",
        **opts: Unpack[StoreBlobOptions],
    ) -> ArtifactRecord:
        """Persist content-addressed blob under quota & per-file cap and record DB metadata."""
        if len(data) > self._max_blob_bytes:
            raise PreconditionFailedError(
                f"Artifact blob size {len(data)} exceeds per-file cap ({self._max_blob_bytes})."
            )
        digest = hashlib.sha256(data).hexdigest()
        blob_path = self.blob_path_for(digest)
        explicit_id = opts.get("artifact_id")
        if explicit_id:
            artifact_id = explicit_id
        else:
            raw_uid = self._ids.new_id("u").replace("-", "")
            short_uid = raw_uid[-8:] if len(raw_uid) >= 8 else raw_uid
            artifact_id = f"art_{digest[:16]}_{short_uid}"
        metadata = opts.get("metadata")
        meta_json = (
            dump_json(dict(metadata), sort_keys=True, ensure_ascii=False) if metadata else "{}"
        )
        record = ArtifactRecord(
            artifact_id=artifact_id,
            work_id=opts.get("work_id"),
            shift_id=opts.get("shift_id"),
            kind=kind,
            title=title,
            uri=f"artifact://{digest}",
            sha256=digest,
            media_type=media_type,
            byte_size=len(data),
            metadata_json=meta_json,
            created_by=created_by,
            created_at_ns=self._clock.now_ns(),
        )
        with self._io_lock:
            wrote_new = self._ensure_blob_persisted_locked(blob_path, data)
            try:
                with self._state.begin_write() as uow:
                    saved = uow.artifacts.insert(record)
                    uow.commit()
            except Exception:
                if wrote_new:
                    self._unlink_if_unreferenced(digest)
                raise
        return saved

    def get_artifact(self, artifact_id: str) -> ArtifactRecord | None:
        with self._state.begin_read() as ro:
            return ro.artifacts.get(artifact_id)

    def resolve_existing_shift_id(self, shift_id: str | None) -> str | None:
        """Return shift_id iff persisted in shifts table for FK-safe spill attribution."""
        if not shift_id:
            return None
        with self._state.begin_read() as ro:
            return shift_id if ro.scheduler.get_shift(shift_id) is not None else None

    def list_artifacts(
        self,
        *,
        kind: ArtifactKind | None = None,
        work_id: str | None = None,
        shift_id: str | None = None,
        created_by: str | None = None,
        limit: int = 50,
    ) -> Sequence[ArtifactRecord]:
        with self._state.begin_read() as ro:
            return ro.artifacts.list(
                kind=kind,
                work_id=work_id,
                shift_id=shift_id,
                created_by=created_by,
                limit=limit,
            )

    def read_artifact_chunk(
        self,
        artifact_id: str,
        *,
        actor_id: str,
        is_board: bool,
        offset_bytes: int = 0,
        max_bytes: int = MAX_ARTIFACT_READ_BYTES,
    ) -> ArtifactChunkResult:
        """Read one bounded chunk of an artifact enforcing spill owner isolation & provenance."""
        if offset_bytes < 0:
            raise teaching_refusal("offset_bytes", "minimum bound (>= 0)", "a non-negative integer")
        clamped_max = max(1, min(int(max_bytes), MAX_ARTIFACT_READ_BYTES))
        with self._state.begin_read() as ro:
            rec = ro.artifacts.get(artifact_id)
        if rec is None:
            raise NotFoundError(f"Artifact '{artifact_id}' not found.")
        if rec.kind == "delivery_spill" and not is_board and rec.created_by != actor_id:
            raise PolicyDeniedError(
                f"Actor '{actor_id}' is not authorized to read delivery_spill '{artifact_id}'.",
                hint="Only the owning actor or Board may read a delivery_spill artifact.",
            )
        blob_path = self.blob_path_for(rec.sha256)
        raw, total_bytes = _read_blob_slice_nofollow(
            blob_path, offset_bytes=offset_bytes, max_bytes=clamped_max
        )
        has_trailing = (offset_bytes + len(raw)) < total_bytes
        content, returned_bytes, encoding = _decode_chunk_safely(
            raw, has_trailing_bytes=has_trailing
        )
        next_offset = offset_bytes + returned_bytes
        has_more = next_offset < total_bytes
        meta = parse_json_object(rec.metadata_json)
        raw_prov = meta.get("provenance")
        prov = {str(k): v for k, v in raw_prov.items()} if isinstance(raw_prov, Mapping) else None
        if has_more:
            more_res: ArtifactChunkMore = {
                "artifact_id": rec.artifact_id,
                "kind": rec.kind,
                "title": rec.title,
                "sha256": rec.sha256,
                "media_type": rec.media_type,
                "offset_bytes": offset_bytes,
                "returned_bytes": returned_bytes,
                "total_bytes": total_bytes,
                "has_more": True,
                "next_offset_bytes": next_offset,
                "encoding": encoding,
                "content": content,
            }
            if prov is not None:
                more_res["provenance"] = prov
            return more_res
        final_res: ArtifactChunkFinal = {
            "artifact_id": rec.artifact_id,
            "kind": rec.kind,
            "title": rec.title,
            "sha256": rec.sha256,
            "media_type": rec.media_type,
            "offset_bytes": offset_bytes,
            "returned_bytes": returned_bytes,
            "total_bytes": total_bytes,
            "has_more": False,
            "next_offset_bytes": None,
            "encoding": encoding,
            "content": content,
        }
        if prov is not None:
            final_res["provenance"] = prov
        return final_res


__all__ = [
    "DEFAULT_COMPANY_ARTIFACT_QUOTA_BYTES",
    "DEFAULT_SPILL_TTL_SECONDS",
    "MAX_ARTIFACT_BLOB_BYTES",
    "MAX_ARTIFACT_READ_BYTES",
    "ArtifactChunkFinal",
    "ArtifactChunkMore",
    "ArtifactChunkResult",
    "ArtifactService",
    "ArtifactServiceOptions",
    "StoreBlobOptions",
    "validate_sha256_hex",
]
