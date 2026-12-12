"""L4 portable company export bundle streaming (`declarative` | `snapshot`) and purge helpers."""

from __future__ import annotations

import io
import json
import tarfile
from typing import TYPE_CHECKING

from sourdough.foundation.clock import Clock, format_utc
from sourdough.foundation.errors import ConflictError, PayloadTooLargeError, ValidationError
from sourdough.foundation.ids import generate_uuidv7_str
from sourdough.platform.db.runtime import CompanyDatabase
from sourdough.platform.sovereignty import get_company

if TYPE_CHECKING:
    import pathlib

    from sourdough.foundation.ports import BlobStore, GitProvider, SecretStore
    from sourdough.platform.db.runtime import SqlReadHandle

_BUNDLE_SCHEMA_VERSION = 1
_EXPORT_QUERY_LIMIT = 5_000
_EXPORT_PRECEDENTS_LIMIT = 200
_EXPORT_BLOB_PAGE_LIMIT = 200
MAX_BUNDLE_DECOMPRESSED_RATIO = 7
MAX_BUNDLE_TAR_MEMBERS = 10_000
_MAX_EXPORT_DURABLE_BLOBS = MAX_BUNDLE_TAR_MEMBERS - 16


class _BoundedExportWriter:
    """Disk-backed tar.gz writer aborting immediately if compressed output exceeds `max_bytes`."""

    def __init__(self, inner: io.BufferedWriter, *, max_bytes: int) -> None:
        self._inner = inner
        self._max_bytes = max_bytes
        self.written = 0

    def read(self, size: int = -1, /) -> bytes:
        _ = size
        return b""

    def write(self, data: bytes, /) -> int:
        if self.written + len(data) > self._max_bytes:
            raise PayloadTooLargeError(
                "export_bundle_too_large",
                f"Company export bundle exceeded maximum allowed {self._max_bytes} bytes.",
            )
        n = self._inner.write(data)
        self.written += n
        return n

    def tell(self) -> int:
        return self.written

    def seek(self, offset: int, whence: int = 0, /) -> int:
        return self._inner.seek(offset, whence)

    def flush(self) -> None:
        self._inner.flush()

    def close(self) -> None:
        self._inner.flush()


def _stage_git_archive_file(
    *,
    company_id: str,
    git: GitProvider,
    dest_path: pathlib.Path,
    max_bundle_bytes: int,
) -> None:
    stream_fn = getattr(git, "export_archive_to_path", None)
    if callable(stream_fn):
        stream_fn(company_id, dest_path, max_bytes=max_bundle_bytes)
        return
    git_bytes = git.export_archive(company_id)
    if len(git_bytes) > max_bundle_bytes:
        raise PayloadTooLargeError(
            "export_bundle_too_large",
            f"Workspace Git archive exceeded maximum allowed {max_bundle_bytes} bytes.",
        )
    dest_path.write_bytes(git_bytes)


def _stream_durable_blobs_into_tar(
    *,
    tar: tarfile.TarFile,
    company_id: str,
    blob_store: BlobStore | None,
    scratch_dir: pathlib.Path,
    max_uncompressed_bytes: int,
) -> list[dict[str, object]]:
    """Stream durable blobs one-by-one into `tar` in bounded chunks without buffering in RAM."""
    durable_meta: list[dict[str, object]] = []
    if blob_store is None:
        return durable_meta
    total_raw = 0
    cursor: str | None = None
    while True:
        page = blob_store.list_blobs(
            company_id, tier="artifacts", limit=_EXPORT_BLOB_PAGE_LIMIT, cursor=cursor
        )
        for meta in page.items:
            if len(durable_meta) >= _MAX_EXPORT_DURABLE_BLOBS:
                raise PayloadTooLargeError(
                    "export_bundle_too_many_members",
                    f"Durable artifacts exceed max {_MAX_EXPORT_DURABLE_BLOBS} entries.",
                )
            stream, bmeta = blob_store.open_verified_stream(company_id, meta.blob_id)
            blob_tmp = scratch_dir / f"blob_{generate_uuidv7_str()}.bin"
            try:
                with blob_tmp.open("wb") as out_fh:
                    for chunk in stream:
                        total_raw += len(chunk)
                        if total_raw > max_uncompressed_bytes:
                            raise PayloadTooLargeError(
                                "export_bundle_too_large",
                                "Durable artifacts exceed maximum allowed company export size.",
                            )
                        out_fh.write(chunk)
                tar.add(str(blob_tmp), arcname=f"blobs/{bmeta.blob_id}")
            finally:
                blob_tmp.unlink(missing_ok=True)
            durable_meta.append(
                {
                    "blob_id": bmeta.blob_id,
                    "tier": bmeta.tier,
                    "size_bytes": bmeta.size_bytes,
                    "sha256": bmeta.sha256,
                    "content_type": bmeta.content_type,
                    "provenance": bmeta.provenance,
                    "created_at": bmeta.created_at,
                }
            )
        if not page.has_more or page.next_cursor is None:
            break
        cursor = page.next_cursor
    return durable_meta


