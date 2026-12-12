"""Ed25519 signing, WebAuthn UV COSE verification, and Noise_NK/NKpsk2 E2EE transport crypto."""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import struct
from dataclasses import dataclass
from typing import Literal

import cbor2
from cryptography.exceptions import InvalidSignature, InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, x25519
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from pydantic import BaseModel, ConfigDict, Field
from pydantic import ValidationError as PydanticValidationError

from sourdough.foundation.errors import AuthenticationError, BadRequestError, ValidationError
from sourdough.foundation.types import sha256_hex

_WEBAUTHN_FLAG_UP = 0x01
_WEBAUTHN_FLAG_UV = 0x04
_MIN_AUTH_DATA_LEN = 37
_NOISE_NK_PROTO = b"Noise_NK_25519_ChaChaPoly_SHA256"
_NOISE_NKPSK2_PROTO = b"Noise_NKpsk2_25519_ChaChaPoly_SHA256"


def b64u_encode(raw: bytes) -> str:
    """Encode bytes as unpadded URL-safe Base64 ASCII."""
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def b64u_decode(encoded: str) -> bytes:
    """Decode padded or unpadded URL-safe Base64 ASCII."""
    stripped = encoded.strip()
    pad = "=" * ((4 - (len(stripped) % 4)) % 4)
    try:
        return base64.urlsafe_b64decode(stripped + pad)
    except Exception as exc:
        raise BadRequestError("invalid_base64url", "Malformed base64url payload.") from exc


def _reject_control_chars(value: str, field_name: str) -> str:
    for ch in value:
        if ord(ch) < 0x20 or ord(ch) == 0x7F:
            raise BadRequestError(
                "invalid_signing_field",
                f"Control character rejected in signed field '{field_name}'.",
            )
    return value


@dataclass(frozen=True, slots=True)
class Ed25519Keypair:
    """Raw 32-byte Ed25519 keypair encoded in unpadded Base64URL."""

    private_key_b64u: str
    public_key_b64u: str

    @property
    def fingerprint_sha256(self) -> str:
        """Return canonical lowercase hex `sha256(public_key_b64u)`."""
        return sha256_hex(self.public_key_b64u)


def generate_ed25519_keypair() -> Ed25519Keypair:
    """Generate a fresh Ed25519 keypair."""
    priv = ed25519.Ed25519PrivateKey.generate()
    priv_raw = priv.private_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PrivateFormat.Raw,
        encryption_algorithm=serialization.NoEncryption(),
    )
    pub_raw = priv.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    return Ed25519Keypair(
        private_key_b64u=b64u_encode(priv_raw),
        public_key_b64u=b64u_encode(pub_raw),
    )


def ed25519_public_from_private(private_key_b64u: str) -> str:
    """Derive canonical Base64URL public key from raw 32-byte private key."""
    priv = ed25519.Ed25519PrivateKey.from_private_bytes(b64u_decode(private_key_b64u))
    pub_raw = priv.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    return b64u_encode(pub_raw)


def sign_ed25519(private_key_b64u: str, message: bytes) -> str:
    """Sign `message` with raw Ed25519 private key and return Base64URL signature."""
    priv = ed25519.Ed25519PrivateKey.from_private_bytes(b64u_decode(private_key_b64u))
    return b64u_encode(priv.sign(message))


def verify_ed25519(public_key_b64u: str, message: bytes, signature_b64u: str) -> bool:
    """Verify Base64URL Ed25519 signature over `message` in constant time."""
    try:
        pub = ed25519.Ed25519PublicKey.from_public_bytes(b64u_decode(public_key_b64u))
        pub.verify(b64u_decode(signature_b64u), message)
    except ValueError, BadRequestError, InvalidSignature:
        return False
    return True


def constant_time_hex_eq(left: str, right: str) -> bool:
    """Compare two hex digests in constant time."""
    return hmac.compare_digest(left.encode("ascii"), right.encode("ascii"))


# ---------------------------------------------------------------------------
# Canonical Domain-Separated Signing Framers (identity-and-secrets.md §1-§2)
# ---------------------------------------------------------------------------


