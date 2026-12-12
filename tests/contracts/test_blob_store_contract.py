"""Contract tests for `BlobStore` implemented by `LocalBlobStore`."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from sourdough.adapters.blob_local import LocalBlobStore
from sourdough.foundation.errors import (
    InvariantViolationError,
    NotFoundError,
    PayloadTooLargeError,
    ValidationError,
)
from sourdough.foundation.ids import new_id

if TYPE_CHECKING:
    import pathlib


def test_blob_store_put_get_quota_reap_and_integrity(tmp_path: pathlib.Path) -> None:
    """Verify put/get checksum integrity, quota ceilings, ephemeral reaping, and purge."""
    store = LocalBlobStore(tmp_path)
    cid = new_id("company")

    meta = store.put(
        cid,
        b"artifact-bytes",
        tier="artifacts",
        content_type="text/plain",
        provenance="internal_workspace",
        created_at="2026-12-01T10:00:00.000000Z",
        max_blob_bytes=1024,
        max_company_blob_bytes=2048,
    )
    data, loaded = store.get(cid, meta.blob_id)
    assert data == b"artifact-bytes"
    assert loaded == meta

    chunks, stream_meta = store.open_verified_stream(cid, meta.blob_id)
    assert b"".join(chunks) == b"artifact-bytes"
    assert stream_meta == meta

    # Oversize single blob rejected.
    with pytest.raises(PayloadTooLargeError):
        store.put(
            cid,
            b"x" * 2048,
            tier="ephemeral",
            content_type="application/octet-stream",
            provenance="untrusted_external",
            created_at="2026-12-01T10:00:00.000000Z",
            max_blob_bytes=1024,
            max_company_blob_bytes=4096,
        )

    # Ephemeral blob older than cutoff gets reaped while durable artifact survives.
    old_eph = store.put(
        cid,
        b"temp-old",
        tier="ephemeral",
        content_type="text/plain",
        provenance="untrusted_external",
        created_at="2026-11-01T00:00:00.000000Z",
        max_blob_bytes=1024,
        max_company_blob_bytes=2048,
    )
    assert store.reap_ephemeral(cid, cutoff_utc_iso="2026-11-15T00:00:00.000000Z") == 1
    with pytest.raises(NotFoundError):
        store.get(cid, old_eph.blob_id)
    assert store.get(cid, meta.blob_id)[0] == b"artifact-bytes"

    # Tampered blob bytes fail closed with integrity error.
    bin_files = list(
        (tmp_path / "companies" / cid / "blobs" / "artifacts").glob(f"{meta.blob_id}*.bin")
    )
    assert len(bin_files) == 1
    bin_files[0].write_bytes(b"tampered-bytes")
    with pytest.raises(InvariantViolationError):
        store.get(cid, meta.blob_id)

    store.delete_company_blobs(cid)
    empty_page = store.list_blobs(cid)
    assert empty_page.items == ()
    assert empty_page.has_more is False
    assert empty_page.next_cursor is None


def test_blob_store_failed_replace_preserves_prior_commit_and_bounded_reads(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Failed metadata commit preserves prior committed blob; `list_blobs` reads only page files."""
    import sourdough.adapters.blob_local as blob_mod

    store = LocalBlobStore(tmp_path)
    cid = new_id("company")
    v1 = store.put(
        cid,
        b"committed-v1",
        tier="artifacts",
        content_type="text/plain",
        provenance="internal_workspace",
        blob_id="blb_atomic",
        created_at="2026-12-01T10:00:00.000000Z",
        max_blob_bytes=1024,
        max_company_blob_bytes=8192,
    )

    real_atomic_write = blob_mod._atomic_write_bytes

    def _fail_on_meta(path: pathlib.Path, data: bytes) -> None:
        if path.name.endswith(".meta.json"):
            raise OSError("simulated_crash_during_meta_commit")
        real_atomic_write(path, data)

    monkeypatch.setattr(blob_mod, "_atomic_write_bytes", _fail_on_meta)
    with pytest.raises(OSError, match="simulated_crash_during_meta_commit"):
        store.put(
            cid,
            b"uncommitted-v2-bytes",
            tier="ephemeral",
            content_type="text/plain",
            provenance="internal_workspace",
            blob_id="blb_atomic",
            created_at="2026-12-01T10:01:00.000000Z",
            max_blob_bytes=1024,
            max_company_blob_bytes=8192,
        )
    monkeypatch.setattr(blob_mod, "_atomic_write_bytes", real_atomic_write)

    # Prior committed generation must still pass integrity verification untouched!
    data_after, meta_after = store.get(cid, "blb_atomic")
    assert data_after == b"committed-v1"
    assert meta_after == v1

    # Add 8 more blobs and prove `list_blobs(limit=2)` parses strictly 2 metadata files (not 9!).
    for idx in range(1, 9):
        store.put(
            cid,
            f"item-{idx}".encode(),
            tier="artifacts",
            content_type="text/plain",
            provenance="internal_workspace",
            created_at=f"2026-12-01T10:00:0{idx}.000000Z",
            max_blob_bytes=1024,
            max_company_blob_bytes=65536,
        )

    parsed_count = 0
    real_parse = blob_mod._meta_from_json

    def _counting_parse(raw: bytes) -> tuple[object, str, str]:
        nonlocal parsed_count
        parsed_count += 1
        return real_parse(raw)

    monkeypatch.setattr(blob_mod, "_meta_from_json", _counting_parse)
    page = store.list_blobs(cid, tier="artifacts", limit=2)
    assert len(page.items) == 2
    assert page.has_more is True
    assert parsed_count == 2
    monkeypatch.setattr(blob_mod, "_meta_from_json", real_parse)

    # Interrupted index write after metadata commit must reconcile automatically on next call!
    cid_idx = new_id("company")
    store.put(
        cid_idx,
        b"12345",
        tier="artifacts",
        content_type="text/plain",
        provenance="internal_workspace",
        created_at="2026-12-01T10:00:00.000000Z",
        max_blob_bytes=10,
        max_company_blob_bytes=10,
    )

    def _fail_on_index(path: pathlib.Path, data: bytes) -> None:
        if path.name == "index.json":
            raise OSError("simulated_crash_during_index_save")
        real_atomic_write(path, data)

    monkeypatch.setattr(blob_mod, "_atomic_write_bytes", _fail_on_index)
    with pytest.raises(OSError, match="simulated_crash_during_index_save"):
        store.put(
            cid_idx,
            b"67890",
            tier="artifacts",
            content_type="text/plain",
            provenance="internal_workspace",
            created_at="2026-12-01T10:00:01.000000Z",
            max_blob_bytes=10,
            max_company_blob_bytes=10,
        )
    monkeypatch.setattr(blob_mod, "_atomic_write_bytes", real_atomic_write)

    # Next list_blobs reconciles both committed blobs and quota blocks any extra byte!
    reconciled = store.list_blobs(cid_idx, tier="artifacts", limit=10)
    assert len(reconciled.items) == 2
    with pytest.raises(PayloadTooLargeError):
        store.put(
            cid_idx,
            b"X",
            tier="artifacts",
            content_type="text/plain",
            provenance="internal_workspace",
            created_at="2026-12-01T10:00:02.000000Z",
            max_blob_bytes=10,
            max_company_blob_bytes=10,
        )