def _add_tar_bytes(tar: tarfile.TarFile, name: str, data: bytes) -> None:
    info = tarfile.TarInfo(name=name)
    info.size = len(data)
    tar.addfile(info, io.BytesIO(data))


def _assert_snapshot_quiescent(ro: SqlReadHandle) -> tuple[int, str, str]:
    """Enforce paused company and zero executing/unknown actions; return consistency watermark."""
    company = get_company(ro)
    if not company.paused:
        raise ConflictError(
            "snapshot_requires_paused_company",
            "Snapshot export requires company.paused == 1.",
        )
    active_row = ro.fetchone(
        "SELECT COUNT(*) AS cnt FROM external_actions WHERE status IN ('executing', 'unknown');"
    )
    if active_row is not None and int(active_row["cnt"] or 0) > 0:
        raise ConflictError(
            "snapshot_has_active_external_actions",
            "Snapshot export requires zero executing or unknown external actions.",
        )
    wm_row = ro.fetchone(
        "SELECT COUNT(*) AS cnt, COALESCE(MAX(audit_id), '') AS last_id FROM audit_log;"
    )
    cnt = int(wm_row["cnt"] or 0) if wm_row is not None else 0
    last_id = str(wm_row["last_id"] or "") if wm_row is not None else ""
    return (cnt, last_id, company.updated_at)


def _assert_snapshot_unchanged(
    db: CompanyDatabase,
    expected_watermark: tuple[int, str, str] | None,
) -> None:
    with db.read_conn() as ro_after, ro_after.read_snapshot():
        after_wm = _assert_snapshot_quiescent(ro_after)
    if expected_watermark is not None and after_wm != expected_watermark:
        raise ConflictError(
            "snapshot_state_mutated_during_export",
            "Company state changed during snapshot export; retry while paused.",
        )


def _assert_snapshot_size(snap_path: pathlib.Path, max_bundle_bytes: int) -> None:
    if snap_path.stat().st_size > max_bundle_bytes:
        raise PayloadTooLargeError(
            "export_bundle_too_large",
            f"SQLite snapshot exceeded maximum allowed {max_bundle_bytes} bytes.",
        )