def canonical_http_signing_payload(
    *,
    scope: str,
    method: str,
    path_and_query: str,
    timestamp_s: str,
    nonce: str,
    body_sha256: str,
) -> bytes:
    """Build canonical `sourdough-http-v1` signing frame rejecting control characters."""
    parts = (
        "sourdough-http-v1",
        _reject_control_chars(scope, "scope"),
        _reject_control_chars(method.upper(), "method"),
        _reject_control_chars(path_and_query, "path_and_query"),
        _reject_control_chars(timestamp_s, "timestamp"),
        _reject_control_chars(nonce, "nonce"),
        _reject_control_chars(body_sha256.lower(), "body_sha256"),
    )
    return "\n".join(parts).encode("utf-8")


def canonical_pair_signing_payload(
    *,
    company_id: str,
    invite_token_sha256: str,
    new_device_public_key_ed25519: str,
    noise_handshake_hash: str = "",
) -> bytes:
    """Build canonical `sourdough-pair-v1` Proof-of-Possession signing payload."""
    parts = (
        "sourdough-pair-v1",
        _reject_control_chars(company_id, "company_id"),
        _reject_control_chars(invite_token_sha256.lower(), "invite_token_sha256"),
        _reject_control_chars(new_device_public_key_ed25519, "new_device_public_key_ed25519"),
        _reject_control_chars(noise_handshake_hash.lower(), "noise_handshake_hash"),
    )
    return "\n".join(parts).encode("utf-8")


def canonical_recover_signing_payload(
    *,
    company_id: str,
    target_owner_member_id: str,
    timestamp_s: str,
    nonce: str,
    body_sha256: str,
) -> bytes:
    """Build canonical `sourdough-recover-v1` offline Owner Recovery signing payload."""
    parts = (
        "sourdough-recover-v1",
        _reject_control_chars(company_id, "company_id"),
        _reject_control_chars(target_owner_member_id, "target_owner_member_id"),
        _reject_control_chars(timestamp_s, "timestamp"),
        _reject_control_chars(nonce, "nonce"),
        _reject_control_chars(body_sha256.lower(), "body_sha256"),
    )
    return "\n".join(parts).encode("utf-8")


def canonical_stepup_digest(
    *,
    company_id: str,
    member_id: str,
    device_id: str,
    challenge_id: str,
    nonce: str,
    method: str,
    path_and_query: str,
    body_sha256: str,
    confirm_slug_header: str = "",
) -> str:
    """Compute canonical `sourdough-stepup-v1` SHA-256 hex digest bound to exact mutation."""
    parts = (
        "sourdough-stepup-v1",
        _reject_control_chars(company_id, "company_id"),
        _reject_control_chars(member_id, "member_id"),
        _reject_control_chars(device_id, "device_id"),
        _reject_control_chars(challenge_id, "challenge_id"),
        _reject_control_chars(nonce, "nonce"),
        _reject_control_chars(method.upper(), "method"),
        _reject_control_chars(path_and_query, "path_and_query"),
        _reject_control_chars(body_sha256.lower(), "body_sha256"),
        _reject_control_chars(confirm_slug_header, "confirm_slug_header"),
    )
    return sha256_hex("\n".join(parts).encode("utf-8"))


def canonical_relay_register_payload(
    *,
    relay_host: str,
    node_id: str,
    relay_nonce: str,
    timestamp_ms: int,
) -> bytes:
    """Build canonical `sourdough-relay-register-v1` node registration payload."""
    parts = (
        "sourdough-relay-register-v1",
        _reject_control_chars(relay_host, "relay_host"),
        _reject_control_chars(node_id, "node_id"),
        _reject_control_chars(relay_nonce, "relay_nonce"),
        str(timestamp_ms),
    )
    return "\n".join(parts).encode("utf-8")


def canonical_relay_claim_payload(
    *,
    relay_host: str,
    node_id: str,
    challenge_nonce: str,
    expires_at: str,
) -> bytes:
    """Build canonical `sourdough-relay-claim-v1` anti-squatting PoP payload."""
    parts = (
        "sourdough-relay-claim-v1",
        _reject_control_chars(relay_host, "relay_host"),
        _reject_control_chars(node_id, "node_id"),
        _reject_control_chars(challenge_nonce, "challenge_nonce"),
        _reject_control_chars(expires_at, "expires_at"),
    )
    return "\n".join(parts).encode("utf-8")