def test_blob_store_list_blobs_cursor_pagination_and_honest_truncation(
    tmp_path: pathlib.Path,
) -> None:
    """Bounded `list_blobs` reports `has_more` honestly and traverses all entries via cursors."""
    store = LocalBlobStore(tmp_path)
    cid = new_id("company")
    inserted_ids: list[str] = []
    for idx in range(5):
        meta = store.put(
            cid,
            f"blob-{idx}".encode(),
            tier="artifacts",
            content_type="text/plain",
            provenance="internal_workspace",
            created_at=f"2026-12-01T10:00:0{idx}.000000Z",
            max_blob_bytes=1024,
            max_company_blob_bytes=8192,
        )
        inserted_ids.append(meta.blob_id)

    page1 = store.list_blobs(cid, tier="artifacts", limit=2)
    assert len(page1.items) == 2
    assert page1.has_more is True
    assert page1.next_cursor is not None

    page2 = store.list_blobs(cid, tier="artifacts", limit=2, cursor=page1.next_cursor)
    assert len(page2.items) == 2
    assert page2.has_more is True
    assert page2.next_cursor is not None

    page3 = store.list_blobs(cid, tier="artifacts", limit=2, cursor=page2.next_cursor)
    assert len(page3.items) == 1
    assert page3.has_more is False
    assert page3.next_cursor is None

    collected = [m.blob_id for m in (*page1.items, *page2.items, *page3.items)]
    assert collected == list(reversed(inserted_ids))

    with pytest.raises(ValidationError):
        store.list_blobs(cid, limit=0)
    with pytest.raises(ValidationError):
        store.list_blobs(cid, cursor="!!!not-valid-base64!!!")


