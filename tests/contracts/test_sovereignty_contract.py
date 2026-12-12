"""Contract tests for L1 Sovereign Node registry, bootstrap, invites, and bounded listing."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest

from sourdough.foundation.clock import FixedClock, format_utc
from sourdough.foundation.errors import (
    AuthenticationError,
    ConflictError,
    ServiceUnavailableError,
    ValidationError,
)
from sourdough.foundation.ids import new_id
from sourdough.foundation.types import CompanyPolicy, sha256_hex
from sourdough.platform.sovereignty import (
    HostOperatorStore,
    NodeRegistry,
    create_pairing_invite,
    insert_company_bootstrap,
    list_devices,
    list_members,
    redeem_pairing_invite,
    revoke_device,
    update_member_last_visited,
)

if TYPE_CHECKING:
    import pathlib


def test_sovereignty_bootstrap_invite_and_last_owner_device_guard(tmp_path: pathlib.Path) -> None:
    """Bootstrap creates company/owner/device, redeems invite once, and protects last owner key."""
    clock = FixedClock(datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC))
    host_store = HostOperatorStore(tmp_path, initial_public_keys=("host-pub-1",))
    assert host_store.lookup_by_fingerprint(sha256_hex("host-pub-1")) == "host-pub-1"
    token_hash = sha256_hex("boot-token-1")
    host_store.mint_bootstrap_token(token_hash, expires_iso="2026-12-01T12:01:00.000000Z")
    now_iso = format_utc(clock.now_utc())
    assert host_store.consume_bootstrap_token(token_hash, now_iso=now_iso) is True
    assert host_store.consume_bootstrap_token(token_hash, now_iso=now_iso) is False

    registry = NodeRegistry(tmp_path)
    with pytest.raises(ValidationError):
        registry.mount_company("../escape")

    cid = new_id("company")
    db = registry.mount_company(cid)
    try:
        with db.write_tx() as tx:
            company, owner, owner_dev = insert_company_bootstrap(
                tx,
                company_id=cid,
                slug="acme",
                name="Acme Co",
                policy=CompanyPolicy(),
                node_public_key_ed25519="node-pub-b64",
                owner_recovery_key_sha256=sha256_hex("recovery-pub-b64"),
                owner_display_name="Founder",
                owner_device_name="MacBook",
                owner_device_kind="cli",
                owner_public_key_ed25519="owner-pub-1",
                relay_url=None,
                clock=clock,
                step_up_credential_kind="local_dev_key",
                step_up_public_key_cose="local-dev-stepup-pubkey",
            )
            assert company.slug == "acme"
            assert owner.role == "owner"
            assert owner_dev.step_up_capable is True

            # Cannot revoke the last active device of the sole active owner!
            with pytest.raises(ConflictError):
                revoke_device(tx, device_id=owner_dev.device_id, clock=clock)

            # Invite & redeem a second device for the owner, then revoking device 1 succeeds.
            raw_token = "pair-secret-token"
            invite = create_pairing_invite(
                tx,
                created_by_member_id=owner.member_id,
                token_sha256=sha256_hex(raw_token),
                clock=clock,
                target_member_id=owner.member_id,
            )
            assert invite.target_member_id == owner.member_id
            redeemed_member, dev2 = redeem_pairing_invite(
                tx,
                token_sha256=sha256_hex(raw_token),
                new_device_public_key_ed25519="owner-pub-2",
                device_name="iPhone",
                device_kind="mobile",
                clock=clock,
            )
            assert redeemed_member.member_id == owner.member_id
            assert dev2.step_up_capable is False

            # Bounded list queries report honest coverage metadata.
            dev_partial = list_devices(tx, member_id=owner.member_id, limit=1)
            assert len(dev_partial.items) == 1
            assert dev_partial.has_more is True
            assert dev_partial.coverage_complete is False

            dev_full = list_devices(tx, member_id=owner.member_id, limit=2)
            assert len(dev_full.items) == 2
            assert dev_full.has_more is False
            assert dev_full.coverage_complete is True

            mem_full = list_members(tx, limit=10)
            assert len(mem_full.items) == 1
            assert mem_full.coverage_complete is True

            revoked = revoke_device(tx, device_id=owner_dev.device_id, clock=clock)
            assert revoked.revoked_at is not None

            # Out-of-order briefing acknowledgements must never regress last_visited_at.
            later_ack = "2026-12-01T11:55:00.000000Z"
            earlier_ack = "2026-12-01T11:00:00.000000Z"
            m1 = update_member_last_visited(
                tx, member_id=owner.member_id, ack_at_iso=later_ack, clock=clock
            )
            assert m1.last_visited_at == later_ack
            m2 = update_member_last_visited(
                tx, member_id=owner.member_id, ack_at_iso=earlier_ack, clock=clock
            )
            assert m2.last_visited_at == later_ack
    finally:
        registry.close_all()


def test_host_nonce_cache_overflow_preserves_live_nonces_and_single_company_discovery(
    tmp_path: pathlib.Path,
) -> None:
    """Live nonce cache fails closed when full; single-company discovery never mounts a second."""
    store = HostOperatorStore(tmp_path / "host", max_nonces=2)
    now = "2026-12-01T12:00:00.000000Z"
    exp = "2026-12-01T12:05:00.000000Z"
    store.record_host_nonce("n1", now_iso=now, expires_iso=exp)
    store.record_host_nonce("n2", now_iso=now, expires_iso=exp)
    with pytest.raises(ServiceUnavailableError):
        store.record_host_nonce("n3", now_iso=now, expires_iso=exp)
    # n1 was preserved (not evicted) so replaying it still fails 401!
    with pytest.raises(AuthenticationError):
        store.record_host_nonce("n1", now_iso=now, expires_iso=exp)

    # Single-company NodeRegistry.mount_existing() never mounts a second company on repeated calls.
    reg_multi = NodeRegistry(tmp_path / "nodes", single_company=False)
    c1, c2 = new_id("company"), new_id("company")
    reg_multi.mount_company(c1)
    reg_multi.mount_company(c2)
    reg_multi.close_all()

    reg_single = NodeRegistry(tmp_path / "nodes", single_company=True)
    try:
        first = reg_single.mount_existing()
        assert len(first) == 1
        second = reg_single.mount_existing()
        assert second == ()
        assert len(reg_single.list_mounted_ids()) == 1
    finally:
        reg_single.close_all()
