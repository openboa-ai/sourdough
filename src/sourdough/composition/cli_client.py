"""L6 CLI Client Core: encrypted local step-up key storage, profiles, and Ed25519 HTTP signing."""

from __future__ import annotations

import base64
import binascii
import contextlib
import fcntl
import getpass
import json
import os
import sys
import threading
import time
import urllib.parse
from dataclasses import dataclass
from typing import TYPE_CHECKING

import httpx
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

from sourdough.foundation.types import sha256_hex
from sourdough.security.crypto import (
    canonical_http_signing_payload,
    ed25519_public_from_private,
    generate_ed25519_keypair,
    random_token_b64u,
    sign_ed25519,
)

if TYPE_CHECKING:
    import pathlib
    from collections.abc import Callable, Iterator

_STEPUP_ENVELOPE_AAD = b"sourdough-cli-stepup-v1"
_SCRYPT_N = 1 << 15
_SCRYPT_R = 8
_SCRYPT_P = 1
_SCRYPT_KEY_LEN = 32
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})


def _b64u_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64u_decode(encoded: str) -> bytes:
    pad = "=" * ((4 - len(encoded) % 4) % 4)
    return base64.urlsafe_b64decode(encoded + pad)


def write_file_0600(path: pathlib.Path, content: str | bytes) -> None:
    """Atomically write `content` to `path` with strict `0600` permissions."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f"{path.suffix}.tmp.{os.getpid()}.{threading.get_ident()}")
    raw = content.encode("utf-8") if isinstance(content, str) else content
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        try:
            fh = os.fdopen(fd, "wb")
        except BaseException:
            os.close(fd)
            raise
        with fh:
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
        tmp.replace(path)
        path.chmod(0o600)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def is_loopback_url(base_url: str) -> bool:
    """Return True strictly when `base_url` targets an HTTP(S) loopback host."""
    parsed = urllib.parse.urlparse(base_url.strip())
    return parsed.scheme in {"http", "https"} and (parsed.hostname or "") in _LOOPBACK_HOSTS


def _derive_step_up_kek(passphrase: str, salt: bytes, *, n: int, r: int, p: int) -> bytes:
    kdf = Scrypt(salt=salt, length=_SCRYPT_KEY_LEN, n=n, r=r, p=p)
    return kdf.derive(passphrase.encode("utf-8"))


def encrypt_step_up_key_envelope(
    *,
    private_key_b64u: str,
    public_key_b64u: str,
    passphrase: str,
) -> dict[str, object]:
    """Encrypt a local-dev Ed25519 step-up private key with Scrypt + AES-256-GCM."""
    if not passphrase:
        raise ValueError("Step-up key passphrase must be non-empty.")
    salt = os.urandom(16)
    nonce = os.urandom(12)
    kek = _derive_step_up_kek(passphrase, salt, n=_SCRYPT_N, r=_SCRYPT_R, p=_SCRYPT_P)
    ct = AESGCM(kek).encrypt(nonce, private_key_b64u.encode("utf-8"), _STEPUP_ENVELOPE_AAD)
    return {
        "v": 1,
        "kdf": "scrypt",
        "n": _SCRYPT_N,
        "r": _SCRYPT_R,
        "p": _SCRYPT_P,
        "salt_b64u": _b64u_encode(salt),
        "nonce_b64u": _b64u_encode(nonce),
        "ciphertext_b64u": _b64u_encode(ct),
        "public_key_ed25519": public_key_b64u,
    }


def decrypt_step_up_key_envelope(envelope: dict[str, object], passphrase: str) -> str:
    """Decrypt and verify a passphrase-protected local-dev Ed25519 step-up key."""
    if envelope.get("v") != 1 or envelope.get("kdf") != "scrypt":
        raise ValueError("Unsupported encrypted step-up key envelope format.")
    n_val, r_val, p_val = envelope.get("n"), envelope.get("r"), envelope.get("p")
    salt_s = envelope.get("salt_b64u")
    nonce_s = envelope.get("nonce_b64u")
    ct_s = envelope.get("ciphertext_b64u")
    expected_pub = envelope.get("public_key_ed25519")
    if (
        not isinstance(n_val, int)
        or isinstance(n_val, bool)
        or not (1 << 14 <= n_val <= 1 << 20)
        or not isinstance(r_val, int)
        or isinstance(r_val, bool)
        or not (1 <= r_val <= 16)
        or not isinstance(p_val, int)
        or isinstance(p_val, bool)
        or not (1 <= p_val <= 8)
        or not isinstance(salt_s, str)
        or not isinstance(nonce_s, str)
        or not isinstance(ct_s, str)
        or not isinstance(expected_pub, str)
    ):
        raise ValueError("Malformed encrypted step-up key envelope.")
    try:
        salt = _b64u_decode(salt_s)
        nonce = _b64u_decode(nonce_s)
        ct = _b64u_decode(ct_s)
        kek = _derive_step_up_kek(passphrase, salt, n=n_val, r=r_val, p=p_val)
        priv = AESGCM(kek).decrypt(nonce, ct, _STEPUP_ENVELOPE_AAD).decode("utf-8").strip()
    except (ValueError, binascii.Error, InvalidTag, UnicodeDecodeError) as exc:
        raise ValueError("Failed to unlock encrypted step-up key (invalid passphrase).") from exc
    if ed25519_public_from_private(priv) != expected_pub:
        raise ValueError("Decrypted step-up key does not match recorded public key.")
    return priv


def _prompt_passphrase(prompt: str, *, confirm: bool = False) -> str:
    env_pw = os.environ.get("SOURDOUGH_STEPUP_PASSPHRASE")
    if env_pw is not None and env_pw != "":
        return env_pw
    if not sys.stdin.isatty():
        raise SystemExit(
            "Step-up passphrase required (run interactively or set SOURDOUGH_STEPUP_PASSPHRASE)."
        )
    pw = getpass.getpass(prompt)
    if not pw:
        raise SystemExit("Step-up passphrase cannot be empty.")
    if confirm:
        pw2 = getpass.getpass("Confirm step-up passphrase: ")
        if pw != pw2:
            raise SystemExit("Passphrases did not match.")
    return pw


@contextlib.contextmanager
def _identity_dir_lock(data_dir: pathlib.Path) -> Iterator[None]:
    """Acquire exclusive advisory lock serializing key file creation across CLI processes."""
    data_dir.mkdir(parents=True, exist_ok=True)
    lock_path = data_dir / ".identity.lock"
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def ensure_encrypted_step_up_key(
    data_dir: pathlib.Path,
    *,
    passphrase_provider: Callable[[str], str] | None = None,
) -> tuple[pathlib.Path, str]:
    """Load public key from `<data_dir>/stepup.key.enc`, or create it atomically encrypted."""
    enc_path = data_dir / "stepup.key.enc"
    with _identity_dir_lock(data_dir):
        if enc_path.is_file():
            loaded = json.loads(enc_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict) and isinstance(loaded.get("public_key_ed25519"), str):
                return enc_path, loaded["public_key_ed25519"]
            raise SystemExit(f"Corrupted encrypted step-up key envelope at {enc_path}.")
        kp = generate_ed25519_keypair()
        pw = (
            passphrase_provider("create")
            if passphrase_provider is not None
            else _prompt_passphrase("Set passphrase for local-dev step-up key: ", confirm=True)
        )
        envelope = encrypt_step_up_key_envelope(
            private_key_b64u=kp.private_key_b64u,
            public_key_b64u=kp.public_key_b64u,
            passphrase=pw,
        )
        write_file_0600(enc_path, json.dumps(envelope, indent=2, sort_keys=True) + "\n")
        return enc_path, kp.public_key_b64u


@dataclass(frozen=True, slots=True)
class CliIdentity:
    """Local CLI Ed25519 device keypair plus optional step-up key reference (never cached plain)."""

    private_key_b64u: str
    public_key_b64u: str
    step_up_private_key_b64u: str | None = None
    step_up_public_key_b64u: str | None = None
    step_up_key_path: pathlib.Path | None = None

    @property
    def fingerprint_sha256(self) -> str:
        """Return canonical lowercase hex fingerprint."""
        return sha256_hex(self.public_key_b64u)


def load_or_create_cli_identity(data_dir: pathlib.Path) -> CliIdentity:
    """Atomically load/create `device.key` (`0600`) and read `stepup.key.enc` metadata."""
    dev_path = data_dir / "device.key"
    enc_path = data_dir / "stepup.key.enc"
    with _identity_dir_lock(data_dir):
        if dev_path.is_file():
            priv = dev_path.read_text(encoding="utf-8").strip()
            pub = ed25519_public_from_private(priv)
        else:
            kp = generate_ed25519_keypair()
            write_file_0600(dev_path, kp.private_key_b64u + "\n")
            priv, pub = kp.private_key_b64u, kp.public_key_b64u

        su_pub: str | None = None
        su_path: pathlib.Path | None = None
        if enc_path.is_file():
            loaded = json.loads(enc_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict) and isinstance(loaded.get("public_key_ed25519"), str):
                su_pub = loaded["public_key_ed25519"]
                su_path = enc_path
    return CliIdentity(
        private_key_b64u=priv,
        public_key_b64u=pub,
        step_up_private_key_b64u=None,
        step_up_public_key_b64u=su_pub,
        step_up_key_path=su_path,
    )


def load_cli_profile(data_dir: pathlib.Path) -> dict[str, str]:
    """Load active target URL & company ID from `<data_dir>/cli-profile.json`."""
    prof_path = data_dir / "cli-profile.json"
    if not prof_path.is_file():
        return {"url": "http://127.0.0.1:4310", "company_id": ""}
    loaded = json.loads(prof_path.read_text(encoding="utf-8"))
    return {str(k): str(v) for k, v in loaded.items()} if isinstance(loaded, dict) else {}


def save_cli_profile(data_dir: pathlib.Path, profile: dict[str, str]) -> None:
    """Persist CLI active target profile safely."""
    write_file_0600(
        data_dir / "cli-profile.json", json.dumps(profile, indent=2, sort_keys=True) + "\n"
    )


def resolve_step_up_enrollment(
    *,
    base_url: str,
    data_dir: pathlib.Path,
    requested_kind: str,
    credential_id: str | None,
    public_key_cose: str | None,
    require_owner_credential: bool,
    passphrase_provider: Callable[[str], str] | None = None,
) -> dict[str, object]:
    """Resolve enrollment step-up fields safely for loopback local-dev vs production WebAuthn."""
    kind = requested_kind.strip().lower()
    if kind not in {"auto", "webauthn_uv", "local_dev_key", "none"}:
        raise SystemExit(f"Unsupported --step-up-kind: {requested_kind!r}")
    if kind == "webauthn_uv":
        if not (
            credential_id and credential_id.strip() and public_key_cose and public_key_cose.strip()
        ):
            raise SystemExit(
                "`--step-up-kind webauthn_uv` requires both "
                "`--step-up-credential-id` and `--step-up-public-key-cose`."
            )
        return {
            "step_up_credential_kind": "webauthn_uv",
            "step_up_credential_id": credential_id.strip(),
            "step_up_public_key_cose": public_key_cose.strip(),
        }
    if kind == "none":
        return {"step_up_credential_kind": "none"}
    if (
        kind == "auto"
        and credential_id
        and credential_id.strip()
        and public_key_cose
        and public_key_cose.strip()
    ):
        return {
            "step_up_credential_kind": "webauthn_uv",
            "step_up_credential_id": credential_id.strip(),
            "step_up_public_key_cose": public_key_cose.strip(),
        }
    if kind == "local_dev_key" or (kind == "auto" and is_loopback_url(base_url)):
        if not is_loopback_url(base_url):
            raise SystemExit(
                "`local_dev_key` is permitted strictly on loopback URLs "
                "(`127.0.0.1`/`::1`/`localhost`)."
            )
        _enc_path, su_pub = ensure_encrypted_step_up_key(
            data_dir, passphrase_provider=passphrase_provider
        )
        return {
            "step_up_credential_kind": "local_dev_key",
            "step_up_public_key_cose": su_pub,
        }
    if require_owner_credential:
        raise SystemExit(
            "Production/non-loopback nodes reject `local_dev_key` step-up. Pass "
            "`--step-up-kind webauthn_uv --step-up-credential-id <id> "
            "--step-up-public-key-cose <b64u>`, "
            "or explicitly pass `--step-up-kind none` for a non-step-up CLI device."
        )
    return {"step_up_credential_kind": "none"}


class SignedApiClient:
    """Thin Ed25519-signed HTTP client speaking `/api/v1` with encrypted/delegated step-up."""

    def __init__(
        self,
        *,
        base_url: str,
        identity: CliIdentity,
        transport: httpx.BaseTransport | None = None,
        passphrase_provider: Callable[[str], str] | None = None,
        step_up_assertion_provider: Callable[[dict[str, object]], str] | None = None,
    ) -> None:
        """Initialize thin API client over Direct HTTP or an injected test transport."""
        self.base_url = base_url.rstrip("/")
        self.identity = identity
        self._transport = transport
        self._passphrase_provider = passphrase_provider
        self._step_up_assertion_provider = step_up_assertion_provider
        self._client = httpx.Client(
            base_url=self.base_url,
            transport=transport,
            timeout=60.0,
        )

    def close(self) -> None:
        """Close underlying HTTP connection pool."""
        self._client.close()

    def signed_headers(
        self,
        *,
        scope: str,
        method: str,
        path_and_query: str,
        body: bytes,
        extra: dict[str, str] | None = None,
    ) -> dict[str, str]:
        """Compute canonical `sourdough-http-v1` Ed25519 headers."""
        ts = str(int(time.time()))
        nonce = random_token_b64u(16)
        payload = canonical_http_signing_payload(
            scope=scope,
            method=method.upper(),
            path_and_query=path_and_query,
            timestamp_s=ts,
            nonce=nonce,
            body_sha256=sha256_hex(body),
        )
        sig = sign_ed25519(self.identity.private_key_b64u, payload)
        hdrs = {
            "X-Sourdough-Key-Fingerprint": self.identity.fingerprint_sha256,
            "X-Sourdough-Timestamp": ts,
            "X-Sourdough-Nonce": nonce,
            "X-Sourdough-Signature": sig,
        }
        if extra:
            hdrs.update(extra)
        return hdrs

    def _lookup_enrolled_step_up_kind(self, company_id: str) -> str | None:
        """Query company devices to determine this CLI device's enrolled step-up kind."""
        cursor: str | None = None
        for _ in range(20):
            params: dict[str, str] = {"limit": "200"}
            if cursor:
                params["cursor"] = cursor
            path = f"/api/v1/companies/{company_id}/devices?{urllib.parse.urlencode(params)}"
            status, payload = self.request_json("GET", path, scope=company_id)
            if status != 200:
                return None
            items = payload.get("items")
            if not isinstance(items, list):
                return None
            for item in items:
                if (
                    isinstance(item, dict)
                    and item.get("key_fingerprint_sha256") == self.identity.fingerprint_sha256
                    and item.get("revoked_at") is None
                ):
                    kind = item.get("step_up_credential_kind")
                    return kind if isinstance(kind, str) else None
            next_cur = payload.get("next_cursor")
            if not payload.get("has_more") or not isinstance(next_cur, str) or not next_cur:
                break
            cursor = next_cur
        return None

    def _unlock_local_dev_step_up_key(self) -> str:
        if self.identity.step_up_private_key_b64u is not None:
            return self.identity.step_up_private_key_b64u
        if not (is_loopback_url(self.base_url) and self.identity.step_up_key_path is not None):
            raise SystemExit(
                "This device is enrolled with local_dev_key, but no loopback encrypted "
                "stepup.key.enc is available to unlock."
            )
        loaded = json.loads(self.identity.step_up_key_path.read_text(encoding="utf-8"))
        if not isinstance(loaded, dict):
            raise SystemExit("Corrupted encrypted step-up key envelope.")
        pw = (
            self._passphrase_provider("unlock")
            if self._passphrase_provider is not None
            else _prompt_passphrase("Unlock local-dev step-up key passphrase: ", confirm=False)
        )
        try:
            return decrypt_step_up_key_envelope(loaded, pw)
        except ValueError as exc:
            raise SystemExit(str(exc)) from exc

    def _produce_step_up_assertion(
        self, challenge: dict[str, object], digest: str, *, company_id: str
    ) -> str:
        if self._step_up_assertion_provider is not None:
            return self._step_up_assertion_provider(challenge)
        enrolled_kind = self._lookup_enrolled_step_up_kind(company_id)
        if enrolled_kind == "none":
            raise SystemExit(
                "This CLI device is enrolled with step_up_credential_kind='none' and cannot "
                "complete step-up verification; enroll a step-up capable owner device."
            )
        if enrolled_kind == "local_dev_key":
            priv = self._unlock_local_dev_step_up_key()
            return sign_ed25519(priv, digest.encode("ascii"))
        if sys.stdin.isatty():
            sys.stderr.write(
                f"Step-up verification required:\n"
                f"  challenge_id: {challenge.get('challenge_id')}\n"
                f"  canonical_digest_sha256: {digest}\n"
                f"  expires_at: {challenge.get('expires_at', '')}\n"
            )
            pasted = input("Paste signed WebAuthn assertion JSON: ").strip()
            if pasted:
                return pasted
        raise SystemExit(
            f"Step-up verification required (challenge_id={challenge.get('challenge_id')}, "
            f"canonical_digest_sha256={digest}). Sign this challenge with an enrolled "
            "webauthn_uv owner device or pass a WebAuthn assertion provider."
        )

    def request_json(
        self,
        method: str,
        path_and_query: str,
        *,
        scope: str,
        json_body: dict[str, object] | None = None,
        raw_body: bytes | None = None,
        extra_headers: dict[str, str] | None = None,
        step_up_company_id: str | None = None,
        confirm_slug: str = "",
    ) -> tuple[int, dict[str, object]]:
        """Execute signed `/api/v1` request, unlocking step-up only when required."""
        body_bytes = (
            raw_body
            if raw_body is not None
            else (
                json.dumps(json_body, sort_keys=True).encode("utf-8")
                if json_body is not None
                else b""
            )
        )
        req = self._client.build_request(method.upper(), path_and_query, content=body_bytes)
        wire_target = req.url.raw_path.decode("ascii")
        hdrs_extra: dict[str, str] = dict(extra_headers or {})
        if json_body is not None:
            hdrs_extra.setdefault("Content-Type", "application/json")
        if confirm_slug:
            hdrs_extra["X-Confirm-Company-Slug"] = confirm_slug
        if step_up_company_id is not None:
            chg_status, chg_data = self.request_json(
                "POST",
                f"/api/v1/companies/{step_up_company_id}/auth/challenge",
                scope=step_up_company_id,
                json_body={
                    "method": method.upper(),
                    "path_and_query": wire_target,
                    "body_sha256": sha256_hex(body_bytes),
                    "confirm_slug_header": confirm_slug,
                },
            )
            challenge_id = chg_data.get("challenge_id")
            digest = chg_data.get("canonical_digest_sha256")
            if (
                chg_status != 200
                or not isinstance(challenge_id, str)
                or not isinstance(digest, str)
            ):
                return chg_status, chg_data
            assertion = self._produce_step_up_assertion(
                chg_data, digest, company_id=step_up_company_id
            )
            hdrs_extra["X-Sourdough-Step-Up-Challenge"] = challenge_id
            hdrs_extra["X-Sourdough-Step-Up-Assertion"] = assertion

        hdrs = self.signed_headers(
            scope=scope,
            method=method,
            path_and_query=wire_target,
            body=body_bytes,
            extra=hdrs_extra,
        )
        req.headers.update(hdrs)
        resp = self._client.send(req)
        try:
            parsed = resp.json()
            data = parsed if isinstance(parsed, dict) else {"value": parsed}
        except ValueError:
            data = {"raw": resp.text}
        return resp.status_code, data

    def request_bytes(
        self,
        method: str,
        path_and_query: str,
        *,
        scope: str,
    ) -> tuple[int, bytes]:
        """Execute signed binary download (e.g. `/export` or `/blobs`)."""
        req = self._client.build_request(method.upper(), path_and_query)
        wire_target = req.url.raw_path.decode("ascii")
        hdrs = self.signed_headers(
            scope=scope,
            method=method,
            path_and_query=wire_target,
            body=b"",
        )
        req.headers.update(hdrs)
        resp = self._client.send(req)
        return resp.status_code, resp.content

    def post_unsigned(
        self,
        path_and_query: str,
        *,
        raw_body: bytes,
        headers: dict[str, str],
    ) -> tuple[int, dict[str, object]]:
        """Send an unsigned or externally-signed POST (e.g. `/pair` or `/recover`)."""
        resp = self._client.post(path_and_query, content=raw_body, headers=headers)
        try:
            parsed = resp.json()
            data = parsed if isinstance(parsed, dict) else {"value": parsed}
        except ValueError:
            data = {"raw": resp.text}
        return resp.status_code, data