# ---------------------------------------------------------------------------
# WebAuthn / FIDO2 UV COSE Step-Up Verification (Ed25519 + ES256 P-256)
# ---------------------------------------------------------------------------


def encode_cose_ed25519_public_key(public_key_b64u: str) -> str:
    """Encode a raw Ed25519 public key into canonical CBOR COSE_Key Base64URL."""
    cose_map: dict[int, int | bytes] = {
        1: 1,  # kty: OKP
        3: -8,  # alg: EdDSA
        -1: 6,  # crv: Ed25519
        -2: b64u_decode(public_key_b64u),
    }
    return b64u_encode(cbor2.dumps(cose_map))


def encode_cose_es256_public_key(public_key: ec.EllipticCurvePublicKey) -> str:
    """Encode a P-256 EC public key into canonical CBOR COSE_Key Base64URL."""
    nums = public_key.public_numbers()
    cose_map: dict[int, int | bytes] = {
        1: 2,  # kty: EC2
        3: -7,  # alg: ES256
        -1: 1,  # crv: P-256
        -2: nums.x.to_bytes(32, "big"),
        -3: nums.y.to_bytes(32, "big"),
    }
    return b64u_encode(cbor2.dumps(cose_map))


def extract_cose_ed25519_public_key_b64u(cose_b64u: str) -> str | None:
    """Return Base64URL raw Ed25519 public key if `cose_b64u` encodes an OKP/Ed25519 COSE key."""
    try:
        cose = cbor2.loads(b64u_decode(cose_b64u))
    except ValueError, cbor2.CBORDecodeError:
        return None
    if not isinstance(cose, dict):
        return None
    if cose.get(1) == 1 and cose.get(-1) == 6:
        raw_x = cose.get(-2)
        if isinstance(raw_x, bytes) and len(raw_x) == 32:
            return b64u_encode(raw_x)
    return None


class WebAuthnAssertionInput(BaseModel):
    """Typed boundary model for an incoming WebAuthn assertion payload."""

    model_config = ConfigDict(extra="ignore", frozen=True, populate_by_name=True)

    authenticator_data: str = Field(alias="authenticatorData", min_length=1)
    client_data_json: str = Field(alias="clientDataJSON", min_length=1)
    signature: str = Field(min_length=1)


