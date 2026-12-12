"""Unit tests for L6 CLI client: encrypted step-up key storage and production enrollment guards."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import httpx
import pytest

from sourdough.composition.cli_client import (
    CliIdentity,
    SignedApiClient,
    decrypt_step_up_key_envelope,
    encrypt_step_up_key_envelope,
    ensure_encrypted_step_up_key,
    is_loopback_url,
    load_or_create_cli_identity,
    resolve_step_up_enrollment,
)
from sourdough.security.crypto import generate_ed25519_keypair, verify_ed25519

if TYPE_CHECKING:
    from pathlib import Path


def test_encrypted_step_up_key_at_rest_never_stores_plaintext_and_requires_passphrase(
    tmp_path: Path,
) -> None:
    """Verify Scrypt+AES-256-GCM envelope encrypts step-up key and rejects wrong passphrases."""
    kp = generate_ed25519_keypair()
    env = encrypt_step_up_key_envelope(
        private_key_b64u=kp.private_key_b64u,
        public_key_b64u=kp.public_key_b64u,
        passphrase="correct-horse-battery-staple",
    )
    serialized = json.dumps(env)
    assert kp.private_key_b64u not in serialized
    assert decrypt_step_up_key_envelope(env, "correct-horse-battery-staple") == kp.private_key_b64u
    with pytest.raises(ValueError, match="invalid passphrase"):
        decrypt_step_up_key_envelope(env, "wrong-passphrase")

    enc_path, pub = ensure_encrypted_step_up_key(
        tmp_path, passphrase_provider=lambda _confirm: "my-local-secret"
    )
    assert enc_path.name == "stepup.key.enc"
    assert not (tmp_path / "stepup.key").exists()
    raw_disk = enc_path.read_text(encoding="utf-8")
    loaded_id = load_or_create_cli_identity(tmp_path)
    assert loaded_id.step_up_private_key_b64u is None
    assert loaded_id.step_up_public_key_b64u == pub
    assert loaded_id.step_up_key_path == enc_path
    decrypted = decrypt_step_up_key_envelope(json.loads(raw_disk), "my-local-secret")
    assert decrypted not in raw_disk


def test_resolve_step_up_enrollment_enforces_webauthn_on_non_loopback_nodes(
    tmp_path: Path,
) -> None:
    """Verify non-loopback nodes reject local_dev_key and accept explicit webauthn_uv."""
    assert is_loopback_url("http://127.0.0.1:4310") is True
    assert is_loopback_url("https://node.example.com") is False

    # Loopback auto -> encrypted local_dev_key
    local_fields = resolve_step_up_enrollment(
        base_url="http://127.0.0.1:4310",
        data_dir=tmp_path,
        requested_kind="auto",
        credential_id=None,
        public_key_cose=None,
        require_owner_credential=True,
        passphrase_provider=lambda _confirm: "dev-pass",
    )
    assert local_fields["step_up_credential_kind"] == "local_dev_key"
    assert isinstance(local_fields["step_up_public_key_cose"], str)

    # Non-loopback owner creation without WebAuthn fails closed instead of enrolling local_dev_key!
    with pytest.raises(SystemExit, match="webauthn_uv"):
        resolve_step_up_enrollment(
            base_url="https://prod.example.com",
            data_dir=tmp_path,
            requested_kind="auto",
            credential_id=None,
            public_key_cose=None,
            require_owner_credential=True,
        )

    # Non-loopback with explicit WebAuthn credential enrolls webauthn_uv cleanly!
    prod_fields = resolve_step_up_enrollment(
        base_url="https://prod.example.com",
        data_dir=tmp_path,
        requested_kind="webauthn_uv",
        credential_id="cred_fido2_01",
        public_key_cose="cose_pub_b64u_example",
        require_owner_credential=True,
    )
    assert prod_fields == {
        "step_up_credential_kind": "webauthn_uv",
        "step_up_credential_id": "cred_fido2_01",
        "step_up_public_key_cose": "cose_pub_b64u_example",
    }

    # Non-loopback regular pairing defaults to step_up_capable=0 ("none")!
    pair_fields = resolve_step_up_enrollment(
        base_url="https://prod.example.com",
        data_dir=tmp_path,
        requested_kind="auto",
        credential_id=None,
        public_key_cose=None,
        require_owner_credential=False,
    )
    assert pair_fields == {"step_up_credential_kind": "none"}


def test_signed_api_client_unlocks_encrypted_stepup_per_request_and_supports_webauthn_provider(
    tmp_path: Path,
) -> None:
    """Verify SignedApiClient unlocks encrypted key only on step-up and delegates on remote."""
    ensure_encrypted_step_up_key(tmp_path, passphrase_provider=lambda _c: "unlock-pw")
    ident = load_or_create_cli_identity(tmp_path)
    assert ident.step_up_private_key_b64u is None
    assert ident.step_up_public_key_b64u is not None

    seen_assertions: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/auth/challenge"):
            return httpx.Response(
                200,
                json={
                    "challenge_id": "chg_1",
                    "canonical_digest_sha256": "d" * 64,
                },
            )
        seen_assertions.append(request.headers.get("X-Sourdough-Step-Up-Assertion", ""))
        return httpx.Response(200, json={"ok": True})

    # Loopback client unlocks encrypted step-up key via passphrase callback and signs digest!
    client = SignedApiClient(
        base_url="http://127.0.0.1:4310",
        identity=ident,
        transport=httpx.MockTransport(_handler),
        passphrase_provider=lambda _c: "unlock-pw",
    )
    code, body = client.request_json(
        "POST",
        "/api/v1/companies/cmp_1/resume",
        scope="cmp_1",
        json_body={"reason": "go"},
        step_up_company_id="cmp_1",
    )
    assert code == 200
    assert body["ok"] is True
    assert len(seen_assertions) == 1
    assert verify_ed25519(
        ident.step_up_public_key_b64u, ("d" * 64).encode("ascii"), seen_assertions[0]
    )
    client.close()

    # Remote client uses delegated WebAuthn assertion provider (never touches local_dev_key)!
    remote_client = SignedApiClient(
        base_url="https://prod.example.com",
        identity=CliIdentity(ident.private_key_b64u, ident.public_key_b64u),
        transport=httpx.MockTransport(_handler),
        step_up_assertion_provider=lambda chg: f"webauthn:{chg['challenge_id']}",
    )
    code2, body2 = remote_client.request_json(
        "POST",
        "/api/v1/companies/cmp_1/resume",
        scope="cmp_1",
        json_body={"reason": "go"},
        step_up_company_id="cmp_1",
    )
    assert code2 == 200
    assert body2["ok"] is True
    assert seen_assertions[-1] == "webauthn:chg_1"
    remote_client.close()
