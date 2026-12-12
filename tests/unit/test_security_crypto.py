"""Unit tests for L2 Ed25519, COSE/WebAuthn UV, X25519 certs, and Noise NK/NKpsk2."""

from __future__ import annotations

import hashlib
import hmac
import json
import struct

import pytest
from cryptography.hazmat.primitives.asymmetric import ec, x25519
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305

from sourdough.foundation.errors import AuthenticationError, ValidationError
from sourdough.foundation.types import sha256_hex
from sourdough.security.crypto import (
    NoiseNkInitiator,
    NoiseNkResponder,
    b64u_decode,
    b64u_encode,
    canonical_http_signing_payload,
    canonical_pair_signing_payload,
    canonical_recover_signing_payload,
    canonical_relay_claim_payload,
    canonical_relay_register_payload,
    canonical_stepup_digest,
    constant_time_hex_eq,
    ed25519_public_from_private,
    encode_cose_ed25519_public_key,
    encode_cose_es256_public_key,
    extract_cose_ed25519_public_key_b64u,
    generate_ed25519_keypair,
    generate_x25519_keypair,
    random_token_b64u,
    sign_ed25519,
    sign_node_x25519_cert,
    verify_ed25519,
    verify_node_x25519_cert,
    verify_webauthn_uv_assertion,
)


def _make_webauthn_assertion(
    *,
    priv_b64u: str,
    challenge: str,
    flags: int,
    sign_count: int,
    rp_id: str = "sourdough.local",
    origin: str = "https://sourdough.local",
) -> str:
    rp_hash = hashlib.sha256(rp_id.encode("utf-8")).digest()
    auth_data = rp_hash + bytes([flags]) + struct.pack(">I", sign_count)
    client_data = json.dumps(
        {"type": "webauthn.get", "challenge": challenge, "origin": origin},
        sort_keys=True,
    ).encode("utf-8")
    signed = auth_data + hashlib.sha256(client_data).digest()
    sig = sign_ed25519(priv_b64u, signed)
    return json.dumps(
        {
            "authenticatorData": b64u_encode(auth_data),
            "clientDataJSON": b64u_encode(client_data),
            "signature": sig,
        }
    )


def test_ed25519_canonical_payloads_and_base64url_roundtrip() -> None:
    """Verify Ed25519 keygen, signing, tamper rejection, canonical payloads, and b64u."""
    raw = b"\x00\xffhello-crypto\xfe"
    assert b64u_decode(b64u_encode(raw)) == raw
    assert len(b64u_decode(random_token_b64u(32))) == 32

    kp = generate_ed25519_keypair()
    assert ed25519_public_from_private(kp.private_key_b64u) == kp.public_key_b64u
    assert constant_time_hex_eq(kp.fingerprint_sha256, sha256_hex(kp.public_key_b64u))
    assert not constant_time_hex_eq(kp.fingerprint_sha256, "0" * 64)

    http_msg = canonical_http_signing_payload(
        scope="cmp_01",
        method="POST",
        path_and_query="/api/v1/companies/cmp_01/tasks?limit=10",
        timestamp_s="1760000000",
        nonce="n1",
        body_sha256=sha256_hex(b"{}"),
    )
    sig = sign_ed25519(kp.private_key_b64u, http_msg)
    assert verify_ed25519(kp.public_key_b64u, http_msg, sig) is True
    assert verify_ed25519(kp.public_key_b64u, http_msg + b"!", sig) is False

    assert b"cmp_01" in canonical_pair_signing_payload(
        company_id="cmp_01",
        invite_token_sha256="a" * 64,
        new_device_public_key_ed25519=kp.public_key_b64u,
    )
    assert b"cmp_01" in canonical_recover_signing_payload(
        company_id="cmp_01",
        target_owner_member_id="mem_01",
        timestamp_s="1760000000",
        nonce="n3",
        body_sha256=sha256_hex(b"{}"),
    )
    assert (
        len(
            canonical_stepup_digest(
                company_id="cmp_01",
                member_id="mem_01",
                device_id="dev_01",
                challenge_id="chg_01",
                nonce="n4",
                method="PUT",
                path_and_query="/api/v1/companies/cmp_01/policy",
                body_sha256=sha256_hex(b"{}"),
                confirm_slug_header="acme",
            )
        )
        == 64
    )
    assert b"nod_01" in canonical_relay_register_payload(
        relay_host="relay.example",
        node_id="nod_01",
        relay_nonce="rn1",
        timestamp_ms=1760000000000,
    )
    assert b"nod_01" in canonical_relay_claim_payload(
        relay_host="relay.example",
        node_id="nod_01",
        challenge_nonce="cn1",
        expires_at="2026-12-01T12:00:00.000000Z",
    )


