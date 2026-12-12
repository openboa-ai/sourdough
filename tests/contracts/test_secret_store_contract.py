"""Contract tests for `LocalAesGcmSecretStore` and `DirectTransport` loopback security."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest

from sourdough.adapters.secret_vault import LocalAesGcmSecretStore
from sourdough.adapters.transport_direct import DirectTransport, validate_loopback_host_header
from sourdough.foundation.errors import (
    AuthorizationError,
    InvariantViolationError,
    NotFoundError,
    ValidationError,
)
from sourdough.foundation.ids import new_id
from sourdough.foundation.ports import PushWakeSignal

if TYPE_CHECKING:
    import pathlib


def test_secret_vault_encryption_aad_binding_tamper_and_purge(tmp_path: pathlib.Path) -> None:
    """Verify AES-256-GCM custody, AAD tamper detection, idempotent delete, and company purge."""
    cid = new_id("company")
    vault = LocalAesGcmSecretStore(tmp_path)

    vault.put(cid, "ref_primary", "plaintext-value-1")
    assert vault.get(cid, "ref_primary") == "plaintext-value-1"

    # Ciphertext file must never contain plaintext on disk.
    enc_file = tmp_path / "companies" / cid / "vault.enc"
    raw_text = enc_file.read_text(encoding="utf-8")
    assert "plaintext-value-1" not in raw_text

    # Re-binding a ciphertext entry under another ref fails AAD verification.
    data = json.loads(raw_text)
    data["ref_swapped"] = dict(data["ref_primary"])
    enc_file.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(InvariantViolationError):
        vault.get(cid, "ref_swapped")

    # Corrupting ciphertext fails closed with InvariantViolationError.
    data["ref_primary"]["c"] = "AAAA" + data["ref_primary"]["c"][4:]
    enc_file.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(InvariantViolationError):
        vault.get(cid, "ref_primary")

    # Malformed vault record must fail closed rather than being silently dropped on read/write.
    corrupt_cid = new_id("company")
    vault.put(corrupt_cid, "good_ref", "good-secret")
    corrupt_enc = tmp_path / "companies" / corrupt_cid / "vault.enc"
    corrupt_map = json.loads(corrupt_enc.read_text(encoding="utf-8"))
    corrupt_map["broken_ref"] = {"n": 123, "c": None}
    corrupt_enc.write_text(json.dumps(corrupt_map), encoding="utf-8")
    with pytest.raises(InvariantViolationError):
        vault.get(corrupt_cid, "broken_ref")
    with pytest.raises(InvariantViolationError):
        vault.put(corrupt_cid, "other_ref", "should-not-rewrite-corrupt-vault")

    assert vault.delete(cid, "ref_primary") is True
    assert vault.delete(cid, "ref_primary") is False
    with pytest.raises(NotFoundError):
        vault.get(cid, "ref_primary")

    vault.put(cid, "ref_second", "plaintext-value-2")
    vault.delete_company_secrets(cid)
    with pytest.raises(NotFoundError):
        vault.get(cid, "ref_second")

    with pytest.raises(ValidationError):
        vault.put("../escape", "ref", "bad")


@pytest.mark.asyncio
async def test_direct_transport_lifecycle_and_strict_loopback_host_header() -> None:
    """Verify `DirectTransport` readiness and strict DNS-rebinding Host validation."""
    for valid in ("127.0.0.1", "127.0.0.1:4310", "localhost", "localhost:8080", "[::1]", "[::1]:9"):
        validate_loopback_host_header(valid)

    for invalid in (
        None,
        "",
        "evil.com",
        "127.0.0.1.evil.com",
        "localhost:8080@evil.com",
        "localhost:99999",
        "localhost:0",
        "localhost:notaport",
        "[::1]evil.com",
        "[::1",
        "::1",
    ):
        with pytest.raises(AuthorizationError):
            validate_loopback_host_header(invalid)

    transport = DirectTransport(bind_host="127.0.0.1", bind_port=4310)
    wake = PushWakeSignal(node_id="nod_01", urgency="normal", event_id="evt_01")
    assert not bool(transport.is_connected)
    assert await transport.emit_push_wake(wake) is False

    await transport.start()
    assert bool(transport.is_connected)
    assert await transport.emit_push_wake(wake) is True
    assert transport.emitted_wakes == [wake]

    await transport.stop()
    assert not bool(transport.is_connected)