class WebAuthnClientData(BaseModel):
    """Typed boundary model for decoded WebAuthn `clientDataJSON`."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    type: Literal["webauthn.get"]
    challenge: str = Field(min_length=1)
    origin: str = Field(min_length=1)


def parse_webauthn_assertion(assertion_json: str) -> WebAuthnAssertionInput:
    """Parse untrusted WebAuthn assertion JSON at the boundary into a typed model."""
    try:
        return WebAuthnAssertionInput.model_validate_json(assertion_json)
    except PydanticValidationError as exc:
        raise AuthenticationError(
            "step_up_invalid", "Malformed or incomplete WebAuthn step-up assertion."
        ) from exc


def parse_webauthn_client_data(client_data_raw: bytes) -> WebAuthnClientData:
    """Parse raw `clientDataJSON` bytes into a typed model while keeping original bytes intact."""
    try:
        return WebAuthnClientData.model_validate_json(client_data_raw)
    except PydanticValidationError as exc:
        raise AuthenticationError("step_up_invalid", "Invalid WebAuthn clientDataJSON.") from exc


@dataclass(frozen=True, slots=True)
class WebAuthnVerificationResult:
    """Verified WebAuthn assertion metadata including updated monotonic sign count."""

    new_sign_count: int
    rp_id_hash_hex: str
    origin: str


def verify_webauthn_uv_assertion(
    *,
    cose_public_key_b64u: str,
    assertion_json: str | WebAuthnAssertionInput,
    expected_canonical_digest_sha256: str,
    prev_sign_count: int,
    expected_rp_id: str | None = None,
    expected_rp_ids: frozenset[str] | None = None,
    expected_origin: str | None = None,
    expected_origins: frozenset[str] | None = None,
) -> WebAuthnVerificationResult:
    """Verify WebAuthn assertion enforcing UP=1, UV=1, challenge binding, COSE sig, sign_count."""
    parsed = (
        assertion_json
        if isinstance(assertion_json, WebAuthnAssertionInput)
        else parse_webauthn_assertion(assertion_json)
    )
    auth_data = b64u_decode(parsed.authenticator_data)
    client_data_raw = b64u_decode(parsed.client_data_json)
    signature = b64u_decode(parsed.signature)

    if len(auth_data) < _MIN_AUTH_DATA_LEN:
        raise AuthenticationError("step_up_invalid", "WebAuthn authenticatorData too short.")
    rp_id_hash = auth_data[:32]
    flags = auth_data[32]
    sign_count = int(struct.unpack(">I", auth_data[33:37])[0])

    if (flags & _WEBAUTHN_FLAG_UP) == 0 or (flags & _WEBAUTHN_FLAG_UV) == 0:
        raise AuthenticationError(
            "step_up_uv_required",
            "WebAuthn assertion requires both User Presence (UP=1) and User Verification (UV=1).",
        )
    allowed_rp_ids: set[str] = set()
    if expected_rp_id is not None:
        allowed_rp_ids.add(expected_rp_id)
    if expected_rp_ids is not None:
        allowed_rp_ids.update(expected_rp_ids)
    if allowed_rp_ids and not any(
        hmac.compare_digest(rp_id_hash, hashlib.sha256(rp.encode("utf-8")).digest())
        for rp in allowed_rp_ids
    ):
        raise AuthenticationError("step_up_rp_mismatch", "WebAuthn rpIdHash mismatch.")
    if (prev_sign_count > 0 or sign_count > 0) and sign_count <= prev_sign_count:
        raise AuthenticationError(
            "step_up_sign_count_replay",
            "WebAuthn authenticator sign_count did not advance monotonically.",
        )

    client_data = parse_webauthn_client_data(client_data_raw)
    origin = _verify_client_data(
        client_data,
        expected_canonical_digest_sha256=expected_canonical_digest_sha256,
        expected_origin=expected_origin,
        expected_origins=expected_origins,
    )
    signed_data = auth_data + hashlib.sha256(client_data_raw).digest()
    _verify_cose_signature(cose_public_key_b64u, signed_data, signature)
    return WebAuthnVerificationResult(
        new_sign_count=sign_count,
        rp_id_hash_hex=rp_id_hash.hex(),
        origin=origin,
    )


def _verify_client_data(
    client_data: WebAuthnClientData,
    *,
    expected_canonical_digest_sha256: str,
    expected_origin: str | None,
    expected_origins: frozenset[str] | None = None,
) -> str:
    expected_b64u = b64u_encode(expected_canonical_digest_sha256.encode("ascii"))
    if client_data.challenge not in {expected_canonical_digest_sha256, expected_b64u}:
        raise AuthenticationError("step_up_challenge_mismatch", "WebAuthn challenge mismatch.")
    allowed_origins: set[str] = set()
    if expected_origin is not None:
        allowed_origins.add(expected_origin.rstrip("/"))
    if expected_origins is not None:
        allowed_origins.update(o.rstrip("/") for o in expected_origins)
    if allowed_origins and client_data.origin.rstrip("/") not in allowed_origins:
        raise AuthenticationError("step_up_origin_mismatch", "WebAuthn origin mismatch.")
    return client_data.origin


def _verify_cose_signature(cose_b64u: str, signed_data: bytes, signature: bytes) -> None:
    try:
        cose = cbor2.loads(b64u_decode(cose_b64u))
    except (ValueError, cbor2.CBORDecodeError) as exc:
        raise AuthenticationError("step_up_invalid", "Corrupt COSE public key.") from exc
    if not isinstance(cose, dict):
        raise AuthenticationError("step_up_invalid", "COSE public key must decode to a map.")
    kty = cose.get(1)
    if kty == 1 and cose.get(-1) == 6:
        raw_x = cose.get(-2)
        if not isinstance(raw_x, bytes) or len(raw_x) != 32:
            raise AuthenticationError("step_up_invalid", "Invalid COSE Ed25519 key material.")
        try:
            ed25519.Ed25519PublicKey.from_public_bytes(raw_x).verify(signature, signed_data)
        except InvalidSignature as exc:
            raise AuthenticationError(
                "step_up_bad_signature", "COSE Ed25519 signature invalid."
            ) from exc
        return
    if kty == 2 and cose.get(-1) == 1:
        raw_x = cose.get(-2)
        raw_y = cose.get(-3)
        if (
            not isinstance(raw_x, bytes)
            or not isinstance(raw_y, bytes)
            or len(raw_x) != 32
            or len(raw_y) != 32
        ):
            raise AuthenticationError("step_up_invalid", "Invalid COSE ES256 key material.")
        nums = ec.EllipticCurvePublicNumbers(
            int.from_bytes(raw_x, "big"),
            int.from_bytes(raw_y, "big"),
            ec.SECP256R1(),
        )
        pub = nums.public_key()
        der_sig = (
            encode_dss_signature(
                int.from_bytes(signature[:32], "big"),
                int.from_bytes(signature[32:], "big"),
            )
            if len(signature) == 64
            else signature
        )
        try:
            pub.verify(der_sig, signed_data, ec.ECDSA(hashes.SHA256()))
        except InvalidSignature as exc:
            raise AuthenticationError(
                "step_up_bad_signature", "COSE ES256 signature invalid."
            ) from exc
        return
    raise AuthenticationError("step_up_unsupported_alg", "Unsupported COSE key algorithm.")


# ---------------------------------------------------------------------------
# Noise_NK & Noise_NKpsk2 E2EE Tunnel (X25519 + ChaCha20Poly1305 + Ed25519 Pin)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class X25519Keypair:
    """Raw 32-byte X25519 transport keypair."""

    private_bytes: bytes
    public_bytes: bytes

    @property
    def public_b64u(self) -> str:
        """Encode static public key as unpadded Base64URL."""
        return b64u_encode(self.public_bytes)


def generate_x25519_keypair() -> X25519Keypair:
    """Generate a fresh X25519 keypair for Noise_NK transport."""
    priv = x25519.X25519PrivateKey.generate()
    return X25519Keypair(
        private_bytes=priv.private_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PrivateFormat.Raw,
            encryption_algorithm=serialization.NoEncryption(),
        ),
        public_bytes=priv.public_key().public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        ),
    )


def sign_node_x25519_cert(
    *,
    node_ed25519_private_b64u: str,
    node_x25519_public_bytes: bytes,
) -> str:
    """Sign node's X25519 static transport public key with `node.key` Ed25519 identity."""
    msg = b"sourdough-noise-cert-v1\n" + node_x25519_public_bytes
    return sign_ed25519(node_ed25519_private_b64u, msg)