def export_company_bundle_to_file(
    *,
    company_id: str,
    db: CompanyDatabase,
    git: GitProvider,
    mode: str,  # declarative | snapshot
    tmp_dir: pathlib.Path,
    clock: Clock,
    blob_store: BlobStore | None = None,
    max_bundle_bytes: int = 256 * 1024 * 1024,
) -> pathlib.Path:
    """Stream portable `.tar.gz` bundle to bounded disk storage (zero secrets, bounded RAM)."""
    if mode not in {"declarative", "snapshot"}:
        raise ValidationError(
            "invalid_export_mode", "Export mode must be 'declarative' or 'snapshot'."
        )
    tmp_dir.mkdir(parents=True, exist_ok=True)
    run_id = generate_uuidv7_str()
    bundle_path = tmp_dir / f"export_{company_id}_{run_id}.tar.gz"
    git_tmp = tmp_dir / f"git_{company_id}_{run_id}.tar.gz"
    snap_path = tmp_dir / f"snap_{company_id}_{run_id}.db"

    snapshot_watermark: tuple[int, str, str] | None = None
    with db.read_conn() as ro, ro.read_snapshot():
        company = get_company(ro)
        if mode == "snapshot":
            snapshot_watermark = _assert_snapshot_quiescent(ro)
        agents_page = ro.fetch_bounded(
            "SELECT agent_id, slug, name, role_summary, model_preference, sandbox_image, "
            "policy_json, status FROM agents ORDER BY agent_id ASC;",
            max_rows=_EXPORT_QUERY_LIMIT,
        )
        connectors_page = ro.fetch_bounded(
            "SELECT connector_id, slug, kind, config_json, status FROM connectors "
            "ORDER BY connector_id ASC;",
            max_rows=_EXPORT_QUERY_LIMIT,
        )
        triggers_page = ro.fetch_bounded(
            "SELECT trigger_id, owner_agent_id, connector_id, priority_lane, kind, "
            "spec_json, pace_limits_json, next_fire_at, status FROM triggers "
            "WHERE status <> 'cancelled' ORDER BY trigger_id ASC;",
            max_rows=_EXPORT_QUERY_LIMIT,
        )
        secrets_page = ro.fetch_bounded(
            "SELECT name FROM secrets WHERE status <> 'revoked' ORDER BY name ASC;",
            max_rows=_EXPORT_QUERY_LIMIT,
        )
        precedents_page = ro.fetch_bounded(
            "SELECT proposal_id, stop_kind, summary, status, resolution_note, resolved_at "
            "FROM proposals WHERE status IN ('approved', 'steered', 'rejected') "
            "AND resolution_note IS NOT NULL ORDER BY resolved_at DESC;",
            max_rows=_EXPORT_PRECEDENTS_LIMIT,
        )
    agents = agents_page.items
    connectors = connectors_page.items
    triggers = triggers_page.items
    secret_names = [str(r["name"]) for r in secrets_page.items]
    precedents = precedents_page.items
    coverage_complete = (
        agents_page.coverage_complete
        and connectors_page.coverage_complete
        and triggers_page.coverage_complete
        and secrets_page.coverage_complete
        and precedents_page.coverage_complete
    )

    try:
        _stage_git_archive_file(
            company_id=company_id,
            git=git,
            dest_path=git_tmp,
            max_bundle_bytes=max_bundle_bytes,
        )
        with bundle_path.open("wb") as raw_fh:
            bounded = _BoundedExportWriter(raw_fh, max_bytes=max_bundle_bytes)
            with tarfile.open(fileobj=bounded, mode="w:gz") as tar:
                tar.add(str(git_tmp), arcname="workspace.tar.gz")
                durable_blobs_meta = _stream_durable_blobs_into_tar(
                    tar=tar,
                    company_id=company_id,
                    blob_store=blob_store,
                    scratch_dir=tmp_dir,
                    max_uncompressed_bytes=max_bundle_bytes * 4,
                )
                if mode == "snapshot":
                    db.online_backup(snap_path)
                    _assert_snapshot_size(snap_path, max_bundle_bytes)
                    CompanyDatabase.verify_snapshot_integrity(snap_path)
                    _assert_snapshot_unchanged(db, snapshot_watermark)
                    tar.add(str(snap_path), arcname="state.db")
                default_agent_slug = next(
                    (
                        str(a["slug"])
                        for a in agents
                        if company.policy.default_agent_id is not None
                        and str(a["agent_id"]) == company.policy.default_agent_id
                    ),
                    None,
                )
                company_doc = {
                    "bundle_schema_version": _BUNDLE_SCHEMA_VERSION,
                    "mode": mode,
                    "exported_at": format_utc(clock.now_utc()),
                    "coverage_complete": coverage_complete,
                    "company": {
                        "company_id": company.company_id,
                        "slug": company.slug,
                        "name": company.name,
                        "default_agent_slug": default_agent_slug,
                        "policy": json.loads(company.policy.model_dump_json()),
                    },
                    "agents": [dict(a) for a in agents],
                    "connectors": [dict(c) for c in connectors],
                    "triggers": [dict(t) for t in triggers],
                    "secret_names_awaiting_rebind": secret_names,
                    "taste_precedents": [dict(p) for p in precedents],
                }
                artifacts_doc = {
                    "bundle_schema_version": _BUNDLE_SCHEMA_VERSION,
                    "artifacts": durable_blobs_meta,
                }
                _add_tar_bytes(
                    tar,
                    "company.json",
                    json.dumps(company_doc, indent=2, sort_keys=True).encode("utf-8"),
                )
                _add_tar_bytes(
                    tar,
                    "artifacts_manifest.json",
                    json.dumps(artifacts_doc, indent=2, sort_keys=True).encode("utf-8"),
                )
    except BaseException:
        bundle_path.unlink(missing_ok=True)
        raise
    finally:
        git_tmp.unlink(missing_ok=True)
        snap_path.unlink(missing_ok=True)
    return bundle_path


def export_company_bundle(
    *,
    company_id: str,
    db: CompanyDatabase,
    git: GitProvider,
    mode: str,  # declarative | snapshot
    tmp_dir: pathlib.Path,
    clock: Clock,
    blob_store: BlobStore | None = None,
    max_bundle_bytes: int = 256 * 1024 * 1024,
) -> bytes:
    """Export portable `.tar.gz` bundle bytes via bounded temporary disk storage."""
    bundle_path = export_company_bundle_to_file(
        company_id=company_id,
        db=db,
        git=git,
        mode=mode,
        tmp_dir=tmp_dir,
        clock=clock,
        blob_store=blob_store,
        max_bundle_bytes=max_bundle_bytes,
    )
    try:
        return bundle_path.read_bytes()
    finally:
        bundle_path.unlink(missing_ok=True)


def purge_deleted_company_storage(
    *,
    company_id: str,
    git: GitProvider,
    blob_store: BlobStore,
    secret_store: SecretStore,
) -> None:
    """Irreversibly wipe Git repo, Blobs, and Vault after company deletion commits."""
    git.delete_company_repo(company_id)
    blob_store.delete_company_blobs(company_id)
    secret_store.delete_company_secrets(company_id)
