"""Unit tests for L2 Ed25519 request signing, nonce replay, WebAuthn UV step-up, and recovery."""

from __future__ import annotations

import hashlib
import json
import struct
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest

from sourdough.foundation.clock import FixedClock
from sourdough.foundation.config import RuntimeConfig
from sourdough.foundation.errors import AuthenticationError, StepUpRequiredError
from sourdough.foundation.ids import new_id
from sourdough.foundation.types import CompanyPolicy, sha256_hex
from sourdough.platform.db.runtime import CompanyDatabase
from sourdough.platform.sovereignty import insert_company_bootstrap
from sourdough.security.auth import (
    OwnerRecoveryRequest,
    SignedRequestHeaders,
    apply_owner_recovery,
    mint_step_up_challenge,
    verify_and_consume_step_up,
    verify_company_request,
)
from sourdough.security.crypto import (
    b64u_encode,
    canonical_http_signing_payload,
    canonical_recover_signing_payload,
    encode_cose_ed25519_public_key,
    generate_ed25519_keypair,
    sign_ed25519,
)

if TYPE_CHECKING:
    import pathlib


def _make_webauthn_assertion(
    *,
    stepup_priv_b64u: str,
    canonical_digest: str,
    flags: int,
    sign_count: int,
    rp_id: str = "sourdough.local",
    origin: str = "https://sourdough.local",
) -> str:
    rp_hash = hashlib.sha256(rp_id.encode("utf-8")).digest()
    auth_data = rp_hash + bytes([flags]) + struct.pack(">I", sign_count)
    client_data = json.dumps(
        {
            "type": "webauthn.get",
            "challenge": canonical_digest,
            "origin": origin,
        },
        sort_keys=True,
    ).encode("utf-8")
    signed_payload = auth_data + hashlib.sha256(client_data).digest()
    sig_b64u = sign_ed25519(stepup_priv_b64u, signed_payload)
    return json.dumps(
        {
            "authenticatorData": b64u_encode(auth_data),
            "clientDataJSON": b64u_encode(client_data),
            "signature": sig_b64u,
        },
    )