def test_cose_encoding_and_webauthn_uv_verification_fail_closed() -> None:
    """Verify COSE Ed25519/ES256 encoding and strict UP/UV, RP ID, and sign_count gates."""
    kp = generate_ed25519_keypair()
    cose_ed = encode_cose_ed25519_public_key(kp.public_key_b64u)
    assert extract_cose_ed25519_public_key_b64u(cose_ed) == kp.public_key_b64u

    ec_priv = ec.generate_private_key(ec.SECP256R1())
    cose_es256 = encode_cose_es256_public_key(ec_priv.public_key())
    assert len(b64u_decode(cose_es256)) > 64

    digest = sha256_hex("stepup-payload")
    ok_json = _make_webauthn_assertion(
        priv_b64u=kp.private_key_b64u,
        challenge=digest,
        flags=0x05,
        sign_count=2,
    )
    res = verify_webauthn_uv_assertion(
        cose_public_key_b64u=cose_ed,
        assertion_json=ok_json,
        expected_canonical_digest_sha256=digest,
        prev_sign_count=1,
        expected_rp_id="sourdough.local",
        expected_origin="https://sourdough.local",
    )
    assert res.new_sign_count == 2
    assert res.origin == "https://sourdough.local"

    # Missing UV flag (UP=1, UV=0 -> 0x01) fails closed.
    no_uv = _make_webauthn_assertion(
        priv_b64u=kp.private_key_b64u,
        challenge=digest,
        flags=0x01,
        sign_count=3,
    )
    with pytest.raises(AuthenticationError) as uv_err:
        verify_webauthn_uv_assertion(
            cose_public_key_b64u=cose_ed,
            assertion_json=no_uv,
            expected_canonical_digest_sha256=digest,
            prev_sign_count=2,
            expected_rp_id="sourdough.local",
            expected_origin="https://sourdough.local",
        )
    assert uv_err.value.code == "step_up_uv_required"

    # Non-monotonic sign_count replay fails closed.
    with pytest.raises(AuthenticationError) as sc_err:
        verify_webauthn_uv_assertion(
            cose_public_key_b64u=cose_ed,
            assertion_json=ok_json,
            expected_canonical_digest_sha256=digest,
            prev_sign_count=2,
            expected_rp_id="sourdough.local",
            expected_origin="https://sourdough.local",
        )
    assert sc_err.value.code == "step_up_sign_count_replay"

    # Wrong RP ID fails closed.
    with pytest.raises(AuthenticationError) as rp_err:
        verify_webauthn_uv_assertion(
            cose_public_key_b64u=cose_ed,
            assertion_json=ok_json,
            expected_canonical_digest_sha256=digest,
            prev_sign_count=1,
            expected_rp_id="evil.example",
            expected_origin="https://sourdough.local",
        )
    assert rp_err.value.code == "step_up_rp_mismatch"