def verify_node_x25519_cert(
    *,
    node_ed25519_public_b64u: str,
    node_x25519_public_bytes: bytes,
    cert_signature_b64u: str,
) -> bool:
    """Verify node's X25519 transport key certificate against pinned `node_public_key_ed25519`."""
    msg = b"sourdough-noise-cert-v1\n" + node_x25519_public_bytes
    return verify_ed25519(node_ed25519_public_b64u, msg, cert_signature_b64u)


def _hkdf2(ck: bytes, ikm: bytes) -> tuple[bytes, bytes]:
    out = HKDF(algorithm=hashes.SHA256(), length=64, salt=ck, info=b"").derive(ikm)
    return out[:32], out[32:64]


def _hkdf3(ck: bytes, ikm: bytes) -> tuple[bytes, bytes, bytes]:
    out = HKDF(algorithm=hashes.SHA256(), length=96, salt=ck, info=b"").derive(ikm)
    return out[:32], out[32:64], out[64:96]


def _noise_nonce(counter: int) -> bytes:
    if counter < 0 or counter >= (1 << 64):
        raise ValidationError("noise_nonce_overflow", "Noise session nonce exhausted.")
    return b"\x00\x00\x00\x00" + struct.pack("<Q", counter)


def _x25519_dh(private_bytes: bytes, peer_public_bytes: bytes) -> bytes:
    try:
        priv = x25519.X25519PrivateKey.from_private_bytes(private_bytes)
        pub = x25519.X25519PublicKey.from_public_bytes(peer_public_bytes)
        return priv.exchange(pub)
    except ValueError as exc:
        raise AuthenticationError(
            "noise_handshake_failed",
            "Invalid or low-order X25519 peer public key.",
        ) from exc


