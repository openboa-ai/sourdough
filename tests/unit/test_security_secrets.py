"""Unit tests for L2 server-only SecretService lifecycle, bounded listing, and paged sweep."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest

from sourdough.foundation.clock import FixedClock
from sourdough.foundation.errors import ConflictError, NotFoundError
from sourdough.foundation.ids import new_id
from sourdough.platform.db.runtime import CompanyDatabase
from sourdough.security.secrets import (
    SecretService,
    get_active_secret_by_name,
    list_secrets,
)

if TYPE_CHECKING:
    import pathlib


class _MemorySecretStore:
    def __init__(self) -> None:
        self._items: dict[tuple[str, str], str] = {}

    def put(self, company_id: str, handle: str, plaintext: str) -> None:
        self._items[(company_id, handle)] = plaintext

    def get(self, company_id: str, handle: str) -> str:
        val = self._items.get((company_id, handle))
        if val is None:
            raise NotFoundError("secret_handle_missing", f"Handle {handle} missing.")
        return val

    def delete(self, company_id: str, handle: str) -> bool:
        return self._items.pop((company_id, handle), None) is not None

    def delete_company_secrets(self, company_id: str) -> None:
        for key in [k for k in self._items if k[0] == company_id]:
            del self._items[key]


def test_secret_service_create_rotate_revoke_bounded_list_and_sweep(
    tmp_path: pathlib.Path,
) -> None:
    """Verify write-ahead create, grace rotation, revocation, bounded list, and paged sweep."""
    cid = new_id("company")
    clock = FixedClock(datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC))
    db = CompanyDatabase(tmp_path / "companies" / cid)
    store = _MemorySecretStore()
    revoked_ids: list[str] = []
    svc = SecretService(
        company_id=cid,
        db=db,
        secret_store=store,
        clock=clock,
        on_revoked=revoked_ids.append,
    )
    try:
        s1 = svc.create_secret(
            name="stripe_api_key",
            plaintext="sk_test_value_1",
            actor_id="mem_owner",
            device_id="dev_1",
            trace_id="trc_1",
        )
        s2 = svc.create_secret(
            name="github_token",
            plaintext="ghp_value_2",
            actor_id="mem_owner",
            device_id="dev_1",
            trace_id="trc_2",
        )
        assert s1.status == "active"
        assert svc.resolve_active_plaintext(s1.secret_id) == "sk_test_value_1"

        with db.read_conn() as ro:
            by_name = get_active_secret_by_name(ro, "stripe_api_key")
            assert by_name is not None
            assert by_name.secret_id == s1.secret_id

            partial = list_secrets(ro, limit=1)
            assert len(partial.items) == 1
            assert partial.has_more is True
            assert partial.coverage_complete is False

        # Rotate with optimistic version CAS; stale version fails ConflictError.
        with pytest.raises(ConflictError):
            svc.rotate_secret(
                secret_id=s1.secret_id,
                plaintext="sk_test_stale",
                expected_version=s1.version + 99,
                actor_id="mem_owner",
                device_id="dev_1",
                trace_id="trc_stale",
            )

        rotated = svc.rotate_secret(
            secret_id=s1.secret_id,
            plaintext="sk_test_value_rotated",
            expected_version=s1.version,
            actor_id="mem_owner",
            device_id="dev_1",
            trace_id="trc_rot",
        )
        assert svc.resolve_active_plaintext(s1.secret_id) == "sk_test_value_rotated"
        assert len(rotated.superseded_refs) == 1
        old_handle = rotated.superseded_refs[0].store_ref
        assert (cid, old_handle) in store._items

        # Advance past 60s rotation grace and sweep in batch_size=1 pages!
        clock.advance(timedelta(seconds=90))
        cleaned = svc.sweep_orphaned_and_revoked(batch_size=1)
        assert cleaned == 1
        assert (cid, old_handle) not in store._items

        # Revoke s2 (after rotating once) immediately purges active + superseded ciphertext!
        s2_rot = svc.rotate_secret(
            secret_id=s2.secret_id,
            plaintext="ghp_value_2_rot",
            expected_version=s2.version,
            actor_id="mem_owner",
            device_id="dev_1",
            trace_id="trc_rot2",
        )
        s2_old_handle = s2_rot.superseded_refs[0].store_ref
        assert (cid, s2_old_handle) in store._items
        rev = svc.revoke_secret(
            secret_id=s2.secret_id,
            actor_id="mem_owner",
            device_id="dev_1",
            trace_id="trc_rev",
        )
        assert rev.status == "revoked"
        assert rev.store_ref is None
        assert rev.superseded_refs == ()
        assert (cid, s2_old_handle) not in store._items
        assert revoked_ids == [s2.secret_id]
        with pytest.raises(ConflictError):
            svc.resolve_active_plaintext(s2.secret_id)
    finally:
        db.close()