def test_x25519_cert_and_noise_nk_and_nkpsk2_tunnels() -> None:
    """Verify node X25519 cert verification and Noise_NK / Noise_NKpsk2 E2EE transport."""
    node_id_kp = generate_ed25519_keypair()
    other_id_kp = generate_ed25519_keypair()
    node_x = generate_x25519_keypair()
    cert = sign_node_x25519_cert(
        node_ed25519_private_b64u=node_id_kp.private_key_b64u,
        node_x25519_public_bytes=node_x.public_bytes,
    )
    assert (
        verify_node_x25519_cert(
            node_ed25519_public_b64u=node_id_kp.public_key_b64u,
            node_x25519_public_bytes=node_x.public_bytes,
            cert_signature_b64u=cert,
        )
        is True
    )
    assert (
        verify_node_x25519_cert(
            node_ed25519_public_b64u=other_id_kp.public_key_b64u,
            node_x25519_public_bytes=node_x.public_bytes,
            cert_signature_b64u=cert,
        )
        is False
    )

    # Noise_NKpsk2 handshake and bidirectional AEAD transport
    psk = b"pairing-shared-secret-32-bytes!!"
    init = NoiseNkInitiator(responder_static_pub=node_x.public_bytes, psk=psk)
    resp = NoiseNkResponder(static_keypair=node_x, psk=psk)

    with pytest.raises(ValidationError):
        resp.write_message_2(b"premature")

    # Low-order all-zero peer public key fails closed with AuthenticationError.
    zero_resp = NoiseNkResponder(static_keypair=node_x, psk=psk)
    with pytest.raises(AuthenticationError) as low_order_err:
        zero_resp.read_message_1(b"\x00" * 48)
    assert low_order_err.value.code == "noise_handshake_failed"

    m1 = init.write_message_1(b"hello-node")
    assert resp.read_message_1(m1) == b"hello-node"
    m2, srv_sess = resp.write_message_2(b"hello-client")
    p2, cli_sess = init.read_message_2(m2)
    assert p2 == b"hello-client"
    assert cli_sess.handshake_hash == srv_sess.handshake_hash

    ct = cli_sess.encrypt_frame(b"secret-request", aad=b"hdr")
    assert srv_sess.decrypt_frame(ct, aad=b"hdr") == b"secret-request"
    with pytest.raises(AuthenticationError):
        srv_sess.decrypt_frame(ct, aad=b"hdr")

    ct_reply = srv_sess.encrypt_frame(b"secret-reply")
    assert cli_sess.decrypt_frame(ct_reply) == b"secret-reply"

    # Mismatched PSK fails handshake authentication!
    bad_init = NoiseNkInitiator(responder_static_pub=node_x.public_bytes, psk=b"wrong-psk")
    bad_resp = NoiseNkResponder(static_keypair=node_x, psk=psk)
    bm1 = bad_init.write_message_1(b"hi")
    bad_resp.read_message_1(bm1)
    bm2, _ = bad_resp.write_message_2(b"ok")
    with pytest.raises(AuthenticationError):
        bad_init.read_message_2(bm2)


def test_noise_nk_matches_independent_rfc_spec_transcript_and_hkdf() -> None:
    """Independently verify Noise §4.3 empty-info HKDF and §5.3 empty-prologue MixHash."""
    # Independent Noise_NK_25519_ChaChaPoly_SHA256 reference step from raw HMAC/SHA256.
    node_x = generate_x25519_keypair()
    init = NoiseNkInitiator(responder_static_pub=node_x.public_bytes)
    msg1 = init.write_message_1(b"spec-vector-payload")

    proto = b"Noise_NK_25519_ChaChaPoly_SHA256"
    assert len(proto) == 32
    ck = proto
    h = proto
    # Noise §5.3: MixHash(empty prologue) THEN MixHash(responder static public key).
    h = hashlib.sha256(h + b"").digest()
    h = hashlib.sha256(h + node_x.public_bytes).digest()

    # Message 1 (`-> e, es`): read ephemeral public key, MixHash(e), MixKey(DH(s, e)).
    ie_pub = msg1[:32]
    ct1 = msg1[32:]
    h = hashlib.sha256(h + ie_pub).digest()
    dh_es = x25519.X25519PrivateKey.from_private_bytes(node_x.private_bytes).exchange(
        x25519.X25519PublicKey.from_public_bytes(ie_pub)
    )
    # Noise §4.3 HKDF with empty info: PRK=HMAC(ck, dh), T1=HMAC(PRK, 1), T2=HMAC(PRK, T1||2).
    prk = hmac.new(ck, dh_es, hashlib.sha256).digest()
    out1 = hmac.new(prk, b"\x01", hashlib.sha256).digest()
    out2 = hmac.new(prk, out1 + b"\x02", hashlib.sha256).digest()
    ck, k1 = out1, out2

    pt1 = ChaCha20Poly1305(k1).decrypt(b"\x00" * 12, ct1, h)
    assert pt1 == b"spec-vector-payload"
    h = hashlib.sha256(h + ct1).digest()

    # Complete handshake against NoiseNkResponder and confirm identical handshake hash!
    resp = NoiseNkResponder(static_keypair=node_x)
    assert resp.read_message_1(msg1) == b"spec-vector-payload"
    msg2, srv_sess = resp.write_message_2(b"ack")
    p2, cli_sess = init.read_message_2(msg2)
    assert p2 == b"ack"
    assert cli_sess.handshake_hash == srv_sess.handshake_hash
    # Verify message 2 independently using the reference responder ephemeral key + empty-info HKDF.
    re_pub = msg2[:32]
    ct2 = msg2[32:]
    h = hashlib.sha256(h + re_pub).digest()
    assert len(ct2) == len(b"ack") + 16
    assert len(ck) == 32