class NoiseTransportSession:
    """Established Noise_NK / Noise_NKpsk2 bidirectional AEAD tunnel with monotonic nonces."""

    def __init__(
        self,
        *,
        send_key: bytes,
        recv_key: bytes,
        handshake_hash: bytes,
    ) -> None:
        """Initialize transport cipher pair and immutable channel-binding handshake hash."""
        self._send_cipher = ChaCha20Poly1305(send_key)
        self._recv_cipher = ChaCha20Poly1305(recv_key)
        self._send_nonce = 0
        self._recv_nonce = 0
        self.handshake_hash = handshake_hash

    @property
    def handshake_hash_hex(self) -> str:
        """Return 64-char hex Noise handshake hash `h` for channel binding."""
        return self.handshake_hash.hex()

    def encrypt_frame(self, plaintext: bytes, *, aad: bytes = b"") -> bytes:
        """Encrypt one frame using the next strictly monotonic 64-bit nonce."""
        nonce = _noise_nonce(self._send_nonce)
        self._send_nonce += 1
        return self._send_cipher.encrypt(nonce, plaintext, aad)

    def decrypt_frame(self, ciphertext: bytes, *, aad: bytes = b"") -> bytes:
        """Decrypt one frame enforcing strict monotonic nonce progression (replay-proof)."""
        nonce = _noise_nonce(self._recv_nonce)
        try:
            plaintext = self._recv_cipher.decrypt(nonce, ciphertext, aad)
        except InvalidTag as exc:
            raise AuthenticationError(
                "noise_decrypt_failed",
                "E2EE Noise transport frame failed authentication.",
            ) from exc
        self._recv_nonce += 1
        return plaintext


class _NoiseSymmetricState:
    __slots__ = ("ck", "h", "key", "nonce")

    def __init__(self, protocol_name: bytes, responder_static_pub: bytes) -> None:
        h = (
            protocol_name.ljust(32, b"\x00")
            if len(protocol_name) <= 32
            else hashlib.sha256(protocol_name).digest()
        )
        self.h = h
        self.ck = h
        self.key: bytes | None = None
        self.nonce = 0
        # Noise §5.3: MixHash(prologue) before pre-message `<- s` for Noise_NK / Noise_NKpsk2.
        self.mix_hash(b"")
        self.mix_hash(responder_static_pub)

    def mix_hash(self, data: bytes) -> None:
        self.h = hashlib.sha256(self.h + data).digest()

    def mix_key(self, ikm: bytes) -> None:
        self.ck, self.key = _hkdf2(self.ck, ikm)
        self.nonce = 0

    def mix_key_and_hash(self, ikm: bytes) -> None:
        self.ck, temp_h, self.key = _hkdf3(self.ck, ikm)
        self.mix_hash(temp_h)
        self.nonce = 0

    def encrypt_and_hash(self, plaintext: bytes) -> bytes:
        if self.key is None:
            self.mix_hash(plaintext)
            return plaintext
        ct = ChaCha20Poly1305(self.key).encrypt(_noise_nonce(self.nonce), plaintext, self.h)
        self.nonce += 1
        self.mix_hash(ct)
        return ct

    def decrypt_and_hash(self, ciphertext: bytes) -> bytes:
        if self.key is None:
            self.mix_hash(ciphertext)
            return ciphertext
        try:
            pt = ChaCha20Poly1305(self.key).decrypt(_noise_nonce(self.nonce), ciphertext, self.h)
        except InvalidTag as exc:
            raise AuthenticationError(
                "noise_handshake_failed",
                "Noise E2EE handshake authentication failed.",
            ) from exc
        self.nonce += 1
        self.mix_hash(ciphertext)
        return pt

    def split(self) -> tuple[bytes, bytes]:
        return _hkdf2(self.ck, b"")


def _normalize_psk(psk: bytes | None) -> bytes | None:
    if psk is None:
        return None
    if len(psk) == 32:
        return psk
    return hashlib.sha256(psk).digest()