def test_ed25519_auth_replay_webauthn_uv_stepup_and_owner_recovery(tmp_path: pathlib.Path) -> None:
    """Verify Ed25519 request signing, nonce replay block, WebAuthn UV + sign_count, recovery."""
    cid = new_id("company")
    clock = FixedClock(datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC))
    db = CompanyDatabase(tmp_path / "companies" / cid)
    owner_kp = generate_ed25519_keypair()
    stepup_kp = generate_ed25519_keypair()
    recovery_kp = generate_ed25519_keypair()
    node_kp = generate_ed25519_keypair()
    cose_pub = encode_cose_ed25519_public_key(stepup_kp.public_key_b64u)
    ts_s = str(int(clock.now_utc().timestamp()))

    try:
        with db.write_tx() as tx:
            _, owner, _ = insert_company_bootstrap(
                tx,
                company_id=cid,
                slug="acme",
                name="Acme",
                policy=CompanyPolicy(),
                node_public_key_ed25519=node_kp.public_key_b64u,
                owner_recovery_key_sha256=sha256_hex(recovery_kp.public_key_b64u),
                owner_display_name="Founder",
                owner_device_name="Passkey",
                owner_device_kind="browser",
                owner_public_key_ed25519=owner_kp.public_key_b64u,
                relay_url=None,
                clock=clock,
                step_up_credential_kind="webauthn_uv",
                step_up_credential_id="cred_1",
                step_up_public_key_cose=cose_pub,
            )

            body = b'{"daily_budget_micros":1000000}'
            path = f"/api/v1/companies/{cid}/policy"
            payload = canonical_http_signing_payload(
                scope=cid,
                method="PUT",
                path_and_query=path,
                timestamp_s=ts_s,
                nonce="nonce-1",
                body_sha256=sha256_hex(body),
            )
            headers = SignedRequestHeaders(
                key_fingerprint=owner_kp.fingerprint_sha256,
                timestamp_s=ts_s,
                nonce="nonce-1",
                signature_b64u=sign_ed25519(owner_kp.private_key_b64u, payload),
            )
            caller = verify_company_request(
                tx,
                company_id=cid,
                headers=headers,
                method="PUT",
                path_and_query=path,
                body=body,
                clock=clock,
            )
            assert caller.member.member_id == owner.member_id

            # Exact nonce replay fails 401!
            with pytest.raises(AuthenticationError) as replay_err:
                verify_company_request(
                    tx,
                    company_id=cid,
                    headers=headers,
                    method="PUT",
                    path_and_query=path,
                    body=body,
                    clock=clock,
                )
            assert replay_err.value.code == "auth_nonce_replayed"

            # Mint step-up challenge; missing UV flag (UP=1, UV=0) MUST fail closed!
            chg_bad = mint_step_up_challenge(
                tx,
                caller=caller,
                method="PUT",
                path_and_query=path,
                body_sha256=sha256_hex(body),
                confirm_slug_header="",
                clock=clock,
            )
            bad_assertion = _make_webauthn_assertion(
                stepup_priv_b64u=stepup_kp.private_key_b64u,
                canonical_digest=chg_bad.canonical_digest_sha256,
                flags=0x01,  # UP=1, UV=0 -> MUST REJECT!
                sign_count=1,
            )
            with pytest.raises(StepUpRequiredError):
                verify_and_consume_step_up(
                    tx,
                    caller=caller,
                    headers=SignedRequestHeaders(
                        owner_kp.fingerprint_sha256,
                        ts_s,
                        "n2",
                        "sig",
                        step_up_challenge_id=chg_bad.challenge_id,
                        step_up_assertion=bad_assertion,
                    ),
                    method="PUT",
                    path_and_query=path,
                    body=body,
                    config=RuntimeConfig(env="development"),
                    is_loopback_client=True,
                    clock=clock,
                    expected_rp_id="sourdough.local",
                    expected_origin="https://sourdough.local",
                )

            # Missing RP/origin bindings MUST fail closed BEFORE consuming the challenge!
            chg_ok = mint_step_up_challenge(
                tx,
                caller=caller,
                method="PUT",
                path_and_query=path,
                body_sha256=sha256_hex(body),
                confirm_slug_header="",
                clock=clock,
            )
            good_assertion = _make_webauthn_assertion(
                stepup_priv_b64u=stepup_kp.private_key_b64u,
                canonical_digest=chg_ok.canonical_digest_sha256,
                flags=0x05,  # UP=1 & UV=1
                sign_count=1,
            )
            with pytest.raises(StepUpRequiredError, match="RP ID and origin bindings"):
                verify_and_consume_step_up(
                    tx,
                    caller=caller,
                    headers=SignedRequestHeaders(
                        owner_kp.fingerprint_sha256,
                        ts_s,
                        "n3_missing_rp",
                        "sig",
                        step_up_challenge_id=chg_ok.challenge_id,
                        step_up_assertion=good_assertion,
                    ),
                    method="PUT",
                    path_and_query=path,
                    body=body,
                    config=RuntimeConfig(env="development"),
                    is_loopback_client=True,
                    clock=clock,
                )

            # Valid UP=1 & UV=1 with trusted RP+origin bindings succeeds on unconsumed chg_ok!
            verified = verify_and_consume_step_up(
                tx,
                caller=caller,
                headers=SignedRequestHeaders(
                    owner_kp.fingerprint_sha256,
                    ts_s,
                    "n3",
                    "sig",
                    step_up_challenge_id=chg_ok.challenge_id,
                    step_up_assertion=good_assertion,
                ),
                method="PUT",
                path_and_query=path,
                body=body,
                config=RuntimeConfig(env="development"),
                is_loopback_client=True,
                clock=clock,
                expected_rp_id="sourdough.local",
                expected_origin="https://sourdough.local",
            )
            assert verified.step_up_verified is True

            # Offline Owner Recovery enrolls a replacement device and revokes old device!
            new_kp = generate_ed25519_keypair()
            rec_body = b'{"recover":true}'
            rec_sig_payload = canonical_recover_signing_payload(
                company_id=cid,
                target_owner_member_id=owner.member_id,
                timestamp_s=ts_s,
                nonce="rec-nonce-1",
                body_sha256=sha256_hex(rec_body),
            )
            recovered = apply_owner_recovery(
                tx,
                company_id=cid,
                request=OwnerRecoveryRequest(
                    recovery_public_key_ed25519=recovery_kp.public_key_b64u,
                    target_owner_member_id=owner.member_id,
                    new_device_public_key_ed25519=new_kp.public_key_b64u,
                    device_name="Recovered Laptop",
                    device_kind="cli",
                    revoke_all_other_devices=True,
                ),
                raw_body=rec_body,
                timestamp_s=ts_s,
                nonce="rec-nonce-1",
                signature_b64u=sign_ed25519(recovery_kp.private_key_b64u, rec_sig_payload),
                trace_id="trc_rec",
                clock=clock,
            )
            assert recovered.public_key_ed25519 == new_kp.public_key_b64u
    finally:
        db.close()
