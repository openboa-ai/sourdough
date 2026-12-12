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
    bin_file = tmp_path / "companies" / cid / "blobs" / "artifacts" / f"{meta.blob_id}.bin"
    bin_file.write_bytes(b"tampered-bytes")
    with pytest.raises(InvariantViolationError):
        store.get(cid, meta.blob_id)

    store.delete_company_blobs(cid)
    empty_page = store.list_blobs(cid)
    assert empty_page.items == ()
    assert empty_page.has_more is False
    assert empty_page.next_cursor is None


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