class NoiseNkInitiator:
    """Client-side Noise_NK / Noise_NKpsk2 handshake initiator pinned to node's X25519 key."""

    def __init__(
        self,
        *,
        responder_static_pub: bytes,
        psk: bytes | None = None,
    ) -> None:
        """Initialize pinned Noise_NK (or Noise_NKpsk2 when `psk` supplied) initiator."""
        self._rs = responder_static_pub
        self._psk = _normalize_psk(psk)
        proto = _NOISE_NKPSK2_PROTO if self._psk is not None else _NOISE_NK_PROTO
        self._state = _NoiseSymmetricState(proto, responder_static_pub)
        self._ephemeral = generate_x25519_keypair()

    def write_message_1(self, payload: bytes = b"") -> bytes:
        """Produce Noise message 1 (`-> e, es`)."""
        self._state.mix_hash(self._ephemeral.public_bytes)
        if self._psk is not None:
            self._state.mix_key(self._ephemeral.public_bytes)
        self._state.mix_key(_x25519_dh(self._ephemeral.private_bytes, self._rs))
        enc_payload = self._state.encrypt_and_hash(payload)
        return self._ephemeral.public_bytes + enc_payload

    def read_message_2(self, message: bytes) -> tuple[bytes, NoiseTransportSession]:
        """Process Noise message 2 (`<- e, ee[, psk]`) and return payload + transport tunnel."""
        if len(message) < 32:
            raise AuthenticationError("noise_handshake_failed", "Truncated Noise message 2.")
        re_pub = message[:32]
        rest = message[32:]
        self._state.mix_hash(re_pub)
        if self._psk is not None:
            self._state.mix_key(re_pub)
        self._state.mix_key(_x25519_dh(self._ephemeral.private_bytes, re_pub))
        if self._psk is not None:
            self._state.mix_key_and_hash(self._psk)
        payload = self._state.decrypt_and_hash(rest)
        c1, c2 = self._state.split()
        session = NoiseTransportSession(
            send_key=c1,
            recv_key=c2,
            handshake_hash=self._state.h,
        )
        return payload, session


class NoiseNkResponder:
    """Sovereign-Node Noise_NK / Noise_NKpsk2 handshake responder."""

    def __init__(
        self,
        *,
        static_keypair: X25519Keypair,
        psk: bytes | None = None,
    ) -> None:
        """Initialize responder with Sovereign Node's static X25519 transport keypair."""
        self._s = static_keypair
        self._psk = _normalize_psk(psk)
        proto = _NOISE_NKPSK2_PROTO if self._psk is not None else _NOISE_NK_PROTO
        self._state = _NoiseSymmetricState(proto, static_keypair.public_bytes)
        self._re_pub: bytes | None = None

    def read_message_1(self, message: bytes) -> bytes:
        """Process Noise message 1 (`-> e, es`) and return authenticated client payload."""
        if len(message) < 32:
            raise AuthenticationError("noise_handshake_failed", "Truncated Noise message 1.")
        re_pub = message[:32]
        rest = message[32:]
        self._re_pub = re_pub
        self._state.mix_hash(re_pub)
        if self._psk is not None:
            self._state.mix_key(re_pub)
        self._state.mix_key(_x25519_dh(self._s.private_bytes, re_pub))
        return self._state.decrypt_and_hash(rest)

    def write_message_2(self, payload: bytes = b"") -> tuple[bytes, NoiseTransportSession]:
        """Produce Noise message 2 (`<- e, ee[, psk]`) and establish transport tunnel."""
        if self._re_pub is None:
            raise ValidationError(
                "noise_state_error", "read_message_1 must precede write_message_2."
            )
        ephemeral = generate_x25519_keypair()
        self._state.mix_hash(ephemeral.public_bytes)
        if self._psk is not None:
            self._state.mix_key(ephemeral.public_bytes)
        self._state.mix_key(_x25519_dh(ephemeral.private_bytes, self._re_pub))
        if self._psk is not None:
            self._state.mix_key_and_hash(self._psk)
        enc_payload = self._state.encrypt_and_hash(payload)
        c1, c2 = self._state.split()
        session = NoiseTransportSession(
            send_key=c2,
            recv_key=c1,
            handshake_hash=self._state.h,
        )
        return ephemeral.public_bytes + enc_payload, session


def random_token_b64u(num_bytes: int = 32) -> str:
    """Generate a `>= 256`-bit CSPRNG token encoded in unpadded Base64URL."""
    return b64u_encode(os.urandom(num_bytes))