def test_blob_store_delete_and_reap_purge_superseded_cross_tier_generations(
    tmp_path: pathlib.Path,
) -> None:
    """Interrupted cross-tier replace must never resurrect an older generation on delete or reap."""
    store = LocalBlobStore(tmp_path)
    cid = new_id("company")

    for mode in ("delete", "reap"):
        bid = f"blb_cross_{mode}"
        store.put(
            cid,
            b"old-artifact-v1",
            tier="artifacts",
            content_type="text/plain",
            provenance="internal_workspace",
            blob_id=bid,
            created_at="2026-10-01T00:00:00.000000Z",
            max_blob_bytes=1024,
            max_company_blob_bytes=8192,
        )
        art_dir = tmp_path / "companies" / cid / "blobs" / "artifacts"
        v1_meta = art_dir / f"{bid}.meta.json"
        v1_bins = list(art_dir.glob(f"{bid}.*.bin"))
        assert len(v1_bins) == 1
        saved_meta = v1_meta.read_bytes()
        saved_bin_name = v1_bins[0].name
        saved_bin = v1_bins[0].read_bytes()

        # Replace into ephemeral tier, then restore v1 pair to simulate crash before old cleanup.
        store.put(
            cid,
            b"new-ephemeral-v2",
            tier="ephemeral",
            content_type="text/plain",
            provenance="internal_workspace",
            blob_id=bid,
            created_at="2026-10-02T00:00:00.000000Z",
            max_blob_bytes=1024,
            max_company_blob_bytes=8192,
        )
        v1_meta.write_bytes(saved_meta)
        (art_dir / saved_bin_name).write_bytes(saved_bin)

        assert store.get(cid, bid)[0] == b"new-ephemeral-v2"

        if mode == "delete":
            assert store.delete(cid, bid) is True
        else:
            assert store.reap_ephemeral(cid, cutoff_utc_iso="2026-11-01T00:00:00.000000Z") == 1

        with pytest.raises(NotFoundError):
            store.get(cid, bid)
        assert not v1_meta.exists()
        assert not (art_dir / saved_bin_name).exists()

    assert store.list_blobs(cid, limit=10).items == ()


def test_blob_store_dotted_prefix_ids_do_not_delete_sibling_payloads(
    tmp_path: pathlib.Path,
) -> None:
    """Purging `report` must never delete committed generation bytes of `report.part`."""
    store = LocalBlobStore(tmp_path)
    cid = new_id("company")

    store.put(
        cid,
        b"sibling-part-bytes",
        tier="artifacts",
        content_type="text/plain",
        provenance="internal_workspace",
        blob_id="report.part",
        created_at="2026-12-01T10:00:00.000000Z",
        max_blob_bytes=1024,
        max_company_blob_bytes=8192,
    )
    store.put(
        cid,
        b"base-report-bytes",
        tier="artifacts",
        content_type="text/plain",
        provenance="internal_workspace",
        blob_id="report",
        created_at="2026-12-01T10:00:01.000000Z",
        max_blob_bytes=1024,
        max_company_blob_bytes=8192,
    )
    assert store.get(cid, "report.part")[0] == b"sibling-part-bytes"

    assert store.delete(cid, "report") is True
    assert store.get(cid, "report.part")[0] == b"sibling-part-bytes"
